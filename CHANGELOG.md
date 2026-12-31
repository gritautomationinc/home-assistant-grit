# Changelog

All notable project changes are recorded here. This project uses semantic
versioning for public releases.

## 0.7.3 — 2026-12-31

- When the live stream is connected and a running tool's first current reading is missing or 0 A, check once more after two seconds. Skip the retry if the tool stops or a positive reading arrives.
- Keep valid current readings when the tool repeats its running status during a read. Newer live readings still take precedence.

## 0.7.2 — 2026-12-30

- Give GRIT time to finish starting after MQTT reconnects. Retry incomplete device and GRITLock startup readings once before logging warnings; persistent failures still warn.
- Recover late gate and GRITLock readings without delaying Refresh All or changing command confirmation.

## 0.7.1 — 2026-12-29

- Log a delayed gate state at debug level on the first check. Warn if the automatic retry still has no state, and log recovery once at info level.
- Keep immediate warnings for failed requests with missing state, inventory problems and reconciliation timeouts.

## 0.7.0 — 2026-12-29

- Receive device changes and tool current readings through the Hub event stream. Keep MQTT for live device reports and command confirmations.
- Use the configured scan interval for fallback polling when the stream is unavailable. Refresh inventory after reconnecting.

## 0.6.2 — 2026-12-29

- Apply scan interval changes to inventory and tool current readings automatically. Saving a change briefly reconnects MQTT.
- Show the interval chosen during setup in Configure until a different value is saved.

## 0.6.1 — 2026-12-26

- Recover the Hub GRITLock state when a Trigger reports late. Commands still require fresh confirmation from participating Triggers.
- Retry missing gate states after reconnect without refreshing healthy devices. A servo angle alone does not determine open or closed.

## 0.6.0 — 2026-12-19

- Show the open or closed state reported by GRIT, including gates whose servo angles exceed 100 degrees. Calibration stays in GRIT.
- Remove the gate cover `current_position` percentage. Automations using that attribute should check the open or closed state instead.

## 0.5.2 — 2026-12-15

- Enlarge GRIT device artwork in Home Assistant Updates by using the full image slot for each device family. Other entity icons keep their existing size.

## 0.5.1 — 2026-12-15

- Show device-specific icons in Home Assistant Updates and the Hub's servo current warning on Gates.
- Read last-run estimates for metered Triggers and Collectors, recurring high-current Gate movements and the latest Powerbank and Outlet intervals when supported by Hub software. Reports permission is required for these readings.
- Include current-capable Laser Triggers and retain daily tool reporting on older Hubs.

## 0.5.0 — 2026-12-15

- Install Hub software and device-family firmware from Home Assistant’s Updates page. Use the separate Update all device firmware action to start the Hub’s own queue.
- Show available versions and Hub release notes when supplied, follow reported progress and check for reconnection after a restart.
- Add 16 GRIT SVG icons for device entities and dashboards. Reload the browser after restarting Home Assistant.
- Installation is manual. Updating this integration does not initiate any Hub or device updates.

## 0.4.1 — 2026-12-14

- Restore the Hub software update indicator and device firmware count when the Hub reports no firmware offers for one or more device types. Valid offers from other device types remain visible.

## 0.4.0 — 2026-12-14

- Discover local GRIT Hubs automatically with manual setup still available. Add or retire devices as verified Hub inventories change.
- Show tool activity, current, activation thresholds, interval data and wireless Trigger batteries. Add daily runtime and estimated energy for metered tools using the Hub report. Reports permission is needed for daily values. Energy estimates are excluded from the Energy Dashboard.
- Add individual Trigger lock controls, Hub and device update indicators, air handler monitoring and optional particle readings.
- Include the startup recovery fixes from v0.3.9 and v0.3.10.

## 0.3.10 — 2026-12-14

- Clear last-known gate readings when calibration changes and discard stale snapshots when devices go offline or disappear.
- Handle malformed Hub responses through the existing error recovery path so subsequent reads can recover.

## 0.3.9 — 2026-12-14

- Show the last known gate position and air filter state from an online Hub device when live reports are missing. The `state_source` attribute identifies these readings as `hub_snapshot`. Only fresh device reports can confirm gate and air filter commands.
- Accept settled collector state when the Hub has cleared the transition target.
- Request air filter telemetry on startup and retry device telemetry with Refresh All.

## 0.3.8 — 2026-12-14

- Show the unconfirmed Trigger count only for completed Home Assistant lock or unlock commands. A reconnect no longer counts other Triggers as missing, and the count no longer ticks down as replies arrive.

## 0.3.7 — 2026-12-14

- Show AM or PM when the Hub supplies it. Keep 24-hour schedules in 24-hour format.
- Keep inventory refreshes on schedule while MQTT messages arrive. Preserve valid Trigger lock readings across partial updates and clear old confirmation counts when new lock reports arrive.
- Prompt for MQTT credentials when the broker rejects the login. Clear stale GRITLock readings during a disconnect without prompting for temporary outages.

## 0.3.6 — 2026-12-14

- Limited manual gate open and close commands in Home Assistant to five seconds total for the Hub request and gate confirmation. Later gate reports still update the displayed state.

## 0.3.5 — 2026-12-14

- Exclude explicitly offline GRITLock Triggers from shop confirmation and live updates.
- Show the Hub's scheduled automatic lock time when configured.
- Show read-only lock state for individual GRITLock-enabled Triggers.

## 0.3.4 — 2026-12-14

### Fixed

- Show the device's signal average when the gateway includes a text RSSI
  alongside the numeric mesh report.
- Show the same firmware version on the sensor and device page, including
  when a device is offline and the Hub already knows its version.
- Hide old optional sensors with no reading once on upgrade. Keep their
  entity IDs reserved and show them again when data arrives.
- Group identical startup warnings during a minute of reconnect attempts.
  Changed lists of missing devices still appear immediately.

## 0.3.3 — 2026-12-13

### Fixed

- Scale live gate positions to each gate's calibration. Fully closed reads
  0% and fully open reads 100%, including gates with reversed travel.
- Show where to find the Hub's MQTT login. Stop asking users on Hub versions
  through 1.1.1212 to replace the only login offered. Where a notice still
  applies, show instructions instead of an empty repair dialog.
- Read signal strength from compact mesh reports. Show a known offline device
  as disconnected before its first MQTT report.
- Wait for a value before adding Status, Software Branch, MQTT RSSI and CO₂
  sensors. Home Assistant may retain unavailable entries from an older install.
- Show reported firmware and the parent Hub on device pages. Include the
  device type when different types share a name. Existing entity IDs stay
  the same.
- Identify missing startup replies by device type and inventory number
  without logging device names or IDs.

## 0.3.2 — 2026-11-28

### Fixed

- Give the approved integration icon a transparent PNG background outside its
  rounded outline.

## 0.3.1 — 2026-11-27

### Fixed

- Use the approved orange GRIT and Home Assistant artwork as the integration
  icon shown in Home Assistant.

## 0.3.0 — 2026-11-27

### Added

- Graphable Air Quality particulate, gas, temperature, and humidity readings
  where reported, plus timed air-filter control on supported units.
- Graphable pressure and Temp/Humidity Sensor readings where reported.
- Presence occupancy binary sensor and an optional dashboard card with LD2450
  coverage, live targets, four editable radar zones, behavior and debounce
  settings, and an explicitly fleet-wide Presence firmware update action.

### Changed

- Refreshed the repository front page with GRIT Home Assistant artwork and a
  complete entity summary.
- Outlet control remains an Air Quality accessory rather than a standalone
  device entity.

### Installation note

The dashboard card is served by the integration, but must be added as a
JavaScript module resource as described in the README. Existing pre-0.2.0
config entries may still use the legacy MQTT credential and will raise a
repair notice until reconfigured with per-hub credentials.

## 0.2.0 — 2026-11-25

Release for GRIT Hub v1.1.1197 compatibility and safe state authority.

### Finding → ticket map

| Finding | Ticket | Change |
| --- | --- | --- |
| F1 | T4 | GRITLock confirms only on device-originated `gl-d` |
| F2 | T6 | Gate `mv` and switch `s` command echoes ignored (`return {}`) |
| F3 | T5 | GRITLock stays available when unknown; REST seed; late `sts` |
| F4 | T8 | `device_command` uses POST execute |
| F5 | T7 | Path-segment hardening rejects traversal before HTTP |
| F6 | T9 | Options flow no longer assigns read-only `config_entry` |
| F7 | T11 | Manual stale-device removal; no auto-prune; no MQTT re-append |
| F9 | T12 | MQTT topic gate (structure, hub id, device type) before JSON parse |
| F10 | T13 | RFID `sts` refresh; `last_received` on every accepted message |
| F11 | T10 | Restart/Reboot buttons removed |
| F12 | T14 | Lockout 502/409 semantics |
| F13 | T15 | Health-check 503 vs 404 fallback |
| F14 | T16 | Primary entity naming without doubled object ids |
| F15 | T16 | Consistent `bool_state` for dict/string shapes |
| F16 | T17 | Hub version repair (warn); `iot_class` local_push; paho pin |
| F18 | T20 | Stop shipping default MQTT password; legacy repair issue |

### Added

- Home Assistant repair issues for legacy shared MQTT credentials and unverified
  Hub software versions.
- Manual device removal via `async_remove_config_entry_device` when absent from
  the last complete Hub inventory.
- Compatibility documentation for Hub `v1.1.1197` and HA `2026.11.1`.

### Changed

- Manifest version `0.2.0`, `iot_class` `local_push`,
  `requirements` `paho-mqtt>=2.1.0,<3`.
- New installs require explicit per-hub MQTT username and password.
- RFID exact `s` / `st` / `sts` schedule coalesced REST refresh.
- MQTT Last Received stays available while connected (never-seen is unknown).

## 0.1.2 — 2026-08-06

### Fixed

- Consolidated GRITLock startup status and quiet-settled live `/gl` evidence into
  one continuous immutable observed-state channel.
- Kept Lock and Unlock as explicit `PUT /api/hub/lockout` desired-state commands
  and require a fresh matching post-command `/gl` observation on that same
  channel for confirmation.
- Added compatibility for Dion's mixed `gte=1` Lock and sparse/all-`gte=0`
  Unlock patterns, plus Jeff's all-`gte=0` Lock and Unlock pattern.
- Corrected bounded startup hydration for both Dion-style and Jeff-style trigger
  status reporting while ignoring messages without strict binary `gls`.
- Preserved prior valid state when evidence is incomplete or a command times out;
  complete disagreement and MQTT disconnect continue to invalidate authority.
- Preserved gate startup hydration and RFID startup/detail authority.

## 0.1.1 — 2026-08-05

### Fixed

- Made GRITLock compatible with trigger `/gl` messages that report `gte=0`:
  `gls` remains the authoritative live state and `gte` is advisory only. Valid
  REST participant metadata takes precedence; otherwise the exact bounded set
  observed in the fresh quiet-settled `/gl` generation defines participants.
  Empty, incomplete, contradictory, stale, overflowing, timed-out, or unsettled
  generations continue to fail closed.

Released as [GRIT Hub for Home Assistant v0.1.1](https://github.com/gritautomationinc/home-assistant-grit/releases/tag/v0.1.1)
on 2026-08-05. The release passed the all-`gte=0` installation but exposed a
mixed-installation regression and is superseded by v0.1.2.

## 0.1.0 — 2026-08-04

### Changed

- Recorded final transferred-repository live acceptance and verified repository
  security settings.
- Prepared publication documentation, security guidance, repository metadata,
  and offline documentation validation.
- Reduced benign unsupported MQTT-object logging from warning to debug while
  retaining warnings for malformed input.
- Made authenticated REST requests fail closed on HTTP redirects.

### Added

- HACS custom-integration packaging and config-flow localization.
- Authenticated current-hub discovery using `GET /api/hub`, with broker-only
  fallback when the API omits a usable LAN address.
- Direct subscribe-only MQTT v3.1.1 client with bounded lifecycle, input
  validation, exact successful SUBACK readiness, and no publish path.
- Gate covers with MQTT startup hydration, immediate external updates, and
  post-command MQTT confirmation.
- Per-reader RFID locks using authoritative individual REST detail and bounded
  MQTT-triggered invalidation refresh.
- System GRITLock using bounded MQTT trigger consensus with provisional strict
  REST startup state.
- Collector switches using individual REST detail and transition-aware command
  confirmation.
- Hub controls and diagnostics, including LED brightness, connectivity,
  software information, refresh, restart, and disabled-by-default reboot.
- Reconfiguration for API token rotation and MQTT settings while preserving
  config-entry, device, and entity identity.
- Deterministic network-free tests and HACS, Hassfest, and unit-test workflows.

### Security and privacy

- Opaque bounded bearer-token handling shared by production and diagnostic code.
- Sanitized REST and MQTT data retention, bounded generic logging, and no raw
  response/payload entity attributes.
- Redirect refusal for bearer-authenticated requests and diagnostics.
- No arbitrary HTTP endpoint service and no MQTT publishing.

Released as [GRIT Hub for Home Assistant v0.1.0](https://github.com/gritautomationinc/home-assistant-grit/releases/tag/v0.1.0)
on 2026-08-04.
