# Control Model

## Decision inputs and outputs

Each room evaluation uses:

- virtual mode, target, and preset;
- averaged current temperature;
- whether a window input is configured and its current category;
- elapsed AC off time;
- elapsed time since the room output path changed;
- previous active output and heating latch state;
- immutable room settings.

It returns exactly one output path:

- off;
- heat;
- heat assist;
- cool;
- dry;
- fan only.

Heating and cooling paths are mutually exclusive. Heat assist is still a heating path: boost adds supported AC heating to local primary heat or an explicit shared-CO request when `boost_ac_heat_assist` is enabled (the default); an explicit false is authoritative.

## Temperature aggregation

For each selected sensor:

1. Missing, unknown, unavailable, non-numeric, NaN, infinite, and unsupported-unit states are excluded.
2. When `temperature_sensor_max_age_seconds` is explicitly configured, readings at or beyond that age are excluded.
3. Supported temperature units are converted to Celsius.
4. Remaining usable finite values are averaged arithmetically.

Losing one or more temperature sources while at least one usable source remains recomputes the arithmetic mean from the remaining sources without neutralizing active room outputs or unloading the controller. Room climate attributes expose both `valid_temperature_sensor_count` and `configured_temperature_sensor_count` so degraded operation is visible.

Only when no usable temperature value remains does that room fail closed: its outputs are neutralized to off, its effective heat demand becomes false, `current_temperature` becomes `null`, and `controller_status` reports `no_valid_temperature`. Its entities remain reachable so the user can inspect status or update intent (for example, turning the room off) without arming actuation, and the room automatically resumes from its preserved intent when any configured temperature source becomes usable again. Unrelated rooms and the controller entry remain operational.

`temperature_sensor_max_age_seconds` is disabled (`null`/empty) by default so devices that legitimately report infrequently or only on change (such as TRVs, battery thermometers, or powered-off air conditioners) do not trigger false shutdowns. When explicitly configured (1–604800 seconds), freshness uses each source state's authoritative report time when available. An independent expiry timer reevaluates each usable source at its boundary without waiting for another state event, tracks the evaluated source snapshot so unchanged reports cannot hide overdue peer expiry or miss a peer returning from expiry, and preserves protection retries and in-flight primary acknowledgements when the effective snapshot is unchanged.

## Startup barrier

Restored mode, target, and preset are intent only. Runtime starts internally disarmed, neutralizes the shared relay and every room output, requires reported off acknowledgement, validates configured window states and all output states, then arms restored intent. Any failed output neutralization or non-authoritative required output or window state aborts setup (`SETUP_RETRY`) rather than issuing an on request. If a room has no usable temperature source at startup while its outputs are confirmed off and its window inputs are authoritative, setup still completes: that room stays failed closed (`no_valid_temperature`, outputs off, demand false, intent preserved) and resumes automatically when any of its temperature sources becomes usable, while unrelated rooms operate normally.

## Common interlocks

The following checks happen before mode-specific decisions:

1. No valid current temperature → off, `no_valid_temperature`.
2. Non-finite target → off, `invalid_target`.
3. Configured window input missing, unknown, or unavailable → off, `window_unavailable`.
4. Configured window open → preserve the current HVAC decision during `window_open_delay_minutes`; after the delay, apply the configured policy and report `window_open` or `window_open_fan_only`.
5. Virtual mode off → off, `mode_off`.

Rapid and silent outputs are also suppressed during these interlocks. Unknown or unavailable window input is never delayed and remains fail-closed.

## Heating hysteresis

Let:

- `T` be current temperature;
- `S` be target temperature;
- `H_on` be heating start offset;
- `H_off` be heating stop offset.

When heating is inactive, demand starts when:

```text
T <= S - H_on
```

When heating is active, demand continues while:

```text
T < S + H_off
```

At or above the stop threshold, the room selects off with `heat_target_satisfied`. Once off is acknowledged, a later drop inside the dead band does not restart heating. Active heating/cooling latches follow acknowledged output paths (including AC-only heat); the retained last-active path is used only for reversal protection. The automatic mode uses a strict start boundary; see below.

Heating requests the primary heater when configured. Without a primary heater or an explicit shared-CO request, AC becomes the heating output only when every configured AC reports heat support; this AC-only path does not publish shared heat-source demand. A heating climate output receives target plus TRV offset. Boost selects heat assist by default when enabled and every configured AC reports heat support.

### Shared-CO boost assist

This applies to shared-CO rooms as well as local heaters, in HEAT and the heating branch of AUTO. Shared assist uses `heat_assist`, publishes shared demand only after room-output acknowledgement, and keeps `heater_active` false: it does not invent a local valve or boiler ACK. The AC receives the unchanged room target, not a higher boost target. Comfort and sleep remain CO-only in shared-CO rooms; disabled, absent or unsupported assist also falls back to CO-only. Configured missing/unknown/unavailable outputs remain fail-closed, not permission to ignore their OFF acknowledgement. Hysteresis, window interlocks, optional temperature freshness limits, and final whole-bank ACK checks are unchanged. Routine assist reevaluation and target updates do not cycle AC through OFF. Target satisfaction, window blocking, stale input, explicit OFF and unload withdraw both assist and this room's shared demand. They cannot physically stop an always-open floor while another room still requests shared heat.

## Cooling hysteresis

Cooling hysteresis applies to automatic mode and explicit cool mode.

Let `C_on` be cooling start offset and `C_off` be cooling stop offset. Explicit cool mode starts when:

```text
T >= S + C_on
```

Once active, cooling continues while:

```text
T > S - C_off
```

At or below the cooling stop boundary, the room selects off with `cool_target_satisfied` unless a configured minimum cooling-on interval is still active.

Automatic mode uses the same stop boundary but a strict start boundary: cooling starts only when `T > S + C_on`. Virtual HVAC remains the sole software writer for the AC output; the physical AC may apply its own internal protections, but it is not responsible for room-temperature cutoff.

## Automatic mode

Automatic mode follows this order:

1. Continue the prior heating path while below its heating stop threshold.
2. Continue the prior cooling path while above its cooling stop threshold.
3. If strictly below the heating start threshold, request heat.
4. Otherwise, if strictly above the cooling start threshold, request cool.
5. Otherwise select off with `auto_dead_band`.

With the default offsets and a 22.0-degree target, automatic mode therefore starts heating below 21.0 degrees, starts cooling above 23.0 degrees, and stops either active path at 22.0 degrees. Exact 21.0 and 23.0 degree boundary readings remain idle when no path is already active.

A heat/cool reversal and a cooling start may be delayed by the protection rules below.

## Other modes

| Virtual mode | Effective behavior |
|---|---|
| Off | AC off, heater off, preset switches off, no heat demand. |
| Heat | Hysteresis-controlled local or explicitly configured shared-CO heating, otherwise AC-only heat; supported boost AC heat assist is enabled by default for either CO path. |
| Cool | AC cool with the virtual target after protection timers. |
| Dry | AC dry after protection timers; target is not forced. |
| Fan only | Heater off and AC fan-only; target is not forced and the compressor is treated as inactive. |
| Auto | Hysteresis-controlled heat, dead band, and cool. |

Only modes supported by configured and currently reported physical outputs are exposed. Automatic mode requires both heating and cooling availability.

## Presets

| Preset | Rapid switch | Silent switch | Other effect |
|---|---:|---:|---|
| Comfort | Off | Off | Normal operation. |
| Boost | On during AC heat/cool | Off | Uses AC heat assist by default when supported; it can be disabled per room. |
| Sleep | Off | On during AC heat/cool | No other vendor-specific changes. |

Physical rapid/silent switches are AC thermal-path modifiers, not boiler or primary-heater commands. They remain off for shared-CO-only heat, primary-only heat without AC assist, dry, fan-only (including window fallback), and OFF. Boost/sleep intent, primary-heater targets and supported boost heat assist are retained. An open-window grace period retains the normal path and its applicable flags until the fallback takes effect. OFF acknowledgement still requires every configured output, including these switches, to report off; unknown or rejected flags are not ignored.

## Room protection timers

### Safe cooling delay

When enabled, safe cooling delay applies both configured intervals:

- before cool or dry starts, the compressor must have remained inactive for at least the minimum cooling off interval; both AC off and fan-only count as compressor-inactive states, otherwise output remains off with `ac_minimum_off` and a retry is scheduled;
- when automatic temperature control would end cooling, cooling remains active until the minimum cooling on interval expires, with `ac_minimum_on` and a retry.

Explicit virtual off, an unavailable configured window, invalid temperature input, and heat/cool interlocks remain fail-closed and are not delayed merely to satisfy minimum cooling on time. A known open window follows only its separate per-room grace period.

Elapsed time comes from an integration-owned wall-clock timestamp recorded after confirmed integration-owned AC active/inactive transitions and persisted privately across restart. Every successful startup neutralization records a fresh conservative off baseline, including when the AC already reports off, so minimum-off can finish without trusting an ambiguous historical transition. Missing, corrupt, or future timestamps otherwise yield zero elapsed time and therefore the full conservative delay. Missing, unknown, or unavailable AC state also prevents startup arming or yields conservative delay. External writers are unsupported and can invalidate timer assumptions.

### Heat/cool reversal guard

A transition from a prior heating path to cool or dry, or from a prior cooling path to heat, remains off with `mode_reversal_guard` until the configured interval has elapsed **since the last confirmed room output-path transition**. Confirmed room output-path transitions are recorded in the same durable private wall-clock store. Missing, corrupt, or future values apply the full guard.

This is an elapsed path-dwell guard, **not a guaranteed neutral dead-time after compressor shutdown**. If the previous path has already run longer than the guard, AC-only heat may transition directly to dry/cool. Do not rely on this setting for equipment that requires a post-OFF reversal interval; retain manufacturer protections and establish that requirement before commissioning. Adding a guaranteed post-OFF interval requires a separate explicit control-contract decision.

### Window close

Normal evaluation resumes as soon as explicit closed is reported. There is no separate configurable post-close interval in the current release.

## Actuation result and effective demand

The adapter first requests the opposite path off and requires Home Assistant state acknowledgement, then requests the selected path with another bounded acknowledgement. Target feedback must retain the commanded, available mode. After sequential writes, the entire bank's modes, required targets, and preset outputs are checked again before success; neutralization also rechecks every output OFF. If a required path is unavailable, unsupported, times out, or does not converge, runtime changes the effective decision to off, clears heat demand, records a known failure reason, and attempts acknowledged neutralization.

For optional BOOST AC heat assist on a room with room-owned local primary heaters (`heater_entity_ids`), if the AC heat assist or its preset switch fails to start or confirm while primary heating is valid, the adapter cancels every auxiliary output (all configured ACs and rapid/silent switches) back to OFF without cycling the primary heater off. Each forced auxiliary OFF cancellation requires a causally fresh post-dispatch Home Assistant state acknowledgement (either `state_changed` or a genuine unchanged `state_reported` update for that entity, never an untouched pre-existing cached `off` state or mere service-call success). Only when every auxiliary output provides that fresh OFF confirmation and the full room bank matches local primary-only heat does runtime degrade to primary-only `heat` (`heat_demand` true, `ac_heat_assist_degraded`, `outputs_degraded_primary_only`), preserving the user's BOOST preset intent and retrying AC heat assist on a bounded exponential backoff (30, 60, 120, 240, then capped at 300 seconds) without valve chatter or tight loops on sensor or target updates. AC-only rooms (`ac_heat_not_confirmed`) and shared-only rooms without local heaters (where room `heat_demand` is only a request to the controller's separate shared-relay arbiter, not a room-owned confirmed primary actuator ACK) are excluded from primary-only degradation and remain strictly fail-closed on assist failure while preserving normal shared-only BOOST success, COMFORT/SLEEP CO-only heating, and disabled/unsupported assist CO-only heating. Any missing, unknown, unavailable, unconfirmed, or non-neutral auxiliary output still fails closed and neutralizes all room outputs.

Failed commands retry without requiring a changed temperature: delays are 5, 10, 20, 40, then at most 60 seconds until convergence, with one serialized writer per owner. Recovery from unavailable/unknown to a known output state reevaluates armed intent even if that state matches an emergency OFF. Failed stale-generation neutralization suspends the room with no effective demand and retains `stale_command_neutralization_failed` rather than entering shutdown. Its bounded retries request **OFF only** until the complete room output bank confirms neutral and fresh temperature, configured windows, and output states are authoritative; then the latest mode/target/preset is reevaluated through the normal protection and ACK checks. Input/intent events cannot bypass this recovery barrier. During this transient suspension only, the climate facade stays **command-available** so HA's normal dispatcher accepts `set_hvac_mode(off)`, `turn_off`, target and preset updates instead of filtering them before the setters. Its state represents requested mode, not activity: `hvac_action` remains `off`, `recovering` is `true`, and `controller_status` retains the earliest `stale_command_neutralization_failed` reason. Stale temperature is reported as `current_temperature: null`. Runtime availability and demand remain false, even with stale inputs or an unavailable bank member; accepting intent does not arm outputs. Suspended setters publish the latest intent without actuating. This intentionally replaces the earlier transient-facade-`unavailable` expectation (including that precondition in the original independent probe); keeping that expectation would reproduce HA's rejected-OFF defect. Startup failure and explicit shutdown do not gain this command-availability exception. Explicit shutdown/unload remains disarmed and retries **OFF only**, never automatically rearming, even if it starts while recovery is awaiting acknowledgement. Each acknowledged stale-generation neutralization (including recovery) records effective OFF and fresh output/AC timestamps before the next decision, so a coalesced target/preset request cannot reuse a prior compressor start time to bypass minimum-OFF.

Native TRV schedules and other competing target writers must be disabled during commissioning. Whole-bank target validation covers pending writes, not continuous arbitration with an external schedule. A same-mode target change after reconciliation may remain until the next genuine evaluation; identical temperature reports only refresh freshness. `outputs_confirmed` records the last reconciliation, not guaranteed ongoing ownership or mechanical flow.

Reported state acknowledgement is stronger than service-call completion but still does not prove mechanical movement, valve travel, or safe hydraulic flow.

### Physical climate target precision

The virtual room target remains unchanged in Celsius. The physical target (including the Celsius TRV offset, when applicable) is converted to Home Assistant's configured temperature unit **before** applying reported `min_temp`, `max_temp`, and `target_temp_step` capabilities, service calls, and acknowledgement checks. A midpoint is resolved deterministically toward the lower step. Acknowledgement accepts the exact bounded target, either adjacent grid value, and whole-degree feedback from devices that do not expose their step. Non-finite, unavailable, or unrelated feedback still fails closed.

## Shared heat-source arbitration

Global heat demand is logical OR across effective room heat demands.

If no shared relay is configured, the aggregate demand remains available for an external controller and shared status is `not_configured`.

With a shared relay and safe heating delay enabled:

- demand true and relay already on → no call, `steady_on`;
- demand false and relay already off → no call, `steady_off`;
- on request during minimum-off → no call, `minimum_off`, then retry;
- off request during minimum-on → no call, `minimum_on`, then retry;
- eligible on request → `turn_on`;
- eligible off request → `turn_off`;
- relay missing, unknown, or unavailable → no call, `relay_unavailable`;
- service timeout or missing state acknowledgement → `command_not_confirmed`.

When safe heating delay is disabled, an eligible change bypasses both configured heating intervals while retaining availability checks and acknowledged service calls.

Minimum timing uses an integration-owned timestamp recorded after confirmed relay transitions and persisted privately across restart. Every successful startup neutralization records a fresh conservative off baseline, including when the relay already reports off, so the first retry can finish without trusting an ambiguous historical transition. Missing, corrupt, or future values apply the full guard. If the unreachable relay was already physically on, `relay_unavailable` cannot make it physically safe.

## Status reason reference

Common room status values include:

- normal selection: `explicit_cool`, `explicit_dry`, `explicit_fan_only`, `heat_demand`, `auto_heat`, `auto_cool`, `auto_continue_heat`, `auto_continue_cool`;
- satisfied or idle: `cool_target_satisfied`, `mode_off`, `heat_target_satisfied`, `auto_dead_band`;
- startup, shutdown, or interlock: `startup_disarmed`, `startup_inputs_not_authoritative`, `startup_neutralization_failed`, `shutdown_neutralized`, `no_valid_temperature`, `invalid_target`, `window_open`, `window_open_delay_active`, `window_unavailable`, `ac_minimum_on`, `ac_minimum_off`, `mode_reversal_guard`;
- output fault or degraded assist: `ac_heat_not_confirmed`, `ac_heat_assist_degraded`, `ac_heat_assist_not_confirmed`, `ac_heat_unavailable`, `ac_stop_not_confirmed`, `ac_stop_or_start_not_confirmed`, `heater_start_not_confirmed`, `heater_stop_not_confirmed`, `final_output_not_confirmed`, `neutralization_not_confirmed`, `preset_output_not_confirmed`, `stale_command_neutralization_failed`, `service_call_failed`.

Unknown arbitrary text is not included in downloadable diagnostics.
