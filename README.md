<p align="center">
  <img src="docs/assets/grit-home-assistant-icon.png" alt="GRIT Hub for Home Assistant integration artwork" width="112">
</p>

<h1 align="center">GRIT Hub for Home Assistant</h1>

Bring GRIT Hub gates, RFiD readers, GRITLock, and connected equipment into Home Assistant.

GRIT Automation, Inc. maintains and supports this integration.

**[Install with HACS](#install-with-hacs) Â· [Supported entities](#what-you-get) Â· [Compatibility](docs/COMPATIBILITY.md) Â· [Troubleshooting](docs/TROUBLESHOOTING.md)**

This source targets `v0.7.2`. See the [latest published release](https://github.com/gritautomationinc/home-assistant-grit/releases/latest) for release notes. This project remains a HACS Custom Repository. It is not listed in the default HACS catalogue.

The integration listens for Hub events over SSE and device reports over MQTT.
While SSE is connected, it skips scheduled inventory scans and repeated tool
current requests. If the stream drops, the configured scan interval controls
fallback polling until the connection recovers. **Refresh All** is still available.
No additional credentials are needed.

## Install with HACS

Before you start, have Home Assistant `2026.3.0` or newer, your GRIT API URL and token, and access to the Hub's MQTT broker.

1. In HACS, open **Custom repositories**.
2. Add `https://github.com/gritautomationinc/home-assistant-grit` as an **Integration**.
3. Install **GRIT Hub** and restart Home Assistant.
4. Open **Settings > Devices & services**. Select the discovered GRIT Hub if shown, or select **Add integration** and search for **GRIT Hub**.
5. Check the suggested address or enter your GRIT API URL, then enter the raw bearer token. For MQTT, copy the read-only login from **Admin > Remote Access > MQTT Connections** on the Hub. Use the Hub-specific login when available.

Home Assistant can discover Hubs advertised on the local network over mDNS. Confirm the suggested address before entering credentials. Manual setup remains available if discovery traffic cannot reach Home Assistant.

See the [installation guide](docs/INSTALLATION.md) for manual installation, configuration, verification, and removal.

## What you get

| Equipment or function | Home Assistant entities |
| --- | --- |
| Gates | Open and close gates and see the state reported by GRIT. Calibration stays in GRIT. |
| RFiD readers | Individual lock entities |
| GRITLock | System-wide lock, automatic lock time, individual locks and read-only indicators for enabled Triggers |
| Triggers | Running state, current and activation threshold for wired tools, daily runtime and estimated energy for metered tools, wireless Trigger battery percentage, status and MQTT diagnostics |
| Air quality | Graphable PM1, PM2.5, PM4, PM10, temperature, humidity, COâ‚‚, VOC index, and NOx index readings where reported; timed air-filter switch, automatic mode and current where reported, optional particle counts and Dylos readings |
| Pressure | Graphable pressure and temperature readings |
| Temp/Humidity Sensors | Graphable temperature and humidity readings |
| Presence | Occupied/unoccupied binary sensor, status and MQTT diagnostics; optional radar dashboard card with coverage map, zones, settings, and Presence fleet firmware updates |
| Dustbin | Status and per-device MQTT diagnostics where reported |
| Magswipe, scanner, and extender devices | Status and basic MQTT diagnostics where reported |
| Collectors, solenoids, latches, powerbanks | Switches and available collector timing and speed settings |
| GRIT Hub | LED brightness, refresh and locate controls, connectivity, device diagnostics, software and device firmware updates, release notes and device firmware update count |

The [entity reference](docs/ENTITIES.md) lists the full set and explains where each state comes from. Some controls can operate physical equipment; check the target and site conditions before using them.

### Device changes and individual locks

Home Assistant picks up additions and removals when the Hub refreshes its device list. A device that goes offline stays registered. Use **Refresh All** after changing the equipment on your Hub to check for changes immediately.

For an online Trigger with GRITLock enabled, **Individual GRITLock** controls just that Trigger. Its read-only indicator shows the reported lock state. The system-wide **GRITLock** remains separate. An individual command needs a fresh matching response from that Trigger to confirm the change.

### Tool activity and daily energy

- Use **Running** to start an automation when a tool turns on. The integration checks missing wired tool state at startup and receives current readings through the Hub event stream while the tool is running. If the first reading is missing or 0 A, it checks once more after two seconds unless the tool stops or a positive reading arrives. If a start report was missed, use **Refresh All** to check the tool again. Short runs can end between readings.
- The **Current** attributes include average, minimum and maximum amps, apparent power (VA), interval duration (`powerTimeDuration` in milliseconds) and interval apparent energy (`voltAmpHours` in VAh) when reported.
- **Runtime today** (hours) and **Estimated energy today** (kWh) use the Hubâ€™s tool report and time zone. Home Assistant requests one report for all metered tools about every 15 minutes and on **Refresh All**. Values can reflect the previous day until the next refresh. The Hub account needs Reports permission. Missing tools, unsupported reports and denied requests leave values unknown.
- The Hub estimates energy from recorded current, duration, configured voltage and phase. Actual consumption depends on power factor. The daily estimate is excluded from the Energy Dashboard.

### Last run, Gate current and metered intervals

With Reports permission, **Refresh All** and the 15-minute report request also check for session data. These sensors appear when the Hub first returns a reading. Older Hub software continues to supply the daily tool report.

| Device | What Home Assistant shows |
| --- | --- |
| Current-measuring Trigger or Collector | Last completed run duration, peak recorded amps, estimated kWh and estimated cost. Runs can cross midnight. USB, wireless Switch, E-stop, low-voltage-only Triggers and IR/RF Collectors are excluded. |
| Gate | **Servo current warning** follows the Hub's warning flag. Compare **High current moves in 24 h** with **Recorded moves in 24 h** to spot repeated strain. Last move duration, peak amps, estimated energy and cost use the recorded movement profile at 12 V DC. |
| Powerbank or Outlet | Duration, current, estimated energy and cost of the last timed interval. These devices do not supply tool start and stop events. Powerbanks use their configured voltage (default 12 V). Outlets use the Hub tool voltage. |

The Gate counts use movement profiles recorded after the Hub upgrade. A move counts once when recorded current stays above that Gate's configured warning threshold for its configured sustain time. Brief peaks alone do not count. The counts describe the past 24 hours and disappear when no qualifying profiles remain. A repeated warning is a reason to inspect a Gate, not a diagnosis.

Run and interval reports look back 48 hours. Check **startedAt**, **endedAt**, **voltage** and **coveragePercent** in the sensor attributes. At 80% coverage, the estimate includes only the measured 80% of the run. Missing intervals are never filled with assumed load. Cost uses the Hub's flat rate per kWh (default 0.12 in your rate's currency). Recorded peaks can be lower than instantaneous peaks. These snapshots are unsuitable for the Energy Dashboard.

### Monitoring and notifications

- Use **Battery** to create a low-battery alert for a wireless Trigger.
- For an update notification, create an automation when **Hub software update available** turns on or **Devices with firmware updates** rises above zero. The count includes a breakdown by device type. Checks run about hourly. These sensors do not install updates.
- Enable individual particle counts and Dylos readings in the device's entity list if you want to record them. They start disabled to limit database writes.

### Install Hub software and device firmware

Open **Settings > Updates** as a Home Assistant administrator. Each GRIT update shows a larger, locally bundled SVG image for its device type. Choose the GRIT update you want and review the offer before selecting **Install**. Installing the Home Assistant integration itself leaves the Hub and its devices unchanged.

| Select | What it updates |
| --- | --- |
| **GRIT Hub software** | The Hub on its current release channel. Review the installed version, target version and release notes when the Hub provides them. The Hub may restart and temporarily disconnect. |
| A GRIT family such as **Gate firmware** | All eligible devices in that family on the selected Hub. A family can have several hardware versions. The Hub selects the compatible build for each device. |
| **Developer tools > Actions > GRIT Hub > Update all device firmware** | Choose the GRIT Hub entry and run the action once. The Hub queues all eligible device families. This leaves Hub software unchanged. |

Run updates when the equipment can be offline. A family update covers the whole family, including devices outside the room you are viewing. Use the GRIT action for the full fleet. Home Assistant’s general **Update all** can include unrelated integrations.

- Open the Hub’s device page for the update count, software status and MQTT connection. **Refresh All** requests a new check. While updates are active, the integration checks about every 15 seconds. It shows a percentage when the Hub supplies one.
- During a restart, entities can become unavailable. After reconnection, check the installed version and remaining offers. An accepted request only means the Hub received it. Check the Hub’s maintenance page for per-device results and errors.
- Some Hub releases omit a target version. In that case the update uses a release identifier or descriptive label. No automatic installs, forced reinstalls, channel switches or rollbacks are configured by this integration.

### GRIT device icons

The integration loads 16 GRIT SVG icons locally. Gate covers, collector switches, Trigger activity, GRITLock and other supported entities use their matching icons. Refresh the browser after upgrading. In the dashboard icon picker, search for `grit:` or enter a name such as `grit:gate`, `grit:collector` or `grit:trigger`. Existing custom icon choices take precedence.

### Recover missing startup readings

If a gate or air filter has no live reading, the integration can show the online device's last known Hub reading with `state_source: hub_snapshot`. A live report takes precedence. A Hub snapshot does not confirm a command or guarantee the physical position or state. **Refresh All** retries device telemetry and reads the Hub again. A settled collector no longer needs a transition target to report its state.

### Presence dashboard card

The bundled card follows the GRIT app's LD2450 coverage view: live occupancy, a top-down map, four radar zones, transient target dots, and editable zones/settings. It also checks for eligible Presence firmware updates and starts the Hub's **Presence fleet** update. Firmware installation is not limited to the sensor shown on the card. Editing and update actions require a Home Assistant administrator; other signed-in users can view occupancy and the map.

1. In **Settings > Dashboards**, open the top-right menu and select **Resources**. Add `/grit-presence/presence-card.js` as a **JavaScript module**.
2. Edit a dashboard, add a **Manual card**, and enter:

   ```yaml
   type: custom:grit-presence-card
   entity: binary_sensor.your_presence_occupied
   ```

   Replace `binary_sensor.your_presence_occupied` with the Occupied entity of a GRIT Presence sensor.
3. Reload the dashboard. Use **Start live radar** when you need target dots; the Hub returns the sensor to normal mode when streaming ends. Draw or move zones on the map, edit coordinates in millimeters, then choose **Save zones**. Firmware status and the fleet update action appear below the map.

The card is served by the integration after Home Assistant starts. It uses the Home Assistant session to call the integration's authenticated API; the GRIT API token remains on the server. It does not import past occupancy history.

## Compatibility and behavior

The original route checks used GRIT Hub `v1.1.1197`. The tool report and interval calculations were checked against Hub `v1.1.1214` source. Home Assistant smoke tests used simulated equipment on `2026.11.1` and `2026.12.2`. The declared minimum Home Assistant version is `2026.3.0`. See [Compatibility](docs/COMPATIBILITY.md) for the tested scope.

The integration requires both REST and direct MQTT; HACS does not install a broker, and the Home Assistant MQTT integration is not required. REST provides authenticated discovery, reconciliation, and commands. MQTT supplies live device observations; the integration never publishes to MQTT. Gate and GRITLock command confirmation depends on fresh device state. See [Architecture](docs/ARCHITECTURE.md) for the state and confirmation rules, and [Known limitations](#known-limitations) before relying on a particular entity.

<details>
<summary>Startup state and command confirmation</summary>

After the exact runtime subscription is ready, the integration makes bounded authenticated telemetry requests. Gates use a per-request MQTT status response; `/req-tel` is never state. GRITLock instead opens one bounded current-connection snapshot as soon as MQTT is ready. Trigger status with `gls` can hydrate state during that window; messages without `gls` are ignored. Startup status and settled live `/gl-d` bursts use the same displayed-state field, but only fresh live evidence can confirm a Lock or Unlock command. The integration does not publish MQTT or operate equipment during startup hydration.

</details>

> [!CAUTION]
> GRIT equipment can operate gates and physical access-control devices. This integration must not be relied upon as the sole security or access-control mechanism. Maintain independent safety devices, physical controls, and manual access procedures. It is not a safety, security, or life-safety system.

## Documentation

### Guides

- [Installation and removal](docs/INSTALLATION.md)
- [Compatibility](docs/COMPATIBILITY.md)
- [Entity reference](docs/ENTITIES.md)
- [Architecture and state authority](docs/ARCHITECTURE.md)
- [Troubleshooting and safe log redaction](docs/TROUBLESHOOTING.md)

### Project and release

- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [v0.2.0 acceptance report](docs/ACCEPTANCE_REPORT_v0.2.0.md) and [release checklist](docs/RELEASE_CHECKLIST_v0.2.0.md)

## Known limitations

This is an experimental custom integration. Direct MQTT is required; REST-only operation is unsupported. MQTT uses QoS 0 and has no per-device staleness timer. The integration adds and removes devices on inventory refresh. Offline devices remain registered. Multi-hub use has not been broadly validated. A Hub-level GRITLock change may fail to propagate to an individual trigger. See [Compatibility](docs/COMPATIBILITY.md) and [Architecture](docs/ARCHITECTURE.md) for the detailed boundaries.

Air-quality, pressure, and Temp/Humidity Sensor graphs start accumulating when Home Assistant records the new measurement entities; prior Hub history is not imported. The air-filter switch uses the Hub's configured run time (30 minutes when absent) and waits for a fresh device state report. Presence occupancy also begins recording only after live MQTT coverage is received.

## Privacy and security

Configuration and backups may contain API and MQTT secrets. Share only redacted logs; do not post credentials, raw payloads, private addresses, or customer data. The integration does not expose raw REST or MQTT objects as entity attributes and does not provide a Home Assistant diagnostics download. See the [security policy](SECURITY.md) for vulnerability reporting.

## Support

Start with [Troubleshooting](docs/TROUBLESHOOTING.md). If you still need help, [open a GitHub issue](https://github.com/gritautomationinc/home-assistant-grit/issues/new) with your Home Assistant and integration versions, what you expected, and what happened.

Remove credentials and private information before posting. Report vulnerabilities privately through the [security policy](SECURITY.md).

See the [MIT License](LICENSE) for the full warranty disclaimer.
