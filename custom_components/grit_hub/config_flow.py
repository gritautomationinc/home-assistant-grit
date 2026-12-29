"""Config flow for GRIT Hub."""
from __future__ import annotations

import asyncio
from functools import partial
import threading
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .api import GritHubApiClient, GritHubApiError
from .auth import InvalidBearerToken, validate_bearer_token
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
    DEFAULT_MQTT_KEEPALIVE,
    DEFAULT_MQTT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_MQTT_HOST_LENGTH,
    MAX_MQTT_HUB_ID_LENGTH,
    MAX_MQTT_USERNAME_LENGTH,
    MQTT_DISCOVERY_TIMEOUT,
)
from .discovery import (
    extract_rest_mqtt_discovery,
    passive_mqtt_discover,
)

_MAX_BASE_URL_LENGTH = 2048
_MAX_MQTT_PASSWORD_LENGTH = 4096
_CONF_SHOW_ADVANCED = "show_advanced"
_PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


class _InputError(ValueError):
    """Local form validation error without user-provided values."""

    def __init__(self, field: str, code: str) -> None:
        super().__init__(code)
        self.field = field
        self.code = code


def _text(
    data: dict[str, Any],
    field: str,
    maximum: int,
    code: str,
    *,
    topic_component: bool = False,
) -> str:
    value = data.get(field)
    if not isinstance(value, str):
        raise _InputError(field, code)
    value = value.strip()
    if (
        not value
        or len(value) > maximum
        or not value.isprintable()
        or (topic_component and any(char in value for char in "/+#"))
    ):
        raise _InputError(field, code)
    return value


def _integer(
    data: dict[str, Any],
    field: str,
    default: int,
    minimum: int,
    maximum: int,
    code: str,
) -> int:
    value = data.get(field, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise _InputError(field, code)
    return value


def _boolean(
    data: dict[str, Any],
    field: str,
    default: bool,
    code: str,
) -> bool:
    value = data.get(field, default)
    if not isinstance(value, bool):
        raise _InputError(field, code)
    return value


def _token(
    data: dict[str, Any],
    field: str,
    code: str,
    existing: dict[str, Any] | None,
) -> str:
    value = data.get(field)
    if value is not None and not (
        isinstance(value, str) and not value.strip()
    ):
        try:
            return validate_bearer_token(value)
        except InvalidBearerToken:
            raise _InputError(field, code)
    if existing is not None:
        stored = existing.get(field)
        try:
            return validate_bearer_token(stored)
        except InvalidBearerToken:
            pass
    raise _InputError(field, code)


def _username(data: dict[str, Any]) -> str | None:
    value = data.get(CONF_MQTT_USERNAME)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _InputError(CONF_MQTT_USERNAME, "invalid_mqtt_username")
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_MQTT_USERNAME_LENGTH or not value.isprintable():
        raise _InputError(CONF_MQTT_USERNAME, "invalid_mqtt_username")
    return value


def _password(data: dict[str, Any]) -> str | None:
    value = data.get(CONF_MQTT_PASSWORD)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > _MAX_MQTT_PASSWORD_LENGTH:
        raise _InputError(CONF_MQTT_PASSWORD, "invalid_mqtt_password")
    return value if value.strip() else None


def _normalize_api_config(
    data: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate the small initial REST form without MQTT assumptions."""
    base_url = _text(
        data, CONF_BASE_URL, _MAX_BASE_URL_LENGTH, "invalid_base_url"
    ).rstrip("/")
    try:
        parsed = urlsplit(base_url)
        hostname = parsed.hostname
    except ValueError as err:
        raise _InputError(CONF_BASE_URL, "invalid_base_url") from err
    if (
        not base_url
        or parsed.scheme not in {"http", "https"}
        or hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise _InputError(CONF_BASE_URL, "invalid_base_url")
    return {
        CONF_BASE_URL: base_url,
        CONF_TOKEN: _token(data, CONF_TOKEN, "invalid_token", existing),
        CONF_VERIFY_SSL: _boolean(
            data, CONF_VERIFY_SSL, True, "invalid_verify_ssl"
        ),
    }


def _normalize_config(
    data: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and normalize the complete stored configuration."""
    normalized = _normalize_api_config(data, existing=existing)
    normalized[CONF_SCAN_INTERVAL] = _integer(
        data,
        CONF_SCAN_INTERVAL,
        DEFAULT_SCAN_INTERVAL,
        10,
        3600,
        "invalid_scan_interval",
    )

    mqtt_host = _text(
        data,
        CONF_MQTT_HOST,
        MAX_MQTT_HOST_LENGTH,
        "invalid_mqtt_host",
    )
    if (
        any(char.isspace() for char in mqtt_host)
        or any(char in mqtt_host for char in "/\\")
    ):
        raise _InputError(CONF_MQTT_HOST, "invalid_mqtt_host")
    normalized[CONF_MQTT_HOST] = mqtt_host
    normalized[CONF_MQTT_PORT] = _integer(
        data,
        CONF_MQTT_PORT,
        DEFAULT_MQTT_PORT,
        1,
        65535,
        "invalid_mqtt_port",
    )

    mqtt_hub_id = _text(
        data,
        CONF_MQTT_HUB_ID,
        MAX_MQTT_HUB_ID_LENGTH,
        "invalid_mqtt_hub_id",
        topic_component=True,
    )
    if any(char.isspace() for char in mqtt_hub_id):
        raise _InputError(CONF_MQTT_HUB_ID, "invalid_mqtt_hub_id")
    normalized[CONF_MQTT_HUB_ID] = mqtt_hub_id

    stored_username = _username(existing) if existing is not None else None
    if existing is not None and CONF_MQTT_USERNAME not in data:
        username = stored_username
    else:
        username = _username(data)
    supplied_password = _password(data)
    if username is None and supplied_password is not None:
        raise _InputError(
            CONF_MQTT_PASSWORD, "mqtt_password_requires_username"
        )
    if username is None:
        password = None
    elif supplied_password is not None:
        password = supplied_password
    elif existing is not None and username == stored_username:
        stored = existing.get(CONF_MQTT_PASSWORD)
        password = stored if isinstance(stored, str) else None
    else:
        password = None
    # New installs always require credentials. Reconfigure may retain a legacy
    # blank pair already stored on the entry, but cannot clear or leave a
    # username without a password.
    if username is None or password is None:
        legacy_blank = (
            existing is not None
            and stored_username is None
            and not isinstance(existing.get(CONF_MQTT_PASSWORD), str)
        )
        if not legacy_blank or username is not None or password is not None:
            if username is None:
                raise _InputError(
                    CONF_MQTT_USERNAME, "mqtt_credentials_required"
                )
            raise _InputError(
                CONF_MQTT_PASSWORD, "mqtt_credentials_required"
            )
    normalized[CONF_MQTT_USERNAME] = username
    normalized[CONF_MQTT_PASSWORD] = password

    use_tls = _boolean(
        data, CONF_MQTT_USE_TLS, False, "invalid_mqtt_tls"
    )
    verify_tls = _boolean(
        data, CONF_MQTT_VERIFY_TLS, True, "invalid_mqtt_tls"
    )
    normalized[CONF_MQTT_USE_TLS] = use_tls
    normalized[CONF_MQTT_VERIFY_TLS] = verify_tls if use_tls else True
    normalized[CONF_MQTT_KEEPALIVE] = _integer(
        data,
        CONF_MQTT_KEEPALIVE,
        DEFAULT_MQTT_KEEPALIVE,
        1,
        65535,
        "invalid_mqtt_keepalive",
    )
    return normalized


def _api_schema(
    defaults: dict[str, Any] | None = None,
    *,
    reconfigure: bool = False,
) -> dict[Any, Any]:
    defaults = defaults or {}
    base_url = (
        vol.Required(CONF_BASE_URL, default=defaults[CONF_BASE_URL])
        if CONF_BASE_URL in defaults
        else vol.Required(CONF_BASE_URL)
    )
    token = (
        vol.Optional(CONF_TOKEN)
        if reconfigure
        else vol.Required(CONF_TOKEN)
    )
    return {
        base_url: str,
        token: _PASSWORD_SELECTOR,
        vol.Required(
            CONF_VERIFY_SSL,
            default=defaults.get(CONF_VERIFY_SSL, True),
        ): bool,
    }


def _mqtt_broker_schema(default: str | None = None) -> vol.Schema:
    """Ask only for the broker address missing from REST discovery."""
    host = (
        vol.Required(CONF_MQTT_HOST, default=default)
        if default
        else vol.Required(CONF_MQTT_HOST)
    )
    return vol.Schema({host: str})


def _advanced_schema_fields(
    defaults: dict[str, Any] | None = None,
    *,
    redact_username: bool = False,
) -> dict[Any, Any]:
    defaults = defaults or {}
    username = (
        vol.Optional(CONF_MQTT_USERNAME)
        if redact_username
        else vol.Optional(
            CONF_MQTT_USERNAME,
            default=defaults.get(CONF_MQTT_USERNAME) or "",
        )
    )
    return {
        vol.Required(
            CONF_SCAN_INTERVAL,
            default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        ): int,
        vol.Required(
            CONF_MQTT_HOST,
            default=defaults.get(CONF_MQTT_HOST, ""),
        ): str,
        vol.Required(
            CONF_MQTT_PORT,
            default=defaults.get(CONF_MQTT_PORT, DEFAULT_MQTT_PORT),
        ): int,
        vol.Required(
            CONF_MQTT_HUB_ID,
            default=defaults.get(CONF_MQTT_HUB_ID, ""),
        ): str,
        username: str,
        vol.Optional(CONF_MQTT_PASSWORD): _PASSWORD_SELECTOR,
        vol.Optional(
            CONF_MQTT_USE_TLS,
            default=defaults.get(CONF_MQTT_USE_TLS, False),
        ): bool,
        vol.Optional(
            CONF_MQTT_VERIFY_TLS,
            default=defaults.get(CONF_MQTT_VERIFY_TLS, True),
        ): bool,
        vol.Optional(
            CONF_MQTT_KEEPALIVE,
            default=defaults.get(
                CONF_MQTT_KEEPALIVE, DEFAULT_MQTT_KEEPALIVE
            ),
        ): int,
    }


def _config_schema(
    defaults: dict[str, Any] | None = None,
    *,
    reconfigure: bool = False,
) -> vol.Schema:
    fields = _api_schema(defaults, reconfigure=reconfigure)
    fields.update(
        _advanced_schema_fields(defaults, redact_username=reconfigure)
    )
    return vol.Schema(fields)


def _api_failure_code(error: Exception) -> str:
    """Map only a proven HTTP authentication rejection specially."""
    if (
        isinstance(error, GritHubApiError)
        and getattr(error, "http_status", None) == 401
    ):
        return "invalid_auth"
    return "cannot_connect"

def _valid_authenticated_hub(value: Any) -> bool:
    """Require a non-empty sanitized object from the authenticated route."""
    return isinstance(value, dict) and bool(value)


class GritHubConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure GRIT REST and discover bounded MQTT settings."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        super().__init__()
        self._pending_api: dict[str, Any] | None = None
        self._advanced_defaults: dict[str, Any] = {}

    def _show_advanced_form(
        self,
        errors: dict[str, str] | None = None,
    ):
        """Show advanced overrides without exposing pending secrets."""
        return self.async_show_form(
            step_id="advanced",
            data_schema=vol.Schema(
                _advanced_schema_fields(self._advanced_defaults)
            ),
            errors=errors or {},
        )

    async def _async_validate_mqtt(
        self,
        config: dict[str, Any],
    ) -> bool:
        """Require one bounded connection and exact successful subscription.

        Never probes with a built-in password. Missing credentials fail closed.
        """
        username = config.get(CONF_MQTT_USERNAME)
        password = config.get(CONF_MQTT_PASSWORD)
        if (
            not isinstance(username, str)
            or not username
            or not isinstance(password, str)
            or not password
        ):
            return False

        cancel_event = threading.Event()
        try:
            probe = await self.hass.async_add_executor_job(
                partial(
                    passive_mqtt_discover,
                    config[CONF_MQTT_HOST],
                    config[CONF_MQTT_PORT],
                    timeout=MQTT_DISCOVERY_TIMEOUT,
                    expected_hub_id=config[CONF_MQTT_HUB_ID],
                    username=username,
                    password=password,
                    use_tls=config[CONF_MQTT_USE_TLS],
                    verify_tls=config[CONF_MQTT_VERIFY_TLS],
                    keepalive=config[CONF_MQTT_KEEPALIVE],
                    cancel_event=cancel_event,
                )
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        except Exception:
            return False

        try:
            return (
                probe.connected is True
                and probe.hub_id == config[CONF_MQTT_HUB_ID]
            )
        except Exception:
            return False

    async def _async_discover_installation(
        self,
        api_config: dict[str, Any],
        hub: dict[str, Any] | None,
    ):
        rest = extract_rest_mqtt_discovery([hub])

        defaults: dict[str, Any] = {
            CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
            CONF_MQTT_HOST: rest.host or "",
            CONF_MQTT_PORT: DEFAULT_MQTT_PORT,
            CONF_MQTT_HUB_ID: rest.hub_id or "",
            CONF_MQTT_USERNAME: None,
            CONF_MQTT_PASSWORD: None,
            CONF_MQTT_USE_TLS: False,
            CONF_MQTT_VERIFY_TLS: True,
            CONF_MQTT_KEEPALIVE: DEFAULT_MQTT_KEEPALIVE,
        }

        self._pending_api = api_config
        self._advanced_defaults = defaults

        # Never probe MQTT with a built-in password. Collect explicit credentials
        # via the advanced form (or broker host first when the API omitted it).
        if rest.hub_id is None:
            return self._show_advanced_form()
        if rest.host is None:
            return await self.async_step_mqtt_broker()
        return self._show_advanced_form()

    _discovered_url: str | None = None

    async def async_step_zeroconf(self, discovery_info):
        """Use the advertised address only as a suggested form value."""
        # Extenders advertise the same service. Never offer their address for Hub login.
        if discovery_info.properties.get("devicetype") != "hub":
            return self.async_abort(reason="not_hub")
        host = discovery_info.hostname.rstrip(".") if discovery_info.hostname else ""
        if not host or any(not (c.isalnum() or c in ".-") for c in host):
            return self.async_abort(reason="cannot_connect")
        hub_id = extract_rest_mqtt_discovery(
            [{"id": discovery_info.properties.get("deviceid")}]
        ).hub_id
        self._discovered_url = f"http://{host}"
        await self.async_set_unique_id(hub_id or self._discovered_url)
        self._abort_if_unique_id_configured()
        if hub_id and self._known_hub(hub_id):
            return self.async_abort(reason="already_configured")
        return await self.async_step_user()

    def _known_hub(self, hub_id):
        # Entries created before discovery used a URL as the unique ID.
        return any(
            entry.data.get(CONF_MQTT_HUB_ID) == hub_id
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ):
        errors: dict[str, str] = {}
        if user_input is not None:
            self._pending_api = None
            self._advanced_defaults = {}
            try:
                normalized = _normalize_api_config(user_input)
            except _InputError as err:
                errors[err.field] = err.code
            else:
                await self.async_set_unique_id(normalized[CONF_BASE_URL])
                self._abort_if_unique_id_configured()
                api = GritHubApiClient(
                    self.hass,
                    normalized[CONF_BASE_URL],
                    normalized[CONF_TOKEN],
                    normalized[CONF_VERIFY_SSL],
                )
                try:
                    hub = await api.get_hub()
                    if not _valid_authenticated_hub(hub):
                        raise GritHubApiError(
                            "Authenticated hub response is invalid"
                        )
                except asyncio.CancelledError:
                    raise
                except GritHubApiError as err:
                    errors["base"] = _api_failure_code(err)
                except Exception:
                    errors["base"] = "cannot_connect"
                else:
                    hub_id = extract_rest_mqtt_discovery([hub]).hub_id
                    if hub_id:
                        await self.async_set_unique_id(hub_id)
                        self._abort_if_unique_id_configured()
                        if self._known_hub(hub_id):
                            return self.async_abort(reason="already_configured")
                    return await self._async_discover_installation(
                        normalized,
                        hub,
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_api_schema(
                {CONF_BASE_URL: self._discovered_url} if self._discovered_url else {}
            )),
            errors=errors,
        )

    async def async_step_mqtt_broker(
        self,
        user_input: dict[str, Any] | None = None,
    ):
        """Request only the broker address omitted by the authenticated API."""
        if (
            self._pending_api is None
            or not self._advanced_defaults.get(CONF_MQTT_HUB_ID)
        ):
            return await self.async_step_user()

        errors: dict[str, str] = {}
        if user_input is not None:
            combined = {**self._pending_api, **self._advanced_defaults}
            combined[CONF_MQTT_HOST] = user_input.get(CONF_MQTT_HOST)
            try:
                # Validate host only; credentials are collected next.
                host = _text(
                    combined,
                    CONF_MQTT_HOST,
                    MAX_MQTT_HOST_LENGTH,
                    "invalid_mqtt_host",
                )
                if (
                    any(char.isspace() for char in host)
                    or any(char in host for char in "/\\")
                ):
                    raise _InputError(CONF_MQTT_HOST, "invalid_mqtt_host")
            except _InputError as err:
                errors[err.field] = err.code
            else:
                self._advanced_defaults[CONF_MQTT_HOST] = host
                return self._show_advanced_form()

        return self.async_show_form(
            step_id="mqtt_broker",
            data_schema=_mqtt_broker_schema(),
            errors=errors,
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ):
        # Confirm without credentials is no longer used; keep the step as a
        # redirect to advanced MQTT credential collection.
        if self._pending_api is None:
            return await self.async_step_user()
        return await self.async_step_advanced()

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ):
        if self._pending_api is None:
            return await self.async_step_user()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                normalized = _normalize_config(
                    {**self._pending_api, **user_input}
                )
            except _InputError as err:
                errors[err.field] = err.code
            else:
                if await self._async_validate_mqtt(normalized):
                    return self.async_create_entry(
                        title="GRIT Hub",
                        data=normalized,
                    )
                errors["base"] = "mqtt_cannot_connect"
        return self._show_advanced_form(errors)

    async def async_step_reauth(self, entry_data):
        """Replace only the rejected MQTT login on this entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            try:
                credentials = {
                    CONF_MQTT_USERNAME: _username(user_input),
                    CONF_MQTT_PASSWORD: _password(user_input),
                }
            except _InputError as err:
                errors[err.field] = err.code
            else:
                if not all(credentials.values()):
                    errors["base"] = "mqtt_credentials_required"
                elif await self._async_validate_mqtt({**entry.data, **credentials}):
                    return self.async_update_reload_and_abort(
                        entry, data_updates=credentials, reload_even_if_entry_is_unchanged=True
                    )
                else:
                    errors["base"] = "mqtt_cannot_connect"
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_MQTT_USERNAME): str,
                vol.Required(CONF_MQTT_PASSWORD): _PASSWORD_SELECTOR,
            }),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ):
        entry = self._get_reconfigure_entry()
        defaults = dict(entry.data)
        defaults[CONF_SCAN_INTERVAL] = entry.options.get(
            CONF_SCAN_INTERVAL,
            entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                normalized = _normalize_config(
                    user_input, existing=entry.data
                )
            except _InputError as err:
                errors[err.field] = err.code
            else:
                api = GritHubApiClient(
                    self.hass,
                    normalized[CONF_BASE_URL],
                    normalized[CONF_TOKEN],
                    normalized[CONF_VERIFY_SSL],
                )
                try:
                    hub = await api.get_hub()
                    if not _valid_authenticated_hub(hub):
                        raise GritHubApiError(
                            "Authenticated hub response is invalid"
                        )
                except asyncio.CancelledError:
                    raise
                except GritHubApiError as err:
                    errors["base"] = _api_failure_code(err)
                except Exception:
                    errors["base"] = "cannot_connect"
                else:
                    if await self._async_validate_mqtt(normalized):
                        self.hass.config_entries.async_update_entry(
                            entry,
                            options={
                                **entry.options,
                                CONF_SCAN_INTERVAL: normalized[
                                    CONF_SCAN_INTERVAL
                                ],
                            },
                        )
                        return self.async_update_reload_and_abort(
                            entry,
                            data_updates=normalized,
                        )
                    errors["base"] = "mqtt_cannot_connect"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_config_schema(defaults, reconfigure=True),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return GritHubOptionsFlow(config_entry)


class GritHubOptionsFlow(config_entries.OptionsFlowWithReload):
    """Configure polling options."""

    def __init__(self, config_entry) -> None:
        # Home Assistant may expose `config_entry` as a read-only attribute on
        # OptionsFlow instances; avoid assigning to it directly.
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SCAN_INTERVAL,
                        default=self._config_entry.options.get(
                            CONF_SCAN_INTERVAL,
                            self._config_entry.data.get(
                                CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                            ),
                        ),
                    ): vol.All(
                        int,
                        vol.Range(min=10, max=3600),
                    )
                }
            ),
        )
