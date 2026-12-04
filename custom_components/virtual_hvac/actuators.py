"""Home Assistant actuator adapter for Virtual HVAC."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from math import ceil, floor, isclose, isfinite

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_STEP,
    ATTR_TEMPERATURE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    EVENT_STATE_REPORTED,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.unit_conversion import TemperatureConverter

from .control import ControlDecision, OutputMode
from .models import RoomConfig

COMMAND_ACK_TIMEOUT = 10.0
COMMAND_CALL_TIMEOUT = 15.0


@dataclass(frozen=True, slots=True)
class ActuationResult:
    """Result of applying one room decision."""

    success: bool
    reason: str | None = None
    degraded_decision: ControlDecision | None = None


async def _async_wait_for_state(
    hass: HomeAssistant,
    entity_id: str,
    predicate: Callable[[State | None], bool],
) -> bool:
    """Wait a bounded time for an authoritative state acknowledgement."""
    if predicate(hass.states.get(entity_id)):
        return True
    event = asyncio.Event()

    @callback
    def changed(_event: Event[EventStateChangedData]) -> None:
        if predicate(hass.states.get(entity_id)):
            event.set()
        else:
            event.clear()

    remove = async_track_state_change_event(hass, [entity_id], changed)
    try:
        if predicate(hass.states.get(entity_id)):
            return True
        async with asyncio.timeout(COMMAND_ACK_TIMEOUT):
            await event.wait()
        return predicate(hass.states.get(entity_id))
    except TimeoutError:
        return False
    finally:
        remove()


async def _async_call_and_confirm(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: dict[str, object],
    entity_id: str,
    predicate: Callable[[State | None], bool],
    *,
    require_fresh_ack: bool = False,
) -> bool:
    """Issue one bounded service call and require physical-state convergence."""
    if not require_fresh_ack:
        try:
            async with asyncio.timeout(COMMAND_CALL_TIMEOUT):
                await hass.services.async_call(domain, service, data, blocking=True)
        except HomeAssistantError, TimeoutError, ValueError:
            # Downstream integrations may reject their command schema with ValueError.
            return False
        return await _async_wait_for_state(hass, entity_id, predicate)

    event = asyncio.Event()
    fresh_confirmed = False

    @callback
    def _record_state_update(reported: State | None) -> None:
        nonlocal fresh_confirmed
        current = hass.states.get(entity_id)
        if current is not None and current is reported and predicate(current):
            fresh_confirmed = True
            event.set()
        else:
            fresh_confirmed = False
            event.clear()

    @callback
    def _handle_state_changed(ev: Event[EventStateChangedData]) -> None:
        _record_state_update(ev.data["new_state"])

    @callback
    def _handle_state_reported(ev: Event[EventStateReportedData]) -> None:
        _record_state_update(ev.data["new_state"])

    @callback
    def _report_filter(event_data: EventStateReportedData) -> bool:
        return event_data["entity_id"] == entity_id

    remove_changed = async_track_state_change_event(hass, [entity_id], _handle_state_changed)
    remove_reported = hass.bus.async_listen(
        EVENT_STATE_REPORTED,
        _handle_state_reported,
        event_filter=_report_filter,
    )
    try:
        try:
            async with asyncio.timeout(COMMAND_CALL_TIMEOUT):
                await hass.services.async_call(domain, service, data, blocking=True)
        except HomeAssistantError, TimeoutError, ValueError:
            # Downstream integrations may reject their command schema with ValueError.
            return False
        if fresh_confirmed and predicate(hass.states.get(entity_id)):
            return True
        try:
            async with asyncio.timeout(COMMAND_ACK_TIMEOUT):
                await event.wait()
        except TimeoutError:
            return False
        return fresh_confirmed and predicate(hass.states.get(entity_id))
    finally:
        remove_reported()
        remove_changed()


def _as_finite_float(value: object) -> float | None:
    """Convert a climate attribute to a finite number when possible."""
    if isinstance(value, bool) or not isinstance(value, float | int | str):
        return None
    try:
        number = float(value)
    except OverflowError, TypeError, ValueError:
        return None
    return number if isfinite(number) else None


def _climate_temperature_bounds(state: State) -> tuple[float | None, float | None]:
    """Return valid physical temperature bounds, ignoring malformed metadata."""
    minimum = _as_finite_float(state.attributes.get(ATTR_MIN_TEMP))
    maximum = _as_finite_float(state.attributes.get(ATTR_MAX_TEMP))
    if minimum is not None and maximum is not None and minimum > maximum:
        return None, None
    return minimum, maximum


def _bound_climate_temperature(state: State, temperature: float) -> float | None:
    """Keep a command inside the physical climate's reported range."""
    value = _as_finite_float(temperature)
    if value is None:
        return None
    minimum, maximum = _climate_temperature_bounds(state)
    if minimum is not None:
        value = max(value, minimum)
    if maximum is not None:
        value = min(value, maximum)
    return value


def _climate_grid_neighbors(state: State, temperature: float) -> tuple[float, ...]:
    """Return the lower and upper values on the physical climate's target grid."""
    step = _as_finite_float(state.attributes.get(ATTR_TARGET_TEMP_STEP))
    if step is None or step <= 0:
        return ()
    minimum, maximum = _climate_temperature_bounds(state)
    origin = minimum if minimum is not None else 0.0
    scaled = (temperature - origin) / step
    lower = origin + floor(scaled) * step
    upper = origin + ceil(scaled) * step
    values = (lower, upper)
    bounded: list[float] = []
    for value in values:
        if minimum is not None:
            value = max(value, minimum)
        if maximum is not None:
            value = min(value, maximum)
        value = round(value, 6)
        if value not in bounded:
            bounded.append(value)
    return tuple(bounded)


def _climate_temperature_candidates(state: State, temperature: float) -> tuple[float, ...]:
    """Return exact and device-quantized values valid for acknowledgement."""
    bounded = _bound_climate_temperature(state, temperature)
    if bounded is None:
        return ()

    candidates = [round(bounded, 6)]
    candidates.extend(_climate_grid_neighbors(state, bounded))

    # Some climate integrations round to whole degrees without exposing a step.
    if not isclose(bounded, round(bounded), abs_tol=0.01, rel_tol=0.0):
        candidates.extend((floor(bounded), ceil(bounded)))

    minimum, maximum = _climate_temperature_bounds(state)
    result: list[float] = []
    for value in candidates:
        if minimum is not None:
            value = max(value, minimum)
        if maximum is not None:
            value = min(value, maximum)
        value = round(value, 6)
        if value not in result:
            result.append(value)
    return tuple(result)


def _climate_temperature_acknowledged(reported: object, candidates: tuple[float, ...]) -> bool:
    """Accept exact or device-quantized feedback, but not unrelated values."""
    value = _as_finite_float(reported)
    return value is not None and any(
        isclose(value, candidate, abs_tol=0.01, rel_tol=0.0) for candidate in candidates
    )


def _climate_command_temperature(state: State, temperature: float) -> float | None:
    """Choose a deterministic on-grid command while retaining the virtual target."""
    bounded = _bound_climate_temperature(state, temperature)
    if bounded is None:
        return None
    grid = _climate_grid_neighbors(state, bounded)
    if not grid:
        return bounded
    # On an exact half-step tie, choose the lower value; feedback accepts either side.
    return min(grid, key=lambda value: (abs(value - bounded), value))


async def async_set_switch_confirmed(
    hass: HomeAssistant, entity_id: str, enabled: bool, *, force: bool = False
) -> bool:
    """Set a switch and require a bounded state acknowledgement."""
    state = hass.states.get(entity_id)
    desired_state = STATE_ON if enabled else STATE_OFF
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    if not force and state.state == desired_state:
        return True
    return await _async_call_and_confirm(
        hass,
        "switch",
        SERVICE_TURN_ON if enabled else SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: entity_id},
        entity_id,
        lambda current: current is not None and current.state == desired_state,
        require_fresh_ack=force,
    )


class ActuatorAdapter:
    """Translate decisions into serialized, acknowledged HA service calls."""

    def __init__(self, hass: HomeAssistant, config: RoomConfig) -> None:
        self.hass = hass
        self.config = config

    async def async_apply(
        self, decision: ControlDecision, target_temperature: float
    ) -> ActuationResult:
        """Apply outputs only after the opposite path is confirmed stopped."""
        output = decision.output_mode
        try:
            if output in (OutputMode.COOL, OutputMode.DRY, OutputMode.FAN_ONLY):
                if not await self._async_set_heater(False, target_temperature):
                    return ActuationResult(False, "heater_stop_not_confirmed")
                ac_mode = {
                    OutputMode.COOL: HVACMode.COOL,
                    OutputMode.DRY: HVACMode.DRY,
                    OutputMode.FAN_ONLY: HVACMode.FAN_ONLY,
                }[output]
                if not await self._async_set_ac(ac_mode, decision.ac_target_temperature):
                    await self.async_neutralize(target_temperature)
                    return ActuationResult(False, "ac_stop_or_start_not_confirmed")
            elif output in (OutputMode.HEAT, OutputMode.HEAT_ASSIST):
                if decision.heat_demand:
                    stable_heat_assist = (
                        output is OutputMode.HEAT_ASSIST and self._heat_assist_modes_active()
                    )
                    if not stable_heat_assist and not await self._async_set_ac(HVACMode.OFF, None):
                        return ActuationResult(False, "ac_stop_not_confirmed")
                    if decision.heater_active and not await self._async_set_heater(
                        True, target_temperature
                    ):
                        await self.async_neutralize(target_temperature)
                        return ActuationResult(False, "heater_start_not_confirmed")
                    if output is OutputMode.HEAT_ASSIST and not await self._async_set_ac(
                        HVACMode.HEAT, decision.ac_target_temperature
                    ):
                        if degraded := await self._async_degrade_heat_assist(
                            decision, target_temperature
                        ):
                            return degraded
                        await self.async_neutralize(target_temperature)
                        return ActuationResult(False, "ac_heat_assist_not_confirmed")
                else:
                    if not await self._async_set_heater(False, target_temperature):
                        return ActuationResult(False, "heater_stop_not_confirmed")
                    if not await self._async_set_ac(HVACMode.HEAT, decision.ac_target_temperature):
                        await self.async_neutralize(target_temperature)
                        return ActuationResult(False, "ac_heat_not_confirmed")
            elif not (await self.async_neutralize(target_temperature)).success:
                return ActuationResult(False, "neutralization_not_confirmed")

            active = output is not OutputMode.OFF
            if not await self._async_set_presets(
                decision.rapid if active else False,
                decision.silent if active else False,
            ):
                if (
                    output is OutputMode.HEAT_ASSIST
                    and decision.heat_demand
                    and (
                        degraded := await self._async_degrade_heat_assist(
                            decision, target_temperature
                        )
                    )
                ):
                    return degraded
                await self.async_neutralize(target_temperature)
                return ActuationResult(False, "preset_output_not_confirmed")
            if not self.outputs_match(decision, target_temperature):
                if (
                    output is OutputMode.HEAT_ASSIST
                    and decision.heat_demand
                    and (
                        degraded := await self._async_degrade_heat_assist(
                            decision, target_temperature
                        )
                    )
                ):
                    return degraded
                return ActuationResult(False, "final_output_not_confirmed")
            return ActuationResult(True)
        except HomeAssistantError:
            return ActuationResult(False, "service_call_failed")

    def outputs_match(self, decision: ControlDecision, target_temperature: float) -> bool:
        """Validate the whole bank now, not historical per-command acknowledgements."""
        output = decision.output_mode
        ac_mode = {
            OutputMode.COOL: HVACMode.COOL,
            OutputMode.DRY: HVACMode.DRY,
            OutputMode.FAN_ONLY: HVACMode.FAN_ONLY,
            OutputMode.HEAT_ASSIST: HVACMode.HEAT,
        }.get(output, HVACMode.OFF)
        if output is OutputMode.HEAT and not decision.heat_demand:
            ac_mode = HVACMode.HEAT
        expected = dict.fromkeys(self.config.ac_entity_ids, ac_mode.value)
        for entity_id in self.config.heater_entity_ids:
            expected[entity_id] = (
                (
                    HVACMode.HEAT.value
                    if split_entity_id(entity_id)[0] == CLIMATE_DOMAIN
                    else STATE_ON
                )
                if decision.heater_active
                else STATE_OFF
            )
        active = output is not OutputMode.OFF
        for optional_entity_id, enabled in (
            (self.config.rapid_entity_id, active and decision.rapid),
            (self.config.silent_entity_id, active and decision.silent),
        ):
            if optional_entity_id is not None:
                expected[optional_entity_id] = STATE_ON if enabled else STATE_OFF
        targets: dict[str, float] = {}
        if ac_mode is not HVACMode.OFF and decision.ac_target_temperature is not None:
            targets.update(dict.fromkeys(self.config.ac_entity_ids, decision.ac_target_temperature))
        if decision.heater_active:
            targets.update(
                dict.fromkeys(
                    (
                        eid
                        for eid in self.config.heater_entity_ids
                        if split_entity_id(eid)[0] == CLIMATE_DOMAIN
                    ),
                    target_temperature + self.config.trv_target_offset,
                )
            )
        for entity_id, mode in expected.items():
            state = self.hass.states.get(entity_id)
            if state is None or state.state != mode:
                return False
            if entity_id in targets and not _climate_temperature_acknowledged(
                state.attributes.get(ATTR_TEMPERATURE),
                _climate_temperature_candidates(
                    state, self._output_temperature(targets[entity_id])
                ),
            ):
                return False
        return True

    def _heat_assist_modes_active(self) -> bool:
        """Require active AC and any local heaters, not a fictitious shared-source ACK."""
        if not self.config.ac_entity_ids or not (
            self.config.heater_entity_ids or self.config.shared_heat_request
        ):
            return False
        if any(
            (state := self.hass.states.get(entity_id)) is None or state.state != HVACMode.HEAT
            for entity_id in self.config.ac_entity_ids
        ):
            return False
        return all(
            (state := self.hass.states.get(entity_id)) is not None
            and state.state
            == (HVACMode.HEAT if split_entity_id(entity_id)[0] == CLIMATE_DOMAIN else STATE_ON)
            for entity_id in self.config.heater_entity_ids
        )

    async def _async_degrade_heat_assist(
        self, decision: ControlDecision, target_temperature: float
    ) -> ActuationResult | None:
        """Fall back to local primary-only heat only when auxiliary outputs confirm OFF.

        Shared-only rooms have no room-owned primary heater ACK (heat_demand is only
        a request to the controller's separate shared-relay arbiter) and remain
        strictly fail-closed when assist fails.
        """
        if not decision.heater_active or not self.config.heater_entity_ids:
            return None
        degraded = replace(
            decision,
            output_mode=OutputMode.HEAT,
            ac_target_temperature=None,
            rapid=False,
            silent=False,
            reason="ac_heat_assist_degraded",
        )
        if not await self._async_neutralize_assist_outputs():
            return None
        if not self.outputs_match(degraded, target_temperature):
            return None
        return ActuationResult(
            True,
            "ac_heat_assist_degraded",
            degraded_decision=degraded,
        )

    async def _async_neutralize_assist_outputs(self) -> bool:
        """Explicitly cancel AC assist and preset switches, requiring confirmed OFF."""
        results = [
            await self._async_set_climate_mode(entity_id, HVACMode.OFF, force=True)
            for entity_id in self.config.ac_entity_ids
        ]
        if self.config.rapid_entity_id is not None:
            results.append(
                await async_set_switch_confirmed(
                    self.hass, self.config.rapid_entity_id, False, force=True
                )
            )
        if self.config.silent_entity_id is not None:
            results.append(
                await async_set_switch_confirmed(
                    self.hass, self.config.silent_entity_id, False, force=True
                )
            )
        aux_entity_ids = tuple(
            entity_id
            for entity_id in (
                *self.config.ac_entity_ids,
                self.config.rapid_entity_id,
                self.config.silent_entity_id,
            )
            if entity_id is not None
        )
        return all(results) and all(
            (state := self.hass.states.get(entity_id)) is not None and state.state == STATE_OFF
            for entity_id in aux_entity_ids
        )

    async def async_neutralize(self, target_temperature: float) -> ActuationResult:
        """Attempt every OFF command and require all outputs to acknowledge neutral."""
        results = [
            await self._async_set_ac(HVACMode.OFF, None),
            await self._async_set_heater(False, target_temperature),
        ]
        if self.config.rapid_entity_id is not None:
            results.append(
                await async_set_switch_confirmed(self.hass, self.config.rapid_entity_id, False)
            )
        if self.config.silent_entity_id is not None:
            results.append(
                await async_set_switch_confirmed(self.hass, self.config.silent_entity_id, False)
            )
        success = all(results) and all(
            (state := self.hass.states.get(entity_id)) is not None and state.state == STATE_OFF
            for entity_id in self.config.output_entity_ids()
        )
        return ActuationResult(success, None if success else "neutralization_not_confirmed")

    async def async_inputs_authoritative(self) -> bool:
        """Return whether each configured physical output currently has a known state."""
        for entity_id in self.config.output_entity_ids():
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                return False
        return True

    async def async_set_fan_mode(self, fan_mode: str) -> bool:
        """Pass a fan mode to every AC after validating the complete bank."""
        entity_ids = self.config.ac_entity_ids
        if not entity_ids:
            return False
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        if any(
            state is None
            or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or fan_mode not in state.attributes.get("fan_modes", [])
            for state in states
        ):
            return False
        for entity_id, state in zip(entity_ids, states, strict=True):
            if state is not None and state.attributes.get("fan_mode") == fan_mode:
                continue
            if not await _async_call_and_confirm(
                self.hass,
                CLIMATE_DOMAIN,
                "set_fan_mode",
                {ATTR_ENTITY_ID: entity_id, "fan_mode": fan_mode},
                entity_id,
                lambda current: (
                    current is not None and current.attributes.get("fan_mode") == fan_mode
                ),
            ):
                return False
        return True

    async def async_set_swing_mode(self, swing_mode: str) -> bool:
        """Pass a swing mode to every AC after validating the complete bank."""
        entity_ids = self.config.ac_entity_ids
        if not entity_ids:
            return False
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        if any(
            state is None
            or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or swing_mode not in state.attributes.get("swing_modes", [])
            for state in states
        ):
            return False
        for entity_id, state in zip(entity_ids, states, strict=True):
            if state is not None and state.attributes.get("swing_mode") == swing_mode:
                continue
            if not await _async_call_and_confirm(
                self.hass,
                CLIMATE_DOMAIN,
                "set_swing_mode",
                {ATTR_ENTITY_ID: entity_id, "swing_mode": swing_mode},
                entity_id,
                lambda current: (
                    current is not None and current.attributes.get("swing_mode") == swing_mode
                ),
            ):
                return False
        return True

    async def _async_set_ac(self, mode: HVACMode, target_temperature: float | None) -> bool:
        """Set every AC in the bank and require each one to acknowledge."""
        entity_ids = self.config.ac_entity_ids
        if not entity_ids:
            return mode is HVACMode.OFF
        success = True
        for entity_id in entity_ids:
            if not await self._async_set_climate_mode(entity_id, mode):
                success = False
                if mode is not HVACMode.OFF:
                    return False
            if (
                mode is not HVACMode.OFF
                and target_temperature is not None
                and not await self._async_set_climate_temperature(entity_id, target_temperature)
            ):
                return False
        return success

    async def _async_set_heater(self, enabled: bool, target_temperature: float) -> bool:
        """Set every heater in the bank and require each one to acknowledge."""
        entity_ids = self.config.heater_entity_ids
        if not entity_ids:
            return not enabled
        success = True
        for entity_id in entity_ids:
            domain = split_entity_id(entity_id)[0]
            if domain == CLIMATE_DOMAIN:
                desired_mode = HVACMode.HEAT if enabled else HVACMode.OFF
                if not await self._async_set_climate_mode(entity_id, desired_mode):
                    success = False
                    if enabled:
                        return False
                if enabled and not await self._async_set_climate_temperature(
                    entity_id, target_temperature + self.config.trv_target_offset
                ):
                    return False
            elif domain == "switch":
                if not await async_set_switch_confirmed(self.hass, entity_id, enabled):
                    success = False
                    if enabled:
                        return False
            else:
                success = False
                if enabled:
                    return False
        return success

    async def _async_set_climate_mode(
        self, entity_id: str, mode: HVACMode, *, force: bool = False
    ) -> bool:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        if mode not in state.attributes.get("hvac_modes", []):
            return False
        if not force and state.state == mode:
            return True
        return await _async_call_and_confirm(
            self.hass,
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: mode},
            entity_id,
            lambda current: current is not None and current.state == mode,
            require_fresh_ack=force,
        )

    def _output_temperature(self, celsius: float) -> float:
        """HA climate states and service targets use the configured system unit."""
        return TemperatureConverter.convert(
            celsius, UnitOfTemperature.CELSIUS, self.hass.config.units.temperature_unit
        )

    async def _async_set_climate_temperature(self, entity_id: str, temperature: float) -> bool:
        """Convert the Celsius target before physical bounds, grid and ACK checks."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        temperature = self._output_temperature(temperature)
        candidates = _climate_temperature_candidates(state, temperature)
        command_temperature = _climate_command_temperature(state, temperature)
        if not candidates or command_temperature is None:
            return False
        if _climate_temperature_acknowledged(state.attributes.get(ATTR_TEMPERATURE), candidates):
            return True
        return await _async_call_and_confirm(
            self.hass,
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: command_temperature},
            entity_id,
            lambda updated: (
                updated is not None
                and updated.state == state.state
                and _climate_temperature_acknowledged(
                    updated.attributes.get(ATTR_TEMPERATURE), candidates
                )
            ),
        )

    async def _async_set_presets(self, rapid: bool, silent: bool) -> bool:
        results: list[bool] = []
        if self.config.rapid_entity_id is not None:
            results.append(
                await async_set_switch_confirmed(self.hass, self.config.rapid_entity_id, rapid)
            )
        if self.config.silent_entity_id is not None:
            results.append(
                await async_set_switch_confirmed(self.hass, self.config.silent_entity_id, silent)
            )
        return all(results)
