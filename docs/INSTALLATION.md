# Installation

GRIT Hub is an experimental Home Assistant custom integration. Install the
[latest published release](https://github.com/gritautomationinc/home-assistant-grit/releases/latest)
through HACS as a Custom Repository. This integration is not in
the default HACS catalogue.

## Before you begin

You need Home Assistant `2026.3.0` or newer, a reachable GRIT API base URL, a
raw bearer token accepted by `GET /api/hub`, and network reachability from Home
Assistant to the GRIT MQTT broker. Do not paste the `Bearer ` prefix with the
token. HACS installs this integration; it does not install a broker.

Keep an independent, safe means of physical access available during installation
and testing. Installing or configuring the integration must not be treated as a
safety or security validation.

## HACS Custom Repository

1. Open HACS and choose **Custom repositories**.
2. Paste `https://github.com/gritautomationinc/home-assistant-grit`.
3. Choose **Integration** as the category.
4. Add the repository, then install **GRIT Hub**.
5. Restart Home Assistant.
6. Open **Settings > Devices & services > Add integration** and select
   **GRIT Hub**.

The canonical repository URL is `https://github.com/gritautomationinc/home-assistant-grit`.
Use that exact URL and verify it in the browser before trusting an archive or
installation.

## Manual installation

1. Download a trusted published archive or reviewed source checkout.
2. Copy only the integration directory so the installed path is exactly
   `/config/custom_components/grit_hub`.
3. Restart Home Assistant.
4. Add **GRIT Hub** under **Settings > Devices & services**.

Do not copy tests, private references, logs, databases, caches, or repository
metadata into Home Assistant's configuration directory.

## Initial setup

The first page requests:

- **GRIT API URL** — for example `https://your-grit-server.example`.
- **Bearer Token** — the raw opaque token only, without `Bearer `.
- **Verify SSL** — leave enabled for a normally trusted HTTPS certificate.

The integration then:

1. Makes one bounded authenticated `GET /api/hub` request.
2. Retains the valid documented hub `id` for the MQTT topic.
3. Uses a valid `ipAddressEthernet` as the broker when supplied by the API.
4. If the address is missing or invalid, asks only for the GRIT Hub LAN hostname
   or IP address while retaining the hub ID.
5. Connects without publishing and subscribes at QoS 0 only to
   `grit/<hub-id>/+/+/#`.
6. Requires the exact matching successful SUBACK before allowing setup to
   complete.

The normal flow applies these internal defaults:

| Setting | Default |
| --- | --- |
| MQTT port | `1883` |
| MQTT TLS | Off |
| Verify MQTT certificate | On when TLS is used |
| MQTT keepalive | `60` seconds |
| REST interval | `30` seconds |

Copy the read-only username and password from **Admin > Remote Access > MQTT
Connections** on the GRIT Hub. You do not need to create an account on a
separate broker. Use the Hub-specific login when available. Some older Hubs
show only a shared login. Setup does not probe with a built-in shared password.

Setup is bounded and fail closed. It does not publish, operate hardware, scan
hosts or ports, retry in the background, or guess another endpoint.

## Advanced / MQTT settings

After API authentication, setup asks for MQTT settings when credentials are
needed (always for new installs). Available fields are:

- REST interval;
- MQTT broker host and port;
- MQTT topic hub ID;
- MQTT username and password;
- MQTT TLS and certificate verification;
- MQTT keepalive.

Prefer TLS with certificate verification whenever broker traffic crosses an
untrusted network.

## Verify the installation

After setup, verify without commanding equipment:

- the config entry reaches **Loaded**;
- the REST, Internet, and MQTT connectivity diagnostics are sensible;
- hub software and device-count diagnostics are populated where the API returns
  them;
- discovered devices appear under the expected GRIT Hub device;
- gate and GRITLock state become known only after their authoritative evidence;
- RFID readers with a valid individual detail response show their actual state.

Any live gate, lock, collector, locate, reboot, or device-command test requires a
separately stated and explicitly authorized manual procedure.

## Options and reconfiguration

The scan interval controls fallback REST polling when the Hub event stream is
unavailable. Changing it reloads the integration. A healthy stream uses the
existing API token and does not need a separate login.

Use **Reconfigure** to change API and MQTT connection settings. Leave the API
token blank to preserve the stored token. Leave the MQTT password blank only
when keeping the same username. To change logins, enter both new values.
Clearing the username does not remove a configured login.
The replacement token and MQTT subscription are
validated before mutation. A successful reconfigure updates the existing entry
and reloads it once, preserving device and entity identity.

Rotate credentials at their source first, reconfigure the integration, and then
revoke the old credentials. Failed validation leaves the existing config entry
unchanged.

### Replace the legacy shared MQTT credential

After your edge Hub offers a Hub-specific read-only MQTT credential:

1. Sign in to the Hub as an administrator. Open **Admin > Remote Access > MQTT
   Connections** and copy the username and password shown for this Hub.
2. In Home Assistant, open **Settings > Devices & services > GRIT Hub** and
   select **Reconfigure** on the existing entry. Do not delete or add an entry.
3. Enter the Hub's new MQTT username and password. Leave the API token blank
   to keep the existing token, then submit.
4. Confirm the entry loads, MQTT reconnects, and device readings continue to
   update. The legacy-credential repair notice clears after the successful
   reload.

If only the shared login is listed, keep the existing connection. Hub releases
through 1.1.1212 show only that login, so the integration skips the replacement
notice on those versions. On newer or unknown versions, a shared login shows
an informational warning with instructions. The integration cannot generate
or revoke broker credentials. Do not publish either credential in logs or
support messages.

## Normal uninstall

1. Delete the GRIT Hub config entry from **Settings > Devices & services**.
2. Remove GRIT Hub through HACS, or delete the manual
   `/config/custom_components/grit_hub` directory.
3. Restart Home Assistant.
4. Revoke or rotate credentials at their issuing systems if they are no longer
   needed.

Do not edit `/config/.storage` manually.

## Deterministic clean removal

Use this sequence only for development, troubleshooting, or release acceptance:

1. Delete the GRIT Hub config entry.
2. Stop Home Assistant Core.
3. Remove `/config/custom_components/grit_hub` only if it is still present.
4. Verify both that component directory and its `__pycache__` are absent.
5. Start Home Assistant Core.
6. Remove GRIT Hub through HACS.
7. Verify `/config/custom_components/grit_hub` is absent.
8. Do not edit `/config/.storage`.

Use the Home Assistant UI, add-on controls, or host-management commands approved
for your installation. This repository deliberately does not provide commands
that assume a particular supervisor, container, host path, or shell.

See [Troubleshooting](TROUBLESHOOTING.md) for setup failures and safe log
redaction, or return to the [README](../README.md).
