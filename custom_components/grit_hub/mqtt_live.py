"""Small MQTT client for receiving live GRIT device updates.

Paho is imported only when :meth:`GritLiveMqtt.start` is called. Importing this
module or constructing the client does not load Paho or make a network
connection.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto
import importlib
import json
import math
import logging
import threading
import time
from typing import Any, TypeAlias

_LOGGER = logging.getLogger(__name__)

MQTT_TOPIC = "grit/+/+/+/#"
MQTT_QOS = 0
MQTT_KEEPALIVE = 60
MAX_MQTT_PAYLOAD_SIZE = 65_536
MAX_MQTT_TOPIC_LENGTH = 512
MAX_MQTT_TOPIC_COMPONENT_LENGTH = 128
MAX_MQTT_PAYLOAD_VALUE_TEXT_LENGTH = 128
# Keep in sync with const.DEVICE_TYPES. mqtt_live stays import-light for tests.
_ALLOWED_DEVICE_TYPES = frozenset(
    {
        "rfid",
        "solenoid",
        "latch",
        "collector",
        "powerbank",
        "gate",
        "airquality",
        "climate",
        "dustbin",
        "magswipe",
        "presence",
        "pressure",
        "scanner",
        "trigger",
        "xtndr",
    }
)
_NON_DEVICE_TOPIC_TYPES = frozenset(
    {"mesh", "hub", "global", "gateway"}
)
_WARNING_RATE_LIMIT_SECONDS = 600.0
_ALLOWED_MQTT_PAYLOAD_KEYS = frozenset(
    {
        "p",
        "position",
        "open",
        "state",
        "s",
        "gls",
        "gle",
        "gte",
        "onlineStatus",
        "online",
        "connected",
        "available",
        "sts",
        "rssi",
        "firmware_version",
        "firmwareVersion",
        "av",
        "version",
        "source_sequence",
        "sequence",
        "seq",
        "source_timestamp",
        "timestamp",
        "ts",
        "numberConcentration",
        "nc",
        "dylos05",
        "dylos25",
        "sensorCurrent",
        "c",
        "batteryLevel",
        "b",
        "particulateMatter",
        "pm",
        "carbonDioxide",
        "co2",
        "temperature",
        "t",
        "humidity",
        "hum",
        "volatileOrganic",
        "voc",
        "nitrogenOxide",
        "nox",
        "pressure",
        "pr",
        "occupied",
        "zid",
        "zoc",
        "tgts",
    }
)

GritMqttMessageCallback: TypeAlias = Callable[
    [str, str, str, str, dict[str, Any]], None
]
GritMqttConnectionStateCallback: TypeAlias = Callable[[bool], None]


class _LifecycleState(Enum):
    """Internal MQTT client lifecycle states."""

    STOPPED = auto()
    STARTING = auto()
    RUNNING = auto()
    STOPPING = auto()


class GritLiveMqtt:
    """Receive GRIT MQTT messages and pass parsed data to a callback."""

    def __init__(
        self,
        host: str,
        port: int,
        message_callback: GritMqttMessageCallback,
        *,
        username: str | None = None,
        password: str | None = None,
        keepalive: int = MQTT_KEEPALIVE,
        use_tls: bool = False,
        verify_tls: bool = True,
        connection_state_callback: GritMqttConnectionStateCallback | None = None,
        auth_failure_callback: Callable[[], None] | None = None,
        expected_hub_id: str | None = None,
    ) -> None:
        """Initialize connection settings without connecting to the broker."""
        if not isinstance(host, str) or not host.strip():
            raise ValueError("MQTT host must be a non-empty string")
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise ValueError("MQTT port must be between 1 and 65535")
        if (
            isinstance(keepalive, bool)
            or not isinstance(keepalive, int)
            or not 1 <= keepalive <= 65535
        ):
            raise ValueError("MQTT keepalive must be between 1 and 65535")
        if not isinstance(use_tls, bool):
            raise TypeError("MQTT TLS setting must be a boolean")
        if not isinstance(verify_tls, bool):
            raise TypeError("MQTT TLS verification setting must be a boolean")
        if username is not None and not isinstance(username, str):
            raise TypeError("MQTT username must be a string or None")
        if password is not None and not isinstance(password, str):
            raise TypeError("MQTT password must be a string or None")
        if password is not None and username is None:
            raise ValueError("MQTT password requires a username")
        if not callable(message_callback):
            raise TypeError("MQTT message callback must be callable")
        if connection_state_callback is not None and not callable(
            connection_state_callback
        ):
            raise TypeError("MQTT connection-state callback must be callable")
        if expected_hub_id is not None and (
            not isinstance(expected_hub_id, str)
            or not expected_hub_id.strip()
            or len(expected_hub_id) > MAX_MQTT_TOPIC_COMPONENT_LENGTH
            or "/" in expected_hub_id
            or any(ord(char) < 32 for char in expected_hub_id)
        ):
            raise ValueError("MQTT expected hub id is invalid")

        self._host = host.strip()
        self._port = port
        self._username = username
        self._password = password
        self._keepalive = keepalive
        self._use_tls = use_tls
        self._verify_tls = verify_tls
        self._message_callback = message_callback
        self._connection_state_callback = connection_state_callback
        self._auth_failure_callback = auth_failure_callback
        self._expected_hub_id = (
            None if expected_hub_id is None else expected_hub_id.strip()
        )

        self._client: Any | None = None
        self._network_loop_started = False
        self._connected = False
        self._subscription_mid: int | None = None
        self._subscription_in_progress = False
        self._early_suback: tuple[int, bool] | None = None
        self._reported_connection_state: bool | None = None
        self._state = _LifecycleState.STOPPED
        self._state_condition = threading.Condition()
        self._warning_last_logged: dict[tuple[str, str], float] = {}

    def _rate_limited_warning(
        self,
        reason: str,
        device_type: str,
        message: str,
    ) -> None:
        """Log at most one WARNING per reason/device_type every 10 minutes."""
        key = (reason, device_type)
        now = time.monotonic()
        last = self._warning_last_logged.get(key)
        if last is not None and now - last < _WARNING_RATE_LIMIT_SECONDS:
            return
        self._warning_last_logged[key] = now
        _LOGGER.warning(message)

    @property
    def connected(self) -> bool:
        """Return whether the broker connection and subscription are active."""
        with self._state_condition:
            return self._connected

    def start(self) -> bool:
        """Connect and start the Paho network loop once."""
        with self._state_condition:
            if self._state is not _LifecycleState.STOPPED:
                return False
            self._state = _LifecycleState.STARTING
            self._connected = False
            self._subscription_mid = None
            self._subscription_in_progress = False
            self._early_suback = None
            self._reported_connection_state = None

        client: Any | None = None
        loop_started = False
        try:
            mqtt = importlib.import_module("paho.mqtt.client")
            client = self._create_client(mqtt)

            with self._state_condition:
                cancelled = self._state is not _LifecycleState.STARTING
                if not cancelled:
                    self._client = client

            if cancelled:
                self._abort_start(client, loop_started)
                return False

            if self._username is not None:
                client.username_pw_set(self._username, self._password)

            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            client.on_subscribe = self._on_subscribe

            if self._use_tls:
                client.tls_set()
                if not self._verify_tls:
                    client.tls_insecure_set(True)
            if self._start_was_cancelled(client):
                self._abort_start(client, loop_started)
                return False

            client.connect(self._host, self._port, keepalive=self._keepalive)

            if self._start_was_cancelled(client):
                self._abort_start(client, loop_started)
                return False

            loop_started = True
            client.loop_start()

            with self._state_condition:
                cancelled = (
                    self._state is not _LifecycleState.STARTING
                    or self._client is not client
                )
                if not cancelled:
                    self._network_loop_started = True
                    self._state = _LifecycleState.RUNNING
                    self._state_condition.notify_all()

            if cancelled:
                self._abort_start(client, loop_started)
                return False

            return True
        except Exception:  # Paho and socket implementations vary.
            with self._state_condition:
                cancelled = self._state is _LifecycleState.STOPPING
            if not cancelled:
                _LOGGER.error("GRIT MQTT client failed to start")
            self._abort_start(client, loop_started)
            return False

    def stop(self) -> None:
        """Disconnect and stop the network loop; repeated calls are safe."""
        with self._state_condition:
            if self._state is _LifecycleState.STOPPED:
                return

            if self._state is _LifecycleState.STOPPING:
                self._state_condition.wait_for(
                    lambda: self._state is _LifecycleState.STOPPED
                )
                return

            if self._state is _LifecycleState.STARTING:
                self._state = _LifecycleState.STOPPING
                self._connected = False
                self._subscription_mid = None
                self._subscription_in_progress = False
                self._early_suback = None
                self._state_condition.wait_for(
                    lambda: self._state is _LifecycleState.STOPPED
                )
                return

            self._state = _LifecycleState.STOPPING
            client = self._client
            loop_started = self._network_loop_started
            self._client = None
            self._network_loop_started = False
            self._connected = False
            self._subscription_mid = None
            self._subscription_in_progress = False
            self._early_suback = None

        if client is not None:
            self._close_client(client, loop_started)

        with self._state_condition:
            self._state = _LifecycleState.STOPPED
            self._state_condition.notify_all()

    def _start_was_cancelled(self, client: Any) -> bool:
        """Return whether stop was requested for the starting client."""
        with self._state_condition:
            return (
                self._state is not _LifecycleState.STARTING
                or self._client is not client
            )

    def _abort_start(self, client: Any | None, loop_started: bool) -> None:
        """Clean up a failed or cancelled start and release waiting stops."""
        with self._state_condition:
            if self._state is _LifecycleState.STARTING:
                self._state = _LifecycleState.STOPPING
            if self._client is client:
                self._client = None
            self._network_loop_started = False
            self._connected = False
            self._subscription_mid = None
            self._subscription_in_progress = False
            self._early_suback = None

        if client is not None:
            self._close_client(client, loop_started)

        with self._state_condition:
            self._state = _LifecycleState.STOPPED
            self._state_condition.notify_all()

    @staticmethod
    def _create_client(mqtt: Any) -> Any:
        """Create a Paho client across supported callback API versions."""
        try:
            return mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
                protocol=mqtt.MQTTv311,
            )
        except (AttributeError, TypeError):
            return mqtt.Client(protocol=mqtt.MQTTv311)

    @staticmethod
    def _close_client(client: Any, loop_started: bool) -> None:
        """Close a Paho client without exposing connection details."""
        try:
            client.disconnect()
        except Exception:  # Paho and socket implementations vary.
            _LOGGER.warning("GRIT MQTT client disconnect failed")
        finally:
            if loop_started:
                try:
                    client.loop_stop()
                except Exception:  # Paho and socket implementations vary.
                    _LOGGER.warning("GRIT MQTT network loop failed to stop")

    @staticmethod
    def _reason_code_is_success(reason_code: Any) -> bool:
        """Classify Paho reason codes without raising into callback threads."""
        try:
            is_failure = getattr(reason_code, "is_failure", None)
            if isinstance(is_failure, bool):
                return not is_failure
            value = getattr(reason_code, "value", reason_code)
            return int(value) == 0
        except Exception:  # Third-party reason-code implementations vary.
            return False

    @staticmethod
    def _subscription_message_id(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value if 1 <= value <= 65_535 else None

    @classmethod
    def _suback_is_success(cls, reason_codes: Any) -> bool:
        if isinstance(reason_codes, (list, tuple)):
            return bool(reason_codes) and all(
                cls._reason_code_is_success(reason_code)
                for reason_code in reason_codes
            )
        return cls._reason_code_is_success(reason_codes)

    def _clear_subscription_state_locked(self) -> None:
        self._subscription_mid = None
        self._subscription_in_progress = False
        self._early_suback = None

    def _client_is_connected(self, client: Any) -> bool:
        with self._state_condition:
            return (
                self._client is client
                and self._state in (
                    _LifecycleState.STARTING,
                    _LifecycleState.RUNNING,
                )
                and self._connected
            )

    @staticmethod
    def _sanitize_payload(payload: dict[str, Any]) -> dict[str, Any]:
        sanitized: dict[str, Any] = {}
        for key in _ALLOWED_MQTT_PAYLOAD_KEYS:
            if key not in payload:
                continue
            value = payload[key]
            if isinstance(value, bool) or isinstance(value, int):
                sanitized[key] = value
            elif (
                isinstance(value, list)
                and (
                    (key in {"particulateMatter", "pm"} and len(value) in {3, 4})
                    or (key in {"numberConcentration", "nc"} and len(value) in {6, 8})
                )
            ):
                if all(
                    item is None
                    or (
                        isinstance(item, (int, float))
                        and not isinstance(item, bool)
                        and 0 <= item <= 1_000_000
                    )
                    for item in value
                ):
                    sanitized[key] = list(value)
            elif key == "tgts" and isinstance(value, list) and len(value) <= 3:
                targets = []
                for target in value:
                    if not isinstance(target, dict):
                        break
                    point = {field: target.get(field) for field in ("x", "y", "v", "r")}
                    if not all(
                        isinstance(number, (int, float))
                        and not isinstance(number, bool)
                        and math.isfinite(number)
                        and abs(number) <= 10_000
                        for number in point.values()
                    ):
                        break
                    targets.append(point)
                else:
                    sanitized[key] = targets
            elif isinstance(value, float) and math.isfinite(value):
                sanitized[key] = value
            elif (
                isinstance(value, str)
                and len(value) <= MAX_MQTT_PAYLOAD_VALUE_TEXT_LENGTH
                and value.isprintable()
            ):
                sanitized[key] = value
        return sanitized

    def _fail_subscription(self, client: Any) -> None:
        with self._state_condition:
            if self._client is not client or self._state not in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            ):
                return
            self._clear_subscription_state_locked()
        if self._set_connection_state(client, False):
            _LOGGER.warning("GRIT MQTT subscription failed")

    def _complete_subscription(
        self,
        client: Any,
        message_id: int,
        acknowledged: bool,
    ) -> None:
        with self._state_condition:
            if (
                self._client is not client
                or self._state not in (
                    _LifecycleState.STARTING,
                    _LifecycleState.RUNNING,
                )
                or self._subscription_mid != message_id
            ):
                return
            self._clear_subscription_state_locked()
        if not acknowledged:
            if self._set_connection_state(client, False):
                _LOGGER.warning("GRIT MQTT subscription failed")
            return
        if self._set_connection_state(client, True):
            _LOGGER.info("GRIT MQTT connection established")

    def _client_is_current(self, client: Any) -> bool:
        """Return whether a callback belongs to the active client generation."""
        with self._state_condition:
            return self._client is client and self._state in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            )

    def _set_connection_state(self, client: Any, connected: bool) -> bool:
        """Update and report state for the current client without duplicates."""
        callback: GritMqttConnectionStateCallback | None = None
        with self._state_condition:
            if self._client is not client or self._state not in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            ):
                return False
            self._connected = connected
            if self._reported_connection_state == connected:
                return True
            self._reported_connection_state = connected
            callback = self._connection_state_callback

        if callback is not None:
            try:
                callback(connected)
            except Exception:
                _LOGGER.error("GRIT MQTT connection-state callback failed")
        return True

    def _on_connect(
        self,
        client: Any,
        _userdata: Any,
        _flags: Any,
        reason_code: Any,
    ) -> None:
        """Subscribe without reporting readiness before a matching SUBACK."""
        success = self._reason_code_is_success(reason_code)
        if not self._client_is_current(client):
            return
        if not success:
            with self._state_condition:
                if self._client is client:
                    self._clear_subscription_state_locked()
            # Paho MQTT 3.1.1 CONNACK only. Disconnect and SUBACK codes
            # have different meanings and must never request credentials.
            if type(reason_code) is int and reason_code in (4, 5) and self._auth_failure_callback:
                try:
                    self._auth_failure_callback()
                except Exception:
                    _LOGGER.error("GRIT MQTT authentication callback failed")
            if self._set_connection_state(client, False):
                _LOGGER.warning("GRIT MQTT connection rejected")
            return

        with self._state_condition:
            if self._client is not client or self._state not in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            ):
                return
            was_connected = self._connected
            self._connected = False
            self._clear_subscription_state_locked()
            self._subscription_in_progress = True
        if was_connected:
            self._set_connection_state(client, False)

        try:
            result, raw_message_id = client.subscribe(
                MQTT_TOPIC,
                qos=MQTT_QOS,
            )
        except Exception:
            self._fail_subscription(client)
            return

        message_id = self._subscription_message_id(raw_message_id)
        if not self._reason_code_is_success(result) or message_id is None:
            self._fail_subscription(client)
            return

        with self._state_condition:
            if self._client is not client or self._state not in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            ):
                return
            self._subscription_in_progress = False
            self._subscription_mid = message_id
            early_suback = self._early_suback
            self._early_suback = None

        if early_suback is not None and early_suback[0] == message_id:
            self._complete_subscription(
                client,
                message_id,
                early_suback[1],
            )

    def _on_subscribe(
        self,
        client: Any,
        _userdata: Any,
        message_id: Any,
        reason_codes: Any,
        _properties: Any = None,
    ) -> None:
        """Accept only the matching successful subscription acknowledgement."""
        normalized_mid = self._subscription_message_id(message_id)
        if normalized_mid is None:
            return
        acknowledged = self._suback_is_success(reason_codes)
        with self._state_condition:
            if self._client is not client or self._state not in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            ):
                return
            if self._subscription_in_progress:
                self._early_suback = (normalized_mid, acknowledged)
                return
        self._complete_subscription(client, normalized_mid, acknowledged)

    def _on_disconnect(
        self,
        client: Any,
        _userdata: Any,
        reason_code: Any,
    ) -> None:
        """Record broker disconnection without logging endpoint details."""
        success = self._reason_code_is_success(reason_code)
        with self._state_condition:
            if self._client is not client or self._state not in (
                _LifecycleState.STARTING,
                _LifecycleState.RUNNING,
            ):
                return
            self._clear_subscription_state_locked()
        if not self._set_connection_state(client, False):
            return
        if success:
            _LOGGER.info("GRIT MQTT connection closed")
        else:
            _LOGGER.debug("GRIT MQTT connection lost")

    def _on_message(self, client: Any, _userdata: Any, message: Any) -> None:
        """Validate topic first, then pass a decoded MQTT message onward."""
        if not self._client_is_connected(client):
            return

        topic = getattr(message, "topic", None)
        if not isinstance(topic, str) or len(topic) > MAX_MQTT_TOPIC_LENGTH:
            _LOGGER.warning("GRIT MQTT message rejected: invalid topic")
            return

        parts = topic.split("/")
        if not parts or parts[0] != "grit":
            _LOGGER.warning("GRIT MQTT message rejected: invalid topic")
            return
        if any(
            not part or len(part) > MAX_MQTT_TOPIC_COMPONENT_LENGTH
            for part in parts
        ):
            _LOGGER.warning("GRIT MQTT message rejected: invalid topic")
            return

        topic_class = parts[2] if len(parts) >= 3 else ""
        if topic_class in _NON_DEVICE_TOPIC_TYPES:
            _LOGGER.debug(
                "GRIT MQTT message ignored: non-device topic class"
            )
            return
        if len(parts) < 5:
            _LOGGER.debug(
                "GRIT MQTT message ignored: topic structure not device-shaped"
            )
            return
        if topic_class not in _ALLOWED_DEVICE_TYPES:
            _LOGGER.debug(
                "GRIT MQTT message ignored: device type not supported"
            )
            return

        hub_id = parts[1]
        # Gate expected hub id before JSON parse (AC9).
        if (
            self._expected_hub_id is not None
            and hub_id != self._expected_hub_id
        ):
            _LOGGER.debug(
                "GRIT MQTT message ignored: hub id does not match configured hub"
            )
            return

        device_type = topic_class
        device_id = parts[3]
        message_type = "/".join(parts[4:])

        raw_payload = getattr(message, "payload", None)
        if not isinstance(raw_payload, (bytes, bytearray, memoryview)):
            _LOGGER.warning("GRIT MQTT message rejected: invalid payload")
            return

        try:
            payload_view = memoryview(raw_payload)
            if payload_view.nbytes > MAX_MQTT_PAYLOAD_SIZE:
                _LOGGER.warning("GRIT MQTT message rejected: payload too large")
                return
            payload_text = payload_view.tobytes().decode("utf-8")
        except (TypeError, ValueError, UnicodeDecodeError):
            _LOGGER.warning("GRIT MQTT message rejected: invalid UTF-8")
            return

        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            # Hub id and device id are allowed in logs; never log payload text.
            self._rate_limited_warning(
                "invalid_json",
                device_type,
                "GRIT MQTT message rejected: invalid JSON on "
                f"grit/{hub_id}/{device_type}/{device_id}/…",
            )
            return

        if not isinstance(payload, dict):
            _LOGGER.warning("GRIT MQTT message rejected: expected an object")
            return
        sanitized = self._sanitize_payload(payload)
        direct = sanitized.get("rssi")
        if message_type == "tel" and not (
            type(direct) in (int, float) and -200 <= direct <= 0
        ):
            # A gateway can attach its own RSSI as text. It must not mask
            # the device average or mark this as a direct signal update.
            sanitized.pop("rssi", None)
            # Hub mesh telemetry encodes [min, max, average, p95] as magnitudes.
            metrics = payload.get("r")
            if isinstance(metrics, list) and len(metrics) == 4:
                average = metrics[2]
                if type(average) in (int, float) and 0 <= average <= 120:
                    # Keep this derived reading distinct from direct RSSI for ordering.
                    sanitized["compact_rssi"] = -average
        if not sanitized:
            _LOGGER.debug(
                "GRIT MQTT message rejected: no supported payload"
            )
            return

        if not self._client_is_connected(client):
            return

        try:
            self._message_callback(
                hub_id,
                device_type,
                device_id,
                message_type,
                sanitized,
            )
        except Exception:  # The callback boundary must not stop Paho's loop.
            _LOGGER.error("GRIT MQTT message callback failed")
