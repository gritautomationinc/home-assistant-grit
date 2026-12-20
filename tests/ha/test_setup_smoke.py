"""Minimal Home Assistant smoke test (CI-only).

This module must be import-safe for `python3 -m unittest discover -s tests`.
The real test content activates only when GRIT_HUB_HA_SMOKE=1 is set.
"""

from __future__ import annotations

import os


if os.environ.get("GRIT_HUB_HA_SMOKE") == "1":
    import asyncio
    from aiohttp import web
    import pytest
    from pytest_homeassistant.common import MockConfigEntry
    from types import SimpleNamespace
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.grit_hub.const import (
        CONF_BASE_URL,
        CONF_MQTT_HOST,
        CONF_MQTT_HUB_ID,
        CONF_MQTT_KEEPALIVE,
        CONF_MQTT_PASSWORD,
        CONF_MQTT_PORT,
        CONF_MQTT_USE_TLS,
        CONF_MQTT_USERNAME,
        CONF_MQTT_VERIFY_TLS,
        CONF_TOKEN,
        CONF_VERIFY_SSL,
        DEFAULT_MQTT_KEEPALIVE,
        DEFAULT_MQTT_PORT,
        DEVICE_TYPES,
        DOMAIN,
    )

    _HUB_ID = "0123456789abcdef0123456789abcdef"


    @pytest.fixture(name="hub_server")
    async def hub_server_fixture(aiohttp_server, socket_enabled):
        """Fake Hub API server for first refresh."""

        async def _health_check(_request: web.Request) -> web.Response:
            return web.json_response({"ok": True})

        async def _hub(_request: web.Request) -> web.Response:
            # Minimal fields required by `sanitize_hub_data`.
            return web.json_response(
                {
                    "id": _request.app["identity"]["id"],
                    "displayName": "Test Hub",
                    "hubVersion": "1.1.1197",
                }
            )

        collections = {
            "outlet": [{"id": "plug-one"}],
            "powerbank": [{"id": "bank-one"}],
            "collector": [{"id": "collector-one", "displayName": "Test Collector"}],
            "gate": [{"id": "gate-one", "displayName": "Test Gate",
                      "ampWarning": True, "gateClosed": 50, "gateOpen": 96, "version": "1.2.0"}],
            "airquality": [
                {
                    "id": "air-one",
                    "displayName": "Test Air",
                    "controlType": "inline",
                    "overrideOnTimer": 30,
                }
            ],
            "climate": [{"id": "climate-one", "displayName": "Test Climate"}],
            "pressure": [{"id": "pressure-one", "displayName": "Test Pressure"}],
        }

        async def _collection(request: web.Request, device_type: str) -> web.Response:
            return web.json_response(collections.get(device_type, []))

        async def _locate(request: web.Request) -> web.Response:
            request.app["locate_calls"].append(
                (request.match_info["device_type"], request.match_info["device_id"])
            )
            return web.json_response({"ok": True})

        async def _telemetry(request):
            return web.json_response({"success": True})

        async def _updates(request):
            return web.json_response(request.app["offers"])

        async def _versions(request):
            return web.json_response({"devices": [{"deviceType": "gate", "version": "1.2.0"}]})

        async def _start_update(request):
            request.app["installs"].append((request.method, request.path, dict(request.query)))
            return web.json_response({"isRunning": True})

        async def _daily(request):
            assert request.query["period"] == "today"
            assert request.query["includeSessions"] == "1"
            sessions = [
                {"deviceId": key, "deviceType": kind, "durationSeconds": 60, "estimatedKwh": 0.005,
                 "estimatedCost": 0, "peakA": 3, "coveragePercent": 80, "highCurrentMoves24h": 2,
                 "moves24h": 7, "startedAt": "2026-12-14T23:59:30Z", "endedAt": "2026-12-15T00:00:30Z"}
                for kind, key in (("trigger", "tool-one"), ("gate", "gate-one"), ("collector", "collector-one"),
                                  ("powerbank", "bank-one"), ("outlet", "plug-one"))
            ]
            return web.json_response({"lastSessions": sessions, "tools": [
                {"toolId": "tool-one", "runtimeHours": 1.25, "kwh": 0.75},
                {"toolId": "other", "runtimeHours": 9, "kwh": 99},
            ]})

        async def _current(request):
            return web.json_response({"id": "tool-one", "sensorCurrent": 3.75, "sensorMaxCurrent": 6.0,
                                      "powerTimeDuration": 60000, "voltAmpHours": 7.5, "state": True})

        async def _detail(request):
            key = request.match_info["key"]
            return web.json_response({
                "id": key, "onlineStatus": True, "state": False,
                "gatePosition": 50, "stateChanging": False,
            })

        app = web.Application()
        app["identity"] = {"id": _HUB_ID}
        app["collections"] = collections
        app.router.add_post("/api/device/mesh-telemetry/refresh/{kind}/{key}", _telemetry)
        app["offers"] = {
            "systemUpdateAvailable": True, "systemUpdateChecksum": "a" * 64,
            "releaseNotes": "Improved reporting",
            "releaseNotesDocument": {"to": {"version": "1.1.1200", "checksum": "a" * 64}},
            "collector": None, "gate": {"count": 2, "data": [{"version": "1.2.1"}]},
        }
        app["installs"] = []
        app.router.add_get("/api/update/status", _updates)
        app.router.add_get("/api/update/devices", _versions)
        app.router.add_get("/api/update/hub", _start_update)
        app.router.add_post("/api/update/gate", _start_update)
        app.router.add_post("/api/update", _start_update)
        app.router.add_get("/api/energy/tool-energy", _daily)
        app.router.add_get("/api/trigger/tool-one", _current)
        for kind in ("collector", "gate", "airquality"):
            app.router.add_get("/api/" + kind + "/{key}", _detail)
        app.router.add_get("/health-check", _health_check)
        app.router.add_get("/api/hub", _hub)
        for device_type in (*DEVICE_TYPES, "outlet"):
            app.router.add_get(
                f"/api/{device_type}",
                lambda request, device_type=device_type: _collection(request, device_type),
            )
        app["locate_calls"] = []
        app.router.add_get("/api/device/locate/{device_type}/{device_id}", _locate)
        return await aiohttp_server(app)


    def _mqtt_start_smoke(self) -> bool:  # noqa: ANN001
        """Pretend the MQTT client connected, without importing paho-mqtt."""
        if getattr(self, "_connection_state_callback", None) is not None:
            self._connection_state_callback(True)
        return True


    def _mqtt_stop_smoke(self) -> None:  # noqa: ANN001
        if getattr(self, "_connection_state_callback", None) is not None:
            self._connection_state_callback(False)


    @pytest.mark.asyncio
    @pytest.mark.parametrize("properties", [{"devicetype": "xtndr"}, {}])
    async def test_non_hubs_never_offer_credentials(hass, properties):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "zeroconf"},
            data=SimpleNamespace(hostname="other.local.", properties=properties),
        )
        assert result["reason"] == "not_hub"

    @pytest.mark.asyncio
    async def test_discovery_prefills_host_without_credentials(hass):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "zeroconf"},
            data=SimpleNamespace(hostname="workshop.local.", properties={"devicetype": "hub", "deviceid": _HUB_ID}),
        )
        assert result["step_id"] == "user"
        fields = result["data_schema"].schema
        assert next(key for key in fields if key == CONF_BASE_URL).default() == "http://workshop.local"
        hass.config_entries.flow.async_abort(result["flow_id"])

    def _entry(hass, hub_server):
        base_url = str(hub_server.make_url("")).rstrip("/")

        entry = MockConfigEntry(
            domain=DOMAIN,
            minor_version=1,
            title="GRIT Hub",
            data={
                CONF_BASE_URL: base_url,
                CONF_TOKEN: "test-token",
                CONF_VERIFY_SSL: False,
                CONF_MQTT_HOST: "mqtt.invalid",
                CONF_MQTT_PORT: DEFAULT_MQTT_PORT,
                CONF_MQTT_HUB_ID: _HUB_ID,
                CONF_MQTT_USERNAME: "smoke-user",
                CONF_MQTT_PASSWORD: "smoke-pass",
                CONF_MQTT_KEEPALIVE: DEFAULT_MQTT_KEEPALIVE,
                CONF_MQTT_USE_TLS: False,
                CONF_MQTT_VERIFY_TLS: True,
            },
        )
        entry.add_to_hass(hass)
        return entry

    @pytest.mark.asyncio
    async def test_native_updates(hass, hub_server, hass_client):
        from homeassistant.exceptions import HomeAssistantError

        entry = _entry(hass, hub_server)
        registry = er.async_get(hass)
        installs = hub_server.app["installs"]
        offers = hub_server.app["offers"]
        with (
            patch("custom_components.grit_hub.mqtt_live.GritLiveMqtt.start", _mqtt_start_smoke),
            patch("custom_components.grit_hub.mqtt_live.GritLiveMqtt.stop", _mqtt_stop_smoke),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            coordinator = entry.runtime_data.coordinator
            await coordinator._update_task
            await hass.async_block_till_done()

            def uid(kind):
                return registry.async_get_entity_id("update", DOMAIN, f"grit_hub_{entry.entry_id}_update_{kind}")

            async def install(kind):
                await hass.services.async_call("update", "install", {"entity_id": uid(kind)}, blocking=True)

            hub = hass.states.get(uid("hub"))
            assert hub.state == "on"
            from custom_components.grit_hub.update import UPDATE_ICONS, GritUpdate
            from custom_components.grit_hub.updates import FAMILIES
            assert set(UPDATE_ICONS) == {"hub", *FAMILIES}
            client = await hass_client()
            for kind in UPDATE_ICONS:
                response = await client.get(GritUpdate(entry, kind).entity_picture)
                assert response.status == 200
                assert response.content_type == "image/svg+xml"
                assert "<svg " in await response.text()
            assert hub.attributes["icon"] == "grit:grit-hub"
            assert hass.states.get(uid("gate")).attributes["icon"] == "grit:gate"
            assert hass.states.get(uid("gate")).attributes["entity_picture"] == "/grit-presence/update-icons/gate.svg"
            assert hub.attributes["entity_picture"] == "/grit-presence/update-icons/grit-hub.svg"
            assert hub.attributes["installed_version"] == "1.1.1197"
            assert hub.attributes["latest_version"] == "1.1.1200"
            assert hass.states.get(uid("gate")).attributes["latest_version"] == "1.2.1"
            assert not installs
            hub_server.app["identity"]["id"] = "d" * 32
            with pytest.raises(HomeAssistantError, match="identity changed"):
                await install("hub")
            assert not installs
            hub_server.app["identity"]["id"] = _HUB_ID
            offers["systemUpdateChecksum"] = "b" * 64
            with pytest.raises(HomeAssistantError, match="release changed"):
                await install("hub")
            assert not installs
            offers["systemUpdateChecksum"] = "a" * 64
            await coordinator._check_updates()
            await install("hub")
            assert installs == [("GET", "/api/update/hub", {"checksum": "a" * 64})]
            assert hass.states.get(uid("hub")).attributes["in_progress"]
            offers["systemUpdateInProgress"] = True
            await coordinator._check_updates()
            with pytest.raises(HomeAssistantError):
                await install("gate")
            from custom_components.grit_hub.api import GritHubApiError
            with patch.object(coordinator.api, "request", side_effect=GritHubApiError("restarting")):
                await coordinator._check_updates()
                assert hass.states.get(uid("hub")).state == "unavailable"
                assert coordinator._update_poll is not None
            offers.update(systemUpdateInProgress=False, systemUpdateAvailable=False)
            await coordinator._check_updates()
            assert hass.states.get(uid("hub")).state == "off"
            await install("gate")
            assert installs[-1] == ("POST", "/api/update/gate", {})
            offers["gate"].update(updateIsRunning=True, percentComplete=37)
            await coordinator._check_updates()
            assert hass.states.get(uid("gate")).attributes["in_progress"]
            assert hass.states.get(uid("gate")).attributes["update_percentage"] == 37
            offers["gate"]["updateIsRunning"] = False
            await coordinator._check_updates()
            await hass.services.async_call(DOMAIN, "update_all_firmware",
                {"config_entry_id": entry.entry_id}, blocking=True)
            assert installs[-1] == ("POST", "/api/update", {})
            assert len(installs) == 3
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert coordinator._update_poll is None

    @pytest.mark.asyncio
    async def test_setup_entry_smoke(hass, hub_server):
        entry = _entry(hass, hub_server)
        registry = er.async_get(hass)
        signal_uid = f"grit_hub_{entry.entry_id}_gate_gate-one_mqtt_rssi"
        firmware_uid = f"grit_hub_{entry.entry_id}_gate_gate-one_mqtt_firmware"
        co2_id = f"grit_hub_{entry.entry_id}_airquality_air-one_carbonDioxide"

        def old_sensor(uid, object_id, **kwargs):
            return registry.async_get_or_create(
                "sensor", DOMAIN, uid, suggested_object_id=object_id,
                config_entry=entry, **kwargs,
            )

        prior = old_sensor(signal_uid, "existing_signal")
        co2 = old_sensor(co2_id, "existing_co2")
        branch = old_sensor("grit_hub_software_branch", "old_branch")
        status = old_sensor("grit_hub_airquality_air-one_status", "old_status")
        disabled = old_sensor(
            "grit_hub_pressure_pressure-one_status", "disabled_status",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        renamed = old_sensor("grit_hub_climate_climate-one_status", "renamed_status")
        registry.async_update_entity(renamed.entity_id, name="Custom status")
        hidden = old_sensor(
            f"grit_hub_{entry.entry_id}_pressure_pressure-one_mqtt_rssi",
            "hidden_signal", hidden_by=er.RegistryEntryHider.USER,
        )
        unrelated = old_sensor("grit_hub_unrelated_status", "keep_this")

        with (
            patch(
                "custom_components.grit_hub.mqtt_live.GritLiveMqtt.start",
                _mqtt_start_smoke,
            ),
            patch(
                "custom_components.grit_hub.mqtt_live.GritLiveMqtt.stop",
                _mqtt_stop_smoke,
            ),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            assert entry.minor_version == 2
            assert registry.async_get(disabled.entity_id).disabled_by is er.RegistryEntryDisabler.USER
            assert registry.async_get(renamed.entity_id).name == "Custom status"
            assert registry.async_get(hidden.entity_id).hidden_by is er.RegistryEntryHider.USER
            assert registry.async_get(unrelated.entity_id) is not None
            for pending in (prior, co2, branch, status):
                assert registry.async_get(pending.entity_id).hidden_by is er.RegistryEntryHider.INTEGRATION
            competing = old_sensor("another_device_signal", "existing_signal")
            assert competing.entity_id != prior.entity_id

            unique_ids = {
                entity.unique_id
                for entity in er.async_entries_for_config_entry(
                    registry, entry.entry_id
                )
                if not entity.hidden
            }
            assert f"grit_hub_gate_gate-one_locate" in unique_ids
            assert f"grit_hub_{entry.entry_id}_airquality_air-one_density25" in unique_ids
            assert f"grit_hub_{entry.entry_id}_pressure_pressure-one_pressure" in unique_ids
            assert f"grit_hub_{entry.entry_id}_climate_climate-one_temperature" in unique_ids
            assert "grit_hub_software_branch" not in unique_ids
            assert "grit_hub_airquality_air-one_status" not in unique_ids
            assert co2_id not in unique_ids
            devices = dr.async_get(hass)
            cover_id = registry.async_get_entity_id("cover", DOMAIN, "grit_hub_gate_gate-one")
            hub_id = registry.async_get_entity_id("sensor", DOMAIN, "grit_hub_status")
            gate = devices.async_get(registry.async_get(cover_id).device_id)
            hub = devices.async_get(registry.async_get(hub_id).device_id)
            assert gate and hub and gate.via_device_id == hub.id
            assert gate.sw_version == "1.2.0"
            filter_id = registry.async_get_entity_id("switch", DOMAIN, "grit_hub_airquality_air-one_filter")
            collector_id = registry.async_get_entity_id("switch", DOMAIN, "grit_hub_collector_collector-one")
            async with asyncio.timeout(2):
                while hass.states.get(cover_id).state != "closed" or hass.states.get(filter_id).state != "off":
                    await asyncio.sleep(0.01)
            assert "current_position" not in hass.states.get(cover_id).attributes
            assert hass.states.get(cover_id).attributes["icon"] == "grit:gate"
            assert hass.states.get(filter_id).attributes["state_source"] == "hub_snapshot"
            assert hass.states.get(collector_id).state == "off"
            firmware_id = registry.async_get_entity_id("sensor", DOMAIN, firmware_uid)
            assert hass.states.get(firmware_id).state == "1.2.0"
            mqtt = entry.runtime_data.mqtt
            report = SimpleNamespace(
                topic=f"grit/{_HUB_ID}/gate/gate-one/tel",
                payload=b'{"r":[85,43,62,78],"rssi":"-73","up":5400}',
            )
            with patch.object(mqtt.__class__, "_client_is_connected", return_value=True):
                mqtt._on_message(object(), None, report)
            await hass.async_block_till_done()
            assert registry.async_get(prior.entity_id).id == prior.id
            assert not registry.async_get(prior.entity_id).hidden
            assert hass.states.get(prior.entity_id).state == "-62"
            assert hass.states.get(prior.entity_id).attributes["unit_of_measurement"] == "dBm"
            coordinator = entry.runtime_data.coordinator
            coordinator.handle_mqtt_message(
                _HUB_ID, "pressure", "pressure-one", "tel", {"rssi": -60}
            )
            coordinator.handle_mqtt_message(_HUB_ID, "gate", "gate-one", "mv-d", {"s": 1, "p": 104, "av": "1.2.1"})
            coordinator.handle_mqtt_message(_HUB_ID, "airquality", "air-one", "q", {"co2": 650})
            await hass.async_block_till_done()
            assert devices.async_get(gate.id).sw_version == "1.2.1"
            assert registry.async_get(hidden.entity_id).hidden_by is er.RegistryEntryHider.USER
            assert hass.states.get(hidden.entity_id).state == "-60"
            assert hass.states.get(firmware_id).state == "1.2.1"
            assert hass.states.get(cover_id).state == "open"
            assert "current_position" not in hass.states.get(cover_id).attributes
            assert hass.states.get(registry.async_get_entity_id("sensor", DOMAIN, co2_id)).state == "650"
            assert not registry.async_get(co2.entity_id).hidden

            locate_entity_id = registry.async_get_entity_id(
                "button", DOMAIN, "grit_hub_gate_gate-one_locate"
            )
            assert locate_entity_id is not None
            await hass.services.async_call(
                "button",
                "press",
                {"entity_id": locate_entity_id},
                blocking=True,
            )
            await hass.services.async_call(
                "grit_hub",
                "locate_device",
                {"device_type": "gate", "device_id": "gate-one"},
                blocking=True,
            )
            assert hub_server.app["locate_calls"] == [
                ("gate", "gate-one"),
                ("gate", "gate-one"),
            ]

            # Exercise real registry additions and removals without an MQTT restart.
            collections = hub_server.app["collections"]
            collections["trigger"] = [{"id": "known", "triggerType": "SWITCH", "gritLockEnabled": False}]
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            hub_server.app["identity"]["id"] = "a" * 32
            collections["trigger"] = [{"id": "foreign", "gritLockEnabled": True},
                                      {"id": "known", "gritLockEnabled": True}]
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert not registry.async_get_entity_id(
                "lock", DOMAIN, f"grit_hub_{entry.entry_id}_trigger_foreign_lock"
            )
            assert not registry.async_get_entity_id(
                "lock", DOMAIN, f"grit_hub_{entry.entry_id}_trigger_known_lock"
            )
            hub_server.app["identity"]["id"] = _HUB_ID
            # A failed collection can retain the previous, unverified rows.
            collections["trigger"] = [{"missing": "identifier"}]
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert not registry.async_get_entity_id(
                "lock", DOMAIN, f"grit_hub_{entry.entry_id}_trigger_known_lock"
            )
            collections["trigger"] = [
                {"id": "tool-one", "activationCurrent": 1.5, "onlineStatus": True,
                 "gritLockEnabled": True, "triggerType": "CT"},
                {"id": "wireless", "triggerType": "SWITCH", "batteryLevel": 77, "state": False},
            ]
            await coordinator.async_refresh()
            await hass.async_block_till_done()

            def entity_id(platform, suffix):
                return registry.async_get_entity_id(platform, DOMAIN, f"grit_hub_{entry.entry_id}_{suffix}")

            assert hass.states.get(entity_id("binary_sensor", "software_update")).state == "on"
            assert hass.states.get(entity_id("sensor", "firmware_count")).state == "2"
            assert hass.states.get(entity_id("sensor", "trigger_wireless_batteryLevel")).state == "77"
            assert entity_id("lock", "trigger_tool-one_lock")
            assert entity_id("binary_sensor", "trigger_tool-one_gritlock")
            current = entity_id("sensor", "trigger_tool-one_sensorCurrent")
            assert current
            # The first detail read discovers the running tool without a start event.
            coordinator.handle_mqtt_message(_HUB_ID, "airquality", "air-one", "q",
                                            {"nc": [99, 75, 45, 20, 10, 1, 2, 3]})
            async with asyncio.timeout(2):
                while hass.states.get(current).state != "3.75":
                    await asyncio.sleep(0.01)
            await hass.async_block_till_done()
            assert hass.states.get(current).attributes["sensorMaxCurrent"] == 6.0
            assert hass.states.get(current).attributes["powerTimeDuration"] == 60000
            assert hass.states.get(current).attributes["voltAmpHours"] == 7.5
            await coordinator._daily_task
            runtime = entity_id("sensor", "trigger_tool-one_runtimeHours")
            energy = entity_id("sensor", "trigger_tool-one_kwh")
            assert hass.states.get(runtime).state == "1.25"
            assert hass.states.get(entity_id("binary_sensor", "gate_gate-one_ampWarning")).state == "on"
            assert hass.states.get(entity_id("sensor", "gate_gate-one_highCurrentMoves24h")).state == "2"
            for key in ("trigger_tool-one", "collector_collector-one", "powerbank_bank-one", "outlet_plug-one"):
                session = hass.states.get(entity_id("sensor", key + "_estimatedKwh"))
                assert session.state == "0.005"
                assert "state_class" not in session.attributes
                assert session.attributes["coveragePercent"] == 80
                assert hass.states.get(entity_id("sensor", key + "_estimatedCost")).state == "0"
            assert hass.states.get(energy).state == "0.75"
            assert "state_class" not in hass.states.get(energy).attributes
            assert registry.async_get(entity_id("sensor", "airquality_air-one_num03")).disabled
            assert registry.async_get(entity_id("sensor", "airquality_air-one_dylos25")).disabled
            coordinator.handle_mqtt_message(_HUB_ID, "trigger", "tool-one", "st", {"s": 0})
            assert hass.states.get(current).state == "0"
            assert "voltAmpHours" not in hass.states.get(current).attributes
            assert hass.states.get(energy).state == "0.75"
            # A missed start has no inventory field. Explicit refresh reads it once.
            refresh_id = registry.async_get_entity_id("button", DOMAIN, "grit_hub_refresh_all")
            await hass.services.async_call("button", "press", {"entity_id": refresh_id}, blocking=True)
            async with asyncio.timeout(2):
                while hass.states.get(current).state != "3.75":
                    await asyncio.sleep(0.01)
            coordinator.handle_mqtt_message(_HUB_ID, "trigger", "tool-one", "st", {"s": 0})
            collections["trigger"] = [{"missing": "identifier"}]
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert registry.async_get(current) is not None
            collections["trigger"] = []
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert registry.async_get(current) is None
            assert hass.states.get(current) is None
            assert entry.runtime_data.mqtt is mqtt
            collections["trigger"] = [{"id": "tool-one", "state": False, "triggerType": "CT",
                                       "activationMethod": 1}]
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert not entity_id("sensor", "trigger_tool-one_sensorCurrent")
            collections["trigger"][0]["activationMethod"] = 0
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(entity_id("sensor", "trigger_tool-one_sensorCurrent")).state == "0"

            collections["trigger"][0]["activationMethod"] = 1
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(entity_id("sensor", "trigger_tool-one_sensorCurrent")).state == "unavailable"

            # A routine reload with no MQTT data must retain working diagnostics.
            await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            assert registry.async_get(prior.entity_id).id == prior.id
            assert registry.async_get("sensor.existing_co2").unique_id == co2_id
            assert not registry.async_get(prior.entity_id).hidden
            assert registry.async_get(status.entity_id).hidden
            coordinator = entry.runtime_data.coordinator
            coordinator.data["devices"]["airquality"][0]["mode"] = "auto"
            coordinator.async_update_listeners()
            await hass.async_block_till_done()
            assert not registry.async_get(status.entity_id).hidden
            assert hass.states.get(status.entity_id).state == "auto"
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

    @pytest.mark.asyncio
    async def test_transient_health_logging(hass, hub_server, caplog):
        """HA marks a failed poll unavailable without logging the transient error."""
        from custom_components.grit_hub.api import GritHubApiError

        entry = _entry(hass, hub_server)
        with (
            patch("custom_components.grit_hub.mqtt_live.GritLiveMqtt.start", _mqtt_start_smoke),
            patch("custom_components.grit_hub.mqtt_live.GritLiveMqtt.stop", _mqtt_stop_smoke),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            coordinator = entry.runtime_data.coordinator
            await coordinator._update_task
            error = GritHubApiError("GET /health-check timed out")
            error.__cause__ = TimeoutError()
            caplog.clear()
            with patch.object(coordinator.api, "health_check", side_effect=error):
                await coordinator.async_refresh()
            assert not coordinator.last_update_success
            assert "health" in coordinator._pending
            assert not any(
                "Error fetching grit_hub data" in record.message
                for record in caplog.records if record.levelno >= 30
            )
            await coordinator.async_refresh()
            assert coordinator.last_update_success
            assert "health" not in coordinator._pending
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert coordinator._deadline is None
