"""Event-driven, serialized runtime for Virtual HVAC."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta

from homeassistant.const import (
    EVENT_STATE_REPORTED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util.dt import utcnow
from homeassistant.util.unit_conversion import TemperatureConverter

from .actuators import ActuatorAdapter, async_set_switch_confirmed
from .const import DEFAULT_TARGET_TEMPERATURE
from .control import (
    ControlDecision,
    ControlInput,
    ControlMemory,
    OutputMode,
    Preset,
    RoomController,
    VirtualMode,
)
from .heat_source import decide_heat_source
from .models import ControllerConfig, RoomConfig
from .protection import ProtectionTimestamps
from .temperature import average_valid_temperatures

Listener = Callable[[], None]


class StartupNotReadyError(RuntimeError):
    """A startup safety barrier cannot be completed yet."""


_AC_ACTIVE_MODES = {OutputMode.COOL, OutputMode.DRY, OutputMode.HEAT_ASSIST}
_AC_COMPRESSOR_INACTIVE_STATES = {STATE_OFF, "fan_only"}


class RoomRuntime:
    """Own room state, subscriptions, and one coalescing actuator writer."""

    def __init__(
        self,
        hass: HomeAssistant,
        subentry_id: str,
        config: RoomConfig,
        changed: Callable[[], None],
        timestamps: ProtectionTimestamps | None = None,
    ) -> None:
        self.hass = hass
        self.subentry_id = subentry_id
        self.config = config
        self.mode = VirtualMode.OFF
        self.preset = Preset.COMFORT
        self.target_temperature = DEFAULT_TARGET_TEMPERATURE
        self.decision = ControlDecision(
            OutputMode.OFF, False, False, None, False, False, "startup_disarmed"
        )
        self.physical_status = "startup_disarmed"
        self._memory = ControlMemory()
        self._controller = RoomController(config)
        self._actuators = ActuatorAdapter(hass, config)
        self._changed = changed
        self._timestamps = timestamps or ProtectionTimestamps(None)
        self._listeners: set[Listener] = set()
        self._remove_state_listener: Callable[[], None] | None = None
        self._remove_report_listener: Callable[[], None] | None = None
        self._cancel_timer: Callable[[], None] | None = None
        self._cancel_freshness_timer: Callable[[], None] | None = None
        self._lock = asyncio.Lock()
        self._generation = 0
        self._ready = False
        self._stopping = False
        self._recovering_superseded = False
        self._actuating = False
        self._command_failures = 0
        self._assist_failures = 0
        self._assist_retry_at: datetime | None = None
        self._last_temperature_snapshot: tuple[tuple[str, float], ...] = ()

    @property
    def _output_timestamp_key(self) -> str:
        return f"room:{self.subentry_id}:output"

    @property
    def _ac_timestamp_key(self) -> str:
        return f"room:{self.subentry_id}:ac"

    async def async_start(self) -> None:
        """Subscribe while remaining disarmed until startup inputs are validated."""
        entities = set(self.config.temperature_sensor_entity_ids)
        entities.update(self.config.window_entity_ids)
        entities.update(
            entity_id
            for entity_id in (
                *self.config.ac_entity_ids,
                *self.config.heater_entity_ids,
                self.config.rapid_entity_id,
                self.config.silent_entity_id,
            )
            if entity_id is not None
        )
        self._remove_state_listener = async_track_state_change_event(
            self.hass, entities, self._async_source_changed
        )
        self._remove_report_listener = self.hass.bus.async_listen(
            EVENT_STATE_REPORTED,
            self._async_temperature_reported,
            event_filter=self._temperature_report_filter,
        )

    async def async_finish_startup(self) -> bool:
        """Neutralize known outputs, validate live inputs, then arm restored intent."""
        async with self._lock:
            self._actuating = True
            try:
                result = await self._actuators.async_neutralize(self.target_temperature)
            finally:
                self._actuating = False
            if not result.success:
                self.physical_status = "startup_neutralization_failed"
                self.decision = replace(self.decision, reason="startup_neutralization_failed")
                self._publish()
                return False
            if self.config.ac_entity_ids:
                self._timestamps.record(self._ac_timestamp_key)
            self._timestamps.record(self._output_timestamp_key)
            if not await self._startup_inputs_authoritative():
                self.physical_status = "startup_inputs_not_authoritative"
                self.decision = replace(self.decision, reason="startup_inputs_not_authoritative")
                self._publish()
                return False
            self._ready = True
            self.physical_status = "outputs_neutral"
        await self.async_evaluate()
        return self.physical_status in ("outputs_confirmed", "outputs_degraded_primary_only")

    @callback
    def _disarm(self) -> None:
        """Invalidate pending work before any shutdown awaits."""
        self._stopping = True
        self._recovering_superseded = False
        self._ready = False
        self._generation += 1
        self._clear_assist_backoff()
        self._cancel_retry_timer()
        if self._cancel_freshness_timer is not None:
            self._cancel_freshness_timer()
            self._cancel_freshness_timer = None
        self.decision = replace(
            self.decision,
            output_mode=OutputMode.OFF,
            heat_demand=False,
            heater_active=False,
            ac_target_temperature=None,
            reason="shutdown_disarmed",
        )

    async def async_stop(self, *, neutralize: bool = True, cleanup: bool = True) -> bool:
        """Neutralize before removing ownership; refuse cleanup on failed acknowledgement."""
        self._disarm()
        if neutralize:
            async with self._lock:
                was_ac_active = self._physical_ac_active()
                self._actuating = True
                try:
                    result = await self._actuators.async_neutralize(self.target_temperature)
                finally:
                    self._actuating = False
                if not result.success:
                    self.physical_status = "shutdown_neutralization_failed"
                    self._cancel_timer = async_call_later(
                        self.hass, min(5 * 2**self._command_failures, 60), self._async_retry
                    )
                    self._command_failures = min(self._command_failures + 1, 4)
                    self._publish()
                    return False
                self._command_failures = 0
                if was_ac_active:
                    self._timestamps.record(self._ac_timestamp_key)
                self._timestamps.record(self._output_timestamp_key)
                self.physical_status = "outputs_neutral"
                self.decision = replace(
                    self.decision,
                    output_mode=OutputMode.OFF,
                    heat_demand=False,
                    heater_active=False,
                    ac_target_temperature=None,
                    reason="shutdown_neutralized",
                )
        if cleanup:
            self._cleanup()
        return True

    @callback
    def _cleanup(self) -> None:
        if self._remove_report_listener is not None:
            self._remove_report_listener()
            self._remove_report_listener = None
        if self._remove_state_listener is not None:
            self._remove_state_listener()
            self._remove_state_listener = None
        self._cancel_retry_timer()
        if self._cancel_freshness_timer is not None:
            self._cancel_freshness_timer()
            self._cancel_freshness_timer = None
        self._listeners.clear()

    @callback
    def async_add_listener(self, listener: Listener) -> Callable[[], None]:
        """Register an entity-state listener."""
        self._listeners.add(listener)

        @callback
        def remove() -> None:
            self._listeners.discard(listener)

        return remove

    @callback
    def _temperature_report_filter(self, data: EventStateReportedData) -> bool:
        return data["entity_id"] in self.config.temperature_sensor_entity_ids

    @callback
    def _async_temperature_reported(self, event: Event[EventStateReportedData]) -> None:
        if self._stopping:
            return
        now = utcnow()
        snapshot = self._valid_temperature_snapshot(now)
        snapshot_changed = snapshot != self._last_temperature_snapshot
        # Unchanged reports refresh freshness, not protection timers or actuation.
        self._schedule_freshness_timer(now)
        if self._ready:
            if snapshot_changed or (
                self.decision.reason == "no_valid_temperature" and bool(snapshot)
            ):
                self.hass.async_create_task(
                    self.async_evaluate(), f"Virtual HVAC source recovered {self.subentry_id}"
                )
        elif self._recovering_superseded and snapshot_changed:
            self._last_temperature_snapshot = snapshot
            self._notify()

    @callback
    def _async_source_changed(self, event: Event[EventStateChangedData]) -> None:
        if self._stopping:
            state = event.data["new_state"]
            if (
                event.data["entity_id"] in self.config.output_entity_ids()
                and state is not None
                and state.state != STATE_OFF
            ):
                self.hass.async_create_task(
                    self.async_stop(cleanup=False),
                    f"Virtual HVAC shutdown recovery {self.subentry_id}",
                )
            return
        if self._recovering_superseded:
            if event.data["entity_id"] in self.config.temperature_sensor_entity_ids:
                now = utcnow()
                self._last_temperature_snapshot = self._valid_temperature_snapshot(now)
                self._schedule_freshness_timer(now)
                self._notify()
            return
        if not self._ready or self._stopping:
            return
        if event.data["entity_id"] in self.config.temperature_sensor_entity_ids:
            now = utcnow()
            snapshot = self._valid_temperature_snapshot(now)
            if (
                snapshot == self._last_temperature_snapshot
                and self.decision.reason != "no_valid_temperature"
                and self._temperature_sample_unchanged(
                    event.data.get("old_state"), event.data["new_state"], now
                )
            ):
                # Forced/attribute-only state_changed reports are freshness, not new intent.
                self._schedule_freshness_timer(now)
                return
        if event.data["entity_id"] in self.config.output_entity_ids():
            old = event.data["old_state"]
            new = event.data["new_state"]
            recovered = (
                (old is None or old.state in (STATE_UNKNOWN, STATE_UNAVAILABLE))
                and new is not None
                and new.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
            )
            if self._lock.locked():
                return
            if not recovered and self._physical_outputs_match_decision():
                # Late ancillary ACKs still change the facade, not the control decision.
                self._notify()
                return
        self.hass.async_create_task(
            self.async_evaluate(), f"Virtual HVAC room update {self.subentry_id}"
        )

    def _temperature_sample_unchanged(
        self, old: State | None, new: State | None, now: datetime | None = None
    ) -> bool:
        """Recognize only equal, valid, still-fresh samples in the same source unit."""
        if old is None or new is None:
            return False
        unit = old.attributes.get("unit_of_measurement")
        if unit != new.attributes.get("unit_of_measurement") or unit not in (
            None,
            *TemperatureConverter.VALID_UNITS,
        ):
            return False
        try:
            value = float(old.state)
            if not math.isfinite(value) or value != float(new.state):
                return False
            if unit is not None:
                value = TemperatureConverter.convert(value, unit, "°C")
        except HomeAssistantError, TypeError, ValueError:
            return False
        max_age = self.config.temperature_sensor_max_age_seconds
        current = utcnow() if now is None else now
        reported = getattr(old, "last_reported", old.last_updated)
        return math.isfinite(value) and (
            max_age is None or (current - reported).total_seconds() < max_age
        )

    @staticmethod
    def _parse_temperature_state(state: State | None) -> float | None:
        """Parse and normalize one usable finite Celsius temperature reading."""
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        source_unit = state.attributes.get("unit_of_measurement")
        if source_unit not in (None, *TemperatureConverter.VALID_UNITS):
            return None
        try:
            value = float(state.state)
            if not math.isfinite(value):
                return None
            if source_unit is not None:
                value = TemperatureConverter.convert(value, source_unit, "°C")
        except HomeAssistantError, TypeError, ValueError:
            return None
        return value if math.isfinite(value) else None

    def _valid_temperature_snapshot(
        self, now: datetime | None = None
    ) -> tuple[tuple[str, float], ...]:
        current = utcnow() if now is None else now
        max_age = self.config.temperature_sensor_max_age_seconds
        usable: list[tuple[str, float]] = []
        for entity_id in self.config.temperature_sensor_entity_ids:
            state = self.hass.states.get(entity_id)
            value = self._parse_temperature_state(state)
            if value is None or state is None:
                continue
            reported = getattr(state, "last_reported", state.last_updated)
            if max_age is not None and (current - reported).total_seconds() >= max_age:
                continue
            usable.append((entity_id, value))
        return tuple(usable)

    @property
    def valid_temperature_sensor_count(self) -> int:
        """Return the number of currently usable temperature sources."""
        return len(self._valid_temperature_snapshot())

    @property
    def configured_temperature_sensor_count(self) -> int:
        """Return the number of configured temperature sources."""
        return len(self.config.temperature_sensor_entity_ids)

    @property
    def current_temperature(self) -> float | None:
        """Return a fresh mean normalized to Celsius."""
        return average_valid_temperatures(value for _, value in self._valid_temperature_snapshot())

    @property
    def available(self) -> bool:
        return self.current_temperature is not None and self._ready

    @property
    def recovering(self) -> bool:
        """Return whether the room is suspended in superseded-ACK recovery."""
        return not self._stopping and self._recovering_superseded

    @property
    def command_available(self) -> bool:
        """Keep loaded and recovering facades reachable without arming unsafe outputs."""
        return not self._stopping and (self._ready or self._recovering_superseded)

    @property
    def heat_demand(self) -> bool:
        """Logical demand is fail-closed independently of physical reachability."""
        return self._ready and self.current_temperature is not None and self.decision.heat_demand

    @property
    def status(self) -> str:
        return self.decision.reason

    def supported_virtual_modes(self) -> list[VirtualMode]:
        """Derive modes from currently configured and supported actuators."""
        result = [VirtualMode.OFF]
        if self.config.heater_entity_ids or self.config.shared_heat_request:
            result.append(VirtualMode.HEAT)
        if self.config.ac_entity_ids:
            states = [self.hass.states.get(entity_id) for entity_id in self.config.ac_entity_ids]
            if any(
                state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
                for state in states
            ):
                return result
            ac_modes = set(
                states[0].attributes.get("hvac_modes", [])  # type: ignore[union-attr]
            )
            for state in states[1:]:
                ac_modes.intersection_update(state.attributes.get("hvac_modes", []))  # type: ignore[union-attr]
            if VirtualMode.HEAT.value in ac_modes and VirtualMode.HEAT not in result:
                result.append(VirtualMode.HEAT)
            result.extend(
                mode
                for mode in (
                    VirtualMode.COOL,
                    VirtualMode.DRY,
                    VirtualMode.FAN_ONLY,
                )
                if mode.value in ac_modes
            )
        if VirtualMode.HEAT in result and VirtualMode.COOL in result:
            result.append(VirtualMode.AUTO)
        return result

    async def async_restore(
        self, mode: VirtualMode, target_temperature: float, preset: Preset
    ) -> None:
        """Restore intent only; startup barrier owns the first physical actuation."""
        # Availability is not intent: a transient AC outage must not persist OFF
        # over a previously valid mode. Startup still requires authoritative outputs,
        # and the adapter/controller validate live capabilities before actuation.
        ac_unavailable = any(
            (state := self.hass.states.get(entity_id)) is None
            or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
            for entity_id in self.config.ac_entity_ids
        )
        if mode in self.supported_virtual_modes() or ac_unavailable:
            self.mode = mode
        if math.isfinite(target_temperature) and 5.0 <= target_temperature <= 35.0:
            self.target_temperature = target_temperature
        self.preset = preset
        self._notify()

    async def async_set_mode(self, mode: VirtualMode) -> None:
        if mode not in self.supported_virtual_modes():
            raise ValueError(f"Unsupported HVAC mode: {mode}")
        self.mode = mode
        await self.async_evaluate()

    async def async_set_target_temperature(self, temperature: float) -> None:
        await self.async_set_temperature_intent(temperature)

    async def async_set_temperature_intent(
        self, temperature: float, mode: VirtualMode | None = None
    ) -> None:
        """Validate the complete command before publishing or evaluating its intent."""
        if not math.isfinite(temperature) or not 5.0 <= temperature <= 35.0:
            raise ValueError("Target temperature must be between 5 and 35")
        if mode is not None and mode not in self.supported_virtual_modes():
            raise ValueError(f"Unsupported HVAC mode: {mode}")
        self.target_temperature = temperature
        if mode is not None:
            self.mode = mode
        await self.async_evaluate()

    async def async_set_preset(self, preset: Preset) -> None:
        self.preset = preset
        await self.async_evaluate()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Drain accepted fan writes before OFF or shutdown can confirm neutral."""
        async with self._lock:
            if not self._ready or self._stopping:
                return
            confirmed = await self._actuators.async_set_fan_mode(fan_mode)
            if confirmed and self._physical_outputs_match_decision():
                self._notify()
        # Output events are suppressed under the writer lock. Recheck even when
        # the ancillary command failed, without recursively acquiring that lock.
        if not self._physical_outputs_match_decision():
            self.hass.async_create_task(
                self.async_evaluate(), f"Virtual HVAC fan output drift {self.subentry_id}"
            )

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Keep swing writes under the same owner and lifecycle as reconciliation."""
        async with self._lock:
            if not self._ready or self._stopping:
                return
            confirmed = await self._actuators.async_set_swing_mode(swing_mode)
            if confirmed and self._physical_outputs_match_decision():
                self._notify()
        if not self._physical_outputs_match_decision():
            self.hass.async_create_task(
                self.async_evaluate(), f"Virtual HVAC swing output drift {self.subentry_id}"
            )

    async def async_evaluate(self) -> None:
        """Serialize, coalesce, and invalidate stale reconciliations."""
        self._generation += 1
        requested_generation = self._generation
        async with self._lock:
            if requested_generation < self._generation or not self._ready:
                # Suspended commands still publish their latest intent and fresh inputs.
                self._notify()
                return
            while self._ready and not self._stopping:
                applying_generation = self._generation
                await self._async_reconcile_once()
                if applying_generation == self._generation:
                    break
                self._actuating = True
                try:
                    stale_neutral = await self._actuators.async_neutralize(self.target_temperature)
                finally:
                    self._actuating = False
                if not stale_neutral.success:
                    # Supersession is not owner shutdown. Suspend actuation until
                    # a retry confirms the entire bank neutral and inputs fresh.
                    self._ready = False
                    self._recovering_superseded = not self._stopping
                    self._schedule_freshness_timer()
                    self._clear_assist_backoff()
                    self._cancel_retry_timer()
                    self._cancel_timer = async_call_later(
                        self.hass, min(5 * 2**self._command_failures, 60), self._async_retry
                    )
                    self._command_failures = min(self._command_failures + 1, 4)
                    self.physical_status = "stale_command_neutralization_failed"
                    self.decision = replace(
                        self.decision,
                        output_mode=OutputMode.OFF,
                        heat_demand=False,
                        heater_active=False,
                        ac_target_temperature=None,
                        reason="stale_command_neutralization_failed",
                    )
                    break
                # This OFF is real even though the command generation was superseded.
                # Publish it to the next decision's memory and both protection clocks.
                confirmed_at = utcnow()
                self._timestamps.record(self._output_timestamp_key, confirmed_at)
                if self.config.ac_entity_ids:
                    self._timestamps.record(self._ac_timestamp_key, confirmed_at)
                self.decision = replace(
                    self.decision,
                    output_mode=OutputMode.OFF,
                    heat_demand=False,
                    heater_active=False,
                    ac_target_temperature=None,
                    reason="stale_command_neutralized",
                )
                self._memory = replace(self._memory, heating_active=False, cooling_active=False)
        self._publish()

    async def _async_reconcile_once(self) -> None:
        self._cancel_retry_timer()
        now = utcnow()
        self._schedule_freshness_timer(now)
        snapshot = self._valid_temperature_snapshot(now)
        self._last_temperature_snapshot = snapshot
        current_temperature = average_valid_temperatures(value for _, value in snapshot)
        window_open, window_open_elapsed = self._window_status(now)
        assist_retry_remaining = self._assist_retry_remaining_seconds(now)
        preset = self.preset
        ac_heating_supported = self._ac_heating_supported()
        decision = self._controller.decide(
            ControlInput(
                mode=self.mode,
                preset=preset,
                target_temperature=self.target_temperature,
                current_temperature=current_temperature,
                window_configured=bool(self.config.window_entity_ids),
                window_open=window_open,
                ac_off_elapsed_seconds=self._ac_off_elapsed(now),
                mode_elapsed_seconds=self._timestamps.elapsed(self._output_timestamp_key, now),
                window_open_elapsed_seconds=window_open_elapsed,
                ac_on_elapsed_seconds=self._ac_on_elapsed(now),
                ac_heating_supported=ac_heating_supported,
                ac_heat_assist_retry_after_seconds=assist_retry_remaining,
            ),
            self._memory,
        )
        previous_decision = self.decision
        previous_output = previous_decision.output_mode
        was_ac_active = self._physical_ac_active()
        confirmed_at: datetime | None = None
        self._actuating = True
        try:
            actuation = await self._actuators.async_apply(decision, self.target_temperature)
        finally:
            self._actuating = False
        if self._stopping:
            return
        if not actuation.success:
            self._actuating = True
            try:
                neutral = await self._actuators.async_neutralize(self.target_temperature)
            finally:
                self._actuating = False
            if self._stopping:
                return
            self._clear_assist_backoff()
            decision = replace(
                decision,
                output_mode=OutputMode.OFF,
                heat_demand=False,
                heater_active=False,
                ac_target_temperature=None,
                reason=actuation.reason or "logical_path_unavailable",
                retry_after_seconds=min(5 * 2**self._command_failures, 60),
            )
            self._command_failures = min(self._command_failures + 1, 4)
            self.physical_status = (
                "outputs_neutral_after_failure"
                if neutral.success
                else "physical_neutralization_failed"
            )
            if neutral.success:
                confirmed_at = utcnow()
        elif actuation.degraded_decision is not None:
            self._command_failures = 0
            confirmed_at = utcnow()
            delay = min(30 * 2**self._assist_failures, 300)
            self._assist_failures = min(self._assist_failures + 1, 4)
            self._assist_retry_at = confirmed_at + timedelta(seconds=delay)
            degraded_reason = (
                decision.reason
                if decision.reason == "window_open_delay_active"
                else "ac_heat_assist_degraded"
            )
            retry_after = (
                min(decision.retry_after_seconds, delay)
                if decision.retry_after_seconds is not None
                else delay
            )
            decision = replace(
                actuation.degraded_decision,
                reason=degraded_reason,
                retry_after_seconds=retry_after,
            )
            self.physical_status = "outputs_degraded_primary_only"
        else:
            self._command_failures = 0
            confirmed_at = utcnow()
            staying_degraded = (
                assist_retry_remaining is not None
                and decision.output_mode is OutputMode.HEAT
                and decision.heat_demand
                and decision.heater_active
                and bool(self.config.heater_entity_ids)
                and preset is Preset.BOOST
                and self.config.boost_ac_heat_assist
                and ac_heating_supported
            )
            if staying_degraded:
                self.physical_status = "outputs_degraded_primary_only"
            else:
                self._clear_assist_backoff()
                self.physical_status = "outputs_confirmed"
        if confirmed_at is not None and not actuation.success:
            # A failed path may have partially actuated before confirmed neutralization.
            self._timestamps.record(self._output_timestamp_key, confirmed_at)
            if self.config.ac_entity_ids:
                self._timestamps.record(self._ac_timestamp_key, confirmed_at)
        elif confirmed_at is not None:
            if decision.output_mode != previous_output:
                self._timestamps.record(self._output_timestamp_key, confirmed_at)
            if self.config.ac_entity_ids and (
                actuation.degraded_decision is not None
                or (
                    decision.output_mode != previous_output
                    and self._decision_uses_ac(previous_decision)
                    != self._decision_uses_ac(decision)
                )
                or (was_ac_active and not self._decision_uses_ac(decision))
            ):
                self._timestamps.record(self._ac_timestamp_key, confirmed_at)
        last_active = self._memory.last_output_mode
        if decision.output_mode is not OutputMode.OFF:
            last_active = decision.output_mode
        elif self.mode is VirtualMode.OFF:
            last_active = OutputMode.OFF
        self._memory = ControlMemory(
            last_output_mode=last_active,
            heating_active=decision.output_mode in (OutputMode.HEAT, OutputMode.HEAT_ASSIST),
            cooling_active=decision.output_mode is OutputMode.COOL,
        )
        self.decision = decision
        if decision.retry_after_seconds is not None:
            self._cancel_timer = async_call_later(
                self.hass, decision.retry_after_seconds, self._async_retry
            )

    async def _startup_inputs_authoritative(self) -> bool:
        if self.config.window_entity_ids and self._window_open() is None:
            return False
        return await self._actuators.async_inputs_authoritative()

    async def _inputs_authoritative(self) -> bool:
        if self.current_temperature is None:
            return False
        return await self._startup_inputs_authoritative()

    def _window_status(self, now: datetime) -> tuple[bool | None, float]:
        """Return aggregated window state and elapsed time since its opening."""
        if not self.config.window_entity_ids:
            return False, 0.0
        indeterminate = False
        open_since: datetime | None = None
        for entity_id in self.config.window_entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                indeterminate = True
            elif state.state == STATE_ON:
                if open_since is None or state.last_changed < open_since:
                    open_since = state.last_changed
            elif state.state != STATE_OFF:
                indeterminate = True
        if open_since is not None:
            return True, max(0.0, (now - open_since).total_seconds())
        return (None if indeterminate else False), 0.0

    def _window_open(self) -> bool | None:
        """Return only the aggregated window state for safety checks and tests."""
        return self._window_status(utcnow())[0]

    def _physical_ac_active(self) -> bool:
        return any(
            self._ac_compressor_active(self.hass.states.get(entity_id)) is True
            for entity_id in self.config.ac_entity_ids
        )

    def _ac_heating_supported(self) -> bool:
        """Return whether every configured AC currently advertises heat mode."""
        if not self.config.ac_entity_ids:
            return False
        states = [self.hass.states.get(entity_id) for entity_id in self.config.ac_entity_ids]
        return all(
            state is not None
            and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
            and VirtualMode.HEAT.value in state.attributes.get("hvac_modes", [])
            for state in states
        )

    @staticmethod
    def _decision_uses_ac(decision: ControlDecision) -> bool:
        """Return whether a decision has the AC compressor path active."""
        return decision.output_mode in _AC_ACTIVE_MODES or (
            decision.output_mode is OutputMode.HEAT and not decision.heat_demand
        )

    @staticmethod
    def _ac_compressor_active(state: State | None) -> bool | None:
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        return state.state not in _AC_COMPRESSOR_INACTIVE_STATES

    def _physical_outputs_match_decision(self) -> bool:
        """Ignore delayed acknowledgements but reconcile external output drift."""
        output = self.decision.output_mode
        ac_expected = {
            OutputMode.COOL: "cool",
            OutputMode.DRY: "dry",
            OutputMode.FAN_ONLY: "fan_only",
            OutputMode.HEAT_ASSIST: "heat",
        }.get(output, STATE_OFF)
        if output is OutputMode.HEAT and not self.decision.heat_demand:
            ac_expected = "heat"
        for entity_id in self.config.ac_entity_ids:
            ac_state = self.hass.states.get(entity_id)
            if ac_state is None or ac_state.state != ac_expected:
                return False
        heater_expected_on = self.decision.heater_active
        for entity_id in self.config.heater_entity_ids:
            heater_state = self.hass.states.get(entity_id)
            if heater_state is None:
                return False
            heater_expected = (
                ("heat" if entity_id.startswith("climate.") else STATE_ON)
                if heater_expected_on
                else STATE_OFF
            )
            if heater_state.state != heater_expected:
                return False
        active = output is not OutputMode.OFF
        for optional_entity_id, expected in (
            (self.config.rapid_entity_id, active and self.decision.rapid),
            (self.config.silent_entity_id, active and self.decision.silent),
        ):
            state = (
                self.hass.states.get(optional_entity_id) if optional_entity_id is not None else None
            )
            if optional_entity_id is not None and (
                state is None or state.state != (STATE_ON if expected else STATE_OFF)
            ):
                return False
        return True

    def _ac_off_elapsed(self, now: datetime) -> float:
        if not self.config.ac_entity_ids:
            return math.inf
        compressor_states = [
            self._ac_compressor_active(self.hass.states.get(entity_id))
            for entity_id in self.config.ac_entity_ids
        ]
        if any(active is None for active in compressor_states):
            return 0.0
        if any(compressor_states):
            return math.inf
        return self._timestamps.elapsed(self._ac_timestamp_key, now)

    def _ac_on_elapsed(self, now: datetime) -> float:
        if not self.config.ac_entity_ids:
            return math.inf
        compressor_states = [
            self._ac_compressor_active(self.hass.states.get(entity_id))
            for entity_id in self.config.ac_entity_ids
        ]
        if any(active is None for active in compressor_states):
            return 0.0
        if not any(compressor_states):
            return math.inf
        return self._timestamps.elapsed(self._ac_timestamp_key, now)

    @callback
    def _schedule_freshness_timer(self, now: datetime | None = None) -> None:
        """Reconcile at each source expiry, independently of protection retries."""
        if self._cancel_freshness_timer is not None:
            self._cancel_freshness_timer()
            self._cancel_freshness_timer = None
        max_age = self.config.temperature_sensor_max_age_seconds
        if max_age is None or not (self._ready or self._recovering_superseded) or self._stopping:
            return
        current = utcnow() if now is None else now
        remaining: list[float] = []
        for entity_id in self.config.temperature_sensor_entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None or self._parse_temperature_state(state) is None:
                continue
            reported = getattr(state, "last_reported", state.last_updated)
            age = (current - reported).total_seconds()
            if age < max_age:
                remaining.append(max_age - age)
        if remaining:
            self._cancel_freshness_timer = async_call_later(
                self.hass, min(remaining), self._async_freshness_expired
            )

    @callback
    def _async_freshness_expired(self, now: datetime) -> None:
        del now
        self._cancel_freshness_timer = None
        if self._ready and not self._stopping:
            self.hass.async_create_task(
                self.async_evaluate(), f"Virtual HVAC source expiry {self.subentry_id}"
            )
        elif self._recovering_superseded and not self._stopping:
            # The intent-only facade must not retain a now-stale temperature or drop later peers.
            current = utcnow()
            self._last_temperature_snapshot = self._valid_temperature_snapshot(current)
            self._schedule_freshness_timer(current)
            self._notify()

    async def _async_recover_superseded(self) -> None:
        """Retry the safety barrier, never reviving an explicitly stopped owner."""
        async with self._lock:
            if self._stopping or not self._recovering_superseded:
                return
            self._cancel_retry_timer()
            self._actuating = True
            try:
                neutral = await self._actuators.async_neutralize(self.target_temperature)
            finally:
                self._actuating = False
            authoritative = neutral.success and await self._inputs_authoritative()
            # Shutdown can invalidate this work during either awaited barrier.
            if self._stopping or not self._recovering_superseded:
                return
            if not authoritative:
                self.physical_status = (
                    "outputs_neutral" if neutral.success else "stale_command_neutralization_failed"
                )
                self._cancel_timer = async_call_later(
                    self.hass, min(5 * 2**self._command_failures, 60), self._async_retry
                )
                self._command_failures = min(self._command_failures + 1, 4)
                self._publish()
                return
            confirmed_at = utcnow()
            self._timestamps.record(self._output_timestamp_key, confirmed_at)
            if self.config.ac_entity_ids:
                self._timestamps.record(self._ac_timestamp_key, confirmed_at)
            self._memory = replace(self._memory, heating_active=False, cooling_active=False)
            self._command_failures = 0
            self._recovering_superseded = False
            self._ready = True
            self.physical_status = "outputs_neutral"
        # Freshly decide from latest intent; normal protection and ACK fences apply.
        await self.async_evaluate()

    @callback
    def _async_retry(self, now: datetime) -> None:
        self._cancel_timer = None
        retry = (
            self.async_stop(cleanup=False)
            if self._stopping
            else (
                self._async_recover_superseded()
                if self._recovering_superseded
                else self.async_evaluate()
            )
        )
        self.hass.async_create_task(retry, f"Virtual HVAC room retry {self.subentry_id}")

    def _assist_retry_remaining_seconds(self, now: datetime) -> int | None:
        """Return whole seconds left before retrying degraded BOOST AC assist."""
        if self._assist_retry_at is None:
            return None
        remaining = (self._assist_retry_at - now).total_seconds()
        if remaining <= 0:
            return None
        return math.ceil(remaining)

    def _clear_assist_backoff(self) -> None:
        self._assist_failures = 0
        self._assist_retry_at = None

    @callback
    def _cancel_retry_timer(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def _publish(self) -> None:
        self._notify()
        self._changed()

    @callback
    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()


class ControllerRuntime:
    """Own room runtimes and the sole serialized shared-relay writer."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        config: ControllerConfig,
        rooms: dict[str, RoomConfig],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.config = config
        self._timestamps = ProtectionTimestamps(hass, entry_id)
        self.rooms = {
            subentry_id: RoomRuntime(
                hass,
                subentry_id,
                room_config,
                self._async_room_changed,
                self._timestamps,
            )
            for subentry_id, room_config in rooms.items()
        }
        self.shared_status = "startup_disarmed"
        self.shared_physical_status = "startup_disarmed"
        self._listeners: set[Listener] = set()
        self._remove_shared_listener: Callable[[], None] | None = None
        self._cancel_shared_timer: Callable[[], None] | None = None
        self._shared_lock = asyncio.Lock()
        self._shared_generation = 0
        self._shared_command_failures = 0
        self._startup_complete = False
        self._stopping = False

    @property
    def _shared_timestamp_key(self) -> str:
        return "controller:shared_heat_source"

    async def async_start(self) -> None:
        """Load durable protection state and subscribe without actuating."""
        await self._timestamps.async_load()
        if self.config.shared_heat_source_entity_id is not None:
            self._remove_shared_listener = async_track_state_change_event(
                self.hass,
                [self.config.shared_heat_source_entity_id],
                self._async_shared_source_changed,
            )
        for room in self.rooms.values():
            await room.async_start()

    async def async_finish_startup(self) -> None:
        """Neutralize shared/room outputs before arming restored room intent."""
        if not await self._async_neutralize_shared("startup"):
            raise StartupNotReadyError("shared heat source startup barrier is not ready")
        for room in self.rooms.values():
            if not await room.async_finish_startup():
                await self._async_neutralize_all()
                raise StartupNotReadyError(f"room {room.subentry_id} startup barrier is not ready")
        self._startup_complete = True
        await self.async_evaluate_shared_heat_source()

    async def async_abort_startup(self) -> None:
        """Remove a failed startup runtime without more physical calls."""
        self._stopping = True
        self._startup_complete = False
        self._shared_generation += 1
        if self._remove_shared_listener is not None:
            self._remove_shared_listener()
            self._remove_shared_listener = None
        self._cancel_shared_retry()
        for room in self.rooms.values():
            await room.async_stop(neutralize=False)
        self._listeners.clear()
        await self._timestamps.async_flush()

    async def async_stop(self, *, cleanup: bool = True) -> bool:
        """Disarm and neutralize; defer ownership removal until platforms unload."""
        self._stopping = True
        self._startup_complete = False
        self._shared_generation += 1
        self._cancel_shared_retry()
        for room in self.rooms.values():
            room._disarm()
        if not await self._async_neutralize_all():
            return False
        if cleanup:
            await self.async_cleanup()
        return True

    async def async_cleanup(self) -> None:
        """Remove ownership only after confirmed neutral and successful platform unload."""
        if self._remove_shared_listener is not None:
            self._remove_shared_listener()
            self._remove_shared_listener = None
        self._cancel_shared_retry()
        for room in self.rooms.values():
            await room.async_stop(neutralize=False)
        self._listeners.clear()
        await self._timestamps.async_flush()

    async def _async_neutralize_all(self) -> bool:
        shared_safe = await self._async_neutralize_shared("shutdown")
        rooms_safe = True
        for room in self.rooms.values():
            if not await room.async_stop(cleanup=False):
                rooms_safe = False
        return shared_safe and rooms_safe

    async def _async_neutralize_shared(self, phase: str) -> bool:
        entity_id = self.config.shared_heat_source_entity_id
        if entity_id is None:
            self.shared_status = "not_configured"
            self.shared_physical_status = "not_configured"
            return True
        async with self._shared_lock:
            self._cancel_shared_retry()
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                self.shared_status = f"{phase}_neutralization_failed"
                self.shared_physical_status = "physical_state_unknown"
                self._schedule_shared_failure_retry()
                self._notify()
                return False
            if not await async_set_switch_confirmed(self.hass, entity_id, False):
                self.shared_status = f"{phase}_neutralization_failed"
                self.shared_physical_status = "physical_off_not_confirmed"
                self._schedule_shared_failure_retry()
                self._notify()
                return False
            self._shared_command_failures = 0
            self._timestamps.record(self._shared_timestamp_key)
            self.shared_status = f"{phase}_neutralized"
            self.shared_physical_status = "physical_off_confirmed"
        self._notify()
        return True

    @property
    def aggregate_heat_demand(self) -> bool:
        return self._startup_complete and any(room.heat_demand for room in self.rooms.values())

    @callback
    def async_add_listener(self, listener: Listener) -> Callable[[], None]:
        self._listeners.add(listener)

        @callback
        def remove() -> None:
            self._listeners.discard(listener)

        return remove

    @callback
    def _async_room_changed(self) -> None:
        if self._startup_complete and not self._stopping:
            self.hass.async_create_task(
                self.async_evaluate_shared_heat_source(),
                f"Virtual HVAC shared heat update {self.entry_id}",
            )
        self._notify()

    @callback
    def _async_shared_source_changed(self, event: Event[EventStateChangedData]) -> None:
        if self._stopping:
            state = event.data["new_state"]
            if state is not None and state.state != STATE_OFF:
                self.hass.async_create_task(
                    self._async_neutralize_shared("shutdown"),
                    f"Virtual HVAC shared shutdown recovery {self.entry_id}",
                )
            return
        if not self._startup_complete or self._stopping:
            return
        self.hass.async_create_task(
            self.async_evaluate_shared_heat_source(),
            f"Virtual HVAC shared source reconcile {self.entry_id}",
        )

    async def async_evaluate_shared_heat_source(self) -> None:
        """Serialize and coalesce shared relay arbitration with durable guards."""
        self._shared_generation += 1
        requested_generation = self._shared_generation
        entity_id = self.config.shared_heat_source_entity_id
        if entity_id is None:
            self.shared_status = "not_configured"
            self.shared_physical_status = "not_configured"
            self._notify()
            return
        async with self._shared_lock:
            if requested_generation < self._shared_generation or self._stopping:
                return
            while not self._stopping:
                applying_generation = self._shared_generation
                self._cancel_shared_retry()
                state = self.hass.states.get(entity_id)
                if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    relay_state = None
                    elapsed = 0.0
                else:
                    relay_state = (
                        state.state == STATE_ON if state.state in (STATE_ON, STATE_OFF) else None
                    )
                    elapsed = self._timestamps.elapsed(self._shared_timestamp_key, utcnow())
                decision = decide_heat_source(
                    self.aggregate_heat_demand,
                    relay_state,
                    elapsed,
                    self.config.minimum_seconds_heating_on,
                    self.config.minimum_seconds_heating_off,
                    safe_delay_enabled=self.config.enable_safe_heating_delay,
                )
                self.shared_status = decision.reason
                if relay_state is None:
                    self.shared_physical_status = "physical_state_unknown"
                elif decision.action is not None:
                    confirmed = await async_set_switch_confirmed(
                        self.hass, entity_id, decision.action
                    )
                    if not confirmed:
                        self.shared_status = "command_not_confirmed"
                        self.shared_physical_status = "physical_command_failed"
                        self._schedule_shared_failure_retry()
                        break
                    self._shared_command_failures = 0
                    self._timestamps.record(self._shared_timestamp_key)
                    self.shared_physical_status = "physical_command_confirmed"
                else:
                    self.shared_physical_status = "physical_state_confirmed"
                if decision.retry_after_seconds is not None:
                    self._cancel_shared_timer = async_call_later(
                        self.hass,
                        decision.retry_after_seconds,
                        self._async_shared_retry,
                    )
                if applying_generation == self._shared_generation:
                    break
        self._notify()

    @callback
    def _schedule_shared_failure_retry(self) -> None:
        self._cancel_shared_retry()
        self._cancel_shared_timer = async_call_later(
            self.hass, min(5 * 2**self._shared_command_failures, 60), self._async_shared_retry
        )
        self._shared_command_failures = min(self._shared_command_failures + 1, 4)

    @callback
    def _async_shared_retry(self, now: datetime) -> None:
        self._cancel_shared_timer = None
        self.hass.async_create_task(
            self._async_neutralize_shared("shutdown")
            if self._stopping
            else self.async_evaluate_shared_heat_source(),
            f"Virtual HVAC shared heat retry {self.entry_id}",
        )

    @callback
    def _cancel_shared_retry(self) -> None:
        if self._cancel_shared_timer is not None:
            self._cancel_shared_timer()
            self._cancel_shared_timer = None

    @callback
    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()
