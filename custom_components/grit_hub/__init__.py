"""GRIT Hub integration."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import time
from typing import Any, Mapping, NoReturn

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from .api import GritHubApiClient, GritHubApiError, GritHubValidationError
from .const import (
    CONF_BASE_URL,
    CONF_MQTT_HOST,
    CONF_MQTT_HUB_ID,
    CONF_MQTT_KEEPALIVE,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_PORT,
    CONF_MQTT_USERNAME,
    CONF_MQTT_USE_TLS,
    CONF_MQTT_VERIFY_TLS,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_VERIFY_SSL,
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TYPES,
    DOMAIN,
    ISSUE_HUB_VERSION_UNVERIFIED,
    ISSUE_LEGACY_MQTT_CREDENTIAL,
    MAX_MQTT_HOST_LENGTH,
    MAX_MQTT_HUB_ID_LENGTH,
    MAX_MQTT_USERNAME_LENGTH,
    MQTT_READY_TIMEOUT,
    PLATFORMS,
    REMOTE_TYPES,
    VERIFIED_HUB_VERSION_LABEL,
)
from .coordinator import GritHubCoordinator
from .hub import hub_version_is_verified, hub_version_label, parse_hub_software_version
from .mqtt_live import GritLiveMqtt

_LOGGER = logging.getLogger(__name__)

SERVICE_DEVICE_COMMAND = "device_command"
SERVICE_REFRESH_DEVICE = "refresh_device"
SERVICE_LOCATE_DEVICE = "locate_device"

_MQTT_CONFIG_ERROR = (
    "MQTT configuration is invalid; reconfigure this GRIT Hub entry"
)
_MQTT_NOT_READY_ERROR = "MQTT connection is not ready"

# Pre-0.2.0 installs could omit MQTT credentials and silently used this
# fleet-wide vendor pair. Kept only for runtime compatibility of those entries;
# never used by discovery or new config-flow probes.
_LEGACY_MQTT_USERNAME = "grit-readonly"
_LEGACY_MQTT_PASSWORD = "grit-readonly"

# Removed in v0.2.0 (F11): Hub requireHumanAdmin routes always 403 for API tokens.
_REMOVED_BUTTON_UNIQUE_IDS = frozenset(
    {
        "grit_hub_restart_service",
        "grit_hub_reboot",
    }
)


@dataclass(frozen=True, slots=True)
class _MqttSettings:
    """Validated MQTT settings retained only for client construction."""

    host: str
    port: int
    hub_id: str
    username: str | None
    password: str | None
    use_tls: bool
    verify_tls: bool
    keepalive: int
    uses_legacy_credential: bool = False


@dataclass(slots=True)
class GritHubRuntimeData:
    """Runtime objects for one config entry."""

    api: GritHubApiClient
    coordinator: GritHubCoordinator
    mqtt: GritLiveMqtt
    active: bool = True
    unloading: bool = False
    mqtt_stopped: bool = False
    login_rejected: bool = False
    ready_future: asyncio.Future[bool] | None = None
    hub_id: str = ""
    presence_frames: dict[str, dict[str, Any]] = field(default_factory=dict)


def _invalid_mqtt_config() -> ConfigEntryError:
    return ConfigEntryError(_MQTT_CONFIG_ERROR)


def _required_mqtt_text(
    data: Mapping[str, Any],
    key: str,
    maximum: int,
    *,
    topic_component: bool = False,
) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _invalid_mqtt_config()
    value = value.strip()
    if (
        not value
        or len(value) > maximum
        or not value.isprintable()
        or any(char.isspace() for char in value)
        or (topic_component and any(char in value for char in "/+#"))
    ):
        raise _invalid_mqtt_config()
    return value


def _required_mqtt_integer(
    data: Mapping[str, Any],
    key: str,
) -> int:
    value = data.get(key)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= 65535
    ):
        raise _invalid_mqtt_config()
    return value


def _required_mqtt_boolean(
    data: Mapping[str, Any],
    key: str,
) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise _invalid_mqtt_config()
    return value


def _validate_mqtt_settings(
    data: Mapping[str, Any],
) -> _MqttSettings:
    """Validate stored MQTT values before any API or MQTT network work."""
    host = _required_mqtt_text(
        data,
        CONF_MQTT_HOST,
        MAX_MQTT_HOST_LENGTH,
    )
    if any(char in host for char in "/\\"):
        raise _invalid_mqtt_config()
    hub_id = _required_mqtt_text(
        data,
        CONF_MQTT_HUB_ID,
        MAX_MQTT_HUB_ID_LENGTH,
        topic_component=True,
    )
    port = _required_mqtt_integer(data, CONF_MQTT_PORT)
    keepalive = _required_mqtt_integer(data, CONF_MQTT_KEEPALIVE)
    use_tls = _required_mqtt_boolean(data, CONF_MQTT_USE_TLS)
    verify_tls = _required_mqtt_boolean(data, CONF_MQTT_VERIFY_TLS)

    username_value = data.get(CONF_MQTT_USERNAME)
    if username_value is None:
        username = None
    elif not isinstance(username_value, str):
        raise _invalid_mqtt_config()
    else:
        username = username_value.strip() or None
        if username is not None and (
            len(username) > MAX_MQTT_USERNAME_LENGTH
            or not username.isprintable()
        ):
            raise _invalid_mqtt_config()

    password_value = data.get(CONF_MQTT_PASSWORD)
    if password_value is None:
        password = None
    elif not isinstance(password_value, str) or len(password_value) > 4096:
        raise _invalid_mqtt_config()
    else:
        password = password_value if password_value.strip() else None
    if password is not None and username is None:
        raise _invalid_mqtt_config()

    uses_legacy_credential = False
    if username is None and password is None:
        # Pre-0.2.0 entries stored blank credentials and used the vendor pair.
        username = _LEGACY_MQTT_USERNAME
        password = _LEGACY_MQTT_PASSWORD
        uses_legacy_credential = True
    elif (
        username == _LEGACY_MQTT_USERNAME
        and password == _LEGACY_MQTT_PASSWORD
    ):
        uses_legacy_credential = True

    return _MqttSettings(
        host=host,
        port=port,
        hub_id=hub_id,
        username=username,
        password=password,
        use_tls=use_tls,
        verify_tls=verify_tls,
        keepalive=keepalive,
        uses_legacy_credential=uses_legacy_credential,
    )


def _async_clear_repair_issues(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Remove all repair issues owned by this config entry."""
    ir.async_delete_issue(
        hass,
        DOMAIN,
        f"{ISSUE_LEGACY_MQTT_CREDENTIAL}_{entry.entry_id}",
    )
    ir.async_delete_issue(
        hass,
        DOMAIN,
        f"{ISSUE_HUB_VERSION_UNVERIFIED}_{entry.entry_id}",
    )


def _async_update_repair_issues(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    uses_legacy_credential: bool,
    hub_data: dict[str, Any] | None,
) -> None:
    """Create or clear non-fatal repair issues for this config entry."""
    # Released Hub builds through 1.1.1212 only show the shared reader.
    # Later/unknown builds may offer a replacement, but HA cannot issue it.
    version = parse_hub_software_version(hub_version_label(hub_data))
    if uses_legacy_credential and (version is None or version > (1, 1, 1212)):
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{ISSUE_LEGACY_MQTT_CREDENTIAL}_{entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LEGACY_MQTT_CREDENTIAL,
            data={"entry_id": entry.entry_id},
        )
    else:
        ir.async_delete_issue(
            hass,
            DOMAIN,
            f"{ISSUE_LEGACY_MQTT_CREDENTIAL}_{entry.entry_id}",
        )

    if hub_version_is_verified(hub_data):
        ir.async_delete_issue(
            hass,
            DOMAIN,
            f"{ISSUE_HUB_VERSION_UNVERIFIED}_{entry.entry_id}",
        )
    else:
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{ISSUE_HUB_VERSION_UNVERIFIED}_{entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_HUB_VERSION_UNVERIFIED,
            translation_placeholders={
                "hub_version": hub_version_label(hub_data) or "unknown",
                "verified_version": VERIFIED_HUB_VERSION_LABEL,
            },
            data={"entry_id": entry.entry_id},
        )


def _apply_mqtt_message(
    runtime: GritHubRuntimeData,
    hub_id: str,
    device_type: str,
    device_id: str,
    message_type: str,
    payload: dict[str, Any],
) -> None:
    """Apply a scheduled MQTT message only while this runtime is active."""
    if (
        not runtime.active
        or runtime.unloading
        or not runtime.coordinator.mqtt_connected
    ):
        return
    if device_type == "presence" and message_type in {"rt", "ze"}:
        if hub_id != runtime.hub_id or not any(
            isinstance(device, dict) and str(device.get("id")) == device_id
            for device in runtime.coordinator.data.get("devices", {}).get("presence", [])
        ):
            return
        frame = runtime.presence_frames.setdefault(device_id, {})
        if message_type == "rt" and isinstance(payload.get("tgts"), list):
            frame["targets"] = payload["tgts"]
            frame["target_at"] = time.monotonic()
        elif message_type == "ze":
            zone_id = payload.get("zid")
            occupied = payload.get("zoc")
            if zone_id in {"z1", "z2", "z3", "z4"} and occupied in (0, 1, False, True):
                frame.setdefault("zones", {})[zone_id] = bool(occupied)
        return
    runtime.coordinator.handle_mqtt_message(
        hub_id,
        device_type,
        device_id,
        message_type,
        payload,
    )
    if device_type == "presence" and message_type == "cov" and payload.get("occupied") in (0, False):
        runtime.presence_frames.setdefault(device_id, {}).pop("zones", None)


def _apply_mqtt_connection_state(
    runtime: GritHubRuntimeData,
    connected: bool,
) -> None:
    """Apply a scheduled broker state and complete initial readiness."""
    if not runtime.active or runtime.unloading:
        return
    if not connected:
        runtime.presence_frames.clear()
    changed = runtime.coordinator.set_mqtt_connected(connected)
    if connected and changed:
        runtime.coordinator.start_state_reconciliation(startup=True)
    ready_future = runtime.ready_future
    if ready_future is not None and not ready_future.done():
        ready_future.set_result(connected)


def _follow_devices(hass, entry, coordinator):
    """Retire only this entry's peripherals absent from a usable family list."""
    previous = None

    def reconcile():
        nonlocal previous
        inventory = coordinator.platform_inventory
        if inventory == previous or not inventory:
            return
        if ("hub" in coordinator.data.get("errors", {})
                or coordinator.hub_data.get("id") != entry.data.get(CONF_MQTT_HUB_ID)):
            return
        previous = inventory
        registry = dr.async_get(hass)
        for device in list(dr.async_entries_for_config_entry(registry, entry.entry_id)):
            for identifier in device.identifiers:
                if len(identifier) != 3 or identifier[0] != DOMAIN:
                    continue
                _, kind, key = identifier
                if kind in inventory and key not in inventory[kind]:
                    registry.async_remove_device(device.id)
                    break

    reconcile()
    entry.async_on_unload(coordinator.async_add_listener(reconcile))


def _remove_retired_button_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Remove Restart/Reboot button registry entries left from older versions."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id in _REMOVED_BUTTON_UNIQUE_IDS:
            registry.async_remove(entity.entity_id)


def _remove_compatibility_storage(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: GritHubRuntimeData,
) -> None:
    entries = hass.data.get(DOMAIN)
    if not isinstance(entries, dict):
        return
    stored = entries.get(entry.entry_id)
    if (
        isinstance(stored, dict)
        and stored.get("coordinator") is runtime.coordinator
    ):
        entries.pop(entry.entry_id, None)


def _clear_runtime_data(
    entry: ConfigEntry,
    runtime: GritHubRuntimeData,
) -> None:
    if getattr(entry, "runtime_data", None) is runtime:
        entry.runtime_data = None


async def _stop_runtime(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: GritHubRuntimeData,
    *,
    unloading: bool,
) -> None:
    """Deactivate callbacks, stop MQTT off-loop, and clear stored references."""
    runtime.active = False
    runtime.unloading = unloading
    ready_future = runtime.ready_future
    runtime.ready_future = None
    if ready_future is not None and not ready_future.done():
        ready_future.cancel()

    try:
        await runtime.coordinator.async_stop_state_reconciliation()
    finally:
        try:
            if not runtime.mqtt_stopped:
                runtime.mqtt_stopped = True
                await hass.async_add_executor_job(runtime.mqtt.stop)
        finally:
            _remove_compatibility_storage(hass, entry, runtime)
            _clear_runtime_data(entry, runtime)


async def _unload_partial_platforms(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Best-effort rollback after platform forwarding has begun."""
    try:
        unloaded = await hass.config_entries.async_unload_platforms(
            entry,
            PLATFORMS,
        )
    except Exception:
        _LOGGER.warning("GRIT platform rollback failed")
    else:
        if not unloaded:
            _LOGGER.warning("GRIT platform rollback was incomplete")


async def _raise_mqtt_not_ready(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: GritHubRuntimeData,
) -> NoReturn:
    await _stop_runtime(
        hass,
        entry,
        runtime,
        unloading=False,
    )
    if runtime.login_rejected:
        raise ConfigEntryAuthFailed("MQTT login rejected") from None
    raise ConfigEntryNotReady(_MQTT_NOT_READY_ERROR) from None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Set up GRIT REST discovery, then prove MQTT readiness."""
    existing_runtime = getattr(entry, "runtime_data", None)
    if (
        isinstance(existing_runtime, GritHubRuntimeData)
        and existing_runtime.active
        and not existing_runtime.unloading
    ):
        return True

    settings = _validate_mqtt_settings(entry.data)

    api = GritHubApiClient(
        hass,
        entry.data[CONF_BASE_URL],
        entry.data[CONF_TOKEN],
        entry.data.get(CONF_VERIFY_SSL, True),
    )
    coordinator = GritHubCoordinator(
        hass,
        api,
        entry.options.get(
            CONF_SCAN_INTERVAL,
            entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        ),
        expected_mqtt_hub_id=settings.hub_id,
    )
    await coordinator.async_setup_inventory()

    runtime: GritHubRuntimeData

    def mqtt_message_callback(
        hub_id: str,
        device_type: str,
        device_id: str,
        message_type: str,
        payload: dict[str, Any],
    ) -> None:
        hass.loop.call_soon_threadsafe(
            _apply_mqtt_message,
            runtime,
            hub_id,
            device_type,
            device_id,
            message_type,
            payload,
        )

    def mqtt_connection_state_callback(connected: bool) -> None:
        hass.loop.call_soon_threadsafe(
            _apply_mqtt_connection_state,
            runtime,
            connected,
        )

    def login_rejected() -> None:
        if not runtime.active or runtime.unloading:
            return
        if runtime.ready_future is not None:
            runtime.login_rejected = True
        else:
            entry.async_start_reauth(hass)

    mqtt = GritLiveMqtt(
        settings.host,
        settings.port,
        mqtt_message_callback,
        username=settings.username,
        password=settings.password,
        keepalive=settings.keepalive,
        use_tls=settings.use_tls,
        verify_tls=settings.verify_tls,
        connection_state_callback=mqtt_connection_state_callback,
        auth_failure_callback=lambda: hass.loop.call_soon_threadsafe(login_rejected),
        expected_hub_id=settings.hub_id,
    )
    runtime = GritHubRuntimeData(
        api=api,
        coordinator=coordinator,
        mqtt=mqtt,
        ready_future=hass.loop.create_future(),
        hub_id=settings.hub_id,
    )

    try:
        started = await hass.async_add_executor_job(mqtt.start)
    except asyncio.CancelledError:
        await _stop_runtime(
            hass,
            entry,
            runtime,
            unloading=False,
        )
        raise
    except Exception:
        await _raise_mqtt_not_ready(hass, entry, runtime)
    if not started:
        await _raise_mqtt_not_ready(hass, entry, runtime)

    try:
        ready = await asyncio.wait_for(
            asyncio.shield(runtime.ready_future),
            timeout=MQTT_READY_TIMEOUT,
        )
    except asyncio.TimeoutError:
        await _raise_mqtt_not_ready(hass, entry, runtime)
    except asyncio.CancelledError:
        await _stop_runtime(
            hass,
            entry,
            runtime,
            unloading=False,
        )
        raise
    if not ready or not coordinator.mqtt_connected:
        await _raise_mqtt_not_ready(hass, entry, runtime)
    runtime.ready_future = None

    forwarding_started = False
    try:
        entry.runtime_data = runtime
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "coordinator": coordinator,
            "runtime": runtime,
        }
        _remove_retired_button_entities(hass, entry)
        _follow_devices(hass, entry, coordinator)
        entry.async_on_unload(coordinator.async_add_listener(coordinator.monitor_tools))
        coordinator.monitor_tools()
        # Platforms load concurrently. Register the Hub before any children.
        coordinator.hub_device_id = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "hub")},
        ).id
        _async_update_repair_issues(
            hass,
            entry,
            uses_legacy_credential=settings.uses_legacy_credential,
            hub_data=coordinator.hub_data,
        )
        forwarding_started = True
        await hass.config_entries.async_forward_entry_setups(
            entry,
            PLATFORMS,
        )
        from .presence_ui import async_register_presence_ui
        await async_register_presence_ui(hass)
        _register_services(hass)
    except asyncio.CancelledError:
        try:
            if forwarding_started:
                await _unload_partial_platforms(hass, entry)
        finally:
            await _stop_runtime(
                hass,
                entry,
                runtime,
                unloading=False,
            )
        raise
    except Exception:
        try:
            if forwarding_started:
                await _unload_partial_platforms(hass, entry)
        finally:
            await _stop_runtime(
                hass,
                entry,
                runtime,
                unloading=False,
            )
        raise

    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Unload platforms before deactivating and stopping MQTT."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry,
        PLATFORMS,
    )
    if not unload_ok:
        return False

    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, GritHubRuntimeData):
        await _stop_runtime(
            hass,
            entry,
            runtime,
            unloading=True,
        )
    else:
        entries = hass.data.get(DOMAIN)
        if isinstance(entries, dict):
            entries.pop(entry.entry_id, None)
    _async_clear_repair_issues(hass, entry)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow manual removal of devices absent from the last complete inventory.

    Returns False while a device is still
    present in the last successful complete Hub inventory, or when inventory
    completeness is unknown.
    """
    grit_identifiers: set[tuple[str, str]] = set()
    for identifier in device_entry.identifiers:
        if not isinstance(identifier, tuple) or not identifier:
            continue
        if identifier[0] != DOMAIN:
            continue
        if len(identifier) == 2 and identifier[1] == "hub":
            return False
        if len(identifier) == 3:
            device_type, device_id = identifier[1], identifier[2]
            if isinstance(device_type, str) and isinstance(device_id, str):
                grit_identifiers.add((device_type, device_id))
    if not grit_identifiers:
        return False

    runtime = getattr(config_entry, "runtime_data", None)
    coordinator = getattr(runtime, "coordinator", None)
    if coordinator is None:
        stored = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
        if isinstance(stored, dict):
            coordinator = stored.get("coordinator")
    inventory = getattr(coordinator, "last_complete_inventory", None)
    if inventory is None:
        return False
    if any(ident in inventory for ident in grit_identifiers):
        return False
    return True


def _first_api(hass: HomeAssistant) -> GritHubApiClient:
    return _first_coordinator(hass).api


def _first_coordinator(hass: HomeAssistant) -> GritHubCoordinator:
    entries = hass.data.get(DOMAIN, {})
    if not entries:
        raise HomeAssistantError("No GRIT Hub instance is configured")
    return next(iter(entries.values()))["coordinator"]


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_DEVICE_COMMAND):
        return

    async def device_command(call: ServiceCall) -> None:
        api = _first_api(hass)
        try:
            await api.call_command(
                call.data["device_type"],
                call.data["device_id"],
                call.data["command_name"],
                call.data["action"],
                call.data.get("remote_type", "api"),
            )
            await _first_coordinator(hass).async_request_refresh()
        except GritHubValidationError as err:
            raise ServiceValidationError(str(err)) from err
        except GritHubApiError as err:
            raise HomeAssistantError(str(err)) from err

    async def refresh_device(call: ServiceCall) -> None:
        api = _first_api(hass)
        try:
            await api.refresh_device(call.data["device_type"], call.data["device_id"])
            await _first_coordinator(hass).async_request_refresh()
        except GritHubValidationError as err:
            raise ServiceValidationError(str(err)) from err
        except GritHubApiError as err:
            raise HomeAssistantError(str(err)) from err

    async def locate_device(call: ServiceCall) -> None:
        api = _first_api(hass)
        try:
            await api.locate_device(call.data["device_type"], call.data["device_id"])
        except GritHubValidationError as err:
            raise ServiceValidationError(str(err)) from err
        except GritHubApiError as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_DEVICE_COMMAND,
        device_command,
        schema=vol.Schema({
            vol.Required("device_type"): vol.In(list(DEVICE_TYPES)),
            vol.Required("device_id"): vol.Any(str, int),
            vol.Required("command_name"): str,
            vol.Required("action"): str,
            vol.Optional("remote_type", default="api"): vol.In(sorted(REMOTE_TYPES)),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_DEVICE,
        refresh_device,
        schema=vol.Schema({
            vol.Required("device_type"): vol.In(list(DEVICE_TYPES)),
            vol.Required("device_id"): vol.Any(str, int),
        }),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LOCATE_DEVICE,
        locate_device,
        schema=vol.Schema({
            vol.Required("device_type"): vol.In(list(DEVICE_TYPES)),
            vol.Required("device_id"): vol.Any(str, int),
        }),
    )
