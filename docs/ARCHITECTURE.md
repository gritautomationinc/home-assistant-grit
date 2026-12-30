# Architecture

GRIT Hub is a Home Assistant config-entry integration with authenticated REST
and a dedicated subscribe-only MQTT client. The coordinator combines bounded,
sanitized observations without assigning one protocol universal authority.

## Module map

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Config-entry setup, readiness, services, platform forwarding, reload, and unload cleanup |
| `config_flow.py` | Initial authentication, discovery, MQTT validation, Advanced fallback, options, and reconfigure |
| `api.py` | Bounded REST methods, bearer authentication, redirect refusal, endpoint-safe errors, and response sanitization |
| `auth.py` | Shared opaque bearer-token validation and exact header construction |
| `discovery.py` | Bounded passive MQTT discovery/readiness validation |
| `mqtt_live.py` | Dynamic Paho import, lifecycle state, exact subscription, sanitization, and parsed-message callbacks |
| `coordinator.py` | Polling, ordering, source authority, immutable observations, bounded refresh work, and cancellation |
| `hub.py` | Strict hub identifier, broker-address, and hub-field sanitization |
| `entity.py` | Shared device identity and bounded diagnostic attributes |
| Platform modules | Entity creation and explicit command/confirmation behavior |
| `const.py` | Configuration constants, platform/device lists, and retained imported/generated endpoint catalogue |

## Configuration and discovery

Local Zeroconf discovery uses `_grit._tcp.local.` to suggest the Hub URL.
The authenticated identity also matches existing entries by MQTT Hub ID.
An announcement never changes a saved address.

The normal config flow accepts an API base URL, raw opaque bearer token, and API
certificate-verification choice. The token is validated without trimming or
format assumptions and is sent only in the `Authorization` header. A bounded
authenticated `GET /api/hub` both proves integration access and returns the hub
identity.

A valid documented hub `id` becomes the MQTT topic hub ID. A valid returned
Ethernet address becomes the broker. If the address is missing, only that field
is requested; the hub ID and internal defaults are retained. Advanced settings
can override broker, port, topic hub ID, credentials, TLS, certificate
verification, keepalive, and REST interval.

Discovery performs no scan and no background retry. It connects to only the
configured candidate, never publishes, and fails closed if any bounded
validation step is incomplete.

## REST client

Every production request has an explicit total timeout. The client refuses HTTP
redirects so a bearer header is never forwarded to a redirect target. Error
responses are not read; exceptions contain only method, a bounded endpoint
identifier, and status where appropriate. Query values, object IDs, response
bodies, bearer tokens, headers, request bodies, and cookies are not logged.

REST response sanitizers retain only fields needed by current entities and
confirmation. Raw hub, health, collection, individual-detail, and error objects
are not retained. Health data is reduced to reachability. No Home Assistant
diagnostics-download platform is implemented.

## MQTT lifecycle and readiness

Paho is imported dynamically only when a client starts. Construction and module
import do not connect. Both paths use MQTT v3.1.1, QoS 0, and callback API
compatibility for Paho 2.1.0.

Config-flow discovery uses `connect_async()`, accepts its normal `None` result,
starts a temporary network loop, and subscribes exactly to:

`grit/<configured-hub-id>/+/+/#`

The established runtime `GritLiveMqtt` client uses bounded `connect()` and
network-loop lifecycle handling, and subscribes to `grit/+/+/+/#`. It delivers
only parsed bounded components; the coordinator requires an exact configured
hub-ID match before retaining any state. Neither path logs or retains the
complete topic.

Readiness in each path requires all of these:

1. successful connection reason code;
2. successful `subscribe()` return;
3. exact message-ID match between that call and a successful SUBACK;
4. no stop, disconnect, replacement, timeout, malformed acknowledgement, or
   stale callback before readiness is latched.

The early-SUBACK latch handles a synchronous `on_subscribe` callback that can
arrive before `subscribe()` returns its message ID. Obsolete callbacks must
belong to the active client or they are ignored generically. Stop is idempotent,
cancels partially started clients, leaves connection state false, and prevents
late callbacks from reviving it. Production code contains no MQTT publish path.

Inbound complete topics, topic components, and payload bytes have conservative
bounds. JSON must be an object and only supported bounded scalar fields survive
sanitization. Complete topics, broker addresses, hub/device IDs, credentials,
and payload bodies are not logged or retained.

## Coordinator and reconciliation

Platforms subscribe to the shared inventory. Each successful device list
updates membership for that family. Failed lists retain prior membership.
The integration opens the authenticated `/api/sse/subscribe` stream before
taking its REST inventory snapshot. A Hub greeting enables push mode. Each
entry owns one stream and closes it on unload. While connected, the coordinator
has no periodic inventory timer. Device events update validated display fields.
Additions, removals and GRITLock participation changes request fresh inventory
through Home Assistant's existing refresh debouncer. A missing state on an
offline reader or collector does not trigger another full scan.

Power events update running wired tools without changing their running state.
Initial reads and Refresh All use the existing bounded REST readers. If a
power report arrives for a tool whose running state is unknown, the next
heartbeat retries that tool's detail read once. A returning collector with
missing state gets an individual detail read. Neither
a power sample nor a device event advances MQTT confirmation sequences.
Commands, individual detail confirmation, historical reports and software
update checks retain their existing REST paths.

If the stream is unavailable, the configured interval (default 30 seconds)
controls inventory and running-tool polling. A silent connection times out
after 65 seconds. Reconnect attempts back off from 5 seconds to 5 minutes.
Each successful reconnection takes a fresh snapshot with the stream already
open, including changes older than the Hub replay buffer.

REST inventory remains bounded and the
last valid sanitized data is preserved when a particular refresh fails. MQTT
updates carry receive-sequence ordering so an older REST observation cannot
silently replace authoritative newer live state. Background telemetry and
individual-detail work is bounded by target count, concurrency, timeout, and
coalescing rules. Disconnect and unload cancel outstanding work and waiters.

Runtime startup reconciliation begins only after the exact successful matching
SUBACK has made MQTT ready. It sends bounded authenticated
`POST /api/device/mesh-telemetry/refresh/{type}/{id}` requests for each known
gate, controllable air filter, RFID reader, and eligible GRITLock trigger, with no MQTT publish and no
device command. Gates retain an exact response boundary for fresh `/sts` or
`/tel`; `/req-tel` is a request marker and never gate state. Per-target gate
waits, the overall pass, target count, and request concurrency are bounded.
During repeated reconnects, the coordinator logs identical incomplete
reconciliation and GRITLock startup warnings once per minute per entry.
An incomplete broker-startup refresh, missing gate state, or initial
GRITLock hydration timeout schedules at most one passive startup retry per
connection generation, 45 seconds after the first qualifying failure. A
gate-only retry targets missing gates; other startup failures request a
full refresh. Startup diagnostics are deferred until that retry has run
(or recovery makes it unnecessary); persistent failures still warn.
Refresh All remains available and coalesces with ongoing telemetry work
without waiting for the passive lock observation window.
Log each delayed gate's recovery once at info level using its inventory
number. Every reconnect still starts the normal refresh. After the startup
retry, ordinary retries target only gates missing a usable open/closed state
every 30 seconds. Skip offline gates until online again. A late live state or
a validated online display snapshot ends that retry. Disconnect and unload
cancel pending retries.

GRITLock collection opens synchronously with the ready MQTT connection, before
the asynchronous refresh pass can send a request. Trigger refreshes are
best-effort stimuli: REST completion is not state evidence and no individual
request is assumed to cause a matching status response. Any strict binary
`gls` from trigger `/sts` or `/tel` received inside the bounded current-
connection window may enter its snapshot. `/tel` without `gls` does not count.
Reconnect creates a new snapshot; disconnect, unload, and failed setup cancel
the window and prevent evidence crossing connection generations.

The coordinator forwards only the fixed platform list: `sensor`,
`binary_sensor`, `switch`, `cover`, `button`, `lock`, and `number`. Failed setup
stops the MQTT client and cancels coordinator work before retry. Unload tears
down platforms, listeners, services when appropriate, MQTT loops, waiters, and
refresh tasks. Reconfigure validates first, updates the existing entry through
supported Home Assistant APIs, and reloads once.

## State authority

| State | Authoritative evidence |
| --- | --- |
| Gate | MQTT live state, including fresh requested `/sts` or `/tel` startup telemetry; individual online Hub gate state is a display fallback only |
| RFID | Strict individual `GET /api/rfid/{id}` boolean `state` (Hub in-memory observation); exact MQTT `s`/`st`/`sts` invalidate and request a coalesced refresh |
| GRITLock | One latest immutable observation published by current-connection startup `/sts` or `/tel` `gls`, a naturally settled live `/gl-d` burst, or explicit disagreement |
| Collector | Strict individual `GET /api/collector/{id}` detail; proven MQTT may supplement displayed state |
| Collections | Discovery/inventory, except existing generic switch reconciliation where specifically implemented |

Startup, reconnect and Refresh All also read individual gate and controllable
air quality records. Only matching online IDs can supply a display snapshot.
The integration keeps boolean gate and air filter `state` outside
the MQTT observation store. These values may lag the hardware. The Hub can
derive filter state from its desired setting. A snapshot cannot advance
command evidence or satisfy a waiting telemetry response.

Gate commands capture an MQTT sequence boundary before REST and require a newer
matching MQTT observation. RFID and collector commands capture their individual
REST generation before REST and require newer matching detail. GRITLock commands
capture the MQTT connection generation and receive sequence before REST, then
wait against the same latest-observation channel for matching fresh live `/gl-d`
authority. The LED writes via REST and requires a newer matching full hub
refresh. No current displayed value or HTTP success alone confirms a command.

For gates, a servo angle alone cannot determine whether a gate is open or
closed. The cover requires a reported boolean state and shows no percentage.
Startup `/sts` or `/tel`, plus
live `/mv-d`, `/p`, and `/st` observations, enter the same sanitized per-device
state path. Hub command `/mv` is ignored as state. Gate `/s` currently still
updates open state through that path when it carries a valid open, state, or
`s` field or a usable position; that behaviour is unchanged here pending an
owner decision relative to ADR 0001. `/req-tel` cannot hydrate or alter a gate.
Gate startup state is never taken from REST.

### Continuous GRITLock observed state

The coordinator retains exactly one latest immutable GRITLock state observation.
It contains `state`, the MQTT connection generation, first and last supporting
receive sequences, a bounded source (`startup_status`, `device_status`,
`rest_seed`, `live_gl_d`, or `disagreement`), and at most 64 participant
identifiers. The entity derives its
state only from this record: `gls=1` is locked (`True`), `gls=0` is unlocked
(`False`), and no valid authority or explicit disagreement is Unknown (`None`).
Exact `False` remains distinct from `None`.

Live `trigger/<id>/gl-d` frames enter one continuous bounded quiet-settled
burst. The latest valid strict `gle` and `gls` observation per trigger replaces
only that trigger.

If REST inventory provides a usable participating trigger set
(`gritLockEnabled=true`), explicitly offline Triggers are excluded. If the
set is entirely offline, no command can be confirmed. Otherwise a returning
enabled Trigger reporting in the same burst joins the consensus even before
the next poll. Missing connectivity does not exclude a Trigger. A burst settles
only when every REST-participating trigger has provided a fresh valid `gls`.
Otherwise, if one or more fresh observations have `gle=1`, exactly that fresh
subset participates. Otherwise (all fresh observations have `gle=0` or omit
`gle`), every fresh observed trigger participates; this includes a sparse valid
one-frame burst.
All selected participants must agree on `gls`. Unanimous one publishes Locked,
unanimous zero publishes Unlocked, and complete selected-participant
disagreement publishes Unknown. The disagreeing live reports carry into the
next settlement with their original receive sequences unless a newer status or
Hub poll contradicts them. A late Trigger can complete consensus. If that
recovery spans a command boundary, confirmation still requires a fresh live
report from every participant after the command, even across quiet intervals. Malformed,
incomplete, overflowing, timed-out, or unsettled evidence publishes no new authority and preserves the last valid
state. Participation for a settling burst is evaluated against the latest
usable REST inventory at settle time (latest inventory wins).

When displayed state is still unknown, a successful REST trigger inventory that
carries agreeing boolean `gritLockState` for every `gritLockEnabled=true`
participant may publish a labelled `rest_seed` observation. That seed is
Hub-rest-derived display state only and cannot confirm a lock or unlock
command. Device `/gl-d` and later device `/sts` evidence replace it.

At startup or reconnect, the exact matching SUBACK opens an initial bounded
connection-scoped status snapshot. If that five-second snapshot times out
with known participants and no usable state, the single delayed startup
retry may open a second passive collection window of at most 20 seconds,
covering the bounded refresh pass and response wait. It cannot supersede
existing lock evidence or live `/gl-d` authority. The incomplete hydration
warning is deferred for 75 seconds after the initial timeout and until any
queued retry has completed; one bounded 500 ms grace lets already-pending
live consensus settle. Recovery suppresses the warning.
Exact binary `gls` from trigger `/sts` or `/tel` may arrive before, during,
or after a best-effort refresh request, within the active snapshot's current
connection generation and receive-sequence boundary.
`/tel` without `gls`, invalid values, pre-readiness observations, and prior-
connection evidence are ignored. A nonempty complete REST
`gritLockEnabled=true` set selects startup participants only when every member
is represented by current valid `gls`. If that metadata is empty, unusable, or
not fully represented, the latest valid observations from at most 64 bounded
unique known reporters form the startup fallback. Messages without `gls` do not
enter or delay the snapshot. Every valid observation restarts one 250 ms quiet
boundary; unanimous or disagreeing evidence then publishes before the relevant
window expires. Startup consensus publishes through the same latest-
observation field as live `/gl-d`, but its
`startup_status` source cannot confirm a command. After that window expires,
later trigger `/sts` frames with strict `gls` may still publish
`device_status` display state when live `/gl-d` authority is absent. The
GRITLock entity stays available whenever Hub REST polling is succeeding, even
while state is unknown.

### GRITLock commands and freshness

Lock sends explicit `PUT /api/hub/lockout` body `{"state": true}` and Unlock
sends `{"state": false}`. The entity captures both the MQTT connection
generation and receive sequence before REST. After REST succeeds,
`async_wait_for_gritlock_state` checks the latest observation before and after
waiter registration, preventing a lost wakeup. A matching observation that
arrives while REST is awaiting remains eligible.

Confirmation requires a naturally settled `live_gl_d` observation on the captured
connection whose first and last supporting receive sequences are strictly newer
than the captured boundary and whose state exactly matches the request. Startup
status, stale or mixed-boundary evidence, HTTP success, the current displayed
state, an opposite state, disagreement, disconnect, reconnect, timeout, or
cancellation cannot confirm. There are no command generation IDs, command-owned
state model, or retained command-result map.

No-op Lock or Unlock requests are not short-circuited: the explicit REST desired
state is still sent and fresh matching live evidence is still required. A
failed REST request or command timeout preserves the latest valid displayed
state. Complete disagreement explicitly publishes Unknown. Disconnect clears
the latest observation, wakes waiters to fail, and cancels the bounded burst
task; reconnect increments the connection
generation and begins new startup hydration.

RFID MQTT event refresh (exact `s`, `st`, and registration `sts`) is debounced
at approximately 250 milliseconds, has at most one active task and one trailing
request per reader, tracks at most 64 readers, and shares a four-request
concurrency limit. Gate/RFID reconnect telemetry requests and best-effort
trigger startup requests are similarly bounded and coalesced. RFID continues to
hydrate from its strict individual REST detail; MQTT payload values do not
replace that authority. Unknown lock state means the Hub has not observed that
reader since the Hub process started. Cancellation propagates; no detached work
should continue after unload.

## Privacy boundary

Only strict bounded fields needed for state, availability, entity identity, and
small diagnostics enter coordinator data. Entity attributes use a scalar
allowlist. The integration does not ingest RFID user identity, card details, raw
telemetry, complete MQTT topics, request/response bodies, cookies, or headers.
Config-entry secrets remain in Home Assistant storage and protected backups;
they are not returned by entities or diagnostics.

## Maintainer evidence rule

> Do not assign semantics to a REST field or MQTT payload based on correlation
> alone. Prove both states and both transitions against live evidence before
> changing authority rules.

For a protocol change, first record a redacted evidence matrix with source,
message or endpoint, precondition, action, expected state, observed state, both
transitions, timing, and contradictions. Then encode the smallest authority rule
and reproduce it with deterministic fake REST/MQTT tests. Live evidence never
belongs in test fixtures or the repository.

See [Entities](ENTITIES.md), [Contributing](../CONTRIBUTING.md), or return to the
[README](../README.md).

## Update control

The coordinator shares one status response between notifications and the update
platform. The platform reads installed firmware from /api/update/devices and Hub
release metadata from /api/update/status. A manual install rechecks the selected
entry's Hub identity and current offer. Hub software uses GET /api/update/hub
with the offered checksum when available. POST /api/update/{family} starts a
family and POST /api/update starts the Hub's own queue. Polls only read status.
Normal inventory and MQTT recovery resume after a restart. No install is replayed.
