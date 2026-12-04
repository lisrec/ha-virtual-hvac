# Configuration

## Before configuration

Complete these checks before assigning any physical output:

- Back up Home Assistant and record the previous HVAC configuration.
- Confirm every selected output supports off and the modes Virtual HVAC will request.
- Remove or disable competing automations, scripts, dashboards, voice routines, external controllers, and manual workflows.
- Confirm the optional shared output is a normally-open, low-voltage heat-demand relay, never equipment mains or domestic-hot-water power.
- Confirm all manufacturer safety controls remain active.
- For TRVs, confirm valve readiness and provide a safe hydraulic bypass or equivalent flow path where required.
- Follow the shadow and rollback procedure in [MIGRATION.md](MIGRATION.md).

Only one Virtual HVAC controller entry is allowed.

## Controller settings

| Setting | Required | Default | Allowed range | Meaning |
|---|---:|---:|---:|---|
| Controller name | Yes | Virtual HVAC | Non-empty text | Display name only. It does not affect unique IDs. |
| Shared heat-demand relay | No | Not configured | Switch entity | Optional controller-owned request contact for a shared heat source. |
| Enable safe heating delay | Yes | On | Boolean | Enforce both minimum heating on and off times. |
| Minimum heating on time | Yes | 300 seconds | 0–86400 seconds | Minimum reported on duration before an off request. |
| Minimum heating off time | Yes | 180 seconds | 0–86400 seconds | Minimum reported off duration before an on request. |

### Shared relay requirements

The relay must:

- be normally open;
- carry only the manufacturer-supported low-voltage heat-demand circuit;
- open when control power is lost;
- be electrically rated and installed for that demand circuit;
- remain independent from domestic-hot-water and equipment power circuits.

Do not select boiler mains, burner power, pump power, or domestic-hot-water power. If the relay is unavailable while already active, Virtual HVAC cannot guarantee physical shutdown.

Leave the relay unconfigured if another dedicated controller will consume the aggregate heat-demand sensor. That controller then owns all physical source safety and timing.

## Adding a room

Open the controller entry and add a **Room** subentry. A room requires:

- a non-empty display name;
- one or more temperature sensors;
- at least one AC or heater output.

No physical output may be reused by another room or by the controller relay. Rapid and silent switches must be different.

## Room input and output settings

| Setting | Required | Meaning |
|---|---:|---|
| Room name | Yes | Display name for the subentry and room device. |
| Temperature sensors | Yes | One or more sensors with temperature device class or a supported temperature unit. |
| Air-conditioning climate output | No | Climate entity used for supported cool, dry, fan-only, AC-only heat, and heat-assist modes. |
| Heater or TRV output | No | Heating climate entity, TRV, or switch. At least one AC, local heater, or explicit shared heat request is required. |
| Request shared heating without a local valve | No | Default off. For an always-open floor; leave local heaters empty. Comfort/sleep use CO only; boost adds supported AC heat when assist is enabled. No local valve or boiler ACK is claimed. |
| Window sensors | No | One or more binary sensors; any open sensor starts the per-room grace period before the selected open-window policy is applied. |
| Rapid-mode switch | No | AC modifier enabled by boost during active AC heat/cool, including heat assist. |
| Silent-mode switch | No | AC modifier enabled by sleep during active AC heat/cool. |

### Temperature sensors

At setup, every selected sensor must exist and report either a temperature device class or Celsius, Fahrenheit, or Kelvin. At runtime, usable finite readings are converted to Celsius and averaged arithmetically. Missing, unknown, unavailable, non-numeric, NaN, infinite, or unsupported-unit peers are skipped while at least one configured source remains usable, so losing one sensor does not interrupt room operation or unload the integration. When `temperature_sensor_max_age_seconds` is explicitly configured, readings older than that limit are excluded; by default it is unset so infrequently reporting TRVs, thermometers, and powered-off air conditioners remain usable. Only when no usable reading remains in a room does that room fail closed (`no_valid_temperature`, outputs neutralized to off, heat demand false) while remaining reachable to inspect status, update intent, and recover automatically as soon as any source returns. Unrelated rooms and the controller entry continue operating normally.

### AC output

The virtual climate entity exposes only AC modes currently reported by every selected physical climate entity. When neither a primary heater nor an explicit shared heat request is selected and every AC reports heat support, AC becomes the room's heating output and the virtual heat mode is exposed without shared CO demand. Automatic mode is available when heating from a local heater, shared CO request or AC and AC cooling are both available. In shared-CO rooms, boost assist uses the normal target and the same hysteresis and safety interlocks; an explicit disabled assist or unsupported/absent AC leaves CO-only heating. A configured missing or unknown AC still blocks its required OFF acknowledgement.

Verify that the AC reports off and each intended mode, and accepts target temperature where required. Dry and fan-only do not force a target.

### Heater or TRV output

A heating climate entity is requested in heat mode and receives the virtual target plus the configured TRV offset. A heating switch is simply requested on or off.

A successful request does not prove that a TRV opened. Virtual HVAC does not currently wait for position or flow acknowledgement before publishing heat demand. Do not use the optional shared relay unless a separate design guarantees safe readiness and circulation.

### Window sensors

Select every window sensor that belongs to the room. Any explicit open state starts the room's `window_open_delay_minutes` grace period. During that period the current HVAC path is preserved, so a short opening does not stop cooling. After the delay expires, the selected open-window policy is applied. The default is 5 minutes; set 0 for an immediate reaction. When none is open, an unknown, unavailable, missing, or unexpected state from any selected sensor still suppresses outputs immediately. Closing every selected sensor cancels the pending reaction and restores normal evaluation.

## Room control settings

| Setting | Default | Allowed range | Meaning |
|---|---:|---:|---|
| Heating start offset | 1.0 degrees | 0.1–5.0 | In automatic mode, start heating only below target minus this offset. |
| Heating stop offset | 0.0 degrees | 0–5.0 | Stop heating when temperature reaches target plus this offset; 0.0 stops at target. |
| Cooling start offset | 1.0 degrees | 0.1–5.0 | In automatic mode, start cooling only above target plus this offset. |
| Cooling stop offset | 0.0 degrees | 0–5.0 | Stop cooling when temperature reaches target minus this offset; 0.0 stops at target. |
| Enable safe cooling delay | Off | Boolean | Enforce both minimum cooling on and off times. |
| Minimum cooling on time | 300 seconds | 0–86400 seconds | Keep automatic cooling active for at least this interval. Explicit off and safety interlocks remain immediate. |
| Minimum cooling off time | 300 seconds | 0–86400 seconds | Delay cooling or dry startup after the AC reports off. |
| Heat/cool reversal guard | 300 seconds | 0–86400 seconds | Delay a transition between heating and cooling paths. |
| TRV target offset | 1.0 degrees | 0–5.0 | Added to the virtual target sent to a heating climate entity. |
| Allow AC heat assist in boost | On | Boolean | Allows boost to request AC heat at the normal target alongside local primary heating or a shared-CO request when every selected AC reports heat support. Explicit false remains authoritative. |
| Temperature reading maximum age | Disabled (empty) | 1–604800 seconds (optional) | When set, excludes readings older than this interval. Leave empty so infrequent TRV or powered-off AC telemetry stays usable. |

The virtual target range is 5–35 degrees with a 0.5-degree step. New rooms start at 22.0 degrees; restored rooms keep their last target.

## Presets

- **Comfort:** rapid and silent switches off.
- **Boost:** rapid switch on during active AC heat/cool; AC heat assist is enabled by default and can be disabled per room.
- **Sleep:** silent switch on during active AC heat/cool and rapid switch off.

Preset switches are requested off for OFF, dry, fan-only (including window fallback), shared-CO-only heat, and primary-only heating without AC assist. Preset intent and primary-heater targets are unchanged. Unknown or rejected preset-switch OFF acknowledgements still block confirmed neutralization.

## Reconfiguration and removal

Reconfiguring a controller or room reloads the parent entry. Before changing output ownership:

1. Set every virtual room to off.
2. Verify every physical output is off.
3. Back up Home Assistant.
4. Apply the change.
5. Verify current source states before selecting an active mode.

Before removing a room or the integration, use the same shutdown checks. Unload requests every output off and refuses cleanup when Home Assistant state acknowledgement fails. This acknowledgement does not prove mechanical shutdown, and unreachable hardware still requires physical verification.

## Validation failures

- **Invalid controller configuration:** a name or protection time is outside its accepted form or range.
- **Invalid room configuration:** required inputs or outputs are missing, duplicated, equal where separation is required, or outside accepted ranges.
- **Invalid temperature sensor:** a selected source is missing or lacks a supported temperature classification.
- **Output already assigned:** an output is already owned elsewhere in Virtual HVAC, including the shared relay.

See [CONTROL_MODEL.md](CONTROL_MODEL.md) for exact behavior after configuration.
