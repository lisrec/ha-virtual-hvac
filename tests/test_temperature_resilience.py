"""Regression tests for multi-source temperature resilience and freshness UX."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import MappingProxyType
from unittest.mock import Mock

import pytest
from ha_fixtures import MockConfigEntry, async_fire_time_changed, async_mock_service
from homeassistant import config_entries
from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ATTR_HVAC_MODES,
    ATTR_TEMPERATURE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    EVENT_CALL_SERVICE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util.dt import utcnow
from test_integration import entity_id
from test_winter_regressions import register_devices, room_config, set_climate

from custom_components.virtual_hvac import actuators, async_migrate_entry
from custom_components.virtual_hvac.const import (
    CONF_TEMPERATURE_MAX_AGE,
    DOMAIN,
    SUBENTRY_ROOM,
)
from custom_components.virtual_hvac.control import OutputMode, VirtualMode
from custom_components.virtual_hvac.diagnostics import async_get_config_entry_diagnostics
from custom_components.virtual_hvac.models import RoomConfig
from custom_components.virtual_hvac.runtime import RoomRuntime


def _emulate_physical_acks(hass, entities: set[str]) -> list[dict]:
    calls: list[dict] = []

    @callback
    def _on_call(event) -> None:
        data = event.data
        service_data = data["service_data"]
        physical_entity = service_data.get(ATTR_ENTITY_ID)
        if physical_entity not in entities:
            return
        calls.append(dict(data))
        old = hass.states.get(physical_entity)
        if old is None:
            return
        if data["domain"] == CLIMATE_DOMAIN:
            if data["service"] == SERVICE_SET_HVAC_MODE:
                hass.states.async_set(physical_entity, service_data["hvac_mode"], old.attributes)
            elif data["service"] == SERVICE_SET_TEMPERATURE:
                hass.states.async_set(
                    physical_entity,
                    old.state,
                    old.attributes | {ATTR_TEMPERATURE: service_data[ATTR_TEMPERATURE]},
                )
        elif data["domain"] == "switch":
            hass.states.async_set(
                physical_entity,
                STATE_ON if data["service"] == "turn_on" else STATE_OFF,
                old.attributes,
            )

    hass.bus.async_listen(EVENT_CALL_SERVICE, _on_call)
    return calls


def _room_subentry(
    name: str,
    *,
    unique_id: str,
    sensors: list[str],
    ac: list[str] | None = None,
    heaters: list[str] | None = None,
    max_age: int | None = None,
    include_max_age: bool = False,
) -> ConfigSubentry:
    data: dict[str, object] = {
        "name": name,
        "temperature_sensor_entity_ids": sensors,
        "ac_entity_ids": ac or [],
        "heater_entity_ids": heaters or [],
        "window_entity_ids": [],
        "heating_hysteresis_on": 0.5,
        "heating_hysteresis_off": 0.0,
        "cooling_hysteresis_on": 0.5,
        "cooling_hysteresis_off": 0.0,
        "enable_safe_cooling_delay": False,
        "minimum_seconds_cooling_on": 0,
        "minimum_seconds_cooling_off": 0,
        "mode_reversal_guard_seconds": 0,
        "trv_target_offset": 1.0,
        "boost_ac_heat_assist": False,
    }
    if include_max_age:
        data[CONF_TEMPERATURE_MAX_AGE] = max_age
    return ConfigSubentry(
        data=MappingProxyType(data),
        subentry_type=SUBENTRY_ROOM,
        title=name,
        unique_id=unique_id,
    )


def _set_room_outputs(hass, ac: str | None = None, heater: str | None = None) -> None:
    if ac is not None:
        hass.states.async_set(
            ac,
            HVACMode.OFF,
            {
                ATTR_HVAC_MODES: [
                    HVACMode.OFF,
                    HVACMode.HEAT,
                    HVACMode.COOL,
                    HVACMode.DRY,
                    HVACMode.FAN_ONLY,
                ],
                ATTR_TEMPERATURE: 22.0,
            },
        )
    if heater is not None:
        hass.states.async_set(
            heater,
            HVACMode.OFF,
            {ATTR_HVAC_MODES: [HVACMode.OFF, HVACMode.HEAT], ATTR_TEMPERATURE: 22.0},
        )


def test_default_freshness_has_no_five_minute_hard_stop() -> None:
    """New room configs must not silently enforce a 300s freshness cutoff."""
    cfg = RoomConfig(
        name="Living room",
        temperature_sensor_entity_ids=("sensor.ext", "sensor.trv", "sensor.ac"),
        ac_entity_ids=("climate.ac",),
    )
    assert cfg.temperature_sensor_max_age_seconds is None


@pytest.mark.asyncio
async def test_config_flow_allows_default_and_clearing_freshness(hass) -> None:
    """UI flow defaults freshness to unset (None), accepts explicit value, and allows clearing."""
    hass.states.async_set(
        "sensor.room_temp",
        "21.0",
        {ATTR_DEVICE_CLASS: "temperature", ATTR_UNIT_OF_MEASUREMENT: "°C"},
    )
    hass.states.async_set("climate.room_ac", "off", {"hvac_modes": ["off", "cool"]})
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
    )
    entry.add_to_hass(hass)

    init = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_ROOM),
        context={"source": config_entries.SOURCE_USER},
    )
    max_age_key = next(
        key for key in init["data_schema"].schema if key.schema == CONF_TEMPERATURE_MAX_AGE
    )
    assert max_age_key.description == {"suggested_value": None}

    base_data = {
        "name": "Living room",
        "temperature_sensor_entity_ids": ["sensor.room_temp"],
        "ac_entity_ids": ["climate.room_ac"],
    }
    created = await hass.config_entries.subentries.async_configure(init["flow_id"], base_data)
    assert created["type"] is FlowResultType.CREATE_ENTRY
    subentry = next(iter(entry.subentries.values()))
    assert subentry.data[CONF_TEMPERATURE_MAX_AGE] is None

    # Set explicit strict freshness via reconfigure.
    reconf = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_ROOM),
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "subentry_id": subentry.subentry_id,
        },
    )
    updated = await hass.config_entries.subentries.async_configure(
        reconf["flow_id"], base_data | {CONF_TEMPERATURE_MAX_AGE: 900}
    )
    assert updated["type"] is FlowResultType.ABORT
    assert entry.subentries[subentry.subentry_id].data[CONF_TEMPERATURE_MAX_AGE] == 900

    # Clear freshness back to None via reconfigure.
    reconf2 = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_ROOM),
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "subentry_id": subentry.subentry_id,
        },
    )
    max_age_key2 = next(
        key for key in reconf2["data_schema"].schema if key.schema == CONF_TEMPERATURE_MAX_AGE
    )
    assert max_age_key2.description == {"suggested_value": 900}
    cleared = await hass.config_entries.subentries.async_configure(reconf2["flow_id"], base_data)
    assert cleared["type"] is FlowResultType.ABORT
    assert entry.subentries[subentry.subentry_id].data[CONF_TEMPERATURE_MAX_AGE] is None


@pytest.mark.asyncio
async def test_migration_clears_legacy_300s_default_but_preserves_custom_freshness(hass) -> None:
    """Migrating minor 5 -> 6 clears legacy forced 300s default while preserving custom values."""
    legacy_default_room = ConfigSubentry(
        data=MappingProxyType(
            {
                "name": "Legacy default",
                "temperature_sensor_entity_ids": ["sensor.t1"],
                "ac_entity_ids": ["climate.ac1"],
                "heater_entity_ids": [],
                "window_entity_ids": [],
                CONF_TEMPERATURE_MAX_AGE: 300,
            }
        ),
        subentry_type=SUBENTRY_ROOM,
        title="Legacy default",
        unique_id="legacy-default",
    )
    custom_freshness_room = ConfigSubentry(
        data=MappingProxyType(
            {
                "name": "Custom strict",
                "temperature_sensor_entity_ids": ["sensor.t2"],
                "ac_entity_ids": ["climate.ac2"],
                "heater_entity_ids": [],
                "window_entity_ids": [],
                CONF_TEMPERATURE_MAX_AGE: 600,
            }
        ),
        subentry_type=SUBENTRY_ROOM,
        title="Custom strict",
        unique_id="custom-strict",
    )
    omitted_freshness_room = ConfigSubentry(
        data=MappingProxyType(
            {
                "name": "Omitted",
                "temperature_sensor_entity_ids": ["sensor.t3"],
                "ac_entity_ids": ["climate.ac3"],
                "heater_entity_ids": [],
                "window_entity_ids": [],
            }
        ),
        subentry_type=SUBENTRY_ROOM,
        title="Omitted",
        unique_id="omitted",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=5,
        data={"name": "Virtual HVAC", "enable_safe_heating_delay": False},
        subentries_data=[
            legacy_default_room.as_dict(),
            custom_freshness_room.as_dict(),
            omitted_freshness_room.as_dict(),
        ],
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)
    assert entry.minor_version == 6
    assert entry.data["enable_safe_heating_delay"] is False
    by_title = {sub.title: sub.data for sub in entry.subentries.values()}
    assert by_title["Legacy default"][CONF_TEMPERATURE_MAX_AGE] is None
    assert by_title["Custom strict"][CONF_TEMPERATURE_MAX_AGE] == 600
    assert by_title["Omitted"][CONF_TEMPERATURE_MAX_AGE] is None


@pytest.mark.asyncio
async def test_startup_succeeds_with_one_usable_source_among_unusable_peers(hass) -> None:
    """Startup with 4 configured sources where only 1 is finite/usable must succeed."""
    _set_room_outputs(hass, ac="climate.room_ac", heater="climate.room_trv")
    _emulate_physical_acks(hass, {"climate.room_ac", "climate.room_trv"})
    hass.states.async_set("sensor.ext_good", "20.5", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.trv_unavail", STATE_UNAVAILABLE, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.ac_unknown", STATE_UNKNOWN, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.bad_text", "not-a-number", {"unit_of_measurement": "°C"})
    # sensor.missing is intentionally absent from hass.states.

    sub = _room_subentry(
        "Mixed Room",
        unique_id="mixed-room",
        sensors=[
            "sensor.ext_good",
            "sensor.trv_unavail",
            "sensor.ac_unknown",
            "sensor.bad_text",
            "sensor.missing",
        ],
        ac=["climate.room_ac"],
        heaters=["climate.room_trv"],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        assert entry.state is ConfigEntryState.LOADED
        room = entry.runtime_data.rooms[sub.subentry_id]
        climate_id = entity_id(hass, "climate", entry, sub, "climate")
        state = hass.states.get(climate_id)
        assert room.available
        assert room.current_temperature == pytest.approx(20.5)
        assert room.valid_temperature_sensor_count == 1
        assert room.configured_temperature_sensor_count == 5
        assert state is not None
        assert state.attributes["valid_temperature_sensor_count"] == 1
        assert state.attributes["configured_temperature_sensor_count"] == 5

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["rooms"][0]["temperature_sensor_count"] == 5
        assert diag["rooms"][0]["runtime"]["valid_temperature_sensor_count"] == 1
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_losing_one_source_recomputes_mean_without_neutralizing_active_output(hass) -> None:
    """Losing one source while another stays usable keeps heating/cooling running cleanly."""
    _set_room_outputs(hass, ac="climate.room_ac", heater="climate.room_trv")
    calls = _emulate_physical_acks(hass, {"climate.room_ac", "climate.room_trv"})
    hass.states.async_set("sensor.ext", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.trv", "21.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.ac", "20.0", {"unit_of_measurement": "°C"})

    sub = _room_subentry(
        "Living",
        unique_id="living",
        sensors=["sensor.ext", "sensor.trv", "sensor.ac"],
        ac=["climate.room_ac"],
        heaters=["climate.room_trv"],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    climate_id = entity_id(hass, "climate", entry, sub, "climate")
    try:
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(20.0)
        assert room.heat_demand
        assert hass.states.get("climate.room_trv").state == HVACMode.HEAT
        calls.clear()

        # Battery dies on sensor.trv -> mean recomputed from 19.0 and 20.0 = 19.5; no OFF call.
        hass.states.async_set("sensor.trv", STATE_UNAVAILABLE, {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.available
        assert room.current_temperature == pytest.approx(19.5)
        assert room.valid_temperature_sensor_count == 2
        assert room.heat_demand
        assert hass.states.get("climate.room_trv").state == HVACMode.HEAT
        assert hass.states.get(climate_id).attributes["valid_temperature_sensor_count"] == 2
        assert hass.states.get(climate_id).attributes["configured_temperature_sensor_count"] == 3
        assert not calls

        # AC sensor goes unknown -> only sensor.ext remains (19.0); still heating, no OFF call.
        hass.states.async_set("sensor.ac", STATE_UNKNOWN, {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.available
        assert room.current_temperature == pytest.approx(19.0)
        assert room.valid_temperature_sensor_count == 1
        assert room.heat_demand
        assert hass.states.get("climate.room_trv").state == HVACMode.HEAT
        assert not calls
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_infrequent_unchanged_trv_and_powered_off_ac_telemetry_stays_usable(
    hass, freezer
) -> None:
    """Devices silent for hours remain usable by default without a short freshness cutoff."""
    _set_room_outputs(hass, ac="climate.room_ac", heater="climate.room_trv")
    _emulate_physical_acks(hass, {"climate.room_ac", "climate.room_trv"})
    hass.states.async_set("sensor.trv_temp", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.ac_temp", "21.0", {"unit_of_measurement": "°C"})

    sub = _room_subentry(
        "Passive Telemetry Room",
        unique_id="passive-room",
        sensors=["sensor.trv_temp", "sensor.ac_temp"],
        ac=["climate.room_ac"],
        heaters=["climate.room_trv"],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    try:
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(20.0)
        assert room.heat_demand

        # Advance 4 hours with ZERO sensor reports (typical powered-off AC & quiet TRV).
        freezer.tick(timedelta(hours=4))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert room.available
        assert room.current_temperature == pytest.approx(20.0)
        assert room.valid_temperature_sensor_count == 2
        assert room.heat_demand
        assert hass.states.get("climate.room_trv").state == HVACMode.HEAT
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_stale_source_under_explicit_max_age_excluded_while_peer_keeps_room_running(
    hass, freezer
) -> None:
    """With explicit strict freshness, one stale source drops out while a fresh peer continues."""
    _set_room_outputs(hass, ac="climate.room_ac", heater="climate.room_trv")
    calls = _emulate_physical_acks(hass, {"climate.room_ac", "climate.room_trv"})
    hass.states.async_set("sensor.slow", "19.0", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(seconds=200))
    hass.states.async_set("sensor.active", "21.0", {"unit_of_measurement": "°C"})

    sub = _room_subentry(
        "Strict Room",
        unique_id="strict-room",
        sensors=["sensor.slow", "sensor.active"],
        ac=["climate.room_ac"],
        heaters=["climate.room_trv"],
        max_age=300,
        include_max_age=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    climate_id = entity_id(hass, "climate", entry, sub, "climate")
    try:
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(20.0)
        assert room.heat_demand
        calls.clear()

        # sensor.slow expires at t=300, sensor.active is still fresh (age 101 < 300).
        freezer.tick(timedelta(seconds=101))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert room.available
        assert room.current_temperature == pytest.approx(21.0)
        assert room.valid_temperature_sensor_count == 1
        assert hass.states.get(climate_id).attributes["valid_temperature_sensor_count"] == 1
        assert room.heat_demand
        assert hass.states.get("climate.room_trv").state == HVACMode.HEAT
        assert not calls
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_startup_with_all_sources_unusable_in_one_room_keeps_other_room_and_controller_up(
    hass,
) -> None:
    """One room with zero usable temperatures at startup fails closed; other rooms still run."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    _set_room_outputs(hass, heater="climate.trv_bad")
    _set_room_outputs(hass, heater="climate.trv_good")
    hass.states.async_set("switch.shared_boiler", STATE_OFF)
    _emulate_physical_acks(hass, {"climate.trv_bad", "climate.trv_good", "switch.shared_boiler"})

    # Room 1 has NO usable temperatures at startup.
    hass.states.async_set("sensor.bad_1", STATE_UNAVAILABLE, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.bad_2", STATE_UNKNOWN, {"unit_of_measurement": "°C"})
    # Room 2 has valid temperature.
    hass.states.async_set("sensor.good_1", "19.0", {"unit_of_measurement": "°C"})

    bad_sub = _room_subentry(
        "Bad Room",
        unique_id="bad-room",
        sensors=["sensor.bad_1", "sensor.bad_2"],
        heaters=["climate.trv_bad"],
    )
    good_sub = _room_subentry(
        "Good Room",
        unique_id="good-room",
        sensors=["sensor.good_1"],
        heaters=["climate.trv_good"],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={
            "name": "Virtual HVAC",
            "shared_heat_source_entity_id": "switch.shared_boiler",
            "enable_safe_heating_delay": False,
        },
        subentries_data=[bad_sub.as_dict(), good_sub.as_dict()],
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    bad_room = entry.runtime_data.rooms[bad_sub.subentry_id]
    good_room = entry.runtime_data.rooms[good_sub.subentry_id]
    bad_climate = entity_id(hass, "climate", entry, bad_sub, "climate")
    bad_status = entity_id(hass, "sensor", entry, bad_sub, "status")
    bad_demand = entity_id(hass, "binary_sensor", entry, bad_sub, "heat_demand")
    good_climate = entity_id(hass, "climate", entry, good_sub, "climate")
    registry = er.async_get(hass)
    aggregate_id = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{entry.entry_id}_aggregate_heat_demand"
    )
    assert aggregate_id is not None

    try:
        # Bad room is failed closed but reachable and honest.
        assert not bad_room.available
        assert bad_room.command_available
        assert not bad_room.heat_demand
        assert bad_room.status == "no_valid_temperature"
        assert hass.states.get("climate.trv_bad").state == HVACMode.OFF
        bad_state = hass.states.get(bad_climate)
        assert bad_state is not None
        assert bad_state.state != STATE_UNAVAILABLE
        assert bad_state.attributes[ATTR_HVAC_ACTION] == HVACAction.OFF
        assert bad_state.attributes["controller_status"] == "no_valid_temperature"
        assert bad_state.attributes["valid_temperature_sensor_count"] == 0
        assert bad_state.attributes["configured_temperature_sensor_count"] == 2
        assert bad_state.attributes["recovering"] is False
        assert hass.states.get(bad_status).state == "no_valid_temperature"
        assert hass.states.get(bad_demand).state == STATE_OFF

        # Good room heats normally and drives shared boiler independently.
        await good_room.async_set_target_temperature(22.0)
        await good_room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert good_room.available
        assert good_room.heat_demand
        assert hass.states.get(good_climate).attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING
        assert hass.states.get("climate.trv_good").state == HVACMode.HEAT
        assert hass.states.get(aggregate_id).state == STATE_ON
        assert hass.states.get("switch.shared_boiler").state == STATE_ON

        # User can still set intent on the bad room while it has no temperature; it stays OFF.
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: bad_climate, ATTR_TEMPERATURE: 23.0, "hvac_mode": HVACMode.HEAT},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert bad_room.mode is VirtualMode.HEAT
        assert bad_room.target_temperature == 23.0
        assert not bad_room.heat_demand
        assert hass.states.get("climate.trv_bad").state == HVACMode.OFF

        # When ANY sensor in bad room recovers, it automatically resumes preserved intent!
        hass.states.async_set("sensor.bad_2", "19.5", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert bad_room.available
        assert bad_room.current_temperature == pytest.approx(19.5)
        assert bad_room.heat_demand
        assert hass.states.get("climate.trv_bad").state == HVACMode.HEAT
        assert hass.states.get(bad_climate).attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING
        assert hass.states.get(bad_climate).attributes["valid_temperature_sensor_count"] == 1
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_all_sources_lost_at_runtime_fails_closed_only_that_room_and_auto_resumes(
    hass,
) -> None:
    """Losing all sources in Room A neutralizes only Room A; Room B & controller continue."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    _set_room_outputs(hass, heater="climate.trv_a")
    _set_room_outputs(hass, heater="climate.trv_b")
    hass.states.async_set("switch.shared_boiler", STATE_OFF)
    _emulate_physical_acks(hass, {"climate.trv_a", "climate.trv_b", "switch.shared_boiler"})
    hass.states.async_set("sensor.a1", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.a2", "20.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.b1", "19.0", {"unit_of_measurement": "°C"})

    sub_a = _room_subentry(
        "Room A", unique_id="room-a", sensors=["sensor.a1", "sensor.a2"], heaters=["climate.trv_a"]
    )
    sub_b = _room_subentry(
        "Room B", unique_id="room-b", sensors=["sensor.b1"], heaters=["climate.trv_b"]
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={
            "name": "Virtual HVAC",
            "shared_heat_source_entity_id": "switch.shared_boiler",
            "enable_safe_heating_delay": False,
        },
        subentries_data=[sub_a.as_dict(), sub_b.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room_a = entry.runtime_data.rooms[sub_a.subentry_id]
    room_b = entry.runtime_data.rooms[sub_b.subentry_id]
    climate_a = entity_id(hass, "climate", entry, sub_a, "climate")
    status_a = entity_id(hass, "sensor", entry, sub_a, "status")
    try:
        for room in (room_a, room_b):
            await room.async_set_target_temperature(23.0)
            await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room_a.heat_demand and room_b.heat_demand
        assert hass.states.get("switch.shared_boiler").state == STATE_ON

        # Both sensors in Room A fail.
        hass.states.async_set("sensor.a1", STATE_UNAVAILABLE, {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.a2", "nan", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert not room_a.available
        assert room_a.command_available
        assert not room_a.heat_demand
        assert room_a.status == "no_valid_temperature"
        assert room_a.mode is VirtualMode.HEAT
        assert room_a.target_temperature == 23.0
        assert hass.states.get("climate.trv_a").state == HVACMode.OFF
        assert hass.states.get(climate_a).state == HVACMode.HEAT
        assert hass.states.get(climate_a).attributes[ATTR_HVAC_ACTION] == HVACAction.OFF
        assert hass.states.get(climate_a).attributes["valid_temperature_sensor_count"] == 0
        assert hass.states.get(status_a).state == "no_valid_temperature"

        # Room B and shared boiler stay completely unaffected!
        assert room_b.available
        assert room_b.heat_demand
        assert hass.states.get("climate.trv_b").state == HVACMode.HEAT
        assert hass.states.get("switch.shared_boiler").state == STATE_ON

        # Single sensor returning in Room A resumes heating automatically.
        hass.states.async_set("sensor.a1", "19.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room_a.available
        assert room_a.heat_demand
        assert hass.states.get("climate.trv_a").state == HVACMode.HEAT
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_unchanged_state_reported_cannot_cancel_overdue_peer_expiry(hass, freezer) -> None:
    """EVENT_STATE_REPORTED on peer B after peer A is overdue must reconcile peer A's expiry."""
    register_devices(hass)
    set_climate(hass, "climate.trv", target=22)
    hass.states.async_set("sensor.a", "10.0", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(seconds=200))
    hass.states.async_set("sensor.b", "30.0", {"unit_of_measurement": "°C"})

    room = RoomRuntime(
        hass,
        "overdue-peer",
        RoomConfig(
            name="Overdue Peer",
            temperature_sensor_entity_ids=("sensor.a", "sensor.b"),
            heater_entity_ids=("climate.trv",),
            mode_reversal_guard_seconds=0,
            temperature_sensor_max_age_seconds=300,
        ),
        Mock(),
    )
    try:
        await room.async_start()
        assert await room.async_finish_startup()
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(20.0)
        assert room.heat_demand
        # Advance past sensor.a's 300s expiry WITHOUT firing the timer yet,
        # then send an unchanged EVENT_STATE_REPORTED on sensor.b.
        freezer.tick(timedelta(seconds=101))
        hass.states.async_set("sensor.b", "30.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()

        assert room.current_temperature == pytest.approx(30.0)
        assert not room.heat_demand
        assert hass.states.get("climate.trv").state == HVACMode.OFF
        assert room.valid_temperature_sensor_count == 1
        assert room._cancel_freshness_timer is not None
    finally:
        room._cleanup()


@pytest.mark.asyncio
async def test_unchanged_state_reported_recovers_previously_expired_peer_into_mean(
    hass, freezer
) -> None:
    """An unchanged EVENT_STATE_REPORTED from an expired peer must update the room mean."""
    register_devices(hass)
    set_climate(hass, "climate.trv", target=22)
    hass.states.async_set("sensor.a", "10.0", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(seconds=200))
    hass.states.async_set("sensor.b", "30.0", {"unit_of_measurement": "°C"})

    room = RoomRuntime(
        hass,
        "peer-recover",
        RoomConfig(
            name="Peer Recover",
            temperature_sensor_entity_ids=("sensor.a", "sensor.b"),
            heater_entity_ids=("climate.trv",),
            mode_reversal_guard_seconds=0,
            temperature_sensor_max_age_seconds=300,
        ),
        Mock(),
    )
    try:
        await room.async_start()
        assert await room.async_finish_startup()
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.heat_demand
        # Expire sensor.a via timer -> mean becomes 30.0 -> heating stops.
        freezer.tick(timedelta(seconds=101))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(30.0)
        assert not room.heat_demand
        assert room.status == "heat_target_satisfied"

        # Now sensor.a sends an UNCHANGED report (EVENT_STATE_REPORTED, not state_changed).
        hass.states.async_set("sensor.a", "10.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(20.0)
        assert room.heat_demand
        assert hass.states.get("climate.trv").state == HVACMode.HEAT
        assert room.valid_temperature_sensor_count == 2
    finally:
        room._cleanup()


@pytest.mark.asyncio
async def test_recovery_facade_multi_source_expiry_does_not_strand_second_peer(
    hass, monkeypatch
) -> None:
    """During superseded-ACK recovery, peer 1 expiry must still schedule peer 2's expiry."""
    register_devices(hass)
    set_climate(hass)
    set_climate(hass, "climate.trv", target=19)
    hass.states.async_set("sensor.one", "18.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.two", "19.0", {"unit_of_measurement": "°C"})
    cfg = room_config(
        temperature_sensor_entity_ids=("sensor.one", "sensor.two"),
        ac_entity_ids=("climate.ac",),
        heater_entity_ids=("climate.trv",),
        temperature_sensor_max_age_seconds=1,
    )
    sub = ConfigSubentry(
        data=MappingProxyType(cfg.to_mapping()),
        subentry_type="room",
        title=cfg.name,
        unique_id=None,
    )
    entry = MockConfigEntry(
        domain="virtual_hvac",
        version=1,
        minor_version=6,
        data={"name": "Multi recovery expiry"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    facade = entity_id(hass, "climate", entry, sub, "climate")

    async def service(name, **data):
        await hass.services.async_call(
            "climate", name, {"entity_id": facade, **data}, blocking=True
        )

    await service("set_temperature", temperature=19, hvac_mode="heat")
    await service("set_preset_mode", preset_mode="boost")
    armed, rejected, superseded = True, False, False
    tasks = []

    async def physical(event):
        nonlocal rejected, superseded
        data = event.data["service_data"]
        eid = data.get("entity_id")
        if eid not in ("climate.ac", "climate.trv"):
            return
        old = hass.states.get(eid)
        attrs = dict(old.attributes)
        if event.data["service"] == "set_temperature":
            attrs["temperature"] = data["temperature"]
            hass.states.async_set(eid, old.state, attrs)
        else:
            mode = data["hvac_mode"]
            if armed and eid == "climate.ac" and mode == "heat" and not superseded:
                superseded = True
                tasks.append(asyncio.create_task(service("set_temperature", temperature=21)))
                await asyncio.sleep(0)
            if armed and eid == "climate.trv" and mode == "off" and not rejected:
                rejected = True
                return
            hass.states.async_set(eid, mode, attrs)

    unsub = hass.bus.async_listen(EVENT_CALL_SERVICE, physical)
    monkeypatch.setattr(actuators, "COMMAND_ACK_TIMEOUT", 0.03)
    try:
        await service("set_temperature", temperature=20)
        await asyncio.gather(*tasks)
        await hass.async_block_till_done()
        assert room.status == "stale_command_neutralization_failed"
        assert room._recovering_superseded
        armed = False

        # Refresh sensor.two 0.5s after sensor.one so sensor.one expires first, then sensor.two.
        await asyncio.sleep(0.5)
        hass.states.async_set("sensor.two", "19.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()

        # Wait for sensor.one to expire (sensor.two still fresh).
        await asyncio.sleep(0.6)
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        published_mid = hass.states.get(facade)
        assert published_mid.attributes["current_temperature"] == pytest.approx(19.0)
        assert published_mid.attributes["valid_temperature_sensor_count"] == 1
        assert room._cancel_freshness_timer is not None

        # Wait for sensor.two to expire too -> facade must NOT strand 19.0!
        await asyncio.sleep(0.6)
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        published_end = hass.states.get(facade)
        assert published_end.attributes["current_temperature"] is None
        assert published_end.attributes["valid_temperature_sensor_count"] == 0

        # Unchanged report during recovery refreshes facade without arming outputs.
        hass.states.async_set("sensor.one", "18.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        published_recovered = hass.states.get(facade)
        assert published_recovered.attributes["current_temperature"] == pytest.approx(18.0)
        assert published_recovered.attributes["valid_temperature_sensor_count"] == 1
        assert not room._ready and not room.heat_demand
    finally:
        armed = False
        assert await hass.config_entries.async_unload(entry.entry_id)
        unsub()
        room._cleanup()


@pytest.mark.asyncio
async def test_single_source_safety_still_fails_closed_on_loss_and_explicit_expiry(
    hass, freezer
) -> None:
    """Single-source room fails closed on unavailable/unknown/non-numeric and explicit max_age."""
    _set_room_outputs(hass, heater="climate.single_trv")
    _emulate_physical_acks(hass, {"climate.single_trv"})
    hass.states.async_set("sensor.only", "19.0", {"unit_of_measurement": "°C"})

    sub = _room_subentry(
        "Single Sensor Room",
        unique_id="single-room",
        sensors=["sensor.only"],
        heaters=["climate.single_trv"],
        max_age=120,
        include_max_age=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    try:
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.heat_demand
        assert hass.states.get("climate.single_trv").state == HVACMode.HEAT

        # Explicit freshness expiry fails closed.
        freezer.tick(timedelta(seconds=121))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()
        assert not room.available
        assert not room.heat_demand
        assert room.status == "no_valid_temperature"
        assert room.decision.output_mode is OutputMode.OFF
        assert hass.states.get("climate.single_trv").state == HVACMode.OFF

        # Recovery via unchanged report resumes heating.
        hass.states.async_set("sensor.only", "19.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.available
        assert room.heat_demand
        assert hass.states.get("climate.single_trv").state == HVACMode.HEAT

        # Sensor goes unavailable -> fails closed immediately.
        hass.states.async_set("sensor.only", STATE_UNAVAILABLE, {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert not room.available
        assert not room.heat_demand
        assert room.status == "no_valid_temperature"
        assert hass.states.get("climate.single_trv").state == HVACMode.OFF
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_unsupported_unit_peer_skipped_at_startup_and_runtime(hass, freezer) -> None:
    """An unsupported-unit peer must be skipped at startup and runtime without aborting the room."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.heater", STATE_OFF)
    _emulate_physical_acks(hass, {"switch.heater"})
    # Make sensor.bad stale AND unsupported at startup, while sensor.good is fresh °C.
    hass.states.async_set("sensor.bad", "20.0", {"unit_of_measurement": "bogus"})
    freezer.tick(timedelta(seconds=301))
    hass.states.async_set("sensor.good", "19.0", {"unit_of_measurement": "°C"})

    sub = _room_subentry(
        "Unsupported Peer Room",
        unique_id="unsupported-peer-room",
        sensors=["sensor.good", "sensor.bad"],
        heaters=["switch.heater"],
        max_age=300,
        include_max_age=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    climate_id = entity_id(hass, "climate", entry, sub, "climate")
    try:
        assert entry.state is ConfigEntryState.LOADED
        assert room.available
        assert room.current_temperature == pytest.approx(19.0)
        assert room.valid_temperature_sensor_count == 1
        assert room.configured_temperature_sensor_count == 2

        facade = hass.states.get(climate_id)
        assert facade is not None
        assert facade.state != STATE_UNAVAILABLE
        assert facade.attributes["current_temperature"] == pytest.approx(19.0)
        assert facade.attributes["valid_temperature_sensor_count"] == 1
        assert facade.attributes["configured_temperature_sensor_count"] == 2

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["rooms"][0]["temperature_sensor_count"] == 2
        assert diag["rooms"][0]["runtime"]["valid_temperature_sensor_count"] == 1

        # Fresh unsupported-unit updates at runtime must still be skipped cleanly.
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.heat_demand
        assert hass.states.get("switch.heater").state == STATE_ON

        hass.states.async_set("sensor.bad", "25.0", {"unit_of_measurement": "bogus"})
        await hass.async_block_till_done()
        assert room.available
        assert room.current_temperature == pytest.approx(19.0)
        assert room.valid_temperature_sensor_count == 1
        assert room.heat_demand
        assert hass.states.get("switch.heater").state == STATE_ON
        assert hass.states.get(climate_id).attributes["valid_temperature_sensor_count"] == 1
        diag_after = await async_get_config_entry_diagnostics(hass, entry)
        assert diag_after["rooms"][0]["runtime"]["valid_temperature_sensor_count"] == 1
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_active_heater_expiry_with_unsupported_unit_peer_neutralizes_and_preserves_intent(
    hass, freezer
) -> None:
    """Expiring the last valid source beside an unsupported-unit peer must neutralize cleanly."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.heater", STATE_OFF)
    _emulate_physical_acks(hass, {"switch.heater"})
    hass.states.async_set("sensor.good", "19.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.bad", STATE_UNAVAILABLE, {"unit_of_measurement": "°C"})

    sub = _room_subentry(
        "Expiry Unsupported Peer",
        unique_id="expiry-unsupported-peer",
        sensors=["sensor.good", "sensor.bad"],
        heaters=["switch.heater"],
        max_age=300,
        include_max_age=True,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    climate_id = entity_id(hass, "climate", entry, sub, "climate")
    try:
        await room.async_set_target_temperature(22.0)
        await room.async_set_mode(VirtualMode.HEAT)
        await hass.async_block_till_done()
        assert room.heat_demand
        assert hass.states.get("switch.heater").state == STATE_ON
        assert room._cancel_freshness_timer is not None

        # Peer switches to an unsupported unit while the valid source is still active.
        hass.states.async_set("sensor.bad", "20.0", {"unit_of_measurement": "bogus"})
        await hass.async_block_till_done()
        assert room.heat_demand
        assert hass.states.get("switch.heater").state == STATE_ON
        assert room._cancel_freshness_timer is not None

        # Last valid source expires: reconciliation must neutralize heater and preserve intent.
        freezer.tick(timedelta(seconds=301))
        async_fire_time_changed(hass, utcnow())
        await hass.async_block_till_done()

        assert not room.available
        assert room.command_available
        assert not room.heat_demand
        assert room.status == "no_valid_temperature"
        assert room.decision.output_mode is OutputMode.OFF
        assert room.physical_status == "outputs_confirmed"
        assert hass.states.get("switch.heater").state == STATE_OFF
        assert room.mode is VirtualMode.HEAT
        assert room.target_temperature == 22.0
        assert room._cancel_freshness_timer is None

        facade = hass.states.get(climate_id)
        assert facade is not None
        assert facade.state == HVACMode.HEAT
        assert facade.attributes[ATTR_HVAC_ACTION] == HVACAction.OFF
        assert facade.attributes["valid_temperature_sensor_count"] == 0

        # A valid reading returning later schedules a fresh expiry timer and resumes heating.
        hass.states.async_set("sensor.good", "19.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.available
        assert room.heat_demand
        assert hass.states.get("switch.heater").state == STATE_ON
        assert room._cancel_freshness_timer is not None
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_all_sources_unsupported_fails_closed_and_recovers_when_valid_source_returns(
    hass,
) -> None:
    """All unsupported units fail closed while staying loaded/reachable, then recover cleanly."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    _set_room_outputs(hass, ac="climate.room_ac")
    hass.states.async_set("switch.heater", STATE_OFF)
    _emulate_physical_acks(hass, {"climate.room_ac", "switch.heater"})
    hass.states.async_set("sensor.bad_1", "20.0", {"unit_of_measurement": "bogus"})
    hass.states.async_set("sensor.bad_2", "21.5", {"unit_of_measurement": "%"})

    sub = _room_subentry(
        "All Unsupported Room",
        unique_id="all-unsupported-room",
        sensors=["sensor.bad_1", "sensor.bad_2"],
        ac=["climate.room_ac"],
        heaters=["switch.heater"],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Virtual HVAC",
        version=1,
        minor_version=6,
        data={"name": "Virtual HVAC"},
        subentries_data=[sub.as_dict()],
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    room = entry.runtime_data.rooms[sub.subentry_id]
    climate_id = entity_id(hass, "climate", entry, sub, "climate")
    status_id = entity_id(hass, "sensor", entry, sub, "status")
    try:
        assert entry.state is ConfigEntryState.LOADED
        assert not room.available
        assert room.command_available
        assert not room.heat_demand
        assert room.status == "no_valid_temperature"
        assert room.decision.output_mode is OutputMode.OFF
        assert room.current_temperature is None
        assert room.valid_temperature_sensor_count == 0
        assert hass.states.get("switch.heater").state == STATE_OFF
        assert hass.states.get("climate.room_ac").state == HVACMode.OFF

        facade = hass.states.get(climate_id)
        assert facade is not None
        assert facade.state != STATE_UNAVAILABLE
        assert facade.attributes[ATTR_HVAC_ACTION] == HVACAction.OFF
        assert facade.attributes["valid_temperature_sensor_count"] == 0
        assert facade.attributes["configured_temperature_sensor_count"] == 2
        assert hass.states.get(status_id).state == "no_valid_temperature"

        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["rooms"][0]["temperature_sensor_count"] == 2
        assert diag["rooms"][0]["runtime"]["valid_temperature_sensor_count"] == 0

        # Intent commands remain accepted while outputs stay fail-closed OFF.
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: climate_id, ATTR_TEMPERATURE: 23.0, "hvac_mode": HVACMode.HEAT},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert room.mode is VirtualMode.HEAT
        assert room.target_temperature == 23.0
        assert not room.heat_demand
        assert room.status == "no_valid_temperature"
        assert hass.states.get("switch.heater").state == STATE_OFF
        assert hass.states.get("climate.room_ac").state == HVACMode.OFF

        # Recovery when one valid source returns (other source remains unsupported).
        hass.states.async_set("sensor.bad_1", "19.0", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        assert room.available
        assert room.current_temperature == pytest.approx(19.0)
        assert room.valid_temperature_sensor_count == 1
        assert room.heat_demand
        assert hass.states.get("switch.heater").state == STATE_ON
        assert hass.states.get(climate_id).attributes[ATTR_HVAC_ACTION] == HVACAction.HEATING
        assert hass.states.get(climate_id).attributes["valid_temperature_sensor_count"] == 1

        # Second source later reports valid Fahrenheit (69.8 °F = 21.0 °C) and joins the mean.
        hass.states.async_set("sensor.bad_2", "69.8", {"unit_of_measurement": "°F"})
        await hass.async_block_till_done()
        assert room.current_temperature == pytest.approx(20.0)
        assert room.valid_temperature_sensor_count == 2
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
