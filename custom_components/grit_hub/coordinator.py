"""Data update coordinator for GRIT Hub."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from typing import Any, Callable

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import GritHubApiClient, GritHubApiError
from .updates import Updates
from .const import (
    DEVICE_TYPES,
    ENERGY_TYPES,
    DOMAIN,
    REST_DISCOVERY_TIMEOUT,
    SWITCH_DEVICE_TYPES,
    supports_current,
)

_LOGGER = logging.getLogger(__name__)
MQTT_STATE_KEY = "_grit_mqtt"
RFID_ENABLED_KEY = "_grit_rfid_enabled"
RFID_ONLINE_KEY = "_grit_rfid_online"
RFID_STATE_GENERATION_KEY = "_grit_rfid_state_generation"
COLLECTOR_STATE_KEY = "_grit_collector_state"
COLLECTOR_STATE_CHANGING_KEY = "_grit_collector_state_changing"
COLLECTOR_STATE_CHANGING_TO_KEY = "_grit_collector_state_changing_to"
COLLECTOR_ONLINE_KEY = "_grit_collector_online"
COLLECTOR_STATE_GENERATION_KEY = "_grit_collector_state_generation"
COLLECTOR_MQTT_BOUNDARY_KEY = "_grit_collector_mqtt_boundary"

_IDENTIFIER_KEYS = (
    "id",
    "deviceId",
    "deviceID",
    "_id",
    "uuid",
    "key",
    "serialNumber",
    "serial",
    "deviceIdentifier",
)
_MAX_IDENTIFIER_LENGTH = 128
_MAX_MESSAGE_TYPE_LENGTH = 128
_MAX_FIRMWARE_LENGTH = 128
_MAX_SOURCE_SEQUENCE = (1 << 63) - 1
_ORDERING_CATEGORIES = (
    "gate", "state", "online", "rssi", "direct_rssi", "firmware", "measurement"
)
_MEASUREMENT_LIMITS = {
    **{key: (0, 1_000_000_000) for key in
       ("num03", "num05", "num1", "num25", "num5", "num10", "dylos05", "dylos25")},
    "batteryLevel": (0, 100),
    "sensorCurrent": (0, 1_000_000),
    "density01": (0, 1_000_000),
    "density25": (0, 1_000_000),
    "density4": (0, 1_000_000),
    "density10": (0, 1_000_000),
    "temperature": (-100, 150),
    "humidity": (0, 100),
    "carbonDioxide": (0, 100_000),
    "volatileOrganic": (0, 100_000),
    "nitrogenOxide": (0, 100_000),
    "pressure": (-1_000, 1_000),
}
_FIELD_CATEGORIES = {
    "position": "gate",
    "open": "gate",
    "state": "state",
    "locked": "state",
    "online": "online",
    "occupied": "state",
    "rssi": "rssi",
    "firmware_version": "firmware",
    **{field: "measurement" for field in _MEASUREMENT_LIMITS},
}
_STATE_FIELDS = tuple(_FIELD_CATEGORIES)
_LOCAL_RECEIVE_SEQUENCE_KEY = "_receive_sequence"
_FIELD_OBSERVATIONS_KEY = "_field_observations"

# Preserve prior inventory on collection errors so GRITLock participation and
# reconciliation targets cannot silently shrink to an empty set mid-burst.
_RECONCILIATION_DEVICE_TYPES = ("gate", "rfid", "collector", "trigger")
_STARTUP_TELEMETRY_DEVICE_TYPES = ("gate", "rfid", "trigger", "airquality")
_COMMAND_STATE_FIELDS = {
    "gate": "open",
    "solenoid": "state",
    "latch": "state",
    "powerbank": "state",
    "airquality": "state",
}
_GATE_STARTUP_RESPONSE_TYPES = frozenset({"sts", "tel"})
_GRITLOCK_STARTUP_RESPONSE_TYPES = frozenset({"sts", "tel"})
_RECONCILIATION_CONCURRENCY = 4
_RECONCILIATION_MAX_TARGETS = 64
_RECONCILIATION_MAX_PASSES = 2
_RECONCILIATION_PASS_TIMEOUT = REST_DISCOVERY_TIMEOUT * 3
_RECONCILIATION_RESPONSE_TIMEOUT = REST_DISCOVERY_TIMEOUT
_MAX_RFID_STATE_TARGETS = 64
_RFID_STATE_CONCURRENCY = 4
_RFID_STATE_REFRESH_TIMEOUT = REST_DISCOVERY_TIMEOUT * 3
_MAX_RFID_READ_TASKS = 64
_MAX_RFID_EVENT_REFRESHES = 64
_RFID_EVENT_DEBOUNCE = 0.25
_MAX_COLLECTOR_STATE_TARGETS = 64
_COLLECTOR_STATE_REFRESH_TIMEOUT = REST_DISCOVERY_TIMEOUT * 3
_MAX_COLLECTOR_CONFIRM_ATTEMPTS = 64
_COLLECTOR_CONFIRM_INTERVAL = 0.25
_MAX_CONFIRM_TIMEOUT = REST_DISCOVERY_TIMEOUT * 6
_GRITLOCK_SETTLE_TIME = 0.25
_MAX_GRITLOCK_OBSERVATIONS = 64
_GRITLOCK_STARTUP_WINDOW = _RECONCILIATION_RESPONSE_TIMEOUT
_GRITLOCK_STARTUP_RETRY_WINDOW = _RECONCILIATION_PASS_TIMEOUT + _GRITLOCK_STARTUP_WINDOW
_STARTUP_WARNING_INTERVAL = 60.0
_STARTUP_LOCK_SETTLE_GRACE = 2 * _GRITLOCK_SETTLE_TIME
_GATE_RETRY_INTERVAL = 30.0
_TOOL_CURRENT_RETRY_DELAY = 2.0
# Allow the Hub backend to finish starting after its broker reconnects.
_STARTUP_REQUEST_RETRY_DELAY = 45.0
_STARTUP_LOCK_WARNING_GRACE = (
    _STARTUP_REQUEST_RETRY_DELAY + 2 * _RECONCILIATION_PASS_TIMEOUT
)
_GRITLOCK_STARTUP_QUIET_TIME = _GRITLOCK_SETTLE_TIME
_MAX_MQTT_STATE_WAITERS = 64

_GRITLOCK_SOURCE_STARTUP = "startup_status"
_GRITLOCK_SOURCE_STATUS = "device_status"
_GRITLOCK_SOURCE_REST_SEED = "rest_seed"
_GRITLOCK_SOURCE_LIVE = "live_gl_d"
_GRITLOCK_SOURCE_DISAGREEMENT = "disagreement"

_INVALID = object()


@dataclass(frozen=True, slots=True)
class _GritlockObservation:
    """One bounded authoritative trigger GRITLock observation (device-originated)."""

    explicitly_participating: bool | None
    locked: bool
    receive_sequence: int
    received_monotonic: float


@dataclass(slots=True)
class _GritlockBurst:
    """One continuous bounded trigger GRITLock transition burst."""

    connection_generation: int
    observations: dict[str, _GritlockObservation]
    overflowed: bool = False
    last_received_monotonic: float | None = None


@dataclass(frozen=True, slots=True)
class _GritlockStateObservation:
    """One immutable authoritative GRITLock state observation."""

    state: bool | None
    connection_generation: int
    first_receive_sequence: int
    last_receive_sequence: int
    source: str
    participants: frozenset[str]


@dataclass(slots=True)
class _StartupHydration:
    """One request-bounded gate startup hydration pass."""

    connection_generation: int
    after_sequence: int
    requested_targets: set[tuple[str, str]]
    observed_targets: set[tuple[str, str]]
    response_events: dict[tuple[str, str], asyncio.Event]


@dataclass(slots=True)
class _GritlockStartupSnapshot:
    """Bounded status evidence from one ready MQTT connection."""

    connection_generation: int
    after_sequence: int
    rest_participants: frozenset[str]
    rest_participants_usable: bool
    fallback_candidates: frozenset[str]
    fallback_usable: bool
    observations: dict[str, tuple[bool, int]]
    updated: asyncio.Event
    deadline_monotonic: float
    last_received_monotonic: float | None = None
    overflowed: bool = False


def _bounded_text(value: Any, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > maximum or not value.isprintable():
        return None
    return value


def _normalize_identifier(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return _bounded_text(str(value), _MAX_IDENTIFIER_LENGTH)


def _normalize_message_type(value: Any) -> str | None:
    return _bounded_text(value, _MAX_MESSAGE_TYPE_LENGTH)


def _strict_bool(value: Any) -> bool | object:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "on", "open", "1"}:
            return True
        if normalized in {"false", "off", "closed", "0"}:
            return False
    return _INVALID


def _strict_binary_bool(value: Any) -> bool | object:
    """Accept only boolean or integer 0/1 device-state fields."""
    if isinstance(value, bool):
        return value
    return bool(value) if isinstance(value, int) and value in (0, 1) else _INVALID


def _gate_position(value: Any) -> int | float | object:
    """Accept bounded numeric gate position, including firmware text form."""
    if isinstance(value, str):
        normalized = value.strip()
        if (
            not normalized
            or len(normalized) > 16
            or not normalized.isprintable()
        ):
            return _INVALID
        try:
            value = float(normalized)
        except ValueError:
            return _INVALID
    bounded = _bounded_number(value, 0, 180)
    if bounded is _INVALID:
        return _INVALID
    if isinstance(bounded, float) and bounded.is_integer():
        return int(bounded)
    return bounded


def _bounded_number(value: Any, minimum: float, maximum: float) -> int | float | object:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _INVALID
    try:
        finite = math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return _INVALID
    if not finite or not minimum <= value <= maximum:
        return _INVALID
    return value


def _firmware(value: Any) -> str | object:
    bounded = _bounded_text(value, _MAX_FIRMWARE_LENGTH)
    return bounded if bounded is not None else _INVALID


def _source_sequence(value: Any) -> int | object:
    if isinstance(value, bool):
        return _INVALID
    if isinstance(value, int):
        sequence = value
    elif isinstance(value, str) and value.isascii() and value.isdigit():
        sequence = int(value)
    else:
        return _INVALID
    if not 0 <= sequence <= _MAX_SOURCE_SEQUENCE:
        return _INVALID
    return sequence


def _local_receive_sequence(value: Any) -> int | object:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _INVALID
    return value


def _source_timestamp(value: Any) -> datetime | object:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and len(value) <= 64:
        candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return _INVALID
    else:
        return _INVALID
    try:
        offset = parsed.utcoffset()
    except (OverflowError, TypeError, ValueError):
        return _INVALID
    if parsed.tzinfo is None or offset is None:
        return _INVALID
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return _INVALID


def _first_valid(
    payload: dict[str, Any],
    aliases: tuple[str, ...],
    converter: Callable[[Any], Any],
) -> Any:
    for key in aliases:
        if key not in payload:
            continue
        converted = converter(payload[key])
        if converted is not _INVALID:
            return converted
    return _INVALID


def _ordering_value(
    payload: dict[str, Any],
    aliases: tuple[str, ...],
    converter: Callable[[Any], Any],
) -> tuple[bool, Any]:
    for key in aliases:
        if key in payload:
            return True, converter(payload[key])
    return False, None


def _device_identifiers(device: Any) -> set[str]:
    if not isinstance(device, dict):
        return set()
    identifiers: set[str] = set()
    for key in _IDENTIFIER_KEYS:
        normalized = _normalize_identifier(device.get(key))
        if normalized is not None:
            identifiers.add(normalized)
    return identifiers


def _telemetry_identifier(device: Any) -> str | None:
    """Return the documented mesh-device ID used by the telemetry route."""
    if not isinstance(device, dict):
        return None
    return _normalize_identifier(device.get("id"))


def _sanitize_mqtt_state(value: Any) -> dict[str, Any] | None:
    """Return a bounded copy of persisted MQTT state."""
    if not isinstance(value, dict):
        return None

    sanitized: dict[str, Any] = {}
    for field in _STATE_FIELDS:
        if field not in value:
            continue
        raw = value[field]
        if field in {"open", "state", "locked", "online", "occupied"}:
            converted = _strict_bool(raw)
        elif field == "position":
            converted = _bounded_number(raw, 0, 180)
        elif field == "rssi":
            converted = _bounded_number(raw, -200, 0)
        elif field in _MEASUREMENT_LIMITS:
            converted = _bounded_number(raw, *_MEASUREMENT_LIMITS[field])
        else:
            converted = _firmware(raw)
        if converted is not _INVALID:
            sanitized[field] = converted


    received_at = _source_timestamp(value.get("last_received_at"))
    if received_at is not _INVALID:
        sanitized["last_received_at"] = received_at

    receive_sequence = _local_receive_sequence(
        value.get(_LOCAL_RECEIVE_SEQUENCE_KEY)
    )
    if receive_sequence is not _INVALID:
        sanitized[_LOCAL_RECEIVE_SEQUENCE_KEY] = receive_sequence

    source_sequence = _source_sequence(value.get("source_sequence"))
    if source_sequence is not _INVALID:
        sanitized["source_sequence"] = source_sequence

    source_timestamp = _source_timestamp(value.get("source_timestamp"))
    if source_timestamp is not _INVALID:
        sanitized["source_timestamp"] = source_timestamp

    raw_ordering = value.get("_ordering")
    ordering: dict[str, dict[str, Any]] = {}
    if isinstance(raw_ordering, dict):
        for category in _ORDERING_CATEGORIES:
            raw_marker = raw_ordering.get(category)
            if not isinstance(raw_marker, dict):
                continue
            marker: dict[str, Any] = {}
            sequence = _source_sequence(raw_marker.get("source_sequence"))
            if sequence is not _INVALID:
                marker["source_sequence"] = sequence
            timestamp = _source_timestamp(raw_marker.get("source_timestamp"))
            if timestamp is not _INVALID:
                marker["source_timestamp"] = timestamp
            if marker:
                ordering[category] = marker
    if ordering:
        sanitized["_ordering"] = ordering

    raw_observations = value.get(_FIELD_OBSERVATIONS_KEY)
    observations: dict[str, int] = {}
    if isinstance(raw_observations, dict):
        for field in _STATE_FIELDS:
            sequence = _local_receive_sequence(raw_observations.get(field))
            if sequence is not _INVALID:
                observations[field] = sequence
    if observations:
        sanitized[_FIELD_OBSERVATIONS_KEY] = observations

    return sanitized or None


def _preserve_mqtt_state(
    previous_devices: Any,
    refreshed_devices: dict[str, Any],
) -> None:
    """Transfer sanitized MQTT state across unique same-type identities."""
    if not isinstance(previous_devices, dict):
        previous_devices = {}

    for device_type, refreshed_collection in refreshed_devices.items():
        if not isinstance(refreshed_collection, list):
            continue
        previous_collection = previous_devices.get(device_type, [])
        if not isinstance(previous_collection, list):
            previous_collection = []

        previous_counts = Counter(
            identifier
            for device in previous_collection
            for identifier in _device_identifiers(device)
        )
        refreshed_counts = Counter(
            identifier
            for device in refreshed_collection
            for identifier in _device_identifiers(device)
        )

        for refreshed in refreshed_collection:
            if not isinstance(refreshed, dict):
                continue
            refreshed.pop(MQTT_STATE_KEY, None)
            unique_ids = {
                identifier
                for identifier in _device_identifiers(refreshed)
                if previous_counts[identifier] == 1
                and refreshed_counts[identifier] == 1
            }
            if not unique_ids:
                continue
            candidates = [
                previous
                for previous in previous_collection
                if isinstance(previous, dict)
                and unique_ids.intersection(_device_identifiers(previous))
            ]
            if len(candidates) != 1:
                continue
            state = _sanitize_mqtt_state(candidates[0].get(MQTT_STATE_KEY))
            if state is not None:
                refreshed[MQTT_STATE_KEY] = state

        # Do not re-append devices omitted from a successful REST inventory.
        # Manual device removal (async_remove_config_entry_device) depends on
        # REST-deleted identities staying absent from coordinator data.


def _payload_state(
    device_type: str, message_type: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Extract only explicitly allowed fields from one decoded MQTT object."""
    updates: dict[str, Any] = {}
    root_message_type = message_type.split("/", 1)[0].lower()

    # Command-echo topics that should not mutate device state. These frames can
    # be retained/replayed by the broker and must not satisfy confirmations.
    # Returning {} (not None) still accepts the message for last_received.
    if device_type == "gate" and root_message_type == "mv":
        return {}
    if device_type in SWITCH_DEVICE_TYPES and root_message_type == "s":
        return {}

    if device_type == "gate" and root_message_type != "req-tel":
        position = _first_valid(payload, ("p",), _gate_position)
        if position is _INVALID:
            position = _first_valid(
                payload,
                ("position",),
                lambda value: _bounded_number(value, 0, 180),
            )
        if position is not _INVALID:
            updates["position"] = position

        aliases = ("open", "state")
        if root_message_type in {"s", "mv-d"}:
            aliases += ("s",)
        open_state = _first_valid(payload, aliases, _strict_bool)
        if open_state is not _INVALID:
            updates["open"] = open_state

    # Device-originated switch observations only (ADR 0001 / AC2).
    # Hub command topic `s` is handled above; `gl` / `gls` are not switch state.
    if (
        device_type in SWITCH_DEVICE_TYPES
        and root_message_type in {"st", "sts"}
    ):
        state = _first_valid(payload, ("s", "state"), _strict_bool)
        if state is not _INVALID:
            updates["state"] = state

    if device_type == "trigger" and root_message_type in {"st", "sts", "tel"}:
        running = _first_valid(payload, ("s", "state"), _strict_binary_bool)
        if running is not _INVALID:
            updates["state"] = running
        battery = _bounded_number(payload.get("b", payload.get("batteryLevel")), 0, 100)
        if battery is not _INVALID:
            updates["batteryLevel"] = battery

    if device_type == "airquality":
        if root_message_type in {"st", "sts", "q", "tel", "pwr"}:
            for key, compact in (("sensorCurrent", "c"), ("dylos05", "dylos05"), ("dylos25", "dylos25")):
                value = _bounded_number(payload.get(key, payload.get(compact)), *_MEASUREMENT_LIMITS[key])
                if value is not _INVALID:
                    updates[key] = value
        if root_message_type in {"st", "sts"}:
            state = _first_valid(payload, ("state", "s"), _strict_bool)
            if state is not _INVALID:
                updates["state"] = state
        if root_message_type == "q":
            counts = payload.get("numberConcentration", payload.get("nc"))
            if isinstance(counts, list) and len(counts) in (6, 8):
                keys = ("num03", "num05", "num1", "num25", "num5", "num10", "dylos05", "dylos25")
                for key, raw in zip(keys, counts):
                    value = _bounded_number(raw, *_MEASUREMENT_LIMITS[key])
                    if value is not _INVALID:
                        updates[key] = value
            particles = payload.get("particulateMatter", payload.get("pm"))
            if isinstance(particles, list) and len(particles) in {3, 4}:
                keys = (
                    ("density01", "density25", "density10")
                    if len(particles) == 3
                    else ("density01", "density25", "density4", "density10")
                )
                for key, raw in zip(keys, particles):
                    value = _bounded_number(raw, *_MEASUREMENT_LIMITS[key])
                    if value is not _INVALID:
                        updates[key] = value
            for key, compact in (
                ("temperature", "t"),
                ("humidity", "hum"),
                ("carbonDioxide", "co2"),
                ("volatileOrganic", "voc"),
                ("nitrogenOxide", "nox"),
            ):
                raw = payload.get(key, payload.get(compact))
                value = _bounded_number(raw, *_MEASUREMENT_LIMITS[key])
                if value is not _INVALID:
                    updates[key] = value
    elif device_type == "pressure" and root_message_type in {"pt", "st"}:
        for key, compact in (("pressure", "pr"), ("temperature", "t")):
            raw = payload.get(key, payload.get(compact))
            value = _bounded_number(raw, *_MEASUREMENT_LIMITS[key])
            if value is not _INVALID:
                updates[key] = value
    elif device_type == "climate" and root_message_type in {"sts", "st"}:
        for key, compact in (("temperature", "t"), ("humidity", "hum")):
            raw = payload.get(key, payload.get(compact))
            value = _bounded_number(raw, *_MEASUREMENT_LIMITS[key])
            if value is not _INVALID:
                updates[key] = value
    elif device_type == "presence" and root_message_type == "cov":
        occupied = _strict_binary_bool(payload.get("occupied"))
        if occupied is not _INVALID:
            updates["occupied"] = occupied

    online = _first_valid(
        payload,
        ("onlineStatus", "online", "connected", "available", "sts"),
        _strict_bool,
    )
    if online is not _INVALID:
        updates["online"] = online

    rssi = _first_valid(
        payload, ("rssi", "compact_rssi"), lambda value: _bounded_number(value, -200, 0)
    )
    if rssi is not _INVALID:
        updates["rssi"] = rssi

    firmware = _first_valid(
        payload,
        ("firmware_version", "firmwareVersion", "av", "version"),
        _firmware,
    )
    if firmware is not _INVALID:
        updates["firmware_version"] = firmware

    return updates or None



class GritHubCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch hub data and accept sanitized, already-parsed MQTT state."""

    def __init__(
        self,
        hass,
        api: GritHubApiClient,
        scan_interval: int,
        expected_mqtt_hub_id: Any | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.api = api
        self.update_status = None
        self.updates = None
        self.update_lock = asyncio.Lock()
        self.update_requested = None
        self._update_deadline = 0.0
        self._update_reconnecting = False
        self._update_poll = None
        self._update_task = None
        self._next_update_check = 0.0
        self.daily_tools = {}
        self.last_sessions = {}
        self._daily_task = None
        self._next_daily_check = 0.0
        self._meter_slots = asyncio.Semaphore(4)
        self._meters = {}
        self._idle_checks = {}
        self._unresolved_power: set[str] = set()
        self._inventory_lock = asyncio.Lock()
        self._pending_details: set[tuple[str, str]] = set()
        self.tool_currents = {}
        self._tool_snapshot = {}
        self._meter_interval = scan_interval
        self._event_task: asyncio.Task[None] | None = None
        self._streaming = False
        self._live_trigger_locks = {}

        self.display_snapshots: dict[tuple[str, str], dict] = {}
        self.hub_device_id: str | None = None
        self._mqtt_connected = False
        self._mqtt_connection_generation = 0
        self._mqtt_receive_sequence = 0
        self._last_gritlock_report_sequence = 0
        self._refresh_sequence = 0
        self._hub_update_sequence = 0
        self._gritlock_update_sequence = 0
        self._gritlock_state_observation: (
            _GritlockStateObservation | None
        ) = None
        self._gritlock_live_burst: _GritlockBurst | None = None
        self._trigger_lock_reports: dict[str, _GritlockObservation] = {}
        self._gritlock_status_snapshot: dict[str, _GritlockObservation] = {}
        self._gritlock_settle_task: asyncio.Task[None] | None = None
        self._reconciliation_task: asyncio.Task[None] | None = None
        self._reconcile_again = False
        self._reconcile_again_startup = False
        self._reconcile_again_startup_retry = False
        self._reconciliation_enabled = True
        self._gate_retry: asyncio.TimerHandle | None = None
        self._missing_gates: set[tuple[str, str]] = set()
        self._pending_gate_logs: dict[tuple[str, str], str] = {}
        self._startup_warnings: dict[str, tuple[str, float]] = {}
        self._startup_hydration: _StartupHydration | None = None
        self._gritlock_warning_timer: asyncio.TimerHandle | None = None
        self._startup_request_retry: asyncio.TimerHandle | None = None
        self._startup_retry_generation: int | None = None
        self._startup_retry_device_failed = False
        self._startup_retry_lock_needed = False
        self._startup_retry_lock_hydration = False
        self._startup_retry_inflight = False
        self._gritlock_warning_due = False
        self._gritlock_warning_settle_waited = False
        self._gritlock_startup_snapshot: (
            _GritlockStartupSnapshot | None
        ) = None
        self._gritlock_startup_task: asyncio.Task[None] | None = None
        self._telemetry_request_tasks: dict[
            tuple[str, str], asyncio.Task[None]
        ] = {}
        self._telemetry_request_waiters: dict[tuple[str, str], int] = {}
        self._rfid_state_request_sequence = 0
        self._collector_state_request_sequence = 0
        # The proven RFID pool is shared with collector detail reads so the
        # integration retains one bounded individual-device concurrency budget.
        self._rfid_read_semaphore = asyncio.Semaphore(_RFID_STATE_CONCURRENCY)
        self._rfid_read_tasks: set[asyncio.Task[dict[str, Any]]] = set()
        self._rfid_event_tasks: dict[str, asyncio.Task[None]] = {}
        self._rfid_event_in_flight: set[str] = set()
        self._rfid_event_trailing: set[str] = set()
        self._mqtt_state_waiters: set[asyncio.Future[None]] = set()
        self.platform_inventory = {}
        self.inventory_verified = False
        self._last_complete_inventory: frozenset[tuple[str, str]] | None = None
        self._expected_mqtt_hub_id = (
            None
            if expected_mqtt_hub_id is None
            else _normalize_identifier(expected_mqtt_hub_id)
        )
        if (
            expected_mqtt_hub_id is not None
            and self._expected_mqtt_hub_id is None
        ):
            raise ValueError("expected MQTT hub identifier is invalid")

    @property
    def last_complete_inventory(self) -> frozenset[tuple[str, str]] | None:
        """Return (device_type, device_id) pairs from the last complete inventory.

        None means no successful complete Hub inventory has been observed yet.
        """
        return self._last_complete_inventory

    @property
    def mqtt_connected(self) -> bool:
        """Return whether MQTT is connected and subscribed."""
        return self._mqtt_connected

    @property
    def mqtt_connection_generation(self) -> int:
        """Return the current ready MQTT connection generation."""
        return self._mqtt_connection_generation

    @property
    def hub_data(self) -> dict[str, Any]:
        """Return only the API client's sanitized hub allowlist."""
        if not isinstance(self.data, dict):
            return {}
        hub = self.data.get("hub")
        return hub if isinstance(hub, dict) else {}

    @property
    def hub_id(self) -> str | None:
        """Return the stable documented hub identifier when available."""
        value = self.hub_data.get("id")
        if isinstance(value, str):
            return value
        return self._expected_mqtt_hub_id

    @property
    def gritlock_state(self) -> bool | None:
        """Return state from the one latest authoritative observation."""
        observation = self._gritlock_state_observation
        return observation.state if observation is not None else None

    @property
    def gritlock_evidence_source(self) -> str | None:
        """Return the bounded source label for the latest observation."""
        observation = self._gritlock_state_observation
        if observation is None:
            return None
        source = observation.source
        return source if isinstance(source, str) and source else None

    @property
    def gritlock_participating_trigger_ids(self) -> frozenset[str]:
        """Return participants from the latest authoritative observation."""
        observation = self._gritlock_state_observation
        return (
            observation.participants
            if observation is not None
            else frozenset()
        )

    @property
    def refresh_sequence(self) -> int:
        """Return the most recently started REST refresh generation."""
        return self._refresh_sequence

    @property
    def mqtt_receive_sequence(self) -> int:
        """Return the latest accepted local MQTT observation sequence."""
        return self._mqtt_receive_sequence

    @property
    def hub_update_sequence(self) -> int:
        """Return the last generation with a valid current-hub response."""
        return self._hub_update_sequence

    @property
    def gritlock_update_sequence(self) -> int:
        """Return the last generation with a successful trigger read."""
        return self._gritlock_update_sequence

    def _rfid_state_observation(
        self,
        device_id: Any,
        devices: Any | None = None,
    ) -> tuple[bool | None, int]:
        """Return one exact RFID REST state and its bounded request generation."""
        normalized_id = _normalize_identifier(device_id)
        if normalized_id is None:
            return None, 0
        if devices is None:
            data = self.data if isinstance(self.data, dict) else {}
            devices = data.get("devices")
        if not isinstance(devices, dict):
            return None, 0
        collection = devices.get("rfid")
        if not isinstance(collection, list):
            return None, 0
        matches = [
            device
            for device in collection
            if _telemetry_identifier(device) == normalized_id
        ]
        if len(matches) != 1:
            return None, 0
        enabled = matches[0].get(RFID_ENABLED_KEY)
        generation = _local_receive_sequence(
            matches[0].get(RFID_STATE_GENERATION_KEY)
        )
        if not isinstance(enabled, bool) or generation is _INVALID:
            return None, 0
        return enabled, generation

    def rfid_enabled(self, device_id: Any) -> bool | None:
        """Return current RFID enabled state from an individual REST read."""
        enabled, _generation = self._rfid_state_observation(device_id)
        return enabled

    def rfid_state_generation(self, device_id: Any) -> int:
        """Return the last valid individual RFID request generation."""
        _enabled, generation = self._rfid_state_observation(device_id)
        return generation

    @staticmethod
    def _preserve_rfid_rest_state(
        previous_devices: Any,
        refreshed_devices: Any,
    ) -> None:
        """Preserve only newer, exact, uniquely matched RFID REST state."""
        if not isinstance(previous_devices, dict) or not isinstance(
            refreshed_devices, dict
        ):
            return
        previous = previous_devices.get("rfid")
        refreshed = refreshed_devices.get("rfid")
        if not isinstance(previous, list) or not isinstance(refreshed, list):
            return

        previous_ids = [_telemetry_identifier(device) for device in previous]
        refreshed_ids = [_telemetry_identifier(device) for device in refreshed]
        previous_counts = Counter(
            identifier for identifier in previous_ids if identifier is not None
        )
        refreshed_counts = Counter(
            identifier for identifier in refreshed_ids if identifier is not None
        )
        previous_by_id = {
            identifier: device
            for identifier, device in zip(previous_ids, previous)
            if identifier is not None
            and previous_counts[identifier] == 1
            and isinstance(device, dict)
        }

        for identifier, device in zip(refreshed_ids, refreshed):
            if (
                identifier is None
                or refreshed_counts[identifier] != 1
                or not isinstance(device, dict)
            ):
                continue
            prior = previous_by_id.get(identifier)
            if prior is None:
                continue
            enabled = prior.get(RFID_ENABLED_KEY)
            prior_generation = _local_receive_sequence(
                prior.get(RFID_STATE_GENERATION_KEY)
            )
            current_generation = _local_receive_sequence(
                device.get(RFID_STATE_GENERATION_KEY)
            )
            if (
                not isinstance(enabled, bool)
                or prior_generation is _INVALID
                or (
                    current_generation is not _INVALID
                    and current_generation >= prior_generation
                )
            ):
                continue
            device[RFID_ENABLED_KEY] = enabled
            device[RFID_ONLINE_KEY] = prior.get(RFID_ONLINE_KEY)
            device[RFID_STATE_GENERATION_KEY] = prior_generation

    @staticmethod
    def _apply_rfid_detail(
        devices: Any,
        requested_id: str,
        detail: Any,
        request_generation: int,
    ) -> bool:
        """Merge one strict detail response into one exact unique RFID record."""
        if not isinstance(devices, dict) or not isinstance(detail, dict):
            return False
        detail_id = _normalize_identifier(detail.get("id"))
        enabled = detail.get("state")
        if detail_id != requested_id or not isinstance(enabled, bool):
            return False
        collection = devices.get("rfid")
        if not isinstance(collection, list):
            return False
        matches = [
            (index, device)
            for index, device in enumerate(collection)
            if _telemetry_identifier(device) == requested_id
        ]
        if len(matches) != 1:
            return False
        index, current = matches[0]
        if not isinstance(current, dict):
            return False
        current_generation = _local_receive_sequence(
            current.get(RFID_STATE_GENERATION_KEY)
        )
        if (
            current_generation is not _INVALID
            and current_generation >= request_generation
        ):
            return False

        merged = dict(current)
        merged.pop("state", None)
        merged.pop("lockout", None)
        for field in ("name", "displayName", "version", "onlineStatus"):
            if field in detail:
                merged[field] = detail[field]
        merged[RFID_ENABLED_KEY] = enabled
        # The lock uses onlineStatus separately. Tie only the diagnostic to
        # this generation, even when the latest detail omits connectivity.
        online = detail.get("onlineStatus")
        merged[RFID_ONLINE_KEY] = online if isinstance(online, bool) else None
        merged[RFID_STATE_GENERATION_KEY] = request_generation
        collection[index] = merged
        return True

    def _has_unique_rfid_target(self, device_id: str) -> bool:
        """Return whether one exact top-level RFID identity is present."""
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        if not isinstance(devices, dict):
            return False
        collection = devices.get("rfid")
        if not isinstance(collection, list):
            return False
        return sum(
            _telemetry_identifier(device) == device_id
            for device in collection
        ) == 1

    def _apply_current_rfid_detail(
        self,
        device_id: str,
        detail: Any,
        generation: int,
    ) -> bool:
        """Apply one detail response to current coordinator data and notify."""
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        if not isinstance(devices, dict):
            return False
        collection = devices.get("rfid")
        if not isinstance(collection, list):
            return False

        next_data = dict(data)
        next_devices = dict(devices)
        next_devices["rfid"] = [
            dict(device) for device in collection if isinstance(device, dict)
        ]
        next_data["devices"] = next_devices
        if not self._apply_rfid_detail(
            next_devices,
            device_id,
            detail,
            generation,
        ):
            return False
        self._publish_partial_update(next_data)
        return True

    def _satisfy_rfid_event_refresh(self, device_id: str) -> None:
        """Let a fresh periodic or command read satisfy pending event work."""
        task = self._rfid_event_tasks.get(device_id)
        if task is None or task.done():
            return
        self._rfid_event_trailing.discard(device_id)
        if device_id not in self._rfid_event_in_flight:
            task.cancel()

    def _finish_rfid_event_refresh(
        self,
        device_id: str,
        task: asyncio.Task[None],
    ) -> None:
        """Release one completed event-task entry without exposing identity."""
        if self._rfid_event_tasks.get(device_id) is task:
            self._rfid_event_tasks.pop(device_id, None)
            self._rfid_event_in_flight.discard(device_id)
            self._rfid_event_trailing.discard(device_id)

    def _schedule_rfid_event_refresh(self, device_id: str) -> bool:
        """Schedule or coalesce one exact RFID invalidation refresh."""
        if (
            not self._reconciliation_enabled
            or not self._mqtt_connected
            or not self._has_unique_rfid_target(device_id)
        ):
            return False

        task = self._rfid_event_tasks.get(device_id)
        if (
            task is not None
            and not task.done()
            and not task.cancelling()
        ):
            if device_id in self._rfid_event_in_flight:
                self._rfid_event_trailing.add(device_id)
            return True
        if task is not None:
            self._rfid_event_tasks.pop(device_id, None)
            self._rfid_event_in_flight.discard(device_id)
            self._rfid_event_trailing.discard(device_id)
        if len(self._rfid_event_tasks) >= _MAX_RFID_EVENT_REFRESHES:
            return False

        task = asyncio.create_task(self._async_rfid_event_refresh(device_id))
        self._rfid_event_tasks[device_id] = task
        task.add_done_callback(
            lambda completed, identifier=device_id: (
                self._finish_rfid_event_refresh(identifier, completed)
            )
        )
        return True

    def _publish_partial_update(self, data: dict[str, Any]) -> None:
        # async_set_updated_data would restart the full inventory timer on
        # every frame and incorrectly mark a failed REST refresh successful.
        self.data = data
        self.async_update_listeners()

    def _touch_device_mqtt_last_received(
        self,
        *,
        devices: dict[str, Any],
        collection: list[Any],
        device_type: str,
        matches: list[tuple[int, dict[str, Any]]],
        bump_sequence: bool = True,
    ) -> None:
        """Record last_received for an accepted device message without state fields."""
        index, device = matches[0]
        previous_state = (
            _sanitize_mqtt_state(device.get(MQTT_STATE_KEY)) or {}
        )
        next_state = dict(previous_state)
        if bump_sequence:
            self._mqtt_receive_sequence += 1
        next_state[_LOCAL_RECEIVE_SEQUENCE_KEY] = (
            self._mqtt_receive_sequence
        )
        next_state["last_received_at"] = datetime.now(timezone.utc)
        next_data = dict(self.data)
        next_devices = dict(devices)
        next_collection = list(collection)
        next_device = dict(device)
        next_device[MQTT_STATE_KEY] = next_state
        next_collection[index] = next_device
        next_devices[device_type] = next_collection
        next_data["devices"] = next_devices
        self._publish_partial_update(next_data)

    def _cancel_rfid_event_refreshes(self) -> None:
        """Cancel pending event refreshes and clear coalescing flags."""
        self._rfid_event_in_flight.clear()
        self._rfid_event_trailing.clear()
        for task in tuple(self._rfid_event_tasks.values()):
            if not task.done():
                task.cancel()

    async def _async_rfid_event_refresh(self, device_id: str) -> None:
        """Run one debounced read and at most one trailing read."""
        current_task = asyncio.current_task()
        try:
            for attempt in range(2):
                await asyncio.sleep(_RFID_EVENT_DEBOUNCE)
                if (
                    not self._reconciliation_enabled
                    or not self._mqtt_connected
                    or self._rfid_event_tasks.get(device_id) is not current_task
                ):
                    return

                self._rfid_event_in_flight.add(device_id)
                try:
                    generation, detail = await self._async_read_rfid_detail(
                        device_id
                    )
                    if (
                        self._rfid_event_tasks.get(device_id) is current_task
                        and self._reconciliation_enabled
                        and self._mqtt_connected
                    ):
                        if self._apply_current_rfid_detail(device_id, detail, generation):
                            self._pending_details.discard(("rfid", device_id))
                except GritHubApiError:
                    if self._streaming:
                        self._pending_details.add(("rfid", device_id))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.warning("GRIT RFID event refresh failed")
                finally:
                    if self._rfid_event_tasks.get(device_id) is current_task:
                        self._rfid_event_in_flight.discard(device_id)

                if (
                    attempt == 0
                    and self._rfid_event_tasks.get(device_id) is current_task
                    and device_id in self._rfid_event_trailing
                    and self._reconciliation_enabled
                    and self._mqtt_connected
                ):
                    self._rfid_event_trailing.discard(device_id)
                    continue
                break
        finally:
            if self._rfid_event_tasks.get(device_id) is current_task:
                self._rfid_event_in_flight.discard(device_id)
                self._rfid_event_trailing.discard(device_id)
                self._rfid_event_tasks.pop(device_id, None)

    async def _async_read_rfid_detail(
        self,
        device_id: str,
    ) -> tuple[int, dict[str, Any]]:
        """Run one tracked, globally concurrency-bounded RFID REST read."""
        if not self._reconciliation_enabled:
            raise GritHubApiError("RFID state reads are unavailable")
        async with self._rfid_read_semaphore:
            if not self._reconciliation_enabled:
                raise GritHubApiError("RFID state reads are unavailable")
            if len(self._rfid_read_tasks) >= _MAX_RFID_READ_TASKS:
                raise GritHubApiError("RFID state request limit reached")
            if self._rfid_state_request_sequence >= _MAX_SOURCE_SEQUENCE:
                raise GritHubApiError("RFID state generation limit reached")
            self._rfid_state_request_sequence += 1
            request_generation = self._rfid_state_request_sequence
            task = asyncio.create_task(self.api.get_rfid_device(device_id))
            self._rfid_read_tasks.add(task)
            try:
                detail = await task
            finally:
                self._rfid_read_tasks.discard(task)
            return request_generation, detail
    async def _async_refresh_rfid_states(self, devices: Any) -> bool:
        """Refresh at most 64 exact RFID records with concurrency four."""
        if not isinstance(devices, dict):
            return False
        collection = devices.get("rfid")
        if not isinstance(collection, list):
            return False

        identifiers = [_telemetry_identifier(device) for device in collection]
        counts = Counter(
            identifier for identifier in identifiers if identifier is not None
        )
        incomplete = any(identifier is None for identifier in identifiers) or any(
            count != 1 for count in counts.values()
        )
        targets: list[str] = []
        for identifier in identifiers:
            if (
                identifier is not None
                and counts[identifier] == 1
                and identifier not in targets
            ):
                targets.append(identifier)
        truncated = len(targets) > _MAX_RFID_STATE_TARGETS
        targets = targets[:_MAX_RFID_STATE_TARGETS]
        if not targets:
            return not incomplete and not truncated
        # The lock can display a saved state even if the reader omitted
        # connectivity. Retry stale readings unless explicitly offline.
        self._pending_details.update(
            ("rfid", _telemetry_identifier(row)) for row in collection
            if isinstance(row, dict) and isinstance(row.get(RFID_ENABLED_KEY), bool)
            and row.get(RFID_ONLINE_KEY) is not False
            and _telemetry_identifier(row) in targets
        )

        async def read_one(device_id: str) -> bool:
            try:
                generation, detail = await self._async_read_rfid_detail(
                    device_id
                )
            except Exception:
                return False
            applied = self._apply_rfid_detail(
                devices,
                device_id,
                detail,
                generation,
            )
            if applied:
                self._pending_details.discard(("rfid", device_id))
                self._satisfy_rfid_event_refresh(device_id)
            return applied

        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(read_one(device_id) for device_id in targets)),
                timeout=_RFID_STATE_REFRESH_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return False
        return not incomplete and not truncated and all(results)

    async def async_confirm_rfid_state(
        self,
        device_id: Any,
        expected_enabled: bool,
        *,
        after_generation: int,
        timeout: float,
    ) -> bool:
        """Require a fresh individual REST read matching a requested state."""
        normalized_id = _normalize_identifier(device_id)
        if (
            normalized_id is None
            or not isinstance(expected_enabled, bool)
            or _local_receive_sequence(after_generation) is _INVALID
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= _MAX_CONFIRM_TIMEOUT
            or not self._reconciliation_enabled
        ):
            return False

        async def read_and_confirm() -> bool:
            generation, detail = await self._async_read_rfid_detail(normalized_id)
            detail_id = (
                _normalize_identifier(detail.get("id"))
                if isinstance(detail, dict)
                else None
            )
            detail_enabled = (
                detail.get("state") if isinstance(detail, dict) else None
            )

            if self._apply_current_rfid_detail(
                normalized_id,
                detail,
                generation,
            ):
                self._satisfy_rfid_event_refresh(normalized_id)

            enabled, current_generation = self._rfid_state_observation(
                normalized_id
            )
            return (
                detail_id == normalized_id
                and isinstance(detail_enabled, bool)
                and detail_enabled is expected_enabled
                and generation > after_generation
                and current_generation >= generation
                and enabled is expected_enabled
            )

        try:
            return await asyncio.wait_for(read_and_confirm(), timeout=timeout)
        except (asyncio.TimeoutError, GritHubApiError):
            return False

    @staticmethod
    def _collector_detail_online(detail: dict[str, Any]) -> Any:
        """Return one unambiguous strict collector availability value."""
        values = [
            detail[field]
            for field in ("isOnline", "onlineStatus")
            if isinstance(detail.get(field), bool)
        ]
        if not values or any(value is not values[0] for value in values[1:]):
            return _INVALID
        return values[0]

    def _collector_state_observation(
        self,
        device_id: Any,
        devices: Any | None = None,
    ) -> tuple[bool | None, bool | None, bool | None, bool | None, int]:
        """Return one exact collector detail observation and its generation."""
        normalized_id = _normalize_identifier(device_id)
        if normalized_id is None:
            return None, None, None, None, 0
        if devices is None:
            data = self.data if isinstance(self.data, dict) else {}
            devices = data.get("devices")
        if not isinstance(devices, dict):
            return None, None, None, None, 0
        collection = devices.get("collector")
        if not isinstance(collection, list):
            return None, None, None, None, 0
        matches = [
            device
            for device in collection
            if _telemetry_identifier(device) == normalized_id
        ]
        if len(matches) != 1 or not isinstance(matches[0], dict):
            return None, None, None, None, 0
        record = matches[0]
        generation = _local_receive_sequence(
            record.get(COLLECTOR_STATE_GENERATION_KEY)
        )
        if generation is _INVALID:
            return None, None, None, None, 0
        state = record.get(COLLECTOR_STATE_KEY)
        changing = record.get(COLLECTOR_STATE_CHANGING_KEY)
        changing_to = record.get(COLLECTOR_STATE_CHANGING_TO_KEY)
        online = record.get(COLLECTOR_ONLINE_KEY)
        return (
            state if isinstance(state, bool) else None,
            changing if isinstance(changing, bool) else None,
            changing_to if isinstance(changing_to, bool) else None,
            online if isinstance(online, bool) else None,
            generation,
        )

    def collector_state(self, device_id: Any) -> bool | None:
        """Return current authoritative collector state from individual REST."""
        state, _changing, _changing_to, _online, _generation = (
            self._collector_state_observation(device_id)
        )
        return state

    def collector_display_state(self, device_id: Any) -> bool | None:
        """Return individual REST state plus only newer MQTT supplementation."""
        normalized_id = _normalize_identifier(device_id)
        if normalized_id is None:
            return None
        state = self.collector_state(normalized_id)
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        collection = devices.get("collector") if isinstance(devices, dict) else None
        matches = [
            device
            for device in collection or []
            if _telemetry_identifier(device) == normalized_id
        ]
        if len(matches) != 1 or not isinstance(matches[0], dict):
            return None
        boundary = _local_receive_sequence(
            matches[0].get(COLLECTOR_MQTT_BOUNDARY_KEY)
        )
        if boundary is _INVALID:
            boundary = 0
        mqtt_state = self._mqtt_field_observation(
            "collector",
            normalized_id,
            "state",
            boundary,
        )
        if isinstance(mqtt_state, bool):
            return mqtt_state
        if state is not None:
            return state
        persisted = _sanitize_mqtt_state(matches[0].get(MQTT_STATE_KEY))
        fallback = persisted.get("state") if persisted else None
        return fallback if isinstance(fallback, bool) else None
    def collector_online(self, device_id: Any) -> bool | None:
        """Return current strict collector availability from individual REST."""
        _state, _changing, _changing_to, online, _generation = (
            self._collector_state_observation(device_id)
        )
        return online

    def collector_state_generation(self, device_id: Any) -> int:
        """Return the last individual collector request generation."""
        _state, _changing, _changing_to, _online, generation = (
            self._collector_state_observation(device_id)
        )
        return generation

    @staticmethod
    def _preserve_collector_rest_state(
        previous_devices: Any,
        refreshed_devices: Any,
    ) -> None:
        """Preserve newer exact collector detail state across inventory reads."""
        if not isinstance(previous_devices, dict) or not isinstance(
            refreshed_devices, dict
        ):
            return
        previous = previous_devices.get("collector")
        refreshed = refreshed_devices.get("collector")
        if not isinstance(previous, list) or not isinstance(refreshed, list):
            return

        previous_ids = [_telemetry_identifier(device) for device in previous]
        refreshed_ids = [_telemetry_identifier(device) for device in refreshed]
        previous_counts = Counter(
            identifier for identifier in previous_ids if identifier is not None
        )
        refreshed_counts = Counter(
            identifier for identifier in refreshed_ids if identifier is not None
        )
        previous_by_id = {
            identifier: device
            for identifier, device in zip(previous_ids, previous)
            if identifier is not None
            and previous_counts[identifier] == 1
            and isinstance(device, dict)
        }

        for identifier, device in zip(refreshed_ids, refreshed):
            if not isinstance(device, dict):
                continue
            # Collection state is inventory-only; individual detail is the
            # proven authority for collector state and transition fields.
            for field in (
                "state",
                "stateChanging",
                "stateChangingTo",
                "onlineStatus",
                "isOnline",
            ):
                device.pop(field, None)
            if identifier is None or refreshed_counts[identifier] != 1:
                continue
            prior = previous_by_id.get(identifier)
            if prior is None:
                continue
            prior_generation = _local_receive_sequence(
                prior.get(COLLECTOR_STATE_GENERATION_KEY)
            )
            current_generation = _local_receive_sequence(
                device.get(COLLECTOR_STATE_GENERATION_KEY)
            )
            if (
                prior_generation is _INVALID
                or (
                    current_generation is not _INVALID
                    and current_generation >= prior_generation
                )
            ):
                continue
            for field in (
                COLLECTOR_STATE_KEY,
                COLLECTOR_STATE_CHANGING_KEY,
                COLLECTOR_STATE_CHANGING_TO_KEY,
                COLLECTOR_ONLINE_KEY,
                COLLECTOR_STATE_GENERATION_KEY,
                COLLECTOR_MQTT_BOUNDARY_KEY,
            ):
                if field in prior:
                    device[field] = prior[field]

    @classmethod
    def _apply_collector_detail(
        cls,
        devices: Any,
        requested_id: str,
        detail: Any,
        request_generation: int,
        mqtt_boundary: int,
    ) -> bool:
        """Merge one strict detail response into one exact collector record."""
        if (
            not isinstance(devices, dict)
            or not isinstance(detail, dict)
            or _local_receive_sequence(mqtt_boundary) is _INVALID
        ):
            return False
        detail_id = _normalize_identifier(detail.get("id"))
        state = detail.get("state")
        changing = detail.get("stateChanging")
        # The Hub removes its desired-state field when a transition settles.
        changing_to = detail.get("stateChangingTo")
        online = cls._collector_detail_online(detail)
        if (
            detail_id != requested_id
            or not isinstance(state, bool)
            or not isinstance(changing, bool)
            or (changing and not isinstance(changing_to, bool))
            or not isinstance(online, bool)
        ):
            return False
        collection = devices.get("collector")
        if not isinstance(collection, list):
            return False
        matches = [
            (index, device)
            for index, device in enumerate(collection)
            if _telemetry_identifier(device) == requested_id
        ]
        if len(matches) != 1:
            return False
        index, current = matches[0]
        if not isinstance(current, dict):
            return False
        current_generation = _local_receive_sequence(
            current.get(COLLECTOR_STATE_GENERATION_KEY)
        )
        if (
            current_generation is not _INVALID
            and current_generation >= request_generation
        ):
            return False

        merged = dict(current)
        for field in (
            "state",
            "stateChanging",
            "stateChangingTo",
            "onlineStatus",
            "isOnline",
        ):
            merged.pop(field, None)
        for field in ("name", "displayName", "version"):
            if field in detail:
                merged[field] = detail[field]
        if online:
            merged[COLLECTOR_STATE_KEY] = state
        merged[COLLECTOR_STATE_CHANGING_KEY] = changing
        merged[COLLECTOR_STATE_CHANGING_TO_KEY] = changing_to
        merged[COLLECTOR_ONLINE_KEY] = online
        merged[COLLECTOR_STATE_GENERATION_KEY] = request_generation
        merged[COLLECTOR_MQTT_BOUNDARY_KEY] = mqtt_boundary
        collection[index] = merged
        return True

    def _apply_current_collector_detail(
        self,
        device_id: str,
        detail: Any,
        generation: int,
    ) -> bool:
        """Apply one collector detail response to current data and notify."""
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        if not isinstance(devices, dict):
            return False
        collection = devices.get("collector")
        if not isinstance(collection, list):
            return False

        next_data = dict(data)
        next_devices = dict(devices)
        next_devices["collector"] = [
            dict(device) for device in collection if isinstance(device, dict)
        ]
        next_data["devices"] = next_devices
        if not self._apply_collector_detail(
            next_devices,
            device_id,
            detail,
            generation,
            self._mqtt_receive_sequence,
        ):
            return False
        self._publish_partial_update(next_data)
        return True

    async def _async_read_collector_detail(
        self,
        device_id: str,
    ) -> tuple[int, dict[str, Any]]:
        """Run one tracked collector read in the shared bounded REST pool."""
        if not self._reconciliation_enabled:
            raise GritHubApiError("Collector state reads are unavailable")
        async with self._rfid_read_semaphore:
            if not self._reconciliation_enabled:
                raise GritHubApiError("Collector state reads are unavailable")
            if len(self._rfid_read_tasks) >= _MAX_RFID_READ_TASKS:
                raise GritHubApiError("Individual state request limit reached")
            if self._collector_state_request_sequence >= _MAX_SOURCE_SEQUENCE:
                raise GritHubApiError("Collector state generation limit reached")
            self._collector_state_request_sequence += 1
            request_generation = self._collector_state_request_sequence
            task = asyncio.create_task(self.api.get_collector_device(device_id))
            self._rfid_read_tasks.add(task)
            try:
                detail = await task
            finally:
                self._rfid_read_tasks.discard(task)
            return request_generation, detail

    async def _async_refresh_collector_states(self, devices: Any) -> bool:
        """Refresh at most 64 collectors using the shared concurrency bound."""
        if not isinstance(devices, dict):
            return False
        collection = devices.get("collector")
        if not isinstance(collection, list):
            return False

        identifiers = [_telemetry_identifier(device) for device in collection]
        counts = Counter(
            identifier for identifier in identifiers if identifier is not None
        )
        incomplete = any(identifier is None for identifier in identifiers) or any(
            count != 1 for count in counts.values()
        )
        targets = list(dict.fromkeys(
            identifier
            for identifier in identifiers
            if identifier is not None and counts[identifier] == 1
        ))
        truncated = len(targets) > _MAX_COLLECTOR_STATE_TARGETS
        targets = targets[:_MAX_COLLECTOR_STATE_TARGETS]
        if not targets:
            return not incomplete and not truncated

        # A stream gap can hide a change. Keep previously online targets
        # pending through partial responses and the batch timeout.
        self._pending_details.update(
            ("collector", _telemetry_identifier(row)) for row in collection
            if isinstance(row, dict) and row.get(COLLECTOR_ONLINE_KEY) is True
            and _telemetry_identifier(row) in targets
        )

        async def read_one(device_id: str) -> bool:
            try:
                generation, detail = await self._async_read_collector_detail(
                    device_id
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                return False
            applied = self._apply_collector_detail(
                devices,
                device_id,
                detail,
                generation,
                self._mqtt_receive_sequence,
            )
            if applied:
                self._pending_details.discard(("collector", device_id))
            return applied

        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(read_one(device_id) for device_id in targets)),
                timeout=_COLLECTOR_STATE_REFRESH_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return False
        return not incomplete and not truncated and all(results)

    def _collector_confirmation_outcome(
        self,
        device_id: str,
        expected: bool,
        after_generation: int,
    ) -> bool | None:
        """Classify one newer collector observation, or request another read."""
        state, changing, changing_to, online, generation = (
            self._collector_state_observation(device_id)
        )
        if generation <= after_generation:
            return None
        if online is not True:
            return False
        if changing is True:
            return None if changing_to is expected else False
        if changing is not False:
            return False
        return state is expected

    async def async_confirm_collector_state(
        self,
        device_id: Any,
        expected: bool,
        *,
        after_generation: int,
        timeout: float,
    ) -> bool:
        """Confirm a collector from newer settled individual REST detail."""
        normalized_id = _normalize_identifier(device_id)
        if (
            normalized_id is None
            or not isinstance(expected, bool)
            or _local_receive_sequence(after_generation) is _INVALID
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= _MAX_CONFIRM_TIMEOUT
            or not self._reconciliation_enabled
        ):
            return False

        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + float(timeout)
            for attempt in range(_MAX_COLLECTOR_CONFIRM_ATTEMPTS):
                outcome = self._collector_confirmation_outcome(
                    normalized_id,
                    expected,
                    after_generation,
                )
                if outcome is not None:
                    return outcome

                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                generation, detail = await asyncio.wait_for(
                    self._async_read_collector_detail(normalized_id),
                    timeout=remaining,
                )
                applied = self._apply_current_collector_detail(
                    normalized_id,
                    detail,
                    generation,
                )
                outcome = self._collector_confirmation_outcome(
                    normalized_id,
                    expected,
                    after_generation,
                )
                if outcome is not None:
                    return outcome
                if not applied or attempt + 1 >= _MAX_COLLECTOR_CONFIRM_ATTEMPTS:
                    return False

                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                await asyncio.sleep(min(_COLLECTOR_CONFIRM_INTERVAL, remaining))
            return False
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, GritHubApiError):
            return False
        except Exception:
            _LOGGER.warning("GRIT collector state confirmation failed")
            return False

    def trigger_lock_state(self, device: dict[str, Any]) -> bool | None:
        """Display individual reports independently of shop consensus."""
        identifier = _telemetry_identifier(device)
        report = self._trigger_lock_reports.get(identifier) if identifier else None
        if report is not None:
            return report.locked
        value = device.get("gritLockState")
        return value if isinstance(value, bool) else None

    def _rest_gritlock_participants(
        self,
        devices: Any | None = None,
        *,
        reporters: frozenset[str] = frozenset(),
    ) -> tuple[frozenset[str], bool]:
        """Return bounded participants and whether REST metadata is usable."""
        if devices is None:
            data = self.data if isinstance(self.data, dict) else {}
            devices = data.get("devices")
        if not isinstance(devices, dict):
            return frozenset(), False
        triggers = devices.get("trigger")
        if not isinstance(triggers, list):
            return frozenset(), False

        identifiers: list[str] = []
        complete = True
        offline = set()
        for trigger in triggers:
            if not isinstance(trigger, dict):
                complete = False
                continue
            enabled = trigger.get("gritLockEnabled", _INVALID)
            if not isinstance(enabled, bool):
                complete = False
                continue
            if not enabled:
                continue
            identifier = _telemetry_identifier(trigger)
            if identifier is None:
                complete = False
                continue
            identifiers.append(identifier)
            if trigger.get("onlineStatus") is False:
                offline.add(identifier)
            if len(identifiers) > _MAX_GRITLOCK_OBSERVATIONS:
                complete = False
                break

        counts = Counter(identifiers)
        unique: list[str] = []
        for identifier in identifiers:
            if counts[identifier] != 1:
                complete = False
                continue
            if identifier not in unique:
                unique.append(identifier)
        if len(unique) > _MAX_GRITLOCK_OBSERVATIONS:
            complete = False
            unique = unique[:_MAX_GRITLOCK_OBSERVATIONS]
        # An empty REST set cannot identify startup participants. Treat it as
        # unavailable so current-connection status reporters can provide the
        # bounded startup fallback instead of remaining Unknown.
        # A known enabled fleet with nobody online is distinct from missing
        # metadata. Never fall back to an unrelated reporter in that case.
        participants = frozenset(unique) - offline
        if participants:
            # A returning enabled Trigger can report before the next Hub poll.
            # Include its fresh evidence so a conflict cannot look unanimous.
            participants |= reporters.intersection(offline)
        return participants, bool(unique) and complete

    def _expire_offline_reports(
        self, triggers: list[dict[str, Any]], before_poll: int
    ) -> None:
        """Do not reuse pre-offline reports when a Trigger rejoins."""
        offline = {
            _telemetry_identifier(trigger) for trigger in triggers
            if trigger.get("onlineStatus") is False
        }
        if not offline:
            return
        burst = self._gritlock_live_burst
        if burst is not None:
            remaining = {
                tid: obs for tid, obs in burst.observations.items()
                if tid not in offline or obs.receive_sequence > before_poll
            }
            if len(remaining) != len(burst.observations):
                # Retire the stale burst without modifying its evidence.
                # The refresh schedules settlement for remaining reporters.
                self._cancel_gritlock_settle_task()
                self._gritlock_live_burst = (
                    replace(burst, observations=remaining) if remaining else None
                )
        startup = self._gritlock_startup_snapshot
        if startup is not None:
            for tid in startup.observations.keys() & offline:
                if startup.observations[tid][1] <= before_poll:
                    del startup.observations[tid]
            if not startup.observations:
                startup.last_received_monotonic = None

    def _cancel_gritlock_settle_task(self) -> None:
        """Cancel the one bounded live-burst settlement task."""
        task = self._gritlock_settle_task
        self._gritlock_settle_task = None
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def _reset_gritlock_mqtt_state(self) -> None:
        """Discard continuous MQTT evidence and authoritative state."""
        self._cancel_gritlock_settle_task()
        self._gritlock_live_burst = None
        self._trigger_lock_reports.clear()
        self._live_trigger_locks.clear()
        self._gritlock_status_snapshot.clear()
        self._gritlock_state_observation = None

    def _publish_gritlock_state_observation(
        self,
        state: bool | None,
        *,
        connection_generation: int,
        first_receive_sequence: int,
        last_receive_sequence: int,
        source: str,
        participants: frozenset[str],
    ) -> bool:
        """Publish one bounded immutable observation and notify once."""
        if (
            connection_generation != self._mqtt_connection_generation
            or not self._mqtt_connected
            or _local_receive_sequence(first_receive_sequence) is _INVALID
            or _local_receive_sequence(last_receive_sequence) is _INVALID
            or first_receive_sequence <= 0
            or first_receive_sequence > last_receive_sequence
            or last_receive_sequence > self._mqtt_receive_sequence
            or not participants
            or len(participants) > _MAX_GRITLOCK_OBSERVATIONS
            or source
            not in {
                _GRITLOCK_SOURCE_STARTUP,
                _GRITLOCK_SOURCE_STATUS,
                _GRITLOCK_SOURCE_LIVE,
                _GRITLOCK_SOURCE_DISAGREEMENT,
            }
            or (
                source == _GRITLOCK_SOURCE_DISAGREEMENT
                and state is not None
            )
            or (
                source != _GRITLOCK_SOURCE_DISAGREEMENT
                and not isinstance(state, bool)
            )
        ):
            return False

        self._gritlock_state_observation = _GritlockStateObservation(
            state=state,
            connection_generation=connection_generation,
            first_receive_sequence=first_receive_sequence,
            last_receive_sequence=last_receive_sequence,
            source=source,
            participants=participants,
        )
        self.async_update_listeners()
        self._wake_mqtt_state_waiters()
        return True

    def _evaluate_gritlock_burst(
        self,
        burst: _GritlockBurst,
    ) -> tuple[bool | None, frozenset[str], bool]:
        """Return state, participants, and explicit disagreement."""
        if burst.overflowed or not burst.observations:
            return None, frozenset(), False
        explicit_participants = frozenset(
            trigger_id
            for trigger_id, observation in burst.observations.items()
            if observation.explicitly_participating
        )
        rest_participants, rest_usable = self._rest_gritlock_participants(
            reporters=frozenset(burst.observations)
        )
        if rest_usable:
            if not rest_participants:
                return None, frozenset(), False
            observed_triggers = frozenset(burst.observations)
            # Require device evidence from every REST-participating trigger to
            # settle a system GRITLock state from live observations.
            if not rest_participants.issubset(observed_triggers):
                return None, frozenset(), False
            participants = rest_participants
        else:
            data = self.data if isinstance(self.data, dict) else {}
            devices = data.get("devices")
            triggers = (
                devices.get("trigger") if isinstance(devices, dict) else None
            )
            # Empty trigger inventory (failed poll wiped the collection) must
            # never confirm LIVE from a partial observation map (AC1).
            if isinstance(triggers, list) and len(triggers) == 0:
                return None, frozenset(), False
            participants = explicit_participants or frozenset(
                burst.observations
            )
        if not participants:
            return None, frozenset(), False
        states = {
            burst.observations[trigger_id].locked
            for trigger_id in participants
        }
        if len(states) == 1:
            return next(iter(states)), participants, False
        return None, participants, True

    def _settle_gritlock_burst(
        self,
        burst: _GritlockBurst,
        *,
        force: bool = False,
        now: float | None = None,
    ) -> bool:
        """Settle one continuous live burst without retaining a result map."""
        if (
            self._gritlock_live_burst is not burst
            or burst.connection_generation
            != self._mqtt_connection_generation
            or not self._mqtt_connected
        ):
            return False
        current_time = time.monotonic() if now is None else now
        last_received = burst.last_received_monotonic
        if (
            not force
            and (
                last_received is None
                or current_time - last_received < _GRITLOCK_SETTLE_TIME
            )
        ):
            return False

        # Read carried evidence only after the quiet window. A Hub poll can
        # supersede any of these readings while the final report settles.
        carried = self._disagreeing_gritlock_reports(burst)
        if carried is not None:
            # The newest report can itself have been superseded. Never
            # merge the raw burst back over validated participant readings.
            if not burst.observations.keys() & carried.keys():
                return False
            burst = replace(burst, observations=carried)
        state, participants, disagreement = self._evaluate_gritlock_burst(
            burst
        )
        # Incomplete against a usable REST participant set: keep the burst so
        # later gl-d frames can complete confirmation (AC1). Clearing here
        # discarded in-flight evidence and allowed a later singleton burst to
        # confirm a subset.
        if (
            not participants
            and not disagreement
            and not burst.overflowed
        ):
            rest_participants, rest_usable = self._rest_gritlock_participants()
            if rest_usable and rest_participants:
                if not force:
                    # A command may span two settled groups after recovery.
                    self._wake_mqtt_state_waiters()
                    return False
                self._gritlock_live_burst = None
                self._cancel_gritlock_settle_task()
                return False

        self._gritlock_live_burst = None
        self._cancel_gritlock_settle_task()
        if not participants:
            return False
        sequences = [
            burst.observations[trigger_id].receive_sequence
            for trigger_id in participants
        ]
        return self._publish_gritlock_state_observation(
            state if isinstance(state, bool) else None,
            connection_generation=burst.connection_generation,
            first_receive_sequence=min(sequences),
            last_receive_sequence=max(sequences),
            source=(
                _GRITLOCK_SOURCE_DISAGREEMENT
                if disagreement
                else _GRITLOCK_SOURCE_LIVE
            ),
            participants=participants,
        )

    async def _async_settle_gritlock_burst(
        self,
        burst: _GritlockBurst,
    ) -> None:
        """Naturally settle the active continuous live burst after quiet."""
        try:
            while self._gritlock_live_burst is burst:
                if (
                    burst.connection_generation
                    != self._mqtt_connection_generation
                    or not self._mqtt_connected
                    or burst.last_received_monotonic is None
                ):
                    return
                remaining = _GRITLOCK_SETTLE_TIME - (
                    time.monotonic() - burst.last_received_monotonic
                )
                if remaining > 0:
                    await asyncio.sleep(remaining)
                    continue
                if self._settle_gritlock_burst(burst):
                    return
                # Incomplete against REST participants: leave the burst open.
                # A later gl-d restarts this settle task via
                # _ensure_gritlock_settle_task.
                return
        finally:
            if self._gritlock_settle_task is asyncio.current_task():
                self._gritlock_settle_task = None

    def _ensure_gritlock_settle_task(
        self,
        burst: _GritlockBurst,
    ) -> None:
        """Ensure at most one continuous live-burst task is active."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        task = self._gritlock_settle_task
        if task is not None and not task.done():
            if self._gritlock_live_burst is burst:
                return
            task.cancel()
        self._gritlock_settle_task = asyncio.create_task(
            self._async_settle_gritlock_burst(burst)
        )

    def _clear_startup_hydration(
        self,
        session: _StartupHydration | None = None,
    ) -> None:
        """Invalidate one gate startup pass and release bounded waiters."""
        current = self._startup_hydration
        if current is None or (session is not None and current is not session):
            return
        self._startup_hydration = None
        for event in current.response_events.values():
            event.set()

    def _record_startup_hydration(
        self,
        device_type: str,
        device_id: str,
        root_message_type: str,
        payload: dict[str, Any],
        updates: dict[str, Any] | None,
        receive_sequence: int,
    ) -> tuple[bool, bool]:
        """Accept one gate response causally bounded by its REST request."""
        session = self._startup_hydration
        target = (device_type, device_id)
        if (
            session is None
            or session.connection_generation
            != self._mqtt_connection_generation
            or receive_sequence <= session.after_sequence
            or target not in session.requested_targets
            or device_type != "gate"
            or root_message_type not in _GATE_STARTUP_RESPONSE_TYPES
            or not isinstance(updates, dict)
            or ("open" not in updates and "position" not in updates)
        ):
            return False, False

        session.observed_targets.add(target)
        event = session.response_events.get(target)
        if event is not None:
            event.set()
        return True, False

    async def _async_wait_startup_response(
        self,
        session: _StartupHydration,
        target: tuple[str, str],
    ) -> bool:
        """Wait for one exact gate response without retaining raw payload."""
        if target in session.observed_targets:
            return True
        event = session.response_events.get(target)
        if event is None:
            return False
        try:
            await asyncio.wait_for(
                event.wait(),
                timeout=_RECONCILIATION_RESPONSE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return False
        return (
            self._startup_hydration is session
            and self._reconciliation_enabled
            and self._mqtt_connected
            and self._mqtt_connection_generation
            == session.connection_generation
            and target in session.observed_targets
        )

    def _gritlock_startup_participants(
        self,
    ) -> tuple[
        frozenset[str],
        bool,
        frozenset[str],
        bool,
    ]:
        """Return REST participants and bounded fallback candidates."""
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        rest_participants, rest_usable = self._rest_gritlock_participants(
            devices
        )
        triggers = (
            devices.get("trigger") if isinstance(devices, dict) else None
        )
        if not isinstance(triggers, list):
            return rest_participants, rest_usable, frozenset(), False

        identifiers = [_telemetry_identifier(trigger) for trigger in triggers]
        counts = Counter(
            identifier for identifier in identifiers if identifier is not None
        )
        candidates = [
            identifier
            for identifier in identifiers
            if identifier is not None and counts[identifier] == 1
        ]
        fallback_usable = (
            bool(candidates)
            and len(candidates) <= _MAX_GRITLOCK_OBSERVATIONS
        )
        return (
            rest_participants,
            rest_usable,
            frozenset(candidates) if fallback_usable else frozenset(),
            fallback_usable,
        )

    def _begin_gritlock_startup_snapshot(
        self, *, retry: bool = False
    ) -> asyncio.Task[None] | None:
        """Open a bounded passive window; a retry cannot replace existing evidence."""
        if retry and (
            self._gritlock_startup_snapshot is not None
            or self._gritlock_state_observation is not None
            or self._gritlock_live_burst is not None
        ):
            return None
        self._clear_gritlock_startup_snapshot()
        if not self._reconciliation_enabled or not self._mqtt_connected:
            return
        (
            rest_participants,
            rest_usable,
            fallback_candidates,
            fallback_usable,
        ) = self._gritlock_startup_participants()
        if retry and not (rest_participants or fallback_candidates):
            return None
        snapshot = _GritlockStartupSnapshot(
            connection_generation=self._mqtt_connection_generation,
            after_sequence=self._mqtt_receive_sequence,
            rest_participants=rest_participants,
            rest_participants_usable=rest_usable,
            fallback_candidates=fallback_candidates,
            fallback_usable=fallback_usable,
            observations={},
            updated=asyncio.Event(),
            deadline_monotonic=(
                time.monotonic() + (
                    _GRITLOCK_STARTUP_RETRY_WINDOW if retry else _GRITLOCK_STARTUP_WINDOW
                )
            ),
        )
        self._gritlock_startup_snapshot = snapshot
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._gritlock_startup_task = asyncio.create_task(
            self._async_collect_gritlock_startup(snapshot, retry=retry)
        )
        return self._gritlock_startup_task

    def _clear_gritlock_startup_snapshot(
        self,
        snapshot: _GritlockStartupSnapshot | None = None,
    ) -> None:
        """Invalidate current-connection status evidence and its task."""
        current = self._gritlock_startup_snapshot
        if current is None or (
            snapshot is not None and current is not snapshot
        ):
            return
        self._gritlock_startup_snapshot = None
        current.updated.set()
        task = self._gritlock_startup_task
        self._gritlock_startup_task = None
        if task is None or task.done():
            return
        try:
            active_task = asyncio.current_task()
        except RuntimeError:
            active_task = None
        if task is not active_task:
            task.cancel()

    def _settle_gritlock_startup_snapshot(
        self,
        snapshot: _GritlockStartupSnapshot,
        *,
        now: float | None = None,
    ) -> bool:
        """Publish one complete exact startup consensus at a safe boundary."""
        if (
            self._gritlock_startup_snapshot is not snapshot
            or snapshot.connection_generation
            != self._mqtt_connection_generation
            or not self._mqtt_connected
            or snapshot.overflowed
        ):
            return False

        current_time = time.monotonic() if now is None else now
        if (
            not snapshot.observations
            or snapshot.last_received_monotonic is None
            or current_time - snapshot.last_received_monotonic
            < _GRITLOCK_STARTUP_QUIET_TIME
        ):
            return False

        current, usable = self._rest_gritlock_participants(
            reporters=frozenset(snapshot.observations)
        )
        if usable and not current:
            # Wait for another report or the deadline, not a zero-delay retry.
            snapshot.last_received_monotonic = None
            return False
        if usable and current.issubset(snapshot.observations):
            participants = current
        elif snapshot.fallback_usable:
            participants = frozenset(snapshot.observations)
        else:
            return False

        states = {
            snapshot.observations[trigger_id][0]
            for trigger_id in participants
        }
        sequences = [
            snapshot.observations[trigger_id][1]
            for trigger_id in participants
        ]
        state = next(iter(states)) if len(states) == 1 else None
        self._gritlock_startup_snapshot = None
        snapshot.updated.set()
        return self._publish_gritlock_state_observation(
            state,
            connection_generation=snapshot.connection_generation,
            first_receive_sequence=min(sequences),
            last_receive_sequence=max(sequences),
            source=(
                _GRITLOCK_SOURCE_STARTUP
                if isinstance(state, bool)
                else _GRITLOCK_SOURCE_DISAGREEMENT
            ),
            participants=participants,
        )

    def _record_gritlock_startup_observation(
        self,
        device_id: str,
        root_message_type: str,
        payload: dict[str, Any],
        receive_sequence: int,
    ) -> bool:
        """Retain one strict scalar status for the active connection only."""
        snapshot = self._gritlock_startup_snapshot
        if (
            snapshot is None
            or snapshot.connection_generation
            != self._mqtt_connection_generation
            or receive_sequence <= snapshot.after_sequence
            or root_message_type not in _GRITLOCK_STARTUP_RESPONSE_TYPES
        ):
            return False

        locked = _strict_binary_bool(payload.get("gls", _INVALID))
        if locked is _INVALID:
            return False
        if device_id not in snapshot.rest_participants and (
            not snapshot.fallback_usable
            or device_id not in snapshot.fallback_candidates
        ):
            return False

        if (
            device_id not in snapshot.observations
            and len(snapshot.observations) >= _MAX_GRITLOCK_OBSERVATIONS
        ):
            snapshot.overflowed = True
            snapshot.updated.set()
            self._clear_gritlock_startup_snapshot(snapshot)
            return False

        snapshot.observations[device_id] = (locked, receive_sequence)
        snapshot.last_received_monotonic = time.monotonic()
        self._trigger_lock_reports[device_id] = _GritlockObservation(
            explicitly_participating=None,
            locked=locked,
            receive_sequence=receive_sequence,
            received_monotonic=snapshot.last_received_monotonic,
        )
        snapshot.updated.set()
        return True

    async def _async_collect_gritlock_startup(
        self,
        snapshot: _GritlockStartupSnapshot,
        *, retry: bool = False,
    ) -> None:
        """Quiet-settle fallback evidence or expire the bounded window."""
        active_task = asyncio.current_task()
        timed_out = False
        try:
            while (
                self._gritlock_startup_snapshot is snapshot
                and self._reconciliation_enabled
                and self._mqtt_connected
                and snapshot.connection_generation
                == self._mqtt_connection_generation
            ):
                snapshot.updated.clear()
                current_time = time.monotonic()
                if self._settle_gritlock_startup_snapshot(
                    snapshot,
                    now=current_time,
                ):
                    return
                if snapshot.overflowed:
                    return
                remaining = snapshot.deadline_monotonic - current_time
                if remaining <= 0:
                    timed_out = True
                    return
                wait_timeout = remaining
                if snapshot.last_received_monotonic is not None:
                    quiet_remaining = _GRITLOCK_STARTUP_QUIET_TIME - (
                        current_time - snapshot.last_received_monotonic
                    )
                    wait_timeout = min(
                        wait_timeout,
                        max(0.0, quiet_remaining),
                    )
                try:
                    await asyncio.wait_for(
                        snapshot.updated.wait(),
                        timeout=wait_timeout,
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            if self._gritlock_startup_snapshot is snapshot:
                self._gritlock_startup_snapshot = None
            if self._gritlock_startup_task is active_task:
                self._gritlock_startup_task = None
            if (
                timed_out
                and not retry
                and self._reconciliation_enabled
                and self._mqtt_connected
                and snapshot.connection_generation
                == self._mqtt_connection_generation
                and self.gritlock_state is None
            ):
                if snapshot.rest_participants or snapshot.fallback_candidates:
                    self._schedule_startup_request_retry(lock_needed=True)
                self._defer_gritlock_startup_warning(snapshot.connection_generation)

    def _cancel_gritlock_startup_warning(self) -> None:
        if self._gritlock_warning_timer is not None:
            self._gritlock_warning_timer.cancel()
            self._gritlock_warning_timer = None
        self._gritlock_warning_due = False
        self._gritlock_warning_settle_waited = False

    def _emit_due_gritlock_startup_warning(self) -> None:
        """Do not diagnose incomplete startup before the real retry finishes."""
        if (
            not self._gritlock_warning_due
            or self._startup_request_retry is not None
            or self._startup_retry_inflight
            or self._gritlock_warning_timer is not None
        ):
            return
        if not self._reconciliation_enabled or not self._mqtt_connected or self.gritlock_state is not None:
            self._gritlock_warning_due = False
            return
        live_settle = self._gritlock_settle_task
        if (
            live_settle is not None and not live_settle.done()
            and not self._gritlock_warning_settle_waited
        ):
            # Live evidence can invalidate the passive collector before the live
            # consensus settles. Give that existing task one bounded opportunity;
            # do not restart the grace if further frames keep arriving.
            self._gritlock_warning_settle_waited = True
            generation = self._mqtt_connection_generation

            def after_settle_grace() -> None:
                if self._mqtt_connection_generation != generation:
                    return
                self._gritlock_warning_timer = None
                self._emit_due_gritlock_startup_warning()

            self._gritlock_warning_timer = asyncio.get_running_loop().call_later(
                _STARTUP_LOCK_SETTLE_GRACE, after_settle_grace
            )
            return
        self._gritlock_warning_due = False
        self._warn_incomplete_startup("GRITLock startup state hydration was incomplete")

    def _defer_gritlock_startup_warning(self, generation: int) -> None:
        """Give ordinary late status recovery a bounded diagnostic grace period."""
        self._cancel_gritlock_startup_warning()

        def warn_if_still_unknown() -> None:
            if self._mqtt_connection_generation != generation:
                return
            self._gritlock_warning_timer = None
            self._gritlock_warning_due = True
            self._emit_due_gritlock_startup_warning()

        if _STARTUP_LOCK_WARNING_GRACE <= 0:
            warn_if_still_unknown()
        else:
            self._gritlock_warning_timer = asyncio.get_running_loop().call_later(
                _STARTUP_LOCK_WARNING_GRACE, warn_if_still_unknown
            )

    def _warn_incomplete_startup(self, message: str, detail: str = "") -> None:
        """Keep the latest summary per warning across a short reconnect burst."""
        now = time.monotonic()
        previous = self._startup_warnings.get(message)
        if (
            previous
            and previous[0] == detail
            and now - previous[1] < _STARTUP_WARNING_INTERVAL
        ):
            return
        self._startup_warnings[message] = (detail, now)
        if detail:
            _LOGGER.warning("%s (%s)", message, detail)
        else:
            _LOGGER.warning(message)

    def set_mqtt_connected(self, connected: bool) -> bool:
        """Update broker state on the event loop and notify once per change."""
        if not isinstance(connected, bool):
            raise TypeError("MQTT connection state must be a boolean")
        if self._mqtt_connected == connected:
            return False
        self._mqtt_connection_generation += 1
        self._mqtt_connected = connected
        if connected:
            self._begin_gritlock_startup_snapshot()
        else:
            self.cancel_state_reconciliation()
            self.display_snapshots.clear()
            self._cancel_rfid_event_refreshes()
            self._reset_gritlock_mqtt_state()
            self._tool_snapshot.clear()
            self._unresolved_power.clear()
            if self.data:
                for trigger in self.data.get("devices", {}).get("trigger", []):
                    trigger.pop("gritLockState", None)
                    trigger.get(MQTT_STATE_KEY, {}).pop("state", None)
                    trigger.pop("state", None)
            self._wake_mqtt_state_waiters()
        self.async_update_listeners()
        return True

    def _wake_mqtt_state_waiters(self) -> None:
        """Wake bounded state waiters without retaining message details."""
        for waiter in tuple(self._mqtt_state_waiters):
            if not waiter.done():
                waiter.set_result(None)

    def _gate_state_received(self, key: str) -> None:
        """Log only the first usable state after an incomplete pass."""
        target = ("gate", key)
        self._missing_gates.discard(target)
        label = self._pending_gate_logs.pop(target, None)
        if label:
            _LOGGER.info("GRIT gate state recovered (%s)", label)

    def _schedule_startup_request_retry(
        self, *, device_failed: bool = False, lock_needed: bool = False
    ) -> bool:
        """Schedule at most one full read retry per MQTT generation without blocking refresh."""
        if not self._reconciliation_enabled or not self._mqtt_connected:
            return False
        generation = self._mqtt_connection_generation
        if self._startup_retry_generation == generation:
            if self._startup_request_retry is None:
                return False
            self._startup_retry_device_failed |= device_failed
            self._startup_retry_lock_needed |= lock_needed
            if self._gate_retry:
                self._gate_retry.cancel()
                self._gate_retry = None
            return True
        if self._gate_retry:
            self._gate_retry.cancel()
            self._gate_retry = None
        self._startup_retry_generation = generation
        self._startup_retry_device_failed = device_failed
        self._startup_retry_lock_needed = lock_needed

        def retry() -> None:
            if self._mqtt_connection_generation != generation:
                return
            self._startup_request_retry = None
            # A provisional aggregate boolean can be invalidated by a late participant.
            # Once lock hydration timed out, always run the one latched passive retry.
            needed = self._startup_retry_device_failed or self._startup_retry_lock_needed
            self._startup_retry_device_failed = False
            self._startup_retry_lock_hydration = self._startup_retry_lock_needed
            self._startup_retry_lock_needed = False
            if self._reconciliation_enabled and self._mqtt_connected:
                if needed:
                    self._startup_retry_inflight = True
                    self.start_state_reconciliation(startup_retry=True)
                elif self._missing_gates:
                    # Keep the gate-only scope, but preserve the startup retry
                    # identity if this request queues behind an ordinary pass.
                    self._startup_retry_inflight = True
                    self.start_state_reconciliation(retry_gates=True, startup_retry=True)
            self._emit_due_gritlock_startup_warning()

        self._startup_request_retry = asyncio.get_running_loop().call_later(
            _STARTUP_REQUEST_RETRY_DELAY, retry
        )
        return True

    def _complete_startup_retry(
        self, generation: int, lock_task: asyncio.Task[None] | None
    ) -> None:
        """Complete the diagnostic only after both passive readback paths finish."""
        if (
            not self._reconciliation_enabled or not self._mqtt_connected
            or self._mqtt_connection_generation != generation
        ):
            return
        if lock_task is not None and not lock_task.done():
            # Keep passive lock hydration independently owned. An open observation
            # window is not REST work and must not block a manual telemetry refresh.
            def finished(task: asyncio.Task[None]) -> None:
                if not task.cancelled():
                    task.exception()  # Retrieve unexpected collector failures.
                self._complete_startup_retry(generation, None)

            lock_task.add_done_callback(finished)
            return
        if lock_task is not None and not lock_task.cancelled():
            lock_task.exception()
        self._startup_retry_inflight = False
        self._emit_due_gritlock_startup_warning()

    def _retry_missing_gates(self) -> None:
        self._gate_retry = None
        if self._missing_gates:
            self.start_state_reconciliation(retry_gates=True)

    def start_state_reconciliation(
        self, *, retry_gates: bool = False, startup: bool = False,
        startup_retry: bool = False,
    ) -> bool:
        """Start or coalesce reconciliation; only broker startup gets a grace retry."""
        if not self._reconciliation_enabled or not self._mqtt_connected:
            return False
        task = self._reconciliation_task
        if task is not None and not task.done():
            self._reconcile_again = True
            self._reconcile_again_startup |= startup
            self._reconcile_again_startup_retry |= startup_retry
            return False
        if self._gate_retry:
            self._gate_retry.cancel()
            self._gate_retry = None
        self._reconcile_again = False
        self._reconcile_again_startup = False
        self._reconcile_again_startup_retry = False
        task = asyncio.create_task(
            self._async_reconciliation_loop(
                retry_gates, startup=startup, startup_retry=startup_retry
            )
        )
        self._reconciliation_task = task
        # A task cancelled before its first instruction never executes finally.
        task.add_done_callback(self._finish_reconciliation_task)
        return True

    def cancel_state_reconciliation(self) -> None:
        """Cancel any in-flight telemetry reconciliation pass."""
        if self._gate_retry:
            self._gate_retry.cancel()
            self._gate_retry = None
        self._missing_gates.clear()
        self._pending_gate_logs.clear()
        if self._startup_request_retry is not None:
            self._startup_request_retry.cancel()
            self._startup_request_retry = None
        self._startup_retry_device_failed = False
        self._startup_retry_lock_needed = False
        self._startup_retry_lock_hydration = False
        self._startup_retry_inflight = False
        self._cancel_gritlock_startup_warning()
        self._reconcile_again = False
        self._reconcile_again_startup = False
        self._reconcile_again_startup_retry = False
        self._clear_startup_hydration()
        self._clear_gritlock_startup_snapshot()
        task = self._reconciliation_task
        if task is not None and not task.done():
            task.cancel()

    async def async_stop_state_reconciliation(self) -> None:
        """Cancel and await telemetry work during unload or failed setup."""
        self._reconciliation_enabled = False
        tasks = list(self._meters.values())
        if self._event_task:
            tasks.append(self._event_task)
            self._event_task = None
        self._streaming = False
        self._meters.clear()
        self._idle_checks.clear()
        if self._update_task:
            tasks.append(self._update_task)
        if self._update_poll:
            self._update_poll.cancel()
            self._update_poll = None
        if self._daily_task:
            tasks.append(self._daily_task)
        for pending in tasks:
            pending.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        startup_task = self._gritlock_startup_task
        self.cancel_state_reconciliation()
        event_tasks = tuple(set(self._rfid_event_tasks.values()))
        self._cancel_rfid_event_refreshes()
        if event_tasks:
            await asyncio.gather(*event_tasks, return_exceptions=True)
        self._rfid_event_tasks.clear()
        self._rfid_event_in_flight.clear()
        self._rfid_event_trailing.clear()
        task = self._reconciliation_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if startup_task is not None:
            await asyncio.gather(startup_task, return_exceptions=True)
        telemetry_tasks = tuple(set(self._telemetry_request_tasks.values()))
        for telemetry_task in telemetry_tasks:
            if not telemetry_task.done():
                telemetry_task.cancel()
        if telemetry_tasks:
            await asyncio.gather(*telemetry_tasks, return_exceptions=True)
        self._telemetry_request_tasks.clear()
        self._telemetry_request_waiters.clear()
        rfid_tasks = tuple(self._rfid_read_tasks)
        for rfid_task in rfid_tasks:
            if not rfid_task.done():
                rfid_task.cancel()
        if rfid_tasks:
            await asyncio.gather(*rfid_tasks, return_exceptions=True)
        self._rfid_read_tasks.clear()
        settle_task = self._gritlock_settle_task
        self._reset_gritlock_mqtt_state()
        if settle_task is not None and not settle_task.done():
            await asyncio.gather(settle_task, return_exceptions=True)
        self._wake_mqtt_state_waiters()

    async def _async_reconciliation_loop(
        self, retry_gates: bool, *, startup: bool = False, startup_retry: bool = False
    ) -> None:
        current_task = asyncio.current_task()
        generation = self._mqtt_connection_generation
        incomplete = None
        lock_retry_task = None
        warn_missing_gates = False
        try:
            for _ in range(_RECONCILIATION_MAX_PASSES):
                if (
                    not self._reconciliation_enabled
                    or not self._mqtt_connected
                ):
                    break
                # A request queued before this task starts is covered by this pass.
                startup |= self._reconcile_again_startup
                startup_retry |= self._reconcile_again_startup_retry
                self._reconcile_again_startup = False
                self._reconcile_again_startup_retry = False
                if startup or (retry_gates and self._reconcile_again):
                    # A manual refresh queued before a gate-only pass starts
                    # needs a full read, not just the missing gates.
                    retry_gates = False
                self._reconcile_again = False
                # If a manual pass trails the real startup retry, preserve its
                # gate diagnostic eligibility while using the latest evidence.
                warn_missing_gates |= startup_retry
                lock_retry_task = None
                if startup_retry and self._startup_retry_lock_hydration:
                    self._startup_retry_lock_hydration = False
                    # A valid late /tel is existing startup readback evidence,
                    # but must not supersede already-established lock authority.
                    lock_retry_task = self._begin_gritlock_startup_snapshot(retry=True)
                incomplete = await self._async_request_device_telemetry(
                    retry_gates, warn_missing_gates=warn_missing_gates
                )
                if (not self._mqtt_connected or not self._reconciliation_enabled
                        or self._mqtt_connection_generation != generation):
                    return
                if startup_retry:
                    self._complete_startup_retry(generation, lock_retry_task)
                if not retry_gates and incomplete is None and self._startup_request_retry:
                    # A successful full refresh already retried the failed requests.
                    self._startup_retry_device_failed = False
                if not startup_retry and (
                    (startup and (incomplete or self._missing_gates)
                     and self._schedule_startup_request_retry(device_failed=bool(incomplete)))
                    or (incomplete and self._startup_request_retry is not None
                        and self._schedule_startup_request_retry(device_failed=True))
                    or (incomplete and self._reconcile_again_startup_retry)
                ):
                    # A manual pass runs promptly during startup grace, but a
                    # failed diagnostic is not final before the pending retry.
                    _LOGGER.debug("GRIT startup reconciliation pending retry")
                    incomplete = None
                retry_gates = False  # A queued manual refresh always covers all devices.
                startup = startup_retry = False
                if not self._reconcile_again:
                    break
            if incomplete:
                self._warn_incomplete_startup(
                    "GRIT device state reconciliation was incomplete", incomplete
                )
            # A bounded startup retry queued during the final pass must not be
            # discarded with ordinary repeat refreshes at the pass limit.
            self._reconcile_again = bool(
                self._reconcile_again_startup or self._reconcile_again_startup_retry
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            if startup_retry:
                self._complete_startup_retry(generation, lock_retry_task)
            _LOGGER.warning("GRIT device state reconciliation failed")
        finally:
            self._finish_reconciliation_task(current_task)

    def _finish_reconciliation_task(self, task: asyncio.Task | None) -> None:
        """Finalize only the owned task, including a pre-start cancellation."""
        if self._reconciliation_task is not task:
            return
        restart = (
            self._reconcile_again and self._reconciliation_enabled and self._mqtt_connected
        )
        restart_startup = self._reconcile_again_startup
        restart_retry = self._reconcile_again_startup_retry
        self._reconciliation_task = None
        self._reconcile_again = False
        self._reconcile_again_startup = False
        self._reconcile_again_startup_retry = False
        if restart:
            self.start_state_reconciliation(
                startup=restart_startup, startup_retry=restart_retry
            )
        elif (
            self._missing_gates and self._mqtt_connected and self._reconciliation_enabled
            and self._startup_request_retry is None
        ):
            self._gate_retry = asyncio.get_running_loop().call_later(
                _GATE_RETRY_INTERVAL, self._retry_missing_gates
            )

    @staticmethod
    def _snapshot_context(devices, kind, key):
        """Keep snapshots only for a unique online device of the same type."""
        rows = [r for r in devices.get(kind, []) if _telemetry_identifier(r) == key]
        if len(rows) != 1:
            return None
        row = rows[0]
        if row.get("onlineStatus") is False or row.get(MQTT_STATE_KEY, {}).get("online") is False:
            return None
        return (kind, row.get("controlType"))

    async def _async_request_device_telemetry(
        self, retry_gates: bool, *, warn_missing_gates: bool = False
    ) -> str | None:
        """Return a redacted summary of missing startup data, if any."""
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        if not isinstance(devices, dict):
            return "inventory unavailable"

        targets: list[tuple[str, str]] = []
        labels: dict[tuple[str, str], str] = {}
        inventory_incomplete = False
        expected_triggers = frozenset[str]()
        for device_type in _STARTUP_TELEMETRY_DEVICE_TYPES:
            collection = devices.get(device_type)
            if not isinstance(collection, list):
                continue
            if device_type == "airquality":
                collection = [row for row in collection if isinstance(row, dict)
                              and row.get("controlType") in {"inline", "ir", "rf"}]
            identifiers = [
                _telemetry_identifier(device) for device in collection
            ]
            counts = Counter(
                identifier
                for identifier in identifiers
                if identifier is not None
            )
            inventory_incomplete = inventory_incomplete or any(
                identifier is None for identifier in identifiers
            ) or any(count != 1 for count in counts.values())
            unique = [
                identifier
                for identifier in identifiers
                if identifier is not None and counts[identifier] == 1
            ]
            if device_type == "trigger":
                rest_participants, rest_usable = (
                    self._rest_gritlock_participants(devices)
                )
                expected_triggers = (
                    rest_participants
                    if rest_usable
                    else frozenset(unique)
                )
                unique = [
                    identifier
                    for identifier in unique
                    if identifier in expected_triggers
                ]
            targets.extend((device_type, identifier) for identifier in unique)
            # Use one-based Hub inventory order. Keep names and IDs out of logs.
            for number, identifier in enumerate(identifiers, 1):
                if identifier is not None:
                    labels[device_type, identifier] = f"{device_type} #{number}"

        truncated = len(targets) > _RECONCILIATION_MAX_TARGETS
        targets = targets[:_RECONCILIATION_MAX_TARGETS]
        gates = {target for target in targets if target[0] == "gate"}
        self._pending_gate_logs = {
            target: labels[target] for target in self._pending_gate_logs if target in gates
        }
        failed_requests = set()
        if retry_gates:
            self._missing_gates.intersection_update(gates)
            targets = [
                target for target in targets
                if target in self._missing_gates
                and self._snapshot_context(devices, *target) is not None
            ]
        else:
            self._missing_gates = gates
            for row in devices.get("gate", []):
                if isinstance(row, dict) and isinstance(row.get(MQTT_STATE_KEY, {}).get("open"), bool):
                    self._gate_state_received(_telemetry_identifier(row))
        response_targets = {
            target for target in targets if target[0] == "gate"
        }
        session = _StartupHydration(
            connection_generation=self._mqtt_connection_generation,
            after_sequence=self._mqtt_receive_sequence,
            requested_targets=set(),
            observed_targets=set(),
            response_events={
                target: asyncio.Event() for target in response_targets
            },
        )
        self._clear_startup_hydration()
        self._startup_hydration = session
        semaphore = asyncio.Semaphore(_RECONCILIATION_CONCURRENCY)

        # Only this pass's validated online snapshots count for display
        # recovery. They never satisfy MQTT waiters or confirm commands.
        async def read_display(kind, key):
            context = self._snapshot_context(devices, kind, key)
            if context is None:
                return
            try:
                async with semaphore:
                    snapshot = await self.api.get_display_snapshot(kind, key)
            except GritHubApiError:
                failed_requests.add((kind, key))
                return
            if (self._startup_hydration is session and self._mqtt_connected
                    and context == self._snapshot_context(self.data["devices"], kind, key)):
                self.display_snapshots[kind, key] = snapshot
                if kind == "gate" and isinstance(snapshot.get("open"), bool):
                    self._gate_state_received(key)
                self.async_update_listeners()

        async def request_one(
            device_type: str,
            device_id: str,
        ) -> bool:
            target = (device_type, device_id)
            try:
                async with semaphore:
                    if (
                        self._startup_hydration is not session
                        or not self._reconciliation_enabled
                        or not self._mqtt_connected
                        or self._mqtt_connection_generation
                        != session.connection_generation
                    ):
                        return False
                    session.requested_targets.add(target)
                    await self._async_request_target_telemetry(
                        device_type,
                        device_id,
                        cancel_if_unshared=True,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                failed_requests.add(target)
                return False
            if device_type in {"rfid", "trigger", "airquality"}:
                return True
            return await self._async_wait_startup_response(session, target)

        try:
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(request_one(*target) for target in targets),
                    *(read_display(*target) for target in targets
                      if target[0] in {"gate", "airquality"}),
                ),
                timeout=_RECONCILIATION_PASS_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return "telemetry pass timed out"
        finally:
            self._clear_startup_hydration(session)
        missing = []
        for target, ok in zip(targets, results):
            if target[0] != "gate":
                if not ok:
                    missing.append(labels[target])
                continue
            if target not in self._missing_gates:
                continue
            label = labels[target]
            self._pending_gate_logs[target] = label
            if retry_gates or warn_missing_gates or target in failed_requests:
                missing.append(label)
            else:
                _LOGGER.debug("GRIT gate state pending retry (%s)", label)
        if truncated:
            missing.append("target limit reached")
        if inventory_incomplete:
            missing.append("missing or duplicate inventory IDs")
        return ", ".join(missing) or None

    async def _async_request_target_telemetry(
        self,
        device_type: str,
        device_id: str,
        *,
        cancel_if_unshared: bool = False,
    ) -> None:
        """Coalesce one bounded telemetry request for a supported target."""
        key = (device_type, device_id)
        task = self._telemetry_request_tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(
                self.api.request_device_telemetry(device_type, device_id)
            )
            self._telemetry_request_tasks[key] = task

            def discard(completed: asyncio.Task[None]) -> None:
                # A shielded reader can finish after its last waiter unloads.
                if not completed.cancelled():
                    completed.exception()
                if self._telemetry_request_tasks.get(key) is completed:
                    self._telemetry_request_tasks.pop(key, None)

            task.add_done_callback(discard)
        self._telemetry_request_waiters[key] = (
            self._telemetry_request_waiters.get(key, 0) + 1
        )
        cancelled = False
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            remaining = self._telemetry_request_waiters.get(key, 1) - 1
            if remaining <= 0:
                self._telemetry_request_waiters.pop(key, None)
                should_cancel = (
                    cancel_if_unshared or not self._reconciliation_enabled
                )
                if cancelled and should_cancel and not task.done():
                    # A retry can arrive before the done callback runs.
                    if self._telemetry_request_tasks.get(key) is task:
                        self._telemetry_request_tasks.pop(key)
                    task.cancel()
            else:
                self._telemetry_request_waiters[key] = remaining

    def _mqtt_field_observation(
        self,
        device_type: str,
        device_id: str,
        field: str,
        after_sequence: int,
    ) -> Any:
        """Return a field only when MQTT observed it after the boundary."""
        data = self.data if isinstance(self.data, dict) else {}
        devices = data.get("devices")
        if not isinstance(devices, dict):
            return _INVALID
        collection = devices.get(device_type)
        if not isinstance(collection, list):
            return _INVALID
        matches = [
            device
            for device in collection
            if device_id in _device_identifiers(device)
        ]
        if len(matches) != 1:
            return _INVALID
        state = _sanitize_mqtt_state(matches[0].get(MQTT_STATE_KEY))
        if state is None:
            return _INVALID
        observations = state.get(_FIELD_OBSERVATIONS_KEY)
        if not isinstance(observations, dict):
            return _INVALID
        observed_sequence = _local_receive_sequence(observations.get(field))
        if (
            observed_sequence is _INVALID
            or observed_sequence <= after_sequence
        ):
            return _INVALID
        return state.get(field, _INVALID)

    async def async_confirm_device_state(
        self,
        device_type: str,
        device_id: Any,
        expected: bool,
        *,
        after_sequence: int,
        timeout: float,
    ) -> bool:
        """Require a newer matching MQTT observation after a device command."""
        field = _COMMAND_STATE_FIELDS.get(device_type)
        normalized_id = _normalize_identifier(device_id)
        if (
            field is None
            or normalized_id is None
            or not isinstance(expected, bool)
            or _local_receive_sequence(after_sequence) is _INVALID
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= _MAX_CONFIRM_TIMEOUT
        ):
            return False

        connection_generation = self._mqtt_connection_generation
        request_telemetry = device_type in _STARTUP_TELEMETRY_DEVICE_TYPES

        def confirmation_result() -> bool | None:
            observation = self._mqtt_field_observation(
                device_type,
                normalized_id,
                field,
                after_sequence,
            )
            if observation is expected:
                return True
            return None

        async def request_and_wait() -> bool:
            if (
                not self._reconciliation_enabled
                or not self._mqtt_connected
                or self._mqtt_connection_generation != connection_generation
            ):
                return False
            if request_telemetry:
                await self._async_request_target_telemetry(
                    device_type,
                    normalized_id,
                    cancel_if_unshared=device_type == "gate",
                )
            while (
                self._reconciliation_enabled
                and self._mqtt_connected
                and self._mqtt_connection_generation == connection_generation
            ):
                result = confirmation_result()
                if result is not None:
                    return result
                if len(self._mqtt_state_waiters) >= _MAX_MQTT_STATE_WAITERS:
                    return False
                waiter = asyncio.get_running_loop().create_future()
                self._mqtt_state_waiters.add(waiter)
                try:
                    result = confirmation_result()
                    if result is not None:
                        return result
                    await waiter
                finally:
                    self._mqtt_state_waiters.discard(waiter)
            return False

        try:
            return await asyncio.wait_for(request_and_wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False

    async def async_wait_for_gritlock_state(
        self,
        expected: bool,
        *,
        after_connection_generation: int,
        after_receive_sequence: int,
        timeout: float,
        trigger_id: str | None = None,
    ) -> bool:
        """Wait for one fresh live /gl-d observation on this connection."""
        if (
            not isinstance(expected, bool)
            or isinstance(after_connection_generation, bool)
            or not isinstance(after_connection_generation, int)
            or after_connection_generation <= 0
            or isinstance(after_receive_sequence, bool)
            or not isinstance(after_receive_sequence, int)
            or after_receive_sequence < 0
            or after_receive_sequence > self._mqtt_receive_sequence
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= _MAX_CONFIRM_TIMEOUT
            or not self._reconciliation_enabled
            or not self._mqtt_connected
            or self._mqtt_connection_generation
            != after_connection_generation
        ):
            return False

        def result() -> bool | None:
            if (
                not self._reconciliation_enabled
                or not self._mqtt_connected
                or self._mqtt_connection_generation
                != after_connection_generation
            ):
                return False
            if trigger_id is not None:
                report = self._live_trigger_locks.get(trigger_id)
                if report is None or report.receive_sequence <= after_receive_sequence:
                    return None
                return report.explicitly_participating is not False and report.locked is expected
            observation = self._gritlock_state_observation
            burst = self._gritlock_live_burst
            if (
                observation is not None
                and observation.source == _GRITLOCK_SOURCE_LIVE
                and observation.first_receive_sequence <= after_receive_sequence
                < observation.last_receive_sequence
                and observation.state is expected
                and burst is not None and not burst.overflowed
                and burst.last_received_monotonic is not None
                and time.monotonic() - burst.last_received_monotonic >= _GRITLOCK_SETTLE_TIME
            ):
                # Recovery used pre-command evidence. Confirm independently
                # only if every participant has since sent a fresh gl-d.
                participants, usable = self._rest_gritlock_participants()
                if usable and participants == observation.participants and all(
                    (report := self._live_trigger_locks.get(tid)) is not None
                    and report.receive_sequence > after_receive_sequence
                    and report.locked is expected
                    and self._trigger_lock_reports.get(tid) is report
                    for tid in participants
                ):
                    return True
            if (
                observation is None
                or observation.connection_generation
                != after_connection_generation
                or observation.last_receive_sequence
                <= after_receive_sequence
                or observation.first_receive_sequence
                <= after_receive_sequence
            ):
                return None
            if observation.source == _GRITLOCK_SOURCE_DISAGREEMENT:
                return False
            if observation.source != _GRITLOCK_SOURCE_LIVE:
                return None
            return observation.state is expected

        async def wait_for_result() -> bool:
            while True:
                outcome = result()
                if outcome is not None:
                    return outcome
                if len(self._mqtt_state_waiters) >= _MAX_MQTT_STATE_WAITERS:
                    return False
                waiter = asyncio.get_running_loop().create_future()
                self._mqtt_state_waiters.add(waiter)
                try:
                    outcome = result()
                    if outcome is not None:
                        return outcome
                    await waiter
                finally:
                    self._mqtt_state_waiters.discard(waiter)

        try:
            return await asyncio.wait_for(wait_for_result(), timeout=timeout)
        except asyncio.TimeoutError:
            return result() is True

    def gritlock_unconfirmed_trigger_count(
        self,
        *,
        after_connection_generation: int,
        after_receive_sequence: int,
    ) -> int | None:
        """Best-effort count of missing trigger confirmations for a lock/unlock."""
        participants, usable = self._rest_gritlock_participants()
        if not usable or not participants:
            return None

        if (
            not self._mqtt_connected
            or self._mqtt_connection_generation != after_connection_generation
        ):
            return len(participants)

        burst = self._gritlock_live_burst
        if (
            burst is None
            or burst.connection_generation != after_connection_generation
        ):
            return len(participants)

        observed = {
            trigger_id
            for trigger_id, obs in burst.observations.items()
            if obs.receive_sequence > after_receive_sequence
        }
        return len(set(participants) - observed)

    @property
    def last_gritlock_report_sequence(self) -> int:
        """Latest accepted gl-d, independent of unrelated telemetry."""
        return self._last_gritlock_report_sequence

    def gritlock_live_unconfirmed_trigger_count(self) -> int | None:
        """Best-effort missing REST participants in the active live burst."""
        participants, usable = self._rest_gritlock_participants()
        if not usable or not participants:
            return None
        burst = self._gritlock_live_burst
        if (
            burst is None
            or burst.connection_generation != self._mqtt_connection_generation
        ):
            return None
        observed = set(burst.observations)
        return len(set(participants) - observed)

    def _disagreeing_gritlock_reports(
        self, burst: _GritlockBurst
    ) -> dict[str, _GritlockObservation] | None:
        """Return live reports a late Trigger can still bring into agreement.

        Settling a disagreement closes its burst. Without these reports the
        next Trigger would wait for peers that have already reported. Receive
        sequences are kept, so old reports still cannot confirm a new command.
        """
        observation = self._gritlock_state_observation
        if (
            observation is None
            or observation.source != _GRITLOCK_SOURCE_DISAGREEMENT
            or observation.connection_generation
            != self._mqtt_connection_generation
        ):
            return None
        participants, usable = self._rest_gritlock_participants(
            reporters=frozenset(burst.observations)
        )
        if not usable:
            # Preserve the existing reporter fallback without mixing groups.
            return None
        reports = {}
        for trigger in self.data["devices"]["trigger"]:
            if not isinstance(trigger, dict):
                continue
            trigger_id = _telemetry_identifier(trigger)
            report = self._live_trigger_locks.get(trigger_id)
            if (
                report is not None
                and trigger_id in participants
                and (trigger_id in observation.participants or trigger_id in burst.observations)
                and report.receive_sequence
                >= observation.first_receive_sequence
                # Drop a report that a newer status or Hub poll contradicts.
                and self.trigger_lock_state(trigger) is report.locked
            ):
                reports[trigger_id] = report
        return reports

    def _apply_gritlock_observation(
        self,
        trigger_id: str,
        payload: dict[str, Any],
    ) -> bool:
        """Add strict trigger /gl-d evidence to the continuous live burst."""
        # Participation is derived from REST `gritLockEnabled` and MQTT `gle`
        # (gritLockEnabled). `gle` is treated only as optional device evidence.
        explicitly_participating_value = payload.get("gle", _INVALID)
        explicitly_participating = _strict_binary_bool(
            explicitly_participating_value
        )
        if explicitly_participating is _INVALID:
            if explicitly_participating_value is _INVALID:
                explicitly_participating = None
            else:
                _LOGGER.debug(
                    "GRIT MQTT message rejected: invalid GRITLock participation"
                )
                return False
        locked = _strict_binary_bool(payload.get("gls", _INVALID))
        if locked is _INVALID:
            _LOGGER.debug(
                "GRIT MQTT message rejected: invalid GRITLock state"
            )
            return False

        now = time.monotonic()
        burst = self._gritlock_live_burst
        if (
            burst is not None
            and burst.connection_generation
            != self._mqtt_connection_generation
        ):
            self._gritlock_live_burst = None
            self._cancel_gritlock_settle_task()
            burst = None
        if (
            burst is not None
            and burst.last_received_monotonic is not None
            and now - burst.last_received_monotonic
            >= _GRITLOCK_SETTLE_TIME
        ):
            self._settle_gritlock_burst(burst, now=now)
            burst = self._gritlock_live_burst
        if burst is None:
            burst = _GritlockBurst(
                connection_generation=self._mqtt_connection_generation,
                observations={},
            )
            self._gritlock_live_burst = burst

        if (
            trigger_id not in burst.observations
            and len(burst.observations) >= _MAX_GRITLOCK_OBSERVATIONS
        ):
            burst.overflowed = True
            burst.last_received_monotonic = now
            self._ensure_gritlock_settle_task(burst)
            self._wake_mqtt_state_waiters()
            _LOGGER.debug(
                "GRIT MQTT message rejected: GRITLock state limit reached"
            )
            return False

        self._clear_gritlock_startup_snapshot()
        self._mqtt_receive_sequence += 1
        self._last_gritlock_report_sequence = self._mqtt_receive_sequence
        burst.observations[trigger_id] = _GritlockObservation(
            explicitly_participating=explicitly_participating,
            locked=locked,
            receive_sequence=self._mqtt_receive_sequence,
            received_monotonic=now,
        )
        self._trigger_lock_reports[trigger_id] = burst.observations[trigger_id]
        self._live_trigger_locks[trigger_id] = burst.observations[trigger_id]
        burst.last_received_monotonic = now
        self._ensure_gritlock_settle_task(burst)
        self._wake_mqtt_state_waiters()
        return True

    def _apply_gritlock_status_observation(
        self,
        trigger_id: str,
        device: dict[str, Any],
        payload: dict[str, Any],
        *,
        receive_sequence: int,
        received_monotonic: float,
    ) -> bool:
        """Apply trigger `/sts` GRITLock evidence as non-confirming device status."""
        explicitly_participating_value = payload.get("gle", _INVALID)
        explicitly_participating = _strict_binary_bool(
            explicitly_participating_value
        )
        if explicitly_participating is _INVALID:
            if explicitly_participating_value is _INVALID:
                explicitly_participating = None
            else:
                return False

        locked = _strict_binary_bool(payload.get("gls", _INVALID))
        if locked is _INVALID:
            return False

        status = _GritlockObservation(
            explicitly_participating=explicitly_participating,
            locked=locked,
            receive_sequence=receive_sequence,
            received_monotonic=received_monotonic,
        )

        # A returning Trigger can fill its own missing reading while peers
        # are settling. Never count status toward live command confirmation.
        if (
            self._gritlock_live_burst is not None
            or self.gritlock_evidence_source == _GRITLOCK_SOURCE_LIVE
        ):
            if (
                self.trigger_lock_state(device) is None
                or self.gritlock_evidence_source == _GRITLOCK_SOURCE_DISAGREEMENT
            ):
                self._trigger_lock_reports[trigger_id] = status
            return True

        self._gritlock_status_snapshot[trigger_id] = status
        self._trigger_lock_reports[trigger_id] = status
        rest_participants, rest_usable = self._rest_gritlock_participants(
            reporters=frozenset(self._gritlock_status_snapshot)
        )
        if rest_usable:
            if not rest_participants or not rest_participants.issubset(
                self._gritlock_status_snapshot
            ):
                return True
            participants = frozenset(rest_participants)
        else:
            explicit_participants = frozenset(
                tid
                for tid, obs in self._gritlock_status_snapshot.items()
                if obs.explicitly_participating
            )
            participants = (
                explicit_participants
                or frozenset(self._gritlock_status_snapshot)
            )

        locked_values: set[bool] = set()
        first_receive_sequence: int | None = None
        last_receive_sequence: int | None = None
        for tid in participants:
            obs = self._gritlock_status_snapshot.get(tid)
            if obs is None:
                return True
            locked_values.add(obs.locked)
            first_receive_sequence = (
                obs.receive_sequence
                if first_receive_sequence is None
                else min(first_receive_sequence, obs.receive_sequence)
            )
            last_receive_sequence = (
                obs.receive_sequence
                if last_receive_sequence is None
                else max(last_receive_sequence, obs.receive_sequence)
            )

        if first_receive_sequence is None or last_receive_sequence is None:
            return True

        if len(locked_values) == 1:
            locked_value = next(iter(locked_values))
            self._publish_gritlock_state_observation(
                state=locked_value,
                participants=participants,
                source=_GRITLOCK_SOURCE_STATUS,
                connection_generation=self._mqtt_connection_generation,
                first_receive_sequence=first_receive_sequence,
                last_receive_sequence=last_receive_sequence,
            )
        else:
            self._publish_gritlock_state_observation(
                state=None,
                participants=participants,
                source=_GRITLOCK_SOURCE_DISAGREEMENT,
                connection_generation=self._mqtt_connection_generation,
                first_receive_sequence=first_receive_sequence,
                last_receive_sequence=last_receive_sequence,
            )

        return True

    def _maybe_seed_gritlock_state_from_rest(
        self, *, devices: dict[str, list[dict[str, Any]]]
    ) -> bool:
        """Seed unknown GRITLock state from REST inventory when consistent.

        This is not device-confirmed; it is a hub REST-derived value. It never
        satisfies command confirmation. Returns True when a seed was published.
        """
        if self._gritlock_state_observation is not None:
            return False

        participants, usable = self._rest_gritlock_participants(devices)
        if not usable or not participants:
            return False

        state_values: list[bool] = []
        seen_participants: set[str] = set()
        triggers = devices.get("trigger")
        if not isinstance(triggers, list):
            return False
        for trigger in triggers:
            if not isinstance(trigger, dict):
                return False
            trigger_id = _telemetry_identifier(trigger)
            if trigger_id is None or trigger_id not in participants:
                continue
            gritlock_state = trigger.get("gritLockState")
            if not isinstance(gritlock_state, bool):
                return False
            seen_participants.add(trigger_id)
            state_values.append(gritlock_state)

        if seen_participants != set(participants):
            return False
        if len(set(state_values)) != 1:
            return False

        self._gritlock_state_observation = _GritlockStateObservation(
            state=state_values[0],
            connection_generation=self._mqtt_connection_generation,
            first_receive_sequence=0,
            last_receive_sequence=0,
            source=_GRITLOCK_SOURCE_REST_SEED,
            participants=participants,
        )
        self.async_update_listeners()
        return True

    async def _open_events(self):
        """Require the Hub's initial clientId, not just a successful HTTP response."""
        stream = self.api.events()
        try:
            async with asyncio.timeout(8):
                if (await anext(stream, (None, None)))[0] != "clientId":
                    raise GritHubApiError("Missing stream greeting")
        except BaseException:
            await stream.aclose()
            raise
        return stream

    async def async_setup_inventory(self):
        """Subscribe before the first snapshot to avoid a gap or a second scan."""
        try:
            stream = await self._open_events()
        except (GritHubApiError, TimeoutError):
            stream = None
        try:
            if stream is not None:
                self.update_interval = None
            await self.async_config_entry_first_refresh()
            if stream is not None and not self.inventory_verified:
                await stream.aclose()
                stream = None
                self.update_interval = timedelta(seconds=self._meter_interval)
            self._streaming = stream is not None
            self._event_task = asyncio.create_task(self._listen_events(stream))
        except BaseException:
            if stream is not None:
                await stream.aclose()
            raise

    async def _listen_events(self, stream):
        delay = 5
        while self._reconciliation_enabled:
            try:
                if stream is None:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 300)
                    stream = await self._open_events()
                async with aclosing(stream):
                    if not self._streaming:
                        # A new snapshot also covers gaps beyond the Hub replay buffer.
                        self.update_interval = None
                        await self.async_refresh()
                        if not self.last_update_success or not self.inventory_verified:
                            raise GritHubApiError("Hub event inventory unavailable")
                        self._streaming = True
                        self.monitor_tools()
                    async for event, payload in stream:
                        if event == "keepAlive":
                            delay = 5
                            # A power report cannot establish running state. Retry
                            # failed seeds once per heartbeat for reporting tools.
                            for key in self._unresolved_power:
                                if self._tool_snapshot.get(key) is None:
                                    self._tool_snapshot.pop(key, None)
                            self._unresolved_power.clear()
                            self.monitor_tools()
                            async with self._inventory_lock:
                                pending = tuple(self._pending_details)
                            for kind, key in pending:
                                rows = self.data["devices"].get(kind, [])
                                if not any(_telemetry_identifier(r) == key for r in rows):
                                    self._pending_details.discard((kind, key))
                                elif kind == "rfid":
                                    self._schedule_rfid_event_refresh(key)
                                else:
                                    await self._read_event_collector(key)
                            # Offline readers can legitimately have no detail state.
                            errors = self.data.get("errors", {})
                            if not self.last_update_success or not self.inventory_verified or (
                                errors.keys() - {"collector_state", "rfid_state"}
                            ):
                                await self.async_request_refresh()
                        else:
                            await self._handle_event(event, payload)
            except asyncio.CancelledError:
                raise
            except (GritHubApiError, TimeoutError):
                _LOGGER.debug("Hub events unavailable, using configured scan interval")
            except Exception:
                _LOGGER.warning("Hub event processing interrupted, restoring polling")
            stream = None
            if not self._reconciliation_enabled:
                return
            if self.update_interval is None:
                self._streaming = False
                self._unresolved_power.clear()
                # A reconnect snapshot can succeed while individual detail reads still fail.
                self.update_interval = timedelta(seconds=self._meter_interval)
                await self.async_refresh()

    async def _read_event_collector(self, key):
        """Only an individual detail response can restore collector state."""
        try:
            generation, detail = await self._async_read_collector_detail(key)
        except GritHubApiError:
            self._pending_details.add(("collector", key))
            return
        if self._apply_current_collector_detail(key, detail, generation):
            self._pending_details.discard(("collector", key))

    def _event_offline(self, kind, key, row):
        self.display_snapshots.pop((kind, key), None)
        self._pending_details.discard((kind, key))
        if kind == "trigger":
            row.pop("state", None)
            row.get(MQTT_STATE_KEY, {}).pop("state", None)
            self._tool_snapshot.pop(key, None)

    async def _handle_event(self, event, payload):
        """Use SSE for Hub data only. Never manufacture an MQTT observation."""
        from .api import power_readings, sanitize_device_data

        # Let HA install any snapshot already being built before mutating rows.
        # Release before handling the event, which may itself request a refresh.
        async with self._inventory_lock:
            if not self.inventory_verified:
                return
            devices = self.data["devices"]
        if event == "device_connectivity":
            if not isinstance(payload, list):
                return
            changed = False
            refresh = False
            for item in payload:
                if not isinstance(item, dict) or type(item.get("onlineStatus")) is not bool:
                    continue
                kind, key = item.get("type"), _telemetry_identifier(item)
                if not key or kind not in (*DEVICE_TYPES, "outlet"):
                    continue
                for row in devices.get(kind, []):
                    if _telemetry_identifier(row) != key or row.get("onlineStatus") is item["onlineStatus"]:
                        continue
                    # Membership affects GRITLock. Confirm changes through
                    # inventory so stale participants are retired normally.
                    if kind == "trigger" and row.get("gritLockEnabled") is True:
                        refresh = True
                        continue
                    if not item["onlineStatus"]:
                        self._event_offline(kind, key, row)
                    if kind == "rfid":
                        if item["onlineStatus"]:
                            self._schedule_rfid_event_refresh(key)
                        else:
                            row["onlineStatus"] = row[RFID_ONLINE_KEY] = False
                            changed = True
                        continue
                    if kind == "collector":
                        if item["onlineStatus"] and self.collector_online(key) is not True:
                            await self._read_event_collector(key)
                            devices = self.data["devices"]
                        elif not item["onlineStatus"]:
                            row[COLLECTOR_ONLINE_KEY] = False
                            changed = True
                        continue
                    row["onlineStatus"] = item["onlineStatus"]
                    changed = True
            if changed:
                self.async_update_listeners()
            if refresh:
                await self.async_request_refresh()
            return
        if not isinstance(payload, dict):
            return
        if event == "metric":
            if payload.get("type") != "power" or not isinstance(payload.get("value"), dict):
                return
            key = _normalize_identifier(payload.get("deviceId"))
            if not key or not self.mqtt_connected:
                return
            row = next((r for r in devices.get("trigger", []) if _telemetry_identifier(r) == key), None)
            if row and supports_current(row):
                reading = power_readings(payload["value"])
                if "sensorCurrent" not in reading:
                    return
                running = self.tool_running(row)
                if running is True:
                    self.tool_currents[key] = reading
                    self.async_update_listeners()
                elif running is None:
                    self._unresolved_power.add(key)
            return
        if event in {"device_insert", "device_delete"}:
            # Reconcile the real collection before adding or retiring entities.
            await self.async_request_refresh()
            return
        kind, key = payload.get("type"), _telemetry_identifier(payload)
        raw = payload.get("data")
        if event != "device_update" or not key or not isinstance(raw, dict):
            return
        if _telemetry_identifier(raw) != key:
            return
        if kind == "hub" and key == self._expected_mqtt_hub_id:
            # Hub controls, including LED brightness, require a REST observation.
            from .hub import sanitize_hub_data
            fields = sanitize_hub_data(raw)
            if any(self.hub_data.get(k) != v for k, v in fields.items()):
                await self.async_request_refresh()
            return
        if kind not in (*DEVICE_TYPES, "outlet"):
            return
        row = next((r for r in devices.get(kind, []) if _telemetry_identifier(r) == key), None)
        if row is None:
            await self.async_request_refresh()
            return
        fields = sanitize_device_data(raw, device_type=kind)
        # Only an inventory refresh can change the participant set. State
        # confirmation remains on the existing MQTT and detail-read paths.
        if kind == "trigger" and (
            fields.get("gritLockEnabled", row.get("gritLockEnabled")) != row.get("gritLockEnabled")
            or (row.get("gritLockEnabled") is True and "onlineStatus" in fields
                and row.get("onlineStatus") != fields["onlineStatus"])
        ):
            await self.async_request_refresh()
            return
        for name in ("gritLockState", "locked", "open"):
            fields.pop(name, None)
        if kind not in SWITCH_DEVICE_TYPES:
            fields.pop("state", None)
        if fields.get("onlineStatus") is False and row.get("onlineStatus") is not False:
            self._event_offline(kind, key, row)
        if kind == "rfid" and type(raw.get("state")) is bool and raw["state"] != self.rfid_enabled(key):
            self._schedule_rfid_event_refresh(key)
        if kind == "collector" and type(raw.get("state")) is bool and raw["state"] != self.collector_state(key):
            await self._read_event_collector(key)
            return
        if any(row.get(k) != v for k, v in fields.items()):
            row.update(fields)
            self.async_update_listeners()

    def tool_running(self, row):
        live = row.get(MQTT_STATE_KEY, {})
        if row.get("onlineStatus") is False or live.get("online") is False:
            return None
        value = live.get("state", row.get("state", self._tool_snapshot.get(_telemetry_identifier(row))))
        return value if type(value) is bool else None

    def monitor_tools(self, *, refresh_idle=False):
        """Start one reader for each active tool and seed missing state once."""
        if not self._reconciliation_enabled:
            return
        if (self.mqtt_connected and (refresh_idle or time.monotonic() >= self._next_update_check)
                and (self._update_task is None or self._update_task.done())):
            self._next_update_check = time.monotonic() + 3600
            self._update_task = asyncio.create_task(self._check_updates())
        active = set()
        rows = self.data.get("devices", {}).get("trigger", [])
        if (self.inventory_verified and self.last_update_success
                and (refresh_idle or time.monotonic() >= self._next_daily_check)
                and (self._daily_task is None or self._daily_task.done())
                and (any(supports_current(row) for row in rows)
                     or any(self.data.get("devices", {}).get(k) for k in ENERGY_TYPES if k != "trigger"))):
            self._next_daily_check = time.monotonic() + 900
            self._daily_task = asyncio.create_task(self._read_daily_tools())
        known = {_telemetry_identifier(row) for row in rows}
        for key in self._tool_snapshot.keys() - known:
            self._tool_snapshot.pop(key)
        if self.mqtt_connected and self.last_update_success:
            for row in rows:
                key = _telemetry_identifier(row)
                live = row.get(MQTT_STATE_KEY, {})
                if not key or row.get("onlineStatus") is False or live.get("online") is False:
                    self._tool_snapshot.pop(key, None)
                    continue
                running = self.tool_running(row)
                if not supports_current(row):
                    continue
                if refresh_idle and running is not True:
                    self._idle_checks[key] = self.mqtt_receive_sequence
                observed = live.get(_FIELD_OBSERVATIONS_KEY, {}).get("state", 0)
                if (running is True or (running is None and key not in self._tool_snapshot)
                        or observed <= self._idle_checks.get(key, -1)):
                    active.add(key)
        for key in self.tool_currents.keys() - active:
            self.tool_currents.pop(key, None)
        for key in self._meters.keys() - active:
            self._idle_checks.pop(key, None)
            self._meters.pop(key).cancel()
            self.tool_currents.pop(key, None)
        for key in active - self._meters.keys():
            # A healthy stream replaces repeated sample reads. Keep the
            # initial sample and explicit Refresh All for missing reports.
            if self._streaming and not refresh_idle and key in self.tool_currents:
                continue
            self._meters[key] = asyncio.create_task(self._read_tool(key))

    async def _read_tool(self, key):
        first_sample = True
        retry_start = False
        while self._meters.get(key) is asyncio.current_task():
            try:
                async with self._meter_slots:
                    before = self.mqtt_receive_sequence
                    previous = self.tool_currents.get(key)
                    row = next((r for r in self.data["devices"]["trigger"]
                                if _telemetry_identifier(r) == key), None)
                    was_running = row is not None and self.tool_running(row) is True
                    if retry_start and self._streaming and (
                        not was_running or (previous or {}).get("sensorCurrent", 0) > 0
                    ):
                        self._meters.pop(key, None)
                        return
                    running, value = await self.api.trigger_sample(key)
            except GritHubApiError:
                running, value = None, {}
            if self._meters.get(key) is not asyncio.current_task():
                return
            row = next((r for r in self.data["devices"]["trigger"] if _telemetry_identifier(r) == key), None)
            if row is None:
                return
            live = row.get(MQTT_STATE_KEY, {})
            observed = live.get(_FIELD_OBSERVATIONS_KEY, {}).get("state", 0)
            # Startup REST samples can still reflect the moment before MQTT start.
            initial_start = (first_sample or retry_start) and live.get("state") is True
            if observed <= before and running is not None and not initial_start:
                self._tool_snapshot[key] = running
                live.pop("state", None)
                row.pop("state", None)
            else:
                self._tool_snapshot.setdefault(key, None)
            self._idle_checks.pop(key, None)
            # A repeated running report doesn't invalidate current for the same
            # run. A stop cancels this reader, and a newer stream reading wins.
            same_run = was_running and self.tool_running(row) is True
            if self.tool_currents.get(key) is previous:
                if observed > before and not same_run:
                    self.tool_currents[key] = {}
                elif not retry_start or "sensorCurrent" in value:
                    self.tool_currents[key] = value
            retry_start = (
                first_sample and self._streaming and self.tool_running(row) is True
                and not self.tool_currents.get(key, {}).get("sensorCurrent")
            )
            first_sample = False
            if self._streaming and not retry_start:
                self._meters.pop(key, None)
            self.async_update_listeners()
            if self._meters.get(key) is not asyncio.current_task():
                return
            await asyncio.sleep(_TOOL_CURRENT_RETRY_DELAY if retry_start else self._meter_interval)

    async def _read_daily_tools(self):
        """Use the Hub's local day and recorded intervals, independent of live samples."""
        try:
            result = await self.api.request(
                "GET", "/api/energy/tool-energy", params={"period": "today", "includeSessions": "1"}, timeout=20
            )
        except GritHubApiError:
            result = None
        tools = result.get("tools") if isinstance(result, dict) else None
        daily = {}
        if isinstance(tools, list):
            for row in tools:
                key = row.get("toolId") if isinstance(row, dict) else None
                if not isinstance(key, str) or not key:
                    continue
                daily[key] = {
                    field: value for field in ("runtimeHours", "kwh")
                    if type(value := row.get(field)) in (int, float) and 0 <= value < float("inf")
                }
        self.daily_tools = daily
        sessions = result.get("lastSessions") if isinstance(result, dict) else None
        self.last_sessions = {}
        for row in sessions if isinstance(sessions, list) else ():
            if not isinstance(row, dict) or row.get("deviceType") not in ENERGY_TYPES:
                continue
            key = row.get("deviceId")
            if not isinstance(key, str) or not 0 < len(key) <= 128:
                continue
            try:
                start, end = (datetime.fromisoformat(row[field]) for field in ("startedAt", "endedAt"))
            except (KeyError, TypeError, ValueError):
                continue
            if not start.tzinfo or not end.tzinfo or start >= end:
                continue
            values = {
                field: value for field in (
                    "durationSeconds", "estimatedKwh", "estimatedCost", "peakA", "coveragePercent",
                    "voltage", "moves24h", "highCurrentMoves24h", "thresholdA", "sustainMs",
                ) if type(value := row.get(field)) in (int, float) and 0 <= value < float("inf")
            }
            self.last_sessions[row["deviceType"], key] = {
                **values, "startedAt": start.isoformat(), "endedAt": end.isoformat(),
            }
        self.async_update_listeners()

    def _poll_updates(self):
        self._update_poll = None
        if self._update_task is None or self._update_task.done():
            self._update_task = asyncio.create_task(self._check_updates())

    async def _check_updates(self):
        async with self.update_lock:
            await self.read_updates()

    def update_accepted(self, kind):
        # The Hub queues work before its status endpoint shows activity.
        self.update_requested = kind
        self._update_deadline = time.monotonic() + 90
        self._schedule_update_poll()

    def _schedule_update_poll(self):
        if self._update_poll:
            self._update_poll.cancel()
            self._update_poll = None
        if self._update_reconnecting or self.update_requested or (self.updates and self.updates.running):
            self._update_poll = asyncio.get_running_loop().call_later(15, self._poll_updates)
        self.async_update_listeners()

    async def read_updates(self):
        """Read without retrying installs. Inventory polling handles reconnection."""
        try:
            result = await self.api.request("GET", "/api/update/status", timeout=20)
        except GritHubApiError:
            result = None
        status = Updates.parse(result)
        if status is not None:
            self._update_reconnecting = False
        elif self.updates and self.updates.running:
            self._update_reconnecting = True
            self._update_deadline = time.monotonic() + 300
        elif self._update_reconnecting and time.monotonic() >= self._update_deadline:
            self._update_reconnecting = False
        if status and (any(status.counts.values()) or status.running or self.update_requested
                       or (self.updates and self.updates.running)):
            try:
                status.read_versions(await self.api.request("GET", "/api/update/devices", timeout=10))
            except GritHubApiError:
                pass
        self.updates = status
        self.update_status = (status.offered, status.counts) if status else None
        if self.update_requested and (
            time.monotonic() >= self._update_deadline
            or (status and (status.running or not status.available(self.update_requested)))
        ):
            self.update_requested = None
        self._next_update_check = time.monotonic() + (3600 if status else 60)
        self._schedule_update_poll()

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._inventory_lock:
            return await self._read_inventory()

    async def _read_inventory(self) -> dict[str, Any]:
        self._refresh_sequence += 1
        refresh_sequence = self._refresh_sequence
        reports_before_poll = self._mqtt_receive_sequence
        generation = self._mqtt_connection_generation
        hub_refreshed = False
        triggers_refreshed = False
        previous_data = self.data if isinstance(self.data, dict) else {}
        previous_devices = previous_data.get("devices", {})
        previous_hub = previous_data.get("hub")
        data: dict[str, Any] = {
            "devices": {},
            "hub": previous_hub if isinstance(previous_hub, dict) else None,
            "health": None,
            "errors": {},
        }
        try:
            await self.api.health_check()
            data["health"] = {"reachable": True}
        except GritHubApiError as err:
            raise UpdateFailed(str(err)) from err

        try:
            refreshed_hub = await self.api.get_hub()
            if isinstance(refreshed_hub, dict) and refreshed_hub:
                data["hub"] = refreshed_hub
                hub_refreshed = True
        except GritHubApiError as err:
            data["errors"]["hub"] = str(err)

        # Outlet inventory is read-only. Do not expand the command allowlist.
        for dev_type in (*DEVICE_TYPES, "outlet"):
            try:
                data["devices"][dev_type] = await self.api.get_collection(
                    dev_type
                )
                if dev_type == "trigger":
                    triggers_refreshed = True
            except GritHubApiError as err:
                if dev_type == "outlet" and err.http_status == 404:
                    continue
                previous_collection = previous_devices.get(dev_type, [])
                if (
                    dev_type in _RECONCILIATION_DEVICE_TYPES
                    and isinstance(previous_collection, list)
                ):
                    data["devices"][dev_type] = [
                        dict(device)
                        for device in previous_collection
                        if isinstance(device, dict)
                    ]
                else:
                    data["devices"][dev_type] = []
                data["errors"][dev_type] = str(err)

        self._preserve_collector_rest_state(
            previous_devices,
            data["devices"],
        )
        # A partial refresh may contain both retained and newly read records.
        data["detail_after"] = {
            "collector": self._collector_state_request_sequence,
            "rfid": self._rfid_state_request_sequence,
        }
        if not await self._async_refresh_collector_states(data["devices"]):
            data["errors"]["collector_state"] = (
                "Collector state refresh was incomplete"
            )
        self._preserve_rfid_rest_state(
            previous_devices,
            data["devices"],
        )
        if not await self._async_refresh_rfid_states(data["devices"]):
            data["errors"]["rfid_state"] = (
                "RFID state refresh was incomplete"
            )

        latest_data = self.data if isinstance(self.data, dict) else previous_data
        latest_devices = latest_data.get("devices", previous_devices)
        self._preserve_collector_rest_state(
            latest_devices,
            data["devices"],
        )
        self._preserve_rfid_rest_state(
            latest_devices,
            data["devices"],
        )
        _preserve_mqtt_state(
            latest_devices,
            data["devices"],
        )
        if hub_refreshed:
            self._hub_update_sequence = refresh_sequence
        if triggers_refreshed:
            # Retry failed initial samples at inventory cadence, never on every frame.
            for key, state in tuple(self._tool_snapshot.items()):
                if state is None:
                    del self._tool_snapshot[key]
            self._gritlock_update_sequence = refresh_sequence
            # Ignore pre-disconnect reads and avoid restoring a stale lock
            # from inventory during an outage. Initial setup polls before MQTT.
            if generation != self._mqtt_connection_generation or (
                generation and not self._mqtt_connected
            ):
                for trigger in data["devices"]["trigger"]:
                    trigger.pop("gritLockState", None)
            # Only a concrete reading supersedes a report from before the poll.
            participants, usable = self._rest_gritlock_participants(data["devices"])
            readings = {
                _telemetry_identifier(row) for row in data["devices"]["trigger"]
                if isinstance(row, dict) and isinstance(row.get("gritLockState"), bool)
            }
            self._live_trigger_locks = {
                key: report for key, report in self._live_trigger_locks.items()
                if key in participants
            }
            for row in data["devices"]["trigger"]:
                live = row.get(MQTT_STATE_KEY, {})
                observed = live.get(_FIELD_OBSERVATIONS_KEY, {}).get("state", 0)
                if row.get("onlineStatus") is False:
                    row.pop("state", None)
                    live.pop("state", None)
                if type(row.get("state")) is bool and observed <= reports_before_poll:
                    live.pop("state", None)
            self._trigger_lock_reports = {
                tid: report for tid, report in self._trigger_lock_reports.items()
                if tid in participants
                and (report.receive_sequence > reports_before_poll or tid not in readings)
            }
            if usable:
                self._expire_offline_reports(data["devices"]["trigger"], reports_before_poll)
                for tid in self._gritlock_status_snapshot.keys() - participants:
                    if self._gritlock_status_snapshot[tid].receive_sequence <= reports_before_poll:
                        del self._gritlock_status_snapshot[tid]
                # A previously unanimous observation may include a Trigger
                # that went offline and has now rejoined with a different state.
                prior, known = self._rest_gritlock_participants(previous_devices)
                previous = self.gritlock_participating_trigger_ids
                if (
                    not participants
                    or (known and not participants.issubset(prior))
                    or not participants.issubset(previous)
                    or (
                        self.gritlock_evidence_source == _GRITLOCK_SOURCE_DISAGREEMENT
                        and participants != previous
                    )
                ):
                    self._gritlock_state_observation = None
            # Seed only from a successful trigger inventory read.
            self._maybe_seed_gritlock_state_from_rest(devices=data["devices"])
            # Assign before re-settle so participation uses the latest
            # inventory (ADR 0001). The update coordinator also stores the
            # returned payload; aligning here lets an open live burst finish
            # when REST participants shrink without a new gl-d frame.
            self.data = data
            burst = self._gritlock_live_burst
            if (
                burst is not None
                and self._mqtt_connected
                and burst.connection_generation
                == self._mqtt_connection_generation
            ):
                self._ensure_gritlock_settle_task(burst)

        collection_errors = {
            key
            for key in data["errors"]
            if isinstance(key, str) and key in (*DEVICE_TYPES, "outlet")
        }
        # A family can reconcile even when an unrelated endpoint is unavailable.
        self.inventory_verified = bool(
            hub_refreshed and self._expected_mqtt_hub_id
            and data["hub"].get("id") == self._expected_mqtt_hub_id
        )
        if self.inventory_verified:
            self.platform_inventory = {
                **self.platform_inventory,
                **{
                    kind: frozenset(str(row["id"]) for row in rows)
                    for kind, rows in data["devices"].items()
                    if kind not in collection_errors and all(
                        isinstance(row, dict) and _telemetry_identifier(row) for row in rows
                    )
                },
            }
        if not collection_errors:
            inventory: set[tuple[str, str]] = set()
            for device_type, collection in data["devices"].items():
                if (
                    not isinstance(device_type, str)
                    or device_type not in (*DEVICE_TYPES, "outlet")
                    or not isinstance(collection, list)
                ):
                    continue
                for device in collection:
                    if not isinstance(device, dict):
                        continue
                    for identifier in _device_identifiers(device):
                        inventory.add((device_type, identifier))
            self._last_complete_inventory = frozenset(inventory)
        for key in tuple(self.display_snapshots):
            current = self._snapshot_context(data["devices"], *key)
            if current is None or current != self._snapshot_context(latest_devices, *key):
                del self.display_snapshots[key]

        return data

    def handle_mqtt_message(
        self,
        hub_id: Any,
        device_type: Any,
        device_id: Any,
        message_type: Any,
        payload: Any,
    ) -> bool:
        """Apply one already-parsed MQTT message without retaining raw input."""
        if self._expected_mqtt_hub_id is None:
            _LOGGER.debug(
                "GRIT MQTT message rejected: hub identity is not configured"
            )
            return False

        normalized_hub_id = _normalize_identifier(hub_id)
        normalized_device_id = _normalize_identifier(device_id)
        normalized_message_type = _normalize_message_type(message_type)
        if (
            normalized_hub_id != self._expected_mqtt_hub_id
            or normalized_device_id is None
            or normalized_message_type is None
            or not isinstance(device_type, str)
            or device_type not in DEVICE_TYPES
            or not isinstance(payload, dict)
        ):
            _LOGGER.debug(
                "GRIT MQTT message rejected: invalid routing or payload"
            )
            return False

        if not isinstance(self.data, dict):
            _LOGGER.debug(
                "GRIT MQTT message rejected: coordinator data is unavailable"
            )
            return False
        devices = self.data.get("devices")
        if not isinstance(devices, dict):
            _LOGGER.debug(
                "GRIT MQTT message rejected: coordinator data is unavailable"
            )
            return False
        collection = devices.get(device_type)
        if not isinstance(collection, list):
            _LOGGER.debug(
                "GRIT MQTT message rejected: device collection is unavailable"
            )
            return False

        matches = [
            (index, device)
            for index, device in enumerate(collection)
            if normalized_device_id in _device_identifiers(device)
        ]
        if len(matches) != 1:
            _LOGGER.debug(
                "GRIT MQTT message rejected: device identity is not unique"
            )
            return False

        root_message_type = normalized_message_type.split("/", 1)[0].lower()
        gritlock_status_frame = (
            device_type == "trigger" and root_message_type == "sts"
        )
        # Exact RFID s/st/sts invalidate Hub-mirrored REST state and schedule a
        # coalesced individual refresh. Compound types such as st/detail do not.
        rfid_event_scheduled = (
            device_type == "rfid"
            and normalized_message_type in {"s", "st", "sts"}
            and self._schedule_rfid_event_refresh(normalized_device_id)
        )
        gritlock_startup_accepted = False
        if (
            device_type == "trigger"
            and root_message_type in _GRITLOCK_STARTUP_RESPONSE_TYPES
        ):
            receive_sequence = self._mqtt_receive_sequence + 1
            gritlock_startup_accepted = (
                self._record_gritlock_startup_observation(
                    normalized_device_id,
                    root_message_type,
                    payload,
                    receive_sequence,
                )
            )
            if gritlock_startup_accepted:
                self._mqtt_receive_sequence = receive_sequence

        sequence_present, source_sequence = _ordering_value(
            payload,
            ("source_sequence", "sequence", "seq"),
            _source_sequence,
        )
        timestamp_present, source_timestamp = _ordering_value(
            payload,
            ("source_timestamp", "timestamp", "ts"),
            _source_timestamp,
        )
        if (
            (sequence_present and source_sequence is _INVALID)
            or (timestamp_present and source_timestamp is _INVALID)
        ):
            if rfid_event_scheduled or gritlock_startup_accepted:
                self._touch_device_mqtt_last_received(
                    devices=devices,
                    collection=collection,
                    device_type=device_type,
                    matches=matches,
                    bump_sequence=not gritlock_startup_accepted,
                )
                return True
            _LOGGER.debug(
                "GRIT MQTT message rejected: invalid ordering metadata"
            )
            return False

        # GRITLock completion evidence is device-originated on `/gl-d`.
        # Hub-originated `/gl` commands are not state authority.
        if device_type == "trigger" and normalized_message_type == "gl-d":
            accepted = self._apply_gritlock_observation(
                normalized_device_id, payload
            )
            if accepted:
                self._touch_device_mqtt_last_received(
                    devices=devices,
                    collection=collection,
                    device_type=device_type,
                    matches=matches,
                    bump_sequence=False,
                )
                self._wake_mqtt_state_waiters()
            return accepted

        updates = _payload_state(
            device_type, normalized_message_type, payload
        )
        if updates is None:
            if (
                gritlock_status_frame
                and "gls" in payload
                and self._mqtt_connected
                and not gritlock_startup_accepted
                and self._gritlock_startup_snapshot is None
            ):
                receive_sequence = self._mqtt_receive_sequence + 1
                self._mqtt_receive_sequence = receive_sequence
                received_monotonic = time.monotonic()
                accepted = self._apply_gritlock_status_observation(
                    normalized_device_id,
                    matches[0][1],
                    payload,
                    receive_sequence=receive_sequence,
                    received_monotonic=received_monotonic,
                )
                if not accepted:
                    return False
                self._touch_device_mqtt_last_received(
                    devices=devices,
                    collection=collection,
                    device_type=device_type,
                    matches=matches,
                    bump_sequence=False,
                )
                self._wake_mqtt_state_waiters()
                return True
            if gritlock_startup_accepted or rfid_event_scheduled:
                self._touch_device_mqtt_last_received(
                    devices=devices,
                    collection=collection,
                    device_type=device_type,
                    matches=matches,
                    bump_sequence=not gritlock_startup_accepted,
                )
                self._wake_mqtt_state_waiters()
                return True
            _LOGGER.debug(
                "GRIT MQTT message rejected: no supported state"
            )
            return False

        index, device = matches[0]
        previous_state = (
            _sanitize_mqtt_state(device.get(MQTT_STATE_KEY)) or {}
        )
        categories = {_FIELD_CATEGORIES[field] for field in updates}
        # Direct readings still order the entire frame against earlier direct
        # readings. Compact telemetry only contributes to signal ordering.
        if "rssi" in categories and "rssi" in payload:
            categories.add("direct_rssi")
        previous_ordering = previous_state.get("_ordering", {})
        if not isinstance(previous_ordering, dict):
            previous_ordering = {}

        for category in tuple(categories):
            marker = previous_ordering.get(category, {})
            if not isinstance(marker, dict):
                continue
            previous_sequence = marker.get("source_sequence")
            previous_timestamp = marker.get("source_timestamp")
            if (
                previous_sequence is not None
                and (not sequence_present or source_sequence <= previous_sequence)
            ) or (
                previous_timestamp is not None
                and (
                    not timestamp_present
                    or source_timestamp <= previous_timestamp
                )
            ):
                if category == "rssi" and len(categories) > 1:
                    # Keep the newer signal without rejecting independent state.
                    updates.pop("rssi")
                    categories.remove("rssi")
                    continue
                if rfid_event_scheduled or gritlock_startup_accepted:
                    self._touch_device_mqtt_last_received(
                        devices=devices,
                        collection=collection,
                        device_type=device_type,
                        matches=matches,
                        bump_sequence=not gritlock_startup_accepted,
                    )
                    return True
                _LOGGER.debug(
                    "GRIT MQTT message rejected: update is not newer"
                )
                return False

        next_state = dict(previous_state)
        if (
            device_type == "gate" and "open" in updates
            and updates["open"] != previous_state.get("open")
        ):
            # A state-only transition supersedes the old servo reading.
            next_state.pop("position", None)
        next_state.update(updates)
        if not gritlock_startup_accepted:
            self._mqtt_receive_sequence += 1
        next_state[_LOCAL_RECEIVE_SEQUENCE_KEY] = (
            self._mqtt_receive_sequence
        )

        if (
            gritlock_status_frame
            and "gls" in payload
            and self._mqtt_connected
            and not gritlock_startup_accepted
            and self._gritlock_startup_snapshot is None
        ):
            received_monotonic = time.monotonic()
            accepted = self._apply_gritlock_status_observation(
                normalized_device_id,
                device,
                payload,
                receive_sequence=self._mqtt_receive_sequence,
                received_monotonic=received_monotonic,
            )
            if not accepted:
                return False

        next_state["last_received_at"] = datetime.now(timezone.utc)
        if sequence_present:
            next_state["source_sequence"] = source_sequence
        else:
            next_state.pop("source_sequence", None)
        if timestamp_present:
            next_state["source_timestamp"] = source_timestamp
        else:
            next_state.pop("source_timestamp", None)

        previous_observations = previous_state.get(
            _FIELD_OBSERVATIONS_KEY,
            {},
        )
        next_observations = (
            dict(previous_observations)
            if isinstance(previous_observations, dict)
            else {}
        )
        for field in updates:
            next_observations[field] = self._mqtt_receive_sequence
        next_state[_FIELD_OBSERVATIONS_KEY] = next_observations

        if device_type == "gate" and isinstance(updates.get("open"), bool):
            self._gate_state_received(normalized_device_id)
        self._record_startup_hydration(
            device_type,
            normalized_device_id,
            root_message_type,
            payload,
            updates,
            self._mqtt_receive_sequence,
        )

        next_ordering = {
            category: dict(marker)
            for category, marker in previous_ordering.items()
            if category in _ORDERING_CATEGORIES and isinstance(marker, dict)
        }
        for category in categories:
            marker: dict[str, Any] = {}
            if sequence_present:
                marker["source_sequence"] = source_sequence
            if timestamp_present:
                marker["source_timestamp"] = source_timestamp
            # Without source metadata, arrival order is the only available order.
            if marker:
                next_ordering[category] = marker
            else:
                next_ordering.pop(category, None)
        if next_ordering:
            next_state["_ordering"] = next_ordering
        else:
            next_state.pop("_ordering", None)

        next_data = dict(self.data)
        next_devices = dict(devices)
        next_collection = list(collection)
        next_device = dict(device)
        if updates.get("online") is False:
            self.display_snapshots.pop((device_type, normalized_device_id), None)
        next_device[MQTT_STATE_KEY] = next_state
        next_collection[index] = next_device
        next_devices[device_type] = next_collection
        next_data["devices"] = next_devices
        self._publish_partial_update(next_data)
        self._wake_mqtt_state_waiters()
        return True
