# Architecture

## Scope

Virtual HVAC coordinates room-level HVAC decisions inside Home Assistant. A singleton controller config entry owns global arbitration. Each room is a config subentry with its own inputs, settings, runtime, and entities.

The integration is an orchestration layer. It does not replace equipment safety controls, prove actuator movement, or create a physical fail-safe.

## Component model

```text
Controller config entry
├── controller configuration
├── ControllerRuntime
│   ├── room runtime collection
│   ├── aggregate heat-demand calculation
│   └── optional shared heat-source arbiter
├── aggregate heat-demand binary sensor
├── shared heat-source status sensor
└── room config subentries
    ├── room configuration
    ├── RoomRuntime
    │   ├── temperature aggregation
    │   ├── deterministic RoomController
    │   ├── ActuatorAdapter
    │   └── state listeners and retry timer
    ├── virtual climate entity
    ├── heat-demand binary sensor
    └── controller-status sensor
```

Home Assistant associates room entities and room devices with their owning config subentry. Unique IDs derive from opaque Home Assistant entry and subentry identifiers rather than names or physical entity identifiers.

## Separation of concerns

### Immutable configuration

`ControllerConfig` and `RoomConfig` validate stored data and expose immutable runtime settings. Config flows provide selectors and bounded numeric fields.

### Pure decisions

`RoomController` and the shared heat-source decision function have no Home Assistant side effects. Given inputs and compact memory, they return an output mode, demand, reason, and optional retry delay.

### Runtime orchestration

`RoomRuntime` reads Home Assistant states, converts temperature units, serializes evaluation with an asynchronous lock, schedules protection retries, calls the adapter, and notifies entities. `ControllerRuntime` owns a separate lock and retry timer for the shared source.

### Side-effect adapter

`ActuatorAdapter` converts a decision to bounded Home Assistant service calls and requires reported state acknowledgement. It avoids calls when reported state already matches the request. For a cooling or AC-only heating path, it confirms the primary heater off before requesting the AC mode. Primary heating first confirms AC off and then enables the heater; boost heat assist subsequently requests AC heat. For an explicit shared-CO room, boost may request the same AC assist without a local-heater command or fabricated boiler acknowledgement; room demand is committed only after all configured room outputs confirm. Confirmed assist is idempotent: reevaluation does not stop and restart the AC. Shared comfort/sleep remain CO-only. When optional boost AC heat assist (or its AC preset switch) fails to start or confirm on a room with room-owned local primary heaters, the adapter explicitly cancels every auxiliary output to OFF and requires a causally fresh post-dispatch Home Assistant state acknowledgement (`state_changed` or genuine `state_reported`, never an untouched cached `off` state); only if all auxiliary outputs confirm fresh OFF and local primary heating matches does runtime degrade cleanly to primary-only heat (`ac_heat_assist_degraded`, `outputs_degraded_primary_only`) with bounded assist retries rather than cycling the primary heater off. Shared-only rooms (no local heaters; room `heat_demand` is only a request to the controller's separate shared-relay arbiter), AC-only rooms, and any unconfirmed auxiliary OFF remain strictly fail-closed, neutralize all room outputs, and are never reported as degraded primary-only or successful.

A reported Home Assistant state acknowledgement does not prove physical movement. Deployment must provide independent mechanical acknowledgement or physical protection where required.

## Ownership model

A room can own:

- one optional AC climate output;
- one optional heater, TRV, or heating switch;
- one optional rapid-mode switch;
- one optional silent-mode switch.

The controller alone can own the optional shared heat-demand relay. Configuration rejects duplicate output assignment within Virtual HVAC, including attempts to reuse the shared relay as a room output.

This is **integration-local ownership**, not system-wide exclusivity. Home Assistant automations, scripts, dashboards, voice assistants, other integrations, external controllers, and manual commands remain possible competing writers. System-wide exclusive ownership is a commissioning requirement.

## Data flow

1. A source state, virtual setting, or protection timer requests room evaluation.
2. Usable temperature readings (finite, numeric, and within any optional configured maximum age) are normalized to Celsius and averaged arithmetically.
3. Window inputs are aggregated: any open input wins and supplies the earliest open timestamp; otherwise any indeterminate input makes the interlock unavailable; only all-closed is clear.
4. Aggregated window state, open elapsed time, virtual mode, target, preset, elapsed times, and control memory form a `ControlInput`.
5. The pure controller returns one mutually exclusive room decision.
6. The adapter applies that decision in a conservative order.
7. If required actuation cannot be requested, runtime clears effective demand and requests off outputs.
8. Room entities publish the effective decision and reason.
9. The controller computes logical OR over room heat demand.
10. The shared arbiter applies minimum-on or minimum-off timing and may request the optional relay.

## Startup, restoration, and shutdown

### Startup

Room listeners are registered before entities are forwarded. Each virtual climate entity restores only intent: its last valid mode, Celsius target, and preset. Intent is stored using HA's native extra restore data separately from availability; an unavailable state published during failed setup must not overwrite HEAT intent with OFF on setup retry. Runtime remains internally disarmed. The startup barrier then neutralizes the shared relay and every room output, requires off acknowledgement, validates configured window states and output states, and only then arms restored intent. Setup fails (`SETUP_RETRY`) if the barrier cannot establish a known neutral physical output state or authoritative window state. A room whose temperature sources are all unusable at startup remains safely failed closed (`no_valid_temperature`) with outputs confirmed off and intent preserved, without preventing unrelated rooms or the controller entry from loading.

This internal startup barrier is not a user-selectable shadow mode. During first commissioning, keep physical outputs independently isolated until startup and restored intent have been observed safely.

### Reconfiguration

Controller or room updates reload the parent config entry. Reconfiguration can therefore cause immediate reconciliation. Back up first and keep the installation in a safe state while changing ownership.

### Unload

Unload disarms every room before awaiting neutralization of the shared relay and room outputs. OFF attempts continue across all bank members after an individual failure; any unconfirmed output still refuses unload. A refused unload retains every owner's subscriptions and retries neutralization on output recovery and bounded command-backoff timers. It does not rearm heating or cooling, including after a user mode request; a successful explicit reload/unload and startup barrier are required to rearm. Listener and delayed-callback cleanup occurs only after all outputs have confirmed neutral **and platform unload has succeeded**; a platform unload rejection retains disarmed OFF-only ownership. An already unreachable active device still requires independent physical protection or intervention.

## Logical demand fail-closed versus physical fail-safe

Logical fail-closed behavior means the integration clears effective heat demand and avoids an on request when required information or an output path is invalid. It does not mean an unreachable active relay, valve, heater, or AC becomes physically off.

Physical fail-safe behavior must come from installation design:

- normally-open low-voltage heat-demand contacts;
- de-energize-to-stop wiring where supported;
- manufacturer controls and independent limits retained;
- safe hydraulic flow, including bypass where required;
- suitable contact ratings and electrical isolation;
- a tested manual shutdown path.

The shared output must be a heat-demand input only. It must never interrupt boiler mains, burner power, pump power, or domestic-hot-water power.

## TRV and hydraulic readiness

A room with local heaters publishes heat demand only after their heating mode and target are acknowledged in Home Assistant. An explicit shared-CO room has no local valve ACK: only its configured room outputs (AC off for CO-only, AC heat at the normal target for boost assist, plus preset switches) must converge before its demand is published. This is not a boiler acknowledgement. The integration still does not confirm valve travel, valve position, end-switch state, or minimum system flow. Consequently, a shared source must not depend solely on a TRV state acknowledgement unless the installation separately guarantees readiness and safe circulation.

Use a manufacturer-approved bypass, a permanently available circuit, a proven valve-ready interlock, or another professionally designed solution appropriate to the system.

## Protection timing

Confirmed integration-owned shared-relay, AC, and room output-path transitions are recorded as wall-clock timestamps in private Home Assistant storage. The records survive restart. Missing, corrupt, or future timestamps produce zero elapsed time, which conservatively applies the full guard interval. Startup records fresh off baselines before restored intent is armed. External writers are unsupported and may invalidate timer assumptions, so every physical output must remain exclusively owned by Virtual HVAC while it is active.

See [CONTROL_MODEL.md](CONTROL_MODEL.md) for exact threshold and timer behavior.

## Privacy boundary

The integration has no cloud dependency, telemetry, credentials, or remote API. Runtime configuration necessarily contains user-selected names and physical entity identifiers inside Home Assistant. Downloadable diagnostics do not expose them. Unknown runtime text is replaced with `unrecognized` rather than copied into diagnostics.

See [SECURITY_AND_PRIVACY.md](SECURITY_AND_PRIVACY.md).
