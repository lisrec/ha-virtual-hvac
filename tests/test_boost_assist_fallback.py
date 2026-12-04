"""Real-HA behavior and safety tests for optional BOOST AC heat-assist fallback."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import MappingProxyType

import pytest
from ha_fixtures import MockConfigEntry, async_fire_time_changed
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.dt import utcnow
from test_integration import entity_id
from test_winter_regressions import register_devices, room_config, set_climate

from custom_components.virtual_hvac import actuators
from custom_components.virtual_hvac.control import OutputMode, Preset, VirtualMode
from custom_components.virtual_hvac.diagnostics import async_get_config_entry_diagnostics
from custom_components.virtual_hvac.models import ControllerConfig
from custom_components.virtual_hvac.runtime import ControllerRuntime


async def _setup_loaded_room(
    hass,
    *,
    room_overrides: dict[str, object] | None = None,
    shared_relay: str | None = None,
):
    """Set up a real controller config entry and room subentry through HA."""
    cfg = room_config(**(room_overrides or {}))
    subentry = ConfigSubentry(
        data=MappingProxyType(cfg.to_mapping()),
        subentry_type="room",
        title=cfg.name,
        unique_id=None,
    )
    entry = MockConfigEntry(
        domain="virtual_hvac",
        data={
            "name": "Boost Controller",
            "shared_heat_source_entity_id": shared_relay,
            "enable_safe_heating_delay": False,
        },
        subentries_data=[subentry.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    controller = entry.runtime_data
    room = controller.rooms[subentry.subentry_id]
    ids = {
        "climate": entity_id(hass, "climate", entry, subentry, "climate"),
        "demand": entity_id(hass, "binary_sensor", entry, subentry, "heat_demand"),
        "status": entity_id(hass, "sensor", entry, subentry, "status"),
    }
    return entry, controller, room, ids


def _apply_climate_event(hass, service: str, data: dict[str, object]) -> None:
    eid = str(data["entity_id"])
    old = hass.states.get(eid)
    assert old is not None
    if service == "set_hvac_mode":
        hass.states.async_set(eid, str(data["hvac_mode"]), old.attributes)
    elif service == "set_temperature":
        hass.states.async_set(eid, old.state, old.attributes | {"temperature": data["temperature"]})


async def _start_controller(
    hass,
    entry_id: str,
    *,
    room_overrides: dict[str, object] | None = None,
    shared_relay: str | None = None,
):
    controller = ControllerRuntime(
        hass,
        entry_id,
        ControllerConfig(
            name="Boost controller",
            shared_heat_source_entity_id=shared_relay,
            enable_safe_heating_delay=False,
        ),
        {"room": room_config(**(room_overrides or {}))},
    )
    await controller.async_start()
    await controller.async_finish_startup()
    await hass.async_block_till_done()
    return controller, controller.rooms["room"]


@pytest.mark.asyncio
async def test_boost_withheld_ac_assist_real_ha_facade_and_diagnostics(hass, monkeypatch) -> None:
    """Production repro: withheld AC heat keeps TRV and CO stable with truthful HA state."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=22)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "18.9", {"unit_of_measurement": "°C"})
    hass.states.async_set("binary_sensor.window", "off")
    hass.states.async_set("switch.rapid", "off")
    hass.states.async_set("switch.shared", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    entry, controller, room, ids = await _setup_loaded_room(
        hass,
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "window_entity_ids": ("binary_sensor.window",),
            "window_open_delay_minutes": 0,
            "rapid_entity_id": "switch.rapid",
            "trv_target_offset": 2.0,
            "boost_ac_heat_assist": True,
        },
        shared_relay="switch.shared",
    )

    withhold_ac_heat = True
    trv_calls: list[tuple[str, dict[str, object]]] = []
    ac_calls: list[tuple[str, dict[str, object]]] = []

    async def on_service(event) -> None:
        if event.data["domain"] != "climate":
            return
        data = dict(event.data["service_data"])
        eid = data.get("entity_id")
        if eid not in {"climate.ac", "climate.trv"}:
            return
        service = event.data["service"]
        if eid == "climate.trv":
            trv_calls.append((service, data))
        elif eid == "climate.ac":
            ac_calls.append((service, data))
            if (
                withhold_ac_heat
                and service == "set_hvac_mode"
                and data["hvac_mode"] == HVACMode.HEAT
            ):
                # Emulate cloud integration withholding command: returns cleanly, AC stays OFF.
                return
        _apply_climate_event(hass, service, data)

    unsub = hass.bus.async_listen(EVENT_CALL_SERVICE, on_service)
    try:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": ids["climate"], "preset_mode": "boost"},
            blocking=True,
        )
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": ids["climate"], "temperature": 22.0, "hvac_mode": "heat"},
            blocking=True,
        )
        await hass.async_block_till_done()

        # Primary heat is active and truthful; BOOST intent is preserved without faking assist.
        facade = hass.states.get(ids["climate"])
        assert facade is not None
        assert facade.state == HVACMode.HEAT
        assert facade.attributes["preset_mode"] == Preset.BOOST.value
        assert facade.attributes["temperature"] == 22.0
        assert facade.attributes["hvac_action"] == HVACAction.HEATING
        assert facade.attributes["controller_status"] == "ac_heat_assist_degraded"
        assert facade.attributes["physical_output_status"] == "outputs_degraded_primary_only"
        assert hass.states.get(ids["status"]).state == "ac_heat_assist_degraded"
        assert hass.states.get(ids["demand"]).state == "on"
        assert room.decision.output_mode is OutputMode.HEAT
        assert room.decision.ac_target_temperature is None
        assert room.decision.rapid is False
        assert room.heat_demand
        assert controller.aggregate_heat_demand
        assert hass.states.get("switch.shared").state == "on"
        assert hass.states.get("climate.trv").state == HVACMode.HEAT
        assert hass.states.get("climate.trv").attributes["temperature"] == 24.0
        assert hass.states.get("climate.ac").state == HVACMode.OFF
        assert hass.states.get("switch.rapid").state == "off"
        # TRV was never cycled OFF; AC received explicit OFF cancellation after failed HEAT.
        assert not any(data.get("hvac_mode") == HVACMode.OFF for _, data in trv_calls)
        assert ("set_hvac_mode", {"entity_id": "climate.ac", "hvac_mode": HVACMode.OFF}) in ac_calls

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["rooms"][0]["runtime"] == {
            "available": True,
            "valid_temperature_sensor_count": 1,
            "mode": "heat",
            "preset": "boost",
            "output_mode": "heat",
            "heat_demand": True,
            "status": "ac_heat_assist_degraded",
            "physical_status": "outputs_degraded_primary_only",
            "retry_after_seconds": 30,
        }

        # Fresh temperature reports during backoff must not chatter TRV or tight-loop AC.
        trv_calls.clear()
        ac_calls.clear()
        for temp in ("18.8", "18.7", "18.6"):
            hass.states.async_set("sensor.winter", temp, {"unit_of_measurement": "°C"})
            await hass.async_block_till_done()
        assert trv_calls == []
        assert ac_calls == []
        assert room.heat_demand
        assert room.status == "ac_heat_assist_degraded"

        # Target change during backoff updates TRV smoothly without touching AC or dropping heat.
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": ids["climate"], "temperature": 23.0},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert hass.states.get("climate.trv").state == HVACMode.HEAT
        assert hass.states.get("climate.trv").attributes["temperature"] == 25.0
        assert not any(data.get("hvac_mode") == HVACMode.OFF for _, data in trv_calls)
        assert ac_calls == []
    finally:
        withhold_ac_heat = False
        assert await hass.config_entries.async_unload(entry.entry_id)
        unsub()


@pytest.mark.asyncio
async def test_boost_withheld_ac_assist_backoff_curve_and_auto_recovery(
    hass, freezer, monkeypatch
) -> None:
    """Degraded BOOST retries on 30/60/120/240/300s backoff with zero TRV chatter and recovers."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=22)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "18.9", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    hass.states.async_set("switch.shared", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        "boost-backoff",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "rapid_entity_id": "switch.rapid",
            "trv_target_offset": 2.0,
            "boost_ac_heat_assist": True,
        },
        shared_relay="switch.shared",
    )

    withhold_ac_heat = True
    trv_calls: list[tuple[str, dict[str, object]]] = []
    ac_calls: list[tuple[str, dict[str, object]]] = []

    async def climate_service(call) -> None:
        data = dict(call.data)
        eid = data["entity_id"]
        if eid == "climate.trv":
            trv_calls.append((call.service, data))
        elif eid == "climate.ac":
            ac_calls.append((call.service, data))
            if (
                withhold_ac_heat
                and call.service == "set_hvac_mode"
                and data["hvac_mode"] == HVACMode.HEAT
            ):
                return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_temperature_intent(22.0, VirtualMode.HEAT)
        await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.HEAT
        assert room.status == "ac_heat_assist_degraded"
        assert room.physical_status == "outputs_degraded_primary_only"
        assert room.decision.retry_after_seconds == 30
        assert hass.states.get("switch.shared").state == "on"
        assert not any(data.get("hvac_mode") == HVACMode.OFF for _, data in trv_calls)

        # Sensor updates and target change during initial 30s backoff keep remaining deadline.
        trv_calls.clear()
        ac_calls.clear()
        for temp in ("18.8", "18.7", "18.6"):
            freezer.tick(timedelta(seconds=5))
            hass.states.async_set("sensor.winter", temp, {"unit_of_measurement": "°C"})
            await hass.async_block_till_done()
        assert trv_calls == []
        assert ac_calls == []

        await room.async_set_target_temperature(23.0)
        await hass.async_block_till_done()
        assert hass.states.get("climate.trv").attributes["temperature"] == 25.0
        assert not any(data.get("hvac_mode") == HVACMode.OFF for _, data in trv_calls)
        assert ac_calls == []

        # Remaining 15s of initial 30s backoff, then 60 -> 120 -> 240 -> 300 -> 300s cap.
        async def flush_retry() -> None:
            # Allow asyncio.timeout(0.0) under freezegun to exit cancelling state before blocking.
            await asyncio.sleep(0)
            await hass.async_block_till_done()

        trv_calls.clear()
        freezer.tick(timedelta(seconds=14))
        async_fire_time_changed(hass, utcnow())
        await flush_retry()
        assert ac_calls == []
        freezer.tick(timedelta(seconds=2))
        async_fire_time_changed(hass, utcnow())
        await flush_retry()
        assert len([c for c in ac_calls if c[1].get("hvac_mode") == HVACMode.HEAT]) == 1
        assert trv_calls == []
        assert room.decision.retry_after_seconds == 60

        for expected_delay, next_delay in ((60, 120), (120, 240), (240, 300), (300, 300)):
            ac_calls.clear()
            hass.states.async_set(
                "sensor.winter", "18.6", {"unit_of_measurement": "°C"}, force_update=True
            )
            freezer.tick(timedelta(seconds=expected_delay - 1))
            async_fire_time_changed(hass, utcnow())
            await flush_retry()
            assert ac_calls == []
            hass.states.async_set(
                "sensor.winter", "18.6", {"unit_of_measurement": "°C"}, force_update=True
            )
            freezer.tick(timedelta(seconds=2))
            async_fire_time_changed(hass, utcnow())
            await flush_retry()
            assert len([c for c in ac_calls if c[1].get("hvac_mode") == HVACMode.HEAT]) == 1
            assert trv_calls == []
            assert room.decision.retry_after_seconds == next_delay

        # When AC recovers, the next scheduled retry converges automatically to HEAT_ASSIST.
        withhold_ac_heat = False
        hass.states.async_set(
            "sensor.winter", "18.6", {"unit_of_measurement": "°C"}, force_update=True
        )
        freezer.tick(timedelta(seconds=299))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        hass.states.async_set(
            "sensor.winter", "18.6", {"unit_of_measurement": "°C"}, force_update=True
        )
        freezer.tick(timedelta(seconds=2))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.HEAT_ASSIST
        assert room.status == "heat_demand"
        assert room.physical_status == "outputs_confirmed"
        assert room.heat_demand
        assert hass.states.get("climate.ac").state == HVACMode.HEAT
        assert hass.states.get("climate.ac").attributes["temperature"] == 23.0
        assert hass.states.get("switch.rapid").state == "on"
        assert hass.states.get("climate.trv").state == HVACMode.HEAT
        assert trv_calls == []
    finally:
        withhold_ac_heat = False
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["mode_rejected", "target_rejected", "rapid_rejected", "ac_off_rejected"]
)
async def test_boost_service_rejection_degrades_only_when_auxiliary_off_is_confirmed(
    hass, monkeypatch, fault
) -> None:
    """Service rejections degrade safely when aux confirms OFF, and fail closed if OFF rejects."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        "boost-rejection",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "rapid_entity_id": "switch.rapid",
            "trv_target_offset": 2.0,
        },
    )

    reject = True

    async def climate_service(call) -> None:
        eid = call.data["entity_id"]
        old = hass.states.get(eid)
        assert old is not None
        if reject and eid == "climate.ac":
            if (
                fault == "mode_rejected"
                and call.service == "set_hvac_mode"
                and call.data["hvac_mode"] == HVACMode.HEAT
            ):
                raise ValueError("downstream rejected heat")
            if fault == "target_rejected" and call.service == "set_temperature":
                raise ValueError("downstream rejected target")
            if fault == "ac_off_rejected" and call.service == "set_hvac_mode":
                if call.data["hvac_mode"] == HVACMode.HEAT:
                    return
                if call.data["hvac_mode"] == HVACMode.OFF:
                    raise HomeAssistantError("downstream rejected off")
        _apply_climate_event(hass, call.service, dict(call.data))

    async def switch_on(call) -> None:
        if reject and fault == "rapid_rejected" and call.data["entity_id"] == "switch.rapid":
            raise HomeAssistantError("rapid switch rejected")
        hass.states.async_set(call.data["entity_id"], "on")

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)
    hass.services.async_register("switch", "turn_on", switch_on)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        if fault == "ac_off_rejected":
            assert room.decision.output_mode is OutputMode.OFF
            assert not room.heat_demand
            assert not controller.aggregate_heat_demand
            assert room.status == "ac_heat_assist_not_confirmed"
            assert hass.states.get("climate.trv").state == HVACMode.OFF
        else:
            assert room.decision.output_mode is OutputMode.HEAT
            assert room.heat_demand
            assert controller.aggregate_heat_demand
            assert room.preset is Preset.BOOST
            assert room.status == "ac_heat_assist_degraded"
            assert room.physical_status == "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.trv").attributes["temperature"] == 24.0
            assert hass.states.get("climate.ac").state == HVACMode.OFF
            assert hass.states.get("switch.rapid").state == "off"
    finally:
        reject = False
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "ac_unavailable",
        "ac_unknown",
        "ac_stuck_heat",
        "second_ac_stuck_heat",
        "rapid_unavailable",
        "rapid_stuck_on",
        "late_heat_unstoppable",
    ],
)
async def test_boost_fails_closed_when_auxiliary_neutral_cannot_be_confirmed(
    hass, monkeypatch, fault
) -> None:
    """Any unconfirmed/non-neutral/late/unknown auxiliary state must fail closed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    ac_entities: tuple[str, ...] = ("climate.ac",)
    if fault == "second_ac_stuck_heat":
        set_climate(hass, "climate.ac_two", target=19)
        ac_entities = ("climate.ac", "climate.ac_two")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    entry, controller, room, ids = await _setup_loaded_room(
        hass,
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ac_entities,
            "rapid_entity_id": "switch.rapid",
            "trv_target_offset": 2.0,
        },
    )

    fail_active = True

    async def switch_service(call) -> None:
        eid = call.data["entity_id"]
        if fail_active and eid == "switch.rapid":
            if call.service == "turn_on":
                if fault == "rapid_unavailable":
                    hass.states.async_set("switch.rapid", "unavailable")
                    return
                if fault == "rapid_stuck_on":
                    hass.states.async_set("switch.rapid", "on")
                    ac_old = hass.states.get("climate.ac")
                    assert ac_old is not None
                    hass.states.async_set("climate.ac", HVACMode.OFF, ac_old.attributes)
                    return
            if call.service == "turn_off" and fault == "rapid_stuck_on":
                return
        hass.states.async_set(eid, "on" if call.service == "turn_on" else "off")

    hass.services.async_register("switch", "turn_on", switch_service)
    hass.services.async_register("switch", "turn_off", switch_service)

    async def on_climate_service(event) -> None:
        if event.data["domain"] != "climate":
            return
        data = dict(event.data["service_data"])
        eid = data.get("entity_id")
        if eid not in {*ac_entities, "climate.trv"}:
            return
        service = event.data["service"]
        if fail_active and eid in ac_entities:
            old = hass.states.get(eid)
            assert old is not None
            if fault in ("ac_unavailable", "ac_unknown") and data.get("hvac_mode") == "heat":
                hass.states.async_set(
                    eid,
                    "unavailable" if fault == "ac_unavailable" else "unknown",
                    old.attributes,
                )
                return
            if fault == "ac_stuck_heat":
                if service == "set_temperature":
                    return
                if data.get("hvac_mode") == HVACMode.OFF:
                    return
            if fault == "second_ac_stuck_heat":
                if eid == "climate.ac_two" and data.get("hvac_mode") == HVACMode.HEAT:
                    return
                if eid == "climate.ac" and data.get("hvac_mode") == HVACMode.OFF:
                    return
            if fault == "late_heat_unstoppable":
                if data.get("hvac_mode") == HVACMode.HEAT:
                    return
                if data.get("hvac_mode") == HVACMode.OFF and old.state == HVACMode.HEAT:
                    return
        _apply_climate_event(hass, service, data)

    unsub = hass.bus.async_listen(EVENT_CALL_SERVICE, on_climate_service)
    try:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": ids["climate"], "preset_mode": "boost"},
            blocking=True,
        )
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": ids["climate"], "hvac_mode": "heat"},
            blocking=True,
        )
        await hass.async_block_till_done()

        if fault == "late_heat_unstoppable":
            assert room.status == "ac_heat_assist_degraded"
            assert room.heat_demand
            old_ac = hass.states.get("climate.ac")
            assert old_ac is not None
            hass.states.async_set("climate.ac", HVACMode.HEAT, old_ac.attributes)
            await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert not controller.aggregate_heat_demand
        assert room.status != "ac_heat_assist_degraded"
        assert room.physical_status != "outputs_degraded_primary_only"
        assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        fail_active = False
        for eid in ac_entities:
            set_climate(hass, eid)
        hass.states.async_set("switch.rapid", "off")
        assert await hass.config_entries.async_unload(entry.entry_id)
        unsub()


@pytest.mark.asyncio
async def test_late_heat_ack_during_degraded_boost_is_neutralized_and_refreshes_ac_clock(
    hass, freezer, monkeypatch
) -> None:
    """Late HEAT drift during degraded BOOST is stopped back to OFF without dropping TRV."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        "late-ack",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "enable_safe_cooling_delay": True,
            "minimum_seconds_cooling_off": 60,
        },
    )

    ac_off_calls = 0

    async def climate_service(call) -> None:
        nonlocal ac_off_calls
        data = dict(call.data)
        if data["entity_id"] == "climate.ac" and call.service == "set_hvac_mode":
            if data["hvac_mode"] == HVACMode.HEAT:
                return
            if data["hvac_mode"] == HVACMode.OFF:
                ac_off_calls += 1
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.status == "ac_heat_assist_degraded"
        off_before = ac_off_calls

        freezer.tick(timedelta(seconds=10))
        old_ac = hass.states.get("climate.ac")
        assert old_ac is not None
        hass.states.async_set("climate.ac", HVACMode.HEAT, old_ac.attributes)
        await hass.async_block_till_done()

        assert ac_off_calls == off_before + 1
        assert hass.states.get("climate.ac").state == HVACMode.OFF
        assert hass.states.get("climate.trv").state == HVACMode.HEAT
        assert room.heat_demand
        assert room.status == "ac_heat_assist_degraded"
        assert room._timestamps.elapsed(room._ac_timestamp_key, utcnow()) == 0.0
    finally:
        assert await controller.async_stop()


@pytest.mark.asyncio
async def test_ac_only_boost_has_no_primary_fallback(hass, monkeypatch) -> None:
    """Without independent primary heat, AC heat failure remains strictly fail-closed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    entry, _, room, ids = await _setup_loaded_room(
        hass,
        room_overrides={
            "heater_entity_ids": (),
            "shared_heat_request": False,
            "ac_entity_ids": ("climate.ac",),
        },
    )

    async def on_service(event) -> None:
        if event.data["domain"] != "climate":
            return
        data = dict(event.data["service_data"])
        if data.get("entity_id") != "climate.ac":
            return
        if event.data["service"] == "set_hvac_mode" and data["hvac_mode"] == HVACMode.HEAT:
            return
        _apply_climate_event(hass, event.data["service"], data)

    unsub = hass.bus.async_listen(EVENT_CALL_SERVICE, on_service)
    try:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": ids["climate"], "preset_mode": "boost"},
            blocking=True,
        )
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": ids["climate"], "hvac_mode": "heat"},
            blocking=True,
        )
        await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert room.status == "ac_heat_not_confirmed"
        assert room.physical_status == "outputs_neutral_after_failure"
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        unsub()


@pytest.mark.asyncio
async def test_shared_only_boost_fails_closed_on_assist_failure_and_preserves_boost_and_comfort(
    hass, freezer, monkeypatch
) -> None:
    """Shared-only BOOST never publishes degraded primary-only status; recovery & COMFORT work."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    hass.states.async_set("switch.shared", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        "shared-fail-closed",
        room_overrides={
            "heater_entity_ids": (),
            "shared_heat_request": True,
            "ac_entity_ids": ("climate.ac",),
            "rapid_entity_id": "switch.rapid",
        },
        shared_relay="switch.shared",
    )

    withhold_ac_heat = True
    withhold_shared_on = True

    async def climate_service(call) -> None:
        data = dict(call.data)
        if (
            withhold_ac_heat
            and data["entity_id"] == "climate.ac"
            and call.service == "set_hvac_mode"
            and data["hvac_mode"] == HVACMode.HEAT
        ):
            return
        _apply_climate_event(hass, call.service, data)

    async def switch_on(call) -> None:
        eid = call.data["entity_id"]
        if withhold_shared_on and eid == "switch.shared":
            return
        hass.states.async_set(eid, "on")

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)
    hass.services.async_register("switch", "turn_on", switch_on)

    try:
        # QA probe 2 regression: shared-only BOOST with withheld AC heat and unconfirmable relay
        # must fail closed instead of publishing outputs_degraded_primary_only / heat_demand.
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert not controller.aggregate_heat_demand
        assert not room.decision.heater_active
        assert room.status == "ac_heat_assist_not_confirmed"
        assert room.physical_status != "outputs_degraded_primary_only"
        assert hass.states.get("climate.ac").state == HVACMode.OFF
        assert hass.states.get("switch.rapid").state == "off"
        assert hass.states.get("switch.shared").state == "off"

        # Normal shared-only COMFORT CO-only path remains intact when switching away from BOOST.
        withhold_shared_on = False
        await room.async_set_preset(Preset.COMFORT)
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.HEAT
        assert room.heat_demand
        assert controller.aggregate_heat_demand
        assert not room.decision.heater_active
        assert room.status == "heat_demand"
        assert room.physical_status == "outputs_confirmed"
        assert hass.states.get("climate.ac").state == HVACMode.OFF
        assert hass.states.get("switch.shared").state == "on"

        # Switching back to BOOST while AC still fails withdraws demand cleanly.
        await room.async_set_preset(Preset.BOOST)
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert not controller.aggregate_heat_demand
        assert room.status == "ac_heat_assist_not_confirmed"
        assert hass.states.get("switch.shared").state == "off"

        # When AC recovers, bounded failure retry converges to full shared-only BOOST HEAT_ASSIST.
        withhold_ac_heat = False
        freezer.tick(timedelta(seconds=6))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.HEAT_ASSIST
        assert room.heat_demand
        assert controller.aggregate_heat_demand
        assert not room.decision.heater_active
        assert room.status == "heat_demand"
        assert room.physical_status == "outputs_confirmed"
        assert hass.states.get("climate.ac").state == HVACMode.HEAT
        assert hass.states.get("switch.rapid").state == "on"
        assert hass.states.get("switch.shared").state == "on"
    finally:
        withhold_ac_heat = False
        withhold_shared_on = False
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt",
    [
        "off",
        "comfort",
        "window_open",
        "window_unavailable",
        "target_satisfied",
        "expired",
        "unload",
    ],
)
async def test_degraded_boost_honors_stop_interlocks_and_intent_changes(
    hass, freezer, monkeypatch, interrupt
) -> None:
    """Explicit OFF, COMFORT, window, satisfaction, expiry, and unload stop degraded BOOST."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("binary_sensor.window", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        f"interrupt-{interrupt}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "window_entity_ids": ("binary_sensor.window",),
            "window_open_delay_minutes": 0,
            "temperature_sensor_max_age_seconds": 300,
        },
    )

    async def climate_service(call) -> None:
        data = dict(call.data)
        if data["entity_id"] == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.status == "ac_heat_assist_degraded"
        assert room.heat_demand

        if interrupt == "off":
            await room.async_set_mode(VirtualMode.OFF)
        elif interrupt == "comfort":
            await room.async_set_preset(Preset.COMFORT)
        elif interrupt == "window_open":
            hass.states.async_set("binary_sensor.window", "on")
        elif interrupt == "window_unavailable":
            hass.states.async_set("binary_sensor.window", "unavailable")
        elif interrupt == "target_satisfied":
            hass.states.async_set("sensor.winter", "22.5", {"unit_of_measurement": "°C"})
        elif interrupt == "expired":
            freezer.tick(timedelta(seconds=301))
            async_fire_time_changed(hass, utcnow())
        else:
            assert await controller.async_stop()

        await hass.async_block_till_done()

        if interrupt == "comfort":
            assert room.preset is Preset.COMFORT
            assert room.heat_demand
            assert room.status == "heat_demand"
            assert room.physical_status == "outputs_confirmed"
            assert room._cancel_timer is None
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.ac").state == HVACMode.OFF
        else:
            assert not room.heat_demand
            assert not controller.aggregate_heat_demand
            assert hass.states.get("climate.trv").state == HVACMode.OFF
            assert hass.states.get("climate.ac").state == HVACMode.OFF
            assert room._cancel_timer is None
    finally:
        if interrupt != "unload":
            assert await controller.async_stop()


@pytest.mark.asyncio
async def test_auto_mode_boost_degrades_and_preserves_window_delay_and_hysteresis(
    hass, freezer, monkeypatch
) -> None:
    """AUTO + BOOST degrades cleanly, continues across dead band, and honors window delay."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "18.9", {"unit_of_measurement": "°C"})
    hass.states.async_set("binary_sensor.window", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        "auto-boost",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "window_entity_ids": ("binary_sensor.window",),
            "window_open_delay_minutes": 2,
            "temperature_sensor_max_age_seconds": 600,
        },
    )

    async def climate_service(call) -> None:
        data = dict(call.data)
        if data["entity_id"] == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.AUTO)
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.HEAT
        assert room.heat_demand
        assert room.status == "ac_heat_assist_degraded"
        assert room.physical_status == "outputs_degraded_primary_only"

        # Inside heating hysteresis band (< 22.0), primary heating continues smoothly.
        freezer.tick(timedelta(seconds=5))
        hass.states.async_set("sensor.winter", "21.5", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.heat_demand
        assert room.status == "ac_heat_assist_degraded"
        assert hass.states.get("climate.trv").state == HVACMode.HEAT

        # Open window enters grace period while keeping primary heating and degraded status.
        hass.states.async_set("binary_sensor.window", "on")
        await hass.async_block_till_done()
        assert room.heat_demand
        assert room.status == "window_open_delay_active"
        assert room.physical_status == "outputs_degraded_primary_only"

        # After the 2-minute window grace period, heating stops cleanly and clears assist backoff.
        freezer.tick(timedelta(seconds=121))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert not room.heat_demand
        assert room.status == "window_open"
        assert room.physical_status == "outputs_confirmed"
        assert room._assist_failures == 0
        assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        assert await controller.async_stop()


@pytest.mark.asyncio
async def test_startup_restored_boost_degrades_cleanly_without_aborting_setup(
    hass, monkeypatch
) -> None:
    """Restoring HEAT + BOOST during an AC heat outage completes startup in degraded heat."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "18.9", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    async def climate_service(call) -> None:
        data = dict(call.data)
        if data["entity_id"] == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    controller = ControllerRuntime(
        hass,
        "startup-degraded",
        ControllerConfig(name="Startup degraded", shared_heat_source_entity_id=None),
        {
            "room": room_config(
                heater_entity_ids=("climate.trv",),
                ac_entity_ids=("climate.ac",),
                boost_ac_heat_assist=True,
            )
        },
    )
    await controller.async_start()
    room = controller.rooms["room"]
    await room.async_restore(VirtualMode.HEAT, 22.0, Preset.BOOST)
    try:
        await controller.async_finish_startup()
        assert room.decision.output_mode is OutputMode.HEAT
        assert room.heat_demand
        assert controller.aggregate_heat_demand
        assert room.status == "ac_heat_assist_degraded"
        assert room.physical_status == "outputs_degraded_primary_only"
        assert hass.states.get("climate.trv").state == HVACMode.HEAT
        assert hass.states.get("climate.ac").state == HVACMode.OFF
    finally:
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("superseder", ["off", "window_open", "comfort"])
async def test_supersession_during_inflight_assist_command_never_overrides_new_intent(
    hass, monkeypatch, superseder
) -> None:
    """Intent or interlock changes arriving while AC assist awaits ACK must win cleanly."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("binary_sensor.window", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.2)

    entry, _, room, ids = await _setup_loaded_room(
        hass,
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "window_entity_ids": ("binary_sensor.window",),
            "window_open_delay_minutes": 0,
        },
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def on_service(event) -> None:
        if event.data["domain"] != "climate":
            return
        data = dict(event.data["service_data"])
        if data.get("entity_id") not in {"climate.ac", "climate.trv"}:
            return
        if data["entity_id"] == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            entered.set()
            await release.wait()
            return
        _apply_climate_event(hass, event.data["service"], data)

    unsub = hass.bus.async_listen(EVENT_CALL_SERVICE, on_service)
    try:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": ids["climate"], "preset_mode": "boost"},
            blocking=True,
        )
        heat_task = asyncio.create_task(
            hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": ids["climate"], "hvac_mode": "heat"},
                blocking=True,
            )
        )
        await asyncio.wait_for(entered.wait(), 1.0)

        if superseder == "off":
            follow_task = asyncio.create_task(
                hass.services.async_call(
                    "climate", "turn_off", {"entity_id": ids["climate"]}, blocking=True
                )
            )
        elif superseder == "comfort":
            follow_task = asyncio.create_task(
                hass.services.async_call(
                    "climate",
                    "set_preset_mode",
                    {"entity_id": ids["climate"], "preset_mode": "comfort"},
                    blocking=True,
                )
            )
        else:
            hass.states.async_set("binary_sensor.window", "on")
            follow_task = None

        await asyncio.sleep(0)
        release.set()
        if follow_task is not None:
            await asyncio.gather(heat_task, follow_task)
        else:
            await heat_task
        await hass.async_block_till_done()

        assert hass.states.get("climate.ac").state == HVACMode.OFF
        if superseder == "comfort":
            assert room.preset is Preset.COMFORT
            assert room.heat_demand
            assert room.status == "heat_demand"
            assert room.physical_status == "outputs_confirmed"
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
        else:
            assert not room.heat_demand
            assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        release.set()
        assert await hass.config_entries.async_unload(entry.entry_id)
        unsub()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_rapid_off", [False, True])
async def test_boost_rapid_timeout_forces_explicit_switch_turn_off_cancellation(
    hass, monkeypatch, reject_rapid_off
) -> None:
    """Timed-out rapid turn_on (still reporting off) must explicitly send switch.turn_off."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        f"rapid-cancel-{reject_rapid_off}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "rapid_entity_id": "switch.rapid",
            "trv_target_offset": 2.0,
        },
    )

    fail_active = True
    rapid_calls: list[str] = []

    async def switch_service(call) -> None:
        eid = call.data["entity_id"]
        if eid == "switch.rapid":
            rapid_calls.append(call.service)
            if fail_active and call.service == "turn_on":
                # Simulate timed-out turn_on while HA state still reads off.
                return
            if fail_active and reject_rapid_off and call.service == "turn_off":
                raise HomeAssistantError("rapid turn_off rejected")
        hass.states.async_set(eid, "on" if call.service == "turn_on" else "off")

    hass.services.async_register("switch", "turn_on", switch_service)
    hass.services.async_register("switch", "turn_off", switch_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        assert "turn_off" in rapid_calls
        if reject_rapid_off:
            assert room.decision.output_mode is OutputMode.OFF
            assert not room.heat_demand
            assert room.status == "preset_output_not_confirmed"
            assert room.physical_status != "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.OFF
            assert hass.states.get("climate.ac").state == HVACMode.OFF
        else:
            assert room.decision.output_mode is OutputMode.HEAT
            assert room.heat_demand
            assert room.status == "ac_heat_assist_degraded"
            assert room.physical_status == "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.ac").state == HVACMode.OFF
            assert hass.states.get("switch.rapid").state == "off"
    finally:
        fail_active = False
        assert await controller.async_stop()


@pytest.mark.asyncio
async def test_degraded_boost_status_and_physical_status_stay_consistent_on_inflight_cap_drop(
    hass, monkeypatch
) -> None:
    """Mid-apply AC heat capability drop must not pair degraded reason with outputs_confirmed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        "inflight-cap-drop",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "trv_target_offset": 2.0,
        },
    )

    drop_ac_heat_cap_on_trv_target = False

    async def climate_service(call) -> None:
        data = dict(call.data)
        eid = data["entity_id"]
        if eid == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            return
        if (
            drop_ac_heat_cap_on_trv_target
            and eid == "climate.trv"
            and call.service == "set_temperature"
        ):
            ac_old = hass.states.get("climate.ac")
            assert ac_old is not None
            hass.states.async_set(
                "climate.ac",
                HVACMode.OFF,
                ac_old.attributes | {"hvac_modes": ["off", "cool"]},
            )
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.status == "ac_heat_assist_degraded"
        assert room.physical_status == "outputs_degraded_primary_only"

        drop_ac_heat_cap_on_trv_target = True
        await room.async_set_target_temperature(23.0)
        await hass.async_block_till_done()

        assert room.status == "ac_heat_assist_degraded"
        assert room.physical_status == "outputs_degraded_primary_only"
        assert room._assist_retry_at is not None
    finally:
        drop_ac_heat_cap_on_trv_target = False
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "silent_unavailable",
        "silent_unknown",
        "silent_stuck_on",
        "late_ac_heat_during_aux_cancel",
        "trv_dropped_off_during_assist",
        "trv_unavailable_during_assist",
    ],
)
async def test_boost_aux_bank_and_primary_invariants_fail_closed_during_degradation(
    hass, monkeypatch, fault
) -> None:
    """Silent switch faults, late AC heat during aux cancel, and primary loss fail closed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    hass.states.async_set("switch.silent", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        f"aux-primary-{fault}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "rapid_entity_id": "switch.rapid",
            "silent_entity_id": "switch.silent",
            "trv_target_offset": 2.0,
        },
    )

    fail_active = True

    async def climate_service(call) -> None:
        data = dict(call.data)
        eid = data["entity_id"]
        if fail_active and eid == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            if fault == "trv_dropped_off_during_assist":
                trv_old = hass.states.get("climate.trv")
                assert trv_old is not None
                hass.states.async_set("climate.trv", HVACMode.OFF, trv_old.attributes)
            elif fault == "trv_unavailable_during_assist":
                trv_old = hass.states.get("climate.trv")
                assert trv_old is not None
                hass.states.async_set("climate.trv", "unavailable", trv_old.attributes)
            elif fault == "silent_unavailable":
                hass.states.async_set("switch.silent", "unavailable")
            elif fault == "silent_unknown":
                hass.states.async_set("switch.silent", "unknown")
            elif fault == "silent_stuck_on":
                hass.states.async_set("switch.silent", "on")
            return
        _apply_climate_event(hass, call.service, data)

    async def switch_service(call) -> None:
        eid = call.data["entity_id"]
        if fail_active and call.service == "turn_off":
            if fault == "silent_stuck_on" and eid == "switch.silent":
                return
            if fault == "late_ac_heat_during_aux_cancel" and eid == "switch.rapid":
                # Simulate late AC HEAT arriving while the remaining aux bank is being cancelled.
                ac_old = hass.states.get("climate.ac")
                assert ac_old is not None
                hass.states.async_set("climate.ac", HVACMode.HEAT, ac_old.attributes)
        hass.states.async_set(eid, "on" if call.service == "turn_on" else "off")

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)
    hass.services.async_register("switch", "turn_on", switch_service)
    hass.services.async_register("switch", "turn_off", switch_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert not controller.aggregate_heat_demand
        assert room.status != "ac_heat_assist_degraded"
        assert room.physical_status != "outputs_degraded_primary_only"
        assert room._assist_retry_at is None
        if fault != "trv_unavailable_during_assist":
            assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        fail_active = False
        set_climate(hass, "climate.trv", target=20)
        set_climate(hass, "climate.ac", target=19)
        hass.states.async_set("switch.silent", "off")
        hass.states.async_set("switch.rapid", "off")
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["trv_unavailable", "ac_unavailable", "ac_unknown"])
async def test_degraded_boost_fails_closed_on_subsequent_primary_or_ac_loss(
    hass, monkeypatch, loss
) -> None:
    """Loss of primary heat or unknown/unavailable AC while degraded must fail closed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.shared", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        f"degraded-loss-{loss}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "trv_target_offset": 2.0,
        },
        shared_relay="switch.shared",
    )

    async def climate_service(call) -> None:
        data = dict(call.data)
        if data["entity_id"] == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.status == "ac_heat_assist_degraded"
        assert room.heat_demand
        assert hass.states.get("switch.shared").state == "on"

        if loss == "trv_unavailable":
            old = hass.states.get("climate.trv")
            assert old is not None
            hass.states.async_set("climate.trv", "unavailable", old.attributes)
        else:
            old = hass.states.get("climate.ac")
            assert old is not None
            hass.states.async_set("climate.ac", loss.removeprefix("ac_"), old.attributes)
        await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert not controller.aggregate_heat_demand
        assert hass.states.get("switch.shared").state == "off"
        assert room.physical_status != "outputs_degraded_primary_only"
        assert room._assist_retry_at is None
        if loss != "trv_unavailable":
            assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        set_climate(hass, "climate.trv", target=20)
        set_climate(hass, "climate.ac", target=19)
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("ac_refuses_off", [False, True])
async def test_active_heat_assist_target_failure_degrades_or_fails_closed(
    hass, freezer, monkeypatch, ac_refuses_off
) -> None:
    """Failing AC target update from active HEAT_ASSIST degrades cleanly if aux confirms OFF."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        f"active-assist-degrade-{ac_refuses_off}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "rapid_entity_id": "switch.rapid",
            "trv_target_offset": 2.0,
        },
    )

    fail_ac_target = False
    trv_off_calls = 0

    async def climate_service(call) -> None:
        nonlocal trv_off_calls
        data = dict(call.data)
        eid = data["entity_id"]
        if eid == "climate.trv" and data.get("hvac_mode") == HVACMode.OFF:
            trv_off_calls += 1
        if fail_ac_target and eid == "climate.ac":
            if call.service == "set_temperature":
                return
            if ac_refuses_off and data.get("hvac_mode") == HVACMode.OFF:
                return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.HEAT_ASSIST
        assert hass.states.get("climate.ac").state == HVACMode.HEAT
        assert hass.states.get("switch.rapid").state == "on"

        freezer.tick(timedelta(seconds=20))
        fail_ac_target = True
        trv_off_calls = 0
        await room.async_set_target_temperature(23.0)
        await hass.async_block_till_done()

        if ac_refuses_off:
            assert room.decision.output_mode is OutputMode.OFF
            assert not room.heat_demand
            assert room.status == "ac_heat_assist_not_confirmed"
            assert hass.states.get("climate.trv").state == HVACMode.OFF
        else:
            assert room.decision.output_mode is OutputMode.HEAT
            assert room.heat_demand
            assert room.status == "ac_heat_assist_degraded"
            assert room.physical_status == "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.trv").attributes["temperature"] == 25.0
            assert hass.states.get("climate.ac").state == HVACMode.OFF
            assert hass.states.get("switch.rapid").state == "off"
            assert trv_off_calls == 0
            assert room._timestamps.elapsed(room._ac_timestamp_key, utcnow()) == 0.0
    finally:
        fail_ac_target = False
        assert await controller.async_stop()


@pytest.mark.asyncio
async def test_degraded_boost_to_cool_honors_compressor_guard_and_cool_stays_fail_closed(
    hass, freezer, monkeypatch
) -> None:
    """Switching degraded BOOST to COOL enforces ac_minimum_off and keeps COOL fail-closed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.0)

    controller, room = await _start_controller(
        hass,
        "degraded-to-cool",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "enable_safe_cooling_delay": True,
            "minimum_seconds_cooling_off": 60,
            "mode_reversal_guard_seconds": 0,
            "temperature_sensor_max_age_seconds": 600,
        },
    )

    withhold_ac_modes = {HVACMode.HEAT, HVACMode.COOL}

    async def climate_service(call) -> None:
        data = dict(call.data)
        if data["entity_id"] == "climate.ac" and data.get("hvac_mode") in withhold_ac_modes:
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.status == "ac_heat_assist_degraded"

        # Warm up and request COOL; AC minimum-off from degraded assist blocks immediate COOL.
        hass.states.async_set("sensor.winter", "26.0", {"unit_of_measurement": "°C"})
        await room.async_set_mode(VirtualMode.COOL)
        await hass.async_block_till_done()
        assert room.status == "ac_minimum_off"
        assert room._assist_retry_at is None
        assert not room.heat_demand
        assert hass.states.get("climate.trv").state == HVACMode.OFF
        assert hass.states.get("climate.ac").state == HVACMode.OFF

        # Once compressor guard elapses, withheld COOL remains strictly fail-closed.
        freezer.tick(timedelta(seconds=61))
        async_fire_time_changed(hass, utcnow())
        await asyncio.sleep(0)
        await hass.async_block_till_done()
        assert room.decision.output_mode is OutputMode.OFF
        assert room.status == "ac_stop_or_start_not_confirmed"
        assert room.physical_status == "outputs_neutral_after_failure"
        assert not room.heat_demand
    finally:
        withhold_ac_modes.clear()
        assert await controller.async_stop()


@pytest.mark.asyncio
async def test_normal_comfort_heat_with_unstoppable_ac_remains_fail_closed(
    hass, monkeypatch
) -> None:
    """Normal COMFORT heating never degrades when AC fails to confirm OFF."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=22)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        "comfort-fail-closed",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "mode_reversal_guard_seconds": 0,
        },
    )

    block_ac_off = False

    async def climate_service(call) -> None:
        data = dict(call.data)
        if block_ac_off and data["entity_id"] == "climate.ac" and data.get("hvac_mode") == "off":
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        # Simulate AC drifting to cool and refusing OFF under COMFORT heat.
        block_ac_off = True
        old_ac = hass.states.get("climate.ac")
        assert old_ac is not None
        hass.states.async_set("climate.ac", HVACMode.COOL, old_ac.attributes)
        await hass.async_block_till_done()

        await room.async_set_preset(Preset.COMFORT)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert room.status == "ac_stop_not_confirmed"
        assert room.physical_status != "outputs_degraded_primary_only"
        assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        block_ac_off = False
        assert await controller.async_stop()


@pytest.mark.asyncio
async def test_multi_room_per_room_isolation_and_shared_relay_arbitration(
    hass, monkeypatch
) -> None:
    """Degraded BOOST in one room isolates backoff/status while preserving OR shared demand."""
    register_devices(hass)
    set_climate(hass, "climate.ac_a", target=19)
    set_climate(hass, "climate.trv_a", target=20)
    set_climate(hass, "climate.ac_b", target=19)
    set_climate(hass, "climate.trv_b", target=20)
    hass.states.async_set("sensor.temp_a", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.temp_b", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.shared", "off")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller = ControllerRuntime(
        hass,
        "multi-room-boost",
        ControllerConfig(
            name="Multi-room",
            shared_heat_source_entity_id="switch.shared",
            enable_safe_heating_delay=False,
        ),
        {
            "room_a": room_config(
                name="Room A",
                temperature_sensor_entity_ids=("sensor.temp_a",),
                heater_entity_ids=("climate.trv_a",),
                ac_entity_ids=("climate.ac_a",),
                boost_ac_heat_assist=True,
            ),
            "room_b": room_config(
                name="Room B",
                temperature_sensor_entity_ids=("sensor.temp_b",),
                heater_entity_ids=("climate.trv_b",),
                ac_entity_ids=("climate.ac_b",),
                boost_ac_heat_assist=True,
            ),
        },
    )
    await controller.async_start()
    await controller.async_finish_startup()
    await hass.async_block_till_done()
    room_a = controller.rooms["room_a"]
    room_b = controller.rooms["room_b"]

    async def climate_service(call) -> None:
        data = dict(call.data)
        if data["entity_id"] == "climate.ac_a" and data.get("hvac_mode") == HVACMode.HEAT:
            return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room_a.async_set_preset(Preset.BOOST)
        await room_a.async_set_mode(VirtualMode.HEAT)
        await room_b.async_set_preset(Preset.BOOST)
        await room_b.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        # Room A degrades primary-only; Room B gets full HEAT_ASSIST independently.
        assert room_a.status == "ac_heat_assist_degraded"
        assert room_a.physical_status == "outputs_degraded_primary_only"
        assert room_a.heat_demand
        assert room_b.decision.output_mode is OutputMode.HEAT_ASSIST
        assert room_b.physical_status == "outputs_confirmed"
        assert room_b.heat_demand
        assert controller.aggregate_heat_demand
        assert hass.states.get("switch.shared").state == "on"

        # Turning Room B OFF keeps shared relay ON via Room A's degraded primary demand.
        await room_b.async_set_mode(VirtualMode.OFF)
        await hass.async_block_till_done()
        assert not room_b.heat_demand
        assert room_a.heat_demand
        assert controller.aggregate_heat_demand
        assert hass.states.get("switch.shared").state == "on"

        # Turning Room A OFF drops aggregate demand and turns shared relay OFF.
        await room_a.async_set_mode(VirtualMode.OFF)
        await hass.async_block_till_done()
        assert not room_a.heat_demand
        assert not controller.aggregate_heat_demand
        assert hass.states.get("switch.shared").state == "off"
    finally:
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient",
    ["unchanged_report", "target_change", "stale_neutral_failed", "shutdown"],
)
async def test_transient_events_during_inflight_assist_vs_stale_confirmation(
    hass, monkeypatch, transient
) -> None:
    """Unchanged reports preserve TRV without superseding; real changes/shutdown supersede."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.04)

    entry, _, room, ids = await _setup_loaded_room(
        hass,
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "trv_target_offset": 2.0,
        },
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    trv_off_calls = 0
    ac_heat_calls = 0
    block_trv_off = transient == "stale_neutral_failed"

    async def on_service(event) -> None:
        nonlocal trv_off_calls, ac_heat_calls
        if event.data["domain"] != "climate":
            return
        data = dict(event.data["service_data"])
        eid = data.get("entity_id")
        if eid not in {"climate.ac", "climate.trv"}:
            return
        if eid == "climate.trv" and data.get("hvac_mode") == HVACMode.OFF:
            trv_off_calls += 1
            if block_trv_off:
                return
        if eid == "climate.ac" and data.get("hvac_mode") == HVACMode.HEAT:
            ac_heat_calls += 1
            entered.set()
            await release.wait()
            return
        _apply_climate_event(hass, event.data["service"], data)

    unsub = hass.bus.async_listen(EVENT_CALL_SERVICE, on_service)
    try:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": ids["climate"], "preset_mode": "boost"},
            blocking=True,
        )
        heat_task = asyncio.create_task(
            hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": ids["climate"], "hvac_mode": "heat"},
                blocking=True,
            )
        )
        await asyncio.wait_for(entered.wait(), 1.0)

        follow_task = None
        if transient == "unchanged_report":
            hass.states.async_set(
                "sensor.winter",
                "19.0",
                {"unit_of_measurement": "°C", "last_seen": "tick"},
            )
        elif transient in ("target_change", "stale_neutral_failed"):
            follow_task = asyncio.create_task(
                hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {"entity_id": ids["climate"], "temperature": 23.0},
                    blocking=True,
                )
            )
        else:
            follow_task = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))

        await asyncio.sleep(0)
        release.set()
        if follow_task is not None:
            results = await asyncio.gather(heat_task, follow_task)
            if transient == "shutdown":
                assert results[1] is True
        else:
            await heat_task
        await hass.async_block_till_done()

        if transient == "unchanged_report":
            assert trv_off_calls == 0
            assert ac_heat_calls == 1
            assert room.status == "ac_heat_assist_degraded"
            assert room.physical_status == "outputs_degraded_primary_only"
            assert room.heat_demand
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.ac").state == HVACMode.OFF
        elif transient == "target_change":
            # Stale generation neutralized cleanly, then G2 applied target 23 in degraded backoff.
            assert trv_off_calls == 1
            assert ac_heat_calls == 1
            assert room.target_temperature == 23.0
            assert room.status == "ac_heat_assist_degraded"
            assert room.physical_status == "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.trv").attributes["temperature"] == 25.0
            assert hass.states.get("climate.ac").state == HVACMode.OFF
        elif transient == "stale_neutral_failed":
            assert room.status == "stale_command_neutralization_failed"
            assert not room.available
            assert not room.heat_demand
            assert room._assist_retry_at is None
            assert room._recovering_superseded
        else:
            assert room._stopping
            assert not room.heat_demand
            assert room._assist_retry_at is None
            assert room._cancel_timer is None
            assert hass.states.get("climate.trv").state == HVACMode.OFF
            assert hass.states.get("climate.ac").state == HVACMode.OFF
    finally:
        block_trv_off = False
        release.set()
        if transient != "shutdown":
            assert await hass.config_entries.async_unload(entry.entry_id)
        unsub()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unreported_aux",
    [
        "ac_off_without_report",
        "second_ac_off_without_report",
        "rapid_off_without_report_on_ac_fail",
        "rapid_off_without_report_on_rapid_fail",
        "silent_off_without_report",
        "unrelated_state_reported_only",
    ],
)
async def test_boost_cached_off_without_fresh_report_fails_closed_across_aux_bank(
    hass, monkeypatch, unreported_aux
) -> None:
    """Identical cached OFF State without fresh post-dispatch report must never confirm cancel."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("switch.rapid", "off")
    hass.states.async_set("switch.silent", "off")
    ac_entities: tuple[str, ...] = ("climate.ac",)
    if unreported_aux == "second_ac_off_without_report":
        set_climate(hass, "climate.ac_two", target=19)
        ac_entities = ("climate.ac", "climate.ac_two")
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.02)

    controller, room = await _start_controller(
        hass,
        f"fresh-off-{unreported_aux}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ac_entities,
            "rapid_entity_id": "switch.rapid",
            "silent_entity_id": "switch.silent",
            "trv_target_offset": 2.0,
        },
    )

    old_ac = hass.states.get("climate.ac")
    off_calls: dict[str, int] = {}
    fail_active = True

    async def climate_service(call) -> None:
        data = dict(call.data)
        eid = str(data["entity_id"])
        if fail_active and eid in ac_entities and call.service == "set_hvac_mode":
            if data["hvac_mode"] == HVACMode.HEAT:
                if unreported_aux == "rapid_off_without_report_on_rapid_fail":
                    _apply_climate_event(hass, call.service, data)
                    return
                if unreported_aux == "second_ac_off_without_report" and eid == "climate.ac":
                    _apply_climate_event(hass, call.service, data)
                    return
                return
            if data["hvac_mode"] == HVACMode.OFF:
                off_calls[eid] = off_calls.get(eid, 0) + 1
                if unreported_aux == "ac_off_without_report" and eid == "climate.ac":
                    return
                if unreported_aux == "second_ac_off_without_report" and eid == "climate.ac_two":
                    return
                if unreported_aux == "unrelated_state_reported_only" and eid == "climate.ac":
                    # An unrelated entity reporting state must never confirm climate.ac OFF.
                    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
                    return
        _apply_climate_event(hass, call.service, data)

    async def switch_service(call) -> None:
        eid = str(call.data["entity_id"])
        if (
            fail_active
            and call.service == "turn_on"
            and unreported_aux == "rapid_off_without_report_on_rapid_fail"
            and eid == "switch.rapid"
        ):
            return
        if fail_active and call.service == "turn_off":
            off_calls[eid] = off_calls.get(eid, 0) + 1
            if (
                unreported_aux
                in ("rapid_off_without_report_on_ac_fail", "rapid_off_without_report_on_rapid_fail")
                and eid == "switch.rapid"
            ):
                return
            if unreported_aux == "silent_off_without_report" and eid == "switch.silent":
                return
        hass.states.async_set(eid, "on" if call.service == "turn_on" else "off")

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)
    hass.services.async_register("switch", "turn_on", switch_service)
    hass.services.async_register("switch", "turn_off", switch_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        if unreported_aux == "ac_off_without_report":
            assert off_calls.get("climate.ac") == 1
            assert hass.states.get("climate.ac") is old_ac
        assert room.decision.output_mode is OutputMode.OFF
        assert not room.heat_demand
        assert not controller.aggregate_heat_demand
        assert room.status != "ac_heat_assist_degraded"
        assert room.physical_status != "outputs_degraded_primary_only"
        assert room._assist_retry_at is None
        assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        fail_active = False
        assert await controller.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "async_unchanged_state_reported_confirms",
        "late_heat_then_fresh_off_confirms",
        "fresh_off_then_late_heat_during_call_fails_closed",
        "fresh_off_then_unavailable_during_call_fails_closed",
        "fresh_off_then_unknown_during_call_fails_closed",
    ],
)
async def test_boost_fresh_cancellation_ack_handles_state_reported_and_races(
    hass, monkeypatch, scenario
) -> None:
    """Genuine post-dispatch state_reported confirms cancel; late/unknown races fail closed."""
    register_devices(hass)
    set_climate(hass, "climate.ac", target=19)
    set_climate(hass, "climate.trv", target=20)
    hass.states.async_set("sensor.winter", "19.0", {"unit_of_measurement": "°C"})
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.05)

    controller, room = await _start_controller(
        hass,
        f"fresh-race-{scenario}",
        room_overrides={
            "heater_entity_ids": ("climate.trv",),
            "ac_entity_ids": ("climate.ac",),
            "trv_target_offset": 2.0,
        },
    )

    old_ac = hass.states.get("climate.ac")
    assert old_ac is not None
    fail_active = True

    async def climate_service(call) -> None:
        data = dict(call.data)
        eid = str(data["entity_id"])
        if fail_active and eid == "climate.ac" and call.service == "set_hvac_mode":
            if data["hvac_mode"] == HVACMode.HEAT:
                return
            if data["hvac_mode"] == HVACMode.OFF:
                cur = hass.states.get("climate.ac")
                assert cur is not None
                if scenario == "async_unchanged_state_reported_confirms":
                    # Service returns cleanly; device asynchronously reports unchanged OFF state.
                    async def delayed_report() -> None:
                        await asyncio.sleep(0.005)
                        hass.states.async_set("climate.ac", HVACMode.OFF, cur.attributes)

                    hass.async_create_task(delayed_report())
                    return
                if scenario == "late_heat_then_fresh_off_confirms":
                    # Late HEAT arrives during cancel, followed by genuine OFF transition.
                    hass.states.async_set("climate.ac", HVACMode.HEAT, cur.attributes)
                    hass.states.async_set("climate.ac", HVACMode.OFF, cur.attributes)
                    return
                if scenario == "fresh_off_then_late_heat_during_call_fails_closed":
                    hass.states.async_set("climate.ac", HVACMode.OFF, cur.attributes)
                    hass.states.async_set("climate.ac", HVACMode.HEAT, cur.attributes)
                    return
                if scenario == "fresh_off_then_unavailable_during_call_fails_closed":
                    hass.states.async_set("climate.ac", HVACMode.OFF, cur.attributes)
                    hass.states.async_set("climate.ac", "unavailable", cur.attributes)
                    return
                if scenario == "fresh_off_then_unknown_during_call_fails_closed":
                    hass.states.async_set("climate.ac", HVACMode.OFF, cur.attributes)
                    hass.states.async_set("climate.ac", "unknown", cur.attributes)
                    return
        _apply_climate_event(hass, call.service, data)

    hass.services.async_register("climate", "set_hvac_mode", climate_service)
    hass.services.async_register("climate", "set_temperature", climate_service)

    try:
        await room.async_set_preset(Preset.BOOST)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()

        if scenario in (
            "async_unchanged_state_reported_confirms",
            "late_heat_then_fresh_off_confirms",
        ):
            assert room.decision.output_mode is OutputMode.HEAT
            assert room.heat_demand
            assert room.status == "ac_heat_assist_degraded"
            assert room.physical_status == "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.HEAT
            assert hass.states.get("climate.ac").state == HVACMode.OFF
            if scenario == "async_unchanged_state_reported_confirms":
                # HA updates last_reported in-place on identical State and fires state_reported.
                assert hass.states.get("climate.ac") is old_ac
        else:
            assert room.decision.output_mode is OutputMode.OFF
            assert not room.heat_demand
            assert not controller.aggregate_heat_demand
            assert room.status != "ac_heat_assist_degraded"
            assert room.physical_status != "outputs_degraded_primary_only"
            assert hass.states.get("climate.trv").state == HVACMode.OFF
    finally:
        fail_active = False
        set_climate(hass, "climate.ac", target=19)
        assert await controller.async_stop()
