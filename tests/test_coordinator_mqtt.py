"""Network-free tests for coordinator MQTT state ingestion."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import importlib.util
import logging
from pathlib import Path
import socket
import sys
import types
import unittest
from unittest import mock


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = REPOSITORY_ROOT / "custom_components" / "grit_hub"
FABRICATED_HUB_ID = "0123456789abcdef0123456789abcdef"


def _load_coordinator_module():
    package_name = "_grit_coordinator_tests"
    package = types.ModuleType(package_name)
    package.__path__ = [str(COMPONENT_ROOT)]
    sys.modules[package_name] = package

    homeassistant = types.ModuleType("homeassistant")
    helpers = types.ModuleType("homeassistant.helpers")
    update_coordinator = types.ModuleType(
        "homeassistant.helpers.update_coordinator"
    )

    class DataUpdateCoordinator:
        @classmethod
        def __class_getitem__(cls, _item):
            return cls

        def __init__(
            self, hass, logger, *, name=None, update_interval=None
        ):
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data = None
            self.updated_data = []
            self.listener_updates = 0

        def async_set_updated_data(self, data):
            self.data = data
            self.updated_data.append(data)

        def async_update_listeners(self):
            self.listener_updates += 1

    class UpdateFailed(Exception):
        pass

    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.UpdateFailed = UpdateFailed
    homeassistant.helpers = helpers
    helpers.update_coordinator = update_coordinator
    sys.modules["homeassistant"] = homeassistant
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules[
        "homeassistant.helpers.update_coordinator"
    ] = update_coordinator

    api_module = types.ModuleType(f"{package_name}.api")

    class GritHubApiClient:
        pass

    class GritHubApiError(Exception):
        pass

    api_module.GritHubApiClient = GritHubApiClient
    api_module.GritHubApiError = GritHubApiError
    sys.modules[api_module.__name__] = api_module

    const_spec = importlib.util.spec_from_file_location(
        f"{package_name}.const", COMPONENT_ROOT / "const.py"
    )
    const_module = importlib.util.module_from_spec(const_spec)
    sys.modules[const_spec.name] = const_module
    const_spec.loader.exec_module(const_module)

    coordinator_spec = importlib.util.spec_from_file_location(
        f"{package_name}.coordinator", COMPONENT_ROOT / "coordinator.py"
    )
    coordinator_module = importlib.util.module_from_spec(coordinator_spec)
    sys.modules[coordinator_spec.name] = coordinator_module
    coordinator_spec.loader.exec_module(coordinator_module)
    return coordinator_module


coordinator_module = _load_coordinator_module()


def _run_immediate(coroutine):
    """Run a fake-I/O coroutine that must complete without suspension."""
    try:
        coroutine.send(None)
    except StopIteration as completed:
        return completed.value
    coroutine.close()
    raise AssertionError("fake API coroutine unexpectedly suspended")


class FakeApi:
    """In-memory API replacement with no I/O capabilities."""

    def __init__(self, collections=None):
        self.collections = deepcopy(collections or {})
        self.health = {"status": "ok"}
        self.hub = {
            "id": FABRICATED_HUB_ID,
            "displayName": "Fabricated Hub",
            "hubVersion": "1.2.3-test",
        }
        self.hub_error = False
        self.hub_calls = 0
        self.collection_errors: set[str] = set()
        self.rfid_details: dict[str, dict | list[dict]] = {}
        self.rfid_detail_calls: list[str] = []
        self.rfid_detail_errors: set[str] = set()
        self.rfid_detail_unexpected_errors: set[str] = set()
        self.rfid_detail_entered: asyncio.Event | None = None
        self.rfid_detail_release: asyncio.Event | None = None
        self.rfid_detail_active = 0
        self.rfid_detail_max_active = 0
        self.rfid_detail_cancelled = 0
        self.collector_details: dict[str, dict | list[dict]] = {}
        self.collector_detail_calls: list[str] = []
        self.collector_detail_errors: set[str] = set()
        self.collector_detail_entered: asyncio.Event | None = None
        self.collector_detail_release: asyncio.Event | None = None
        self.collector_detail_active = 0
        self.collector_detail_max_active = 0
        self.collector_detail_cancelled = 0
        self.telemetry_calls: list[tuple[str, str]] = []
        self.telemetry_errors: set[tuple[str, str]] = set()
        self.telemetry_unexpected_errors: set[tuple[str, str]] = set()
        self.telemetry_entered: asyncio.Event | None = None
        self.telemetry_release: asyncio.Event | None = None
        self.telemetry_active = 0
        self.telemetry_max_active = 0
        self.telemetry_cancelled = 0
        self.telemetry_hook = None
        self.auto_telemetry = True

    async def health_check(self):
        return deepcopy(self.health)

    async def get_hub(self):
        self.hub_calls += 1
        if self.hub_error:
            raise coordinator_module.GritHubApiError(
                "fabricated hub request failure"
            )
        return deepcopy(self.hub)

    async def get_display_snapshot(self, kind, identifier):
        return {}

    async def get_collection(self, device_type):
        if device_type in self.collection_errors:
            raise coordinator_module.GritHubApiError(
                "fabricated collection request failure"
            )
        return deepcopy(self.collections.get(device_type, []))

    async def get_rfid_device(self, device_id):
        target = str(device_id)
        self.rfid_detail_calls.append(target)
        self.rfid_detail_active += 1
        self.rfid_detail_max_active = max(
            self.rfid_detail_max_active,
            self.rfid_detail_active,
        )
        try:
            if self.rfid_detail_entered is not None:
                self.rfid_detail_entered.set()
            if target in self.rfid_detail_unexpected_errors:
                raise RuntimeError("fabricated unexpected RFID detail failure")
            if self.rfid_detail_release is not None:
                await self.rfid_detail_release.wait()
            if target in self.rfid_detail_errors:
                raise coordinator_module.GritHubApiError(
                    "fabricated RFID detail failure"
                )
            detail = self.rfid_details.get(
                target,
                {"id": target, "state": False, "onlineStatus": True},
            )
            if isinstance(detail, list):
                if not detail:
                    raise coordinator_module.GritHubApiError(
                        "fabricated RFID detail sequence exhausted"
                    )
                return deepcopy(detail.pop(0))
            return deepcopy(detail)
        except asyncio.CancelledError:
            self.rfid_detail_cancelled += 1
            raise
        finally:
            self.rfid_detail_active -= 1

    async def get_collector_device(self, device_id):
        target = str(device_id)
        self.collector_detail_calls.append(target)
        self.collector_detail_active += 1
        self.collector_detail_max_active = max(
            self.collector_detail_max_active,
            self.collector_detail_active,
        )
        try:
            if self.collector_detail_entered is not None:
                self.collector_detail_entered.set()
            if self.collector_detail_release is not None:
                await self.collector_detail_release.wait()
            if target in self.collector_detail_errors:
                raise coordinator_module.GritHubApiError(
                    "fabricated collector detail failure"
                )
            detail = self.collector_details.get(
                target,
                {
                    "id": target,
                    "state": False,
                    "stateChanging": False,
                    "stateChangingTo": False,
                    "isOnline": True,
                },
            )
            if isinstance(detail, list):
                if not detail:
                    raise coordinator_module.GritHubApiError(
                        "fabricated collector detail sequence exhausted"
                    )
                return deepcopy(detail.pop(0))
            return deepcopy(detail)
        except asyncio.CancelledError:
            self.collector_detail_cancelled += 1
            raise
        finally:
            self.collector_detail_active -= 1
    async def request_device_telemetry(self, device_type, device_id):
        target = (device_type, str(device_id))
        self.telemetry_calls.append(target)
        self.telemetry_active += 1
        self.telemetry_max_active = max(
            self.telemetry_max_active,
            self.telemetry_active,
        )
        try:
            if self.telemetry_entered is not None:
                self.telemetry_entered.set()
            if target in self.telemetry_unexpected_errors:
                raise RuntimeError("fabricated unexpected telemetry failure")
            if self.telemetry_release is not None:
                await self.telemetry_release.wait()
            if target in self.telemetry_errors:
                raise coordinator_module.GritHubApiError(
                    "fabricated telemetry request failure"
                )
            if self.telemetry_hook is not None:
                self.telemetry_hook(device_type, str(device_id))
        except asyncio.CancelledError:
            self.telemetry_cancelled += 1
            raise
        finally:
            self.telemetry_active -= 1


def _device_map():
    devices = {
        device_type: [] for device_type in coordinator_module.DEVICE_TYPES
    }
    devices["gate"] = [{"id": "device-gate", "name": "Test gate"}]
    devices["solenoid"] = [{"id": "device-switch"}]
    devices["rfid"] = [{"id": "device-rfid"}]
    return devices


class CoordinatorMqttTests(unittest.TestCase):
    def test_presence_occupancy_comes_only_from_coverage_report(self):
        parse = coordinator_module._payload_state
        self.assertEqual(parse("presence", "cov", {"occupied": 1}), {"occupied": True})
        self.assertEqual(parse("presence", "cov", {"occupied": 0}), {"occupied": False})
        self.assertIsNone(parse("presence", "cov", {"occupied": 2}))
        self.assertIsNone(parse("presence", "s", {"occupied": 1}))

    def test_environmental_measurements_follow_device_topics(self):
        parse = coordinator_module._payload_state
        air = parse("airquality", "q", {
            "particulateMatter": [1, 2.5, 4, 10],
            "temperature": 22, "humidity": 48, "carbonDioxide": 700,
            "volatileOrganic": 12, "nitrogenOxide": 8,
        })
        self.assertEqual(air["density25"], 2.5)
        self.assertEqual(air["density4"], 4)
        self.assertEqual(air["carbonDioxide"], 700)
        self.assertNotIn("density25", parse("airquality", "s", {"particulateMatter": [1, 2, 3]} ) or {})
        older = parse("airquality", "q", {"particulateMatter": [1, 2, 10]})
        self.assertEqual(older["density10"], 10)
        self.assertNotIn("density4", older)
        compact_air = parse("airquality", "q", {"pm": [1, 2, None, 10], "co2": 750, "t": 22.5, "hum": 43})
        self.assertEqual(compact_air["density10"], 10)
        self.assertEqual(compact_air["carbonDioxide"], 750)
        self.assertNotIn("density4", compact_air)
        pressure = parse("pressure", "pt", {"pressure": 30.2, "temperature": 21})
        self.assertEqual(pressure["pressure"], 30.2)
        self.assertEqual(pressure["temperature"], 21)
        self.assertEqual(parse("pressure", "pt", {"pr": 52.5, "t": 20})["pressure"], 52.5)
        self.assertEqual(parse("pressure", "pt", {"pr": -42, "t": 20})["pressure"], -42)
        self.assertNotIn("pressure", parse("pressure", "s", {"pressure": 30.2}) or {})

    def test_invalid_environmental_measurements_do_not_enter_state(self):
        parse = coordinator_module._payload_state
        state = parse("airquality", "q", {
            "particulateMatter": [True, -1, float("nan"), 10],
            "humidity": 120, "temperature": "WARMING UP",
        })
        self.assertEqual(state, {"density10": 10})

    def test_climate_temperature_and_humidity_follow_device_reports(self):
        parse = coordinator_module._payload_state
        self.assertEqual(
            parse("climate", "sts", {"sts": 1, "t": 21.5, "hum": 48}),
            {"online": True, "temperature": 21.5, "humidity": 48},
        )
        self.assertEqual(
            parse("climate", "st", {"temperature": -5, "humidity": 99.5}),
            {"temperature": -5, "humidity": 99.5},
        )
        self.assertNotIn(
            "humidity", parse("climate", "st", {"hum": 120, "t": 20}) or {}
        )
        self.assertNotIn(
            "temperature", parse("climate", "cfg", {"t": 20}) or {}
        )

    def setUp(self):
        connect_patch = mock.patch.object(
            socket.socket,
            "connect",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connect_ex_patch = mock.patch.object(
            socket.socket,
            "connect_ex",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connection_patch = mock.patch.object(
            socket,
            "create_connection",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connect_patch.start()
        connect_ex_patch.start()
        connection_patch.start()
        self.addCleanup(connect_patch.stop)
        self.addCleanup(connect_ex_patch.stop)
        self.addCleanup(connection_patch.stop)

    def coordinator(self, *, expected="hub-expected", devices=None, api=None):
        instance = coordinator_module.GritHubCoordinator(
            object(),
            api or FakeApi(),
            30,
            expected_mqtt_hub_id=expected,
        )
        instance.data = {
            "devices": deepcopy(devices or _device_map()),
            "hub": None,
            "health": None,
            "errors": {},
        }
        return instance

    def mqtt_state(self, instance, device_type="gate", index=0):
        return instance.data["devices"][device_type][index][
            coordinator_module.MQTT_STATE_KEY
        ]

    def send(
        self,
        instance,
        *,
        hub_id="hub-expected",
        device_type="gate",
        device_id="device-gate",
        message_type="status",
        payload=None,
    ):
        return instance.handle_mqtt_message(
            hub_id,
            device_type,
            device_id,
            message_type,
            {"online": True} if payload is None else payload,
        )

    def test_connection_state_notifies_only_on_changes(self):
        instance = self.coordinator()
        original_data = deepcopy(instance.data)

        self.assertFalse(instance.mqtt_connected)
        self.assertFalse(instance.set_mqtt_connected(False))
        self.assertTrue(instance.set_mqtt_connected(True))
        self.assertTrue(instance.mqtt_connected)
        self.assertFalse(instance.set_mqtt_connected(True))
        self.assertTrue(instance.set_mqtt_connected(False))
        self.assertFalse(instance.mqtt_connected)

        self.assertEqual(instance.listener_updates, 2)
        self.assertEqual(instance.data, original_data)
        self.assertEqual(instance.updated_data, [])

    def test_connection_state_requires_boolean(self):
        instance = self.coordinator()
        for value in (1, 0, None, "true"):
            with self.subTest(value=value), self.assertRaises(TypeError):
                instance.set_mqtt_connected(value)
    def test_invalid_expected_hub_identifier_is_rejected(self):
        with self.assertRaises(ValueError):
            self.coordinator(expected=" ")

    def test_expected_hub_is_fail_closed(self):
        instance = self.coordinator(expected=None)
        self.assertFalse(self.send(instance))
        self.assertEqual(instance.updated_data, [])

    def test_matching_hub_routes_exact_device_once(self):
        instance = self.coordinator()
        self.assertTrue(self.send(instance))
        self.assertEqual(instance.listener_updates, 1)
        self.assertTrue(self.mqtt_state(instance)["online"])

    def test_wrong_hub_is_rejected(self):
        instance = self.coordinator()
        self.assertFalse(self.send(instance, hub_id="other-hub"))
        self.assertEqual(instance.updated_data, [])

    def test_unknown_device_type_is_rejected(self):
        instance = self.coordinator()
        self.assertFalse(self.send(instance, device_type="unknown-type"))
        self.assertEqual(instance.updated_data, [])

    def test_invalid_mqtt_message_type_is_rejected(self):
        instance = self.coordinator()
        self.assertFalse(self.send(instance, message_type="x" * 200))
        self.assertEqual(instance.updated_data, [])

    def test_invalid_mqtt_device_identifier_is_rejected(self):
        instance = self.coordinator()
        self.assertFalse(self.send(instance, device_id="x" * 200))
        self.assertEqual(instance.updated_data, [])

    def test_unknown_and_ambiguous_devices_are_rejected(self):
        instance = self.coordinator()
        self.assertFalse(self.send(instance, device_id="missing-device"))
        devices = _device_map()
        devices["gate"].append({"deviceId": "device-gate"})
        instance = self.coordinator(devices=devices)
        self.assertFalse(self.send(instance))
        self.assertEqual(instance.updated_data, [])

    def test_same_identifier_in_other_type_does_not_cross_route(self):
        devices = _device_map()
        devices["solenoid"] = [{"id": "device-gate"}]
        instance = self.coordinator(devices=devices)
        self.assertTrue(self.send(instance))
        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            instance.data["devices"]["solenoid"][0],
        )

    def test_identifier_aliases_are_supported(self):
        aliases = (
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
        for alias in aliases:
            with self.subTest(alias=alias):
                devices = _device_map()
                devices["gate"] = [{alias: "alias-device"}]
                instance = self.coordinator(devices=devices)
                self.assertTrue(
                    self.send(instance, device_id="alias-device")
                )

    def test_gate_position_alone_never_reports_open_or_closed(self):
        instance = self.coordinator(devices={"gate": [{
            "id": "device-gate", "gateClosed": 53, "gateOpen": 104,
        }]})
        for topic in ("sts", "tel", "st", "mv-d"):
            for position in (0, 53, 79, 104, 180):
                self.send(instance, message_type=topic, payload={"p": position})
                self.assertNotIn("open", self.mqtt_state(instance))

    def test_gate_mid_position_preserves_previous_open_state(self):
        instance = self.coordinator()
        self.assertTrue(self.send(instance, payload={"open": True}))
        self.assertTrue(self.send(instance, payload={"position": 70}))
        state = self.mqtt_state(instance)
        self.assertEqual(state["position"], 70)
        self.assertTrue(state["open"])

    def test_invalid_gate_positions_are_rejected(self):
        values = (-1, 181, float("nan"), float("inf"), "50", 10**10000)
        for value in values:
            with self.subTest(value=type(value).__name__):
                instance = self.coordinator()
                self.assertFalse(
                    self.send(instance, payload={"position": value})
                )

    def test_strict_boolean_conversions(self):
        values = (
            (True, True),
            (False, False),
            (1, True),
            (0, False),
            ("true", True),
            ("false", False),
            ("on", True),
            ("off", False),
            ("open", True),
            ("closed", False),
            ("1", True),
            ("0", False),
        )
        for raw, expected in values:
            with self.subTest(raw=raw):
                instance = self.coordinator()
                self.assertTrue(
                    self.send(
                        instance,
                        device_type="solenoid",
                        device_id="device-switch",
                        message_type="st",
                        payload={"state": raw},
                    )
                )
                self.assertIs(
                    self.mqtt_state(instance, "solenoid")["state"], expected
                )

    def test_gate_mv_command_echo_is_ignored(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                device_type="gate",
                device_id="device-gate",
                message_type="mv",
                payload={"p": 65, "o": 1},
            )
        )
        state = self.mqtt_state(instance, "gate")
        self.assertNotIn("position", state)
        self.assertNotIn("open", state)

    def test_switch_s_command_echo_is_ignored_for_all_switch_types(self):
        devices = _device_map()
        devices["powerbank"] = [{"id": "device-powerbank"}]
        devices["latch"] = [{"id": "device-latch"}]
        devices["collector"] = [{"id": "device-collector"}]
        instance = self.coordinator(devices=devices)

        for device_type, device_id in (
            ("solenoid", "device-switch"),
            ("powerbank", "device-powerbank"),
            ("latch", "device-latch"),
            ("collector", "device-collector"),
        ):
            with self.subTest(device_type=device_type):
                self.assertTrue(
                    self.send(
                        instance,
                        device_type=device_type,
                        device_id=device_id,
                        message_type="s",
                        payload={"state": 1},
                    )
                )
                state = self.mqtt_state(instance, device_type)
                self.assertNotIn("state", state)

    def test_switch_sts_updates_state_and_gl_does_not(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                device_type="solenoid",
                device_id="device-switch",
                message_type="sts",
                payload={"state": 1},
            )
        )
        self.assertTrue(self.mqtt_state(instance, "solenoid")["state"])

        self.assertFalse(
            self.send(
                instance,
                device_type="solenoid",
                device_id="device-switch",
                message_type="gl",
                payload={"state": 0},
            )
        )
        self.assertTrue(self.mqtt_state(instance, "solenoid")["state"])

    def test_ambiguous_boolean_values_are_rejected(self):
        for raw in ("yes", "enabled", 2, -1, 0.0, None, [], {}):
            with self.subTest(raw=raw):
                instance = self.coordinator()
                self.assertFalse(
                    self.send(
                        instance,
                        device_type="solenoid",
                        device_id="device-switch",
                        message_type="st",
                        payload={"s": raw},
                    )
                )

    def test_rfid_status_updates_only_diagnostic_state(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                device_type="rfid",
                device_id="device-rfid",
                message_type="sts",
                payload={
                    "s": 0,
                    "sts": 1,
                    "av": "1.1.test",
                    "rssi": -61,
                },
            )
        )
        state = self.mqtt_state(instance, "rfid")
        self.assertNotIn("locked", state)
        self.assertNotIn("state", state)
        self.assertTrue(state["online"])
        self.assertEqual(state["firmware_version"], "1.1.test")
        self.assertEqual(state["rssi"], -61)

    def test_switch_message_aliases_are_bounded(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                device_type="solenoid",
                device_id="device-switch",
                message_type="st/detail",
                payload={"state": "closed"},
            )
        )
        self.assertFalse(self.mqtt_state(instance, "solenoid")["state"])

    def test_rfid_status_s_values_never_set_controllable_state(self):
        for raw in (0, 1):
            with self.subTest(raw=raw):
                instance = self.coordinator()
                self.assertTrue(
                    self.send(
                        instance,
                        device_type="rfid",
                        device_id="device-rfid",
                        message_type="sts",
                        payload={"s": raw, "sts": 1},
                    )
                )
                state = self.mqtt_state(instance, "rfid")
                self.assertNotIn("locked", state)
                self.assertNotIn("state", state)

    def test_rfid_s_and_st_do_not_set_controllable_state(self):
        for message_type in ("s", "st"):
            for payload in ({"state": True}, {"s": 0}):
                with self.subTest(message_type=message_type, payload=payload):
                    instance = self.coordinator()
                    self.assertFalse(
                        self.send(
                            instance,
                            device_type="rfid",
                            device_id="device-rfid",
                            message_type=message_type,
                            payload=payload,
                        )
                    )
                    self.assertNotIn(
                        coordinator_module.MQTT_STATE_KEY,
                        instance.data["devices"]["rfid"][0],
                    )

    def test_rfid_status_semantics_are_device_specific(self):
        instance = self.coordinator()
        self.assertFalse(
            self.send(
                instance,
                device_type="gate",
                device_id="device-gate",
                message_type="sts",
                payload={"s": 1},
            )
        )
        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            instance.data["devices"]["gate"][0],
        )

    def test_rssi_range_is_enforced(self):
        instance = self.coordinator()
        self.assertTrue(self.send(instance, payload={"rssi": -62}))
        self.assertEqual(self.mqtt_state(instance)["rssi"], -62)
        for value in (-201, 1, "minus-60", float("nan")):
            with self.subTest(value=value):
                fresh = self.coordinator()
                self.assertFalse(
                    self.send(fresh, payload={"rssi": value})
                )

    def test_firmware_is_bounded_printable_text(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(instance, payload={"firmwareVersion": "v1.2.3"})
        )
        self.assertEqual(
            self.mqtt_state(instance)["firmware_version"], "v1.2.3"
        )
        for value in ("x" * 129, "bad\nvalue", 123):
            with self.subTest(value=type(value).__name__):
                fresh = self.coordinator()
                self.assertFalse(
                    self.send(fresh, payload={"version": value})
                )

    def test_unknown_and_nested_payload_data_is_ignored(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                payload={
                    "online": True,
                    "unknown": "do-not-keep",
                    "nested": {"secret": "do-not-keep"},
                },
            )
        )
        state = self.mqtt_state(instance)
        self.assertNotIn("unknown", state)
        self.assertNotIn("nested", state)
        self.assertFalse(
            self.send(self.coordinator(), payload={"unknown": True})
        )

    def test_reserved_state_schema_contains_no_routing_or_raw_data(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                message_type="status/detail",
                payload={
                    "position": 88,
                    "online": True,
                    "rssi": -50,
                    "version": "v2",
                    "raw_payload": "never-retain",
                },
            )
        )
        state = self.mqtt_state(instance)
        self.assertLessEqual(
            set(state),
            {
                "position",
                "open",
                "state",
                "online",
                "rssi",
                "firmware_version",

                "last_received_at",
                "source_sequence",
                "source_timestamp",
                "_ordering",
                coordinator_module._LOCAL_RECEIVE_SEQUENCE_KEY,
                coordinator_module._FIELD_OBSERVATIONS_KEY,
            },
        )
        serialized = repr(state)
        for forbidden in (
            "raw_payload",
            "hub-expected",
            "device-gate",
            "grit/",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_repeated_unordered_value_is_a_fresh_observation(self):
        instance = self.coordinator()
        self.assertTrue(self.send(instance, payload={"online": True}))
        first_sequence = instance.mqtt_receive_sequence
        self.assertTrue(self.send(instance, payload={"online": True}))
        state = self.mqtt_state(instance)
        self.assertEqual(instance.listener_updates, 2)
        self.assertGreater(instance.mqtt_receive_sequence, first_sequence)
        self.assertEqual(
            state[coordinator_module._FIELD_OBSERVATIONS_KEY]["online"],
            instance.mqtt_receive_sequence,
        )

    def test_receive_timestamp_is_aware_utc(self):
        before = datetime.now(timezone.utc)
        instance = self.coordinator()
        self.assertTrue(self.send(instance))
        received = self.mqtt_state(instance)["last_received_at"]
        after = datetime.now(timezone.utc)
        self.assertEqual(received.tzinfo, timezone.utc)
        self.assertLessEqual(before, received)
        self.assertLessEqual(received, after)

    def test_source_sequence_rejects_equal_and_older_updates(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(instance, payload={"online": False, "seq": 10})
        )
        self.assertFalse(
            self.send(instance, payload={"online": True, "seq": 10})
        )
        self.assertFalse(
            self.send(instance, payload={"online": True, "seq": 9})
        )
        self.assertTrue(
            self.send(instance, payload={"online": True, "seq": 11})
        )
        self.assertTrue(self.mqtt_state(instance)["online"])

    def test_source_timestamp_rejects_stale_updates(self):
        instance = self.coordinator()
        newer = "2026-08-02T10:00:00+00:00"
        older = "2026-08-02T09:59:59+00:00"
        self.assertTrue(
            self.send(
                instance,
                payload={"rssi": -70, "source_timestamp": newer},
            )
        )
        self.assertFalse(
            self.send(
                instance,
                payload={"rssi": -60, "source_timestamp": older},
            )
        )
        self.assertEqual(self.mqtt_state(instance)["rssi"], -70)

    def test_newer_metadata_with_same_value_is_not_a_duplicate(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(instance, payload={"online": True, "seq": 1})
        )
        self.assertTrue(
            self.send(instance, payload={"online": True, "seq": 2})
        )
        self.assertEqual(instance.listener_updates, 2)
        self.assertEqual(self.mqtt_state(instance)["source_sequence"], 2)

    def test_incomparable_update_is_rejected_after_ordered_state(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(instance, payload={"online": False, "seq": 5})
        )
        self.assertFalse(self.send(instance, payload={"online": True}))
        state = self.mqtt_state(instance)
        self.assertFalse(state["online"])
        self.assertEqual(state["source_sequence"], 5)
        self.assertEqual(
            state["_ordering"]["online"]["source_sequence"],
            5,
        )

    def test_ordering_is_scoped_by_state_category(self):
        instance = self.coordinator()
        self.assertTrue(
            self.send(
                instance,
                device_type="solenoid",
                device_id="device-switch",
                payload={"rssi": -80, "seq": 10},
            )
        )
        self.assertTrue(
            self.send(
                instance,
                device_type="solenoid",
                device_id="device-switch",
                message_type="s",
                payload={"state": True, "seq": 2},
            )
        )

    def test_state_schema_does_not_grow_history(self):
        instance = self.coordinator()
        for sequence in range(1, 51):
            self.assertTrue(
                self.send(
                    instance,
                    payload={"rssi": -50 - (sequence % 20), "seq": sequence},
                )
            )
        state = self.mqtt_state(instance)
        self.assertLessEqual(len(state), 6)
        self.assertNotIn("history", state)
        self.assertNotIn("messages", state)

    def test_invalid_ordering_metadata_rejects_entire_message(self):
        values = (-1, 2**63, True, "not-a-number", 1.5)
        for value in values:
            with self.subTest(value=value):
                instance = self.coordinator()
                self.assertFalse(
                    self.send(
                        instance,
                        payload={"online": True, "seq": value},
                    )
                )
        instance = self.coordinator()
        self.assertFalse(
            self.send(
                instance,
                payload={
                    "online": True,
                    "source_timestamp": "2026-08-02T10:00:00",
                },
            )
        )

    def test_rest_refresh_preserves_non_reconciled_same_type_state(self):
        instance = self.coordinator(
            api=FakeApi({"solenoid": [{"deviceId": "device-switch"}]})
        )
        self.assertTrue(
            self.send(
                instance,
                device_type="solenoid",
                device_id="device-switch",
                message_type="st",
                payload={"state": True},
            )
        )
        refreshed = _run_immediate(instance._async_update_data())
        state = refreshed["devices"]["solenoid"][0][
            coordinator_module.MQTT_STATE_KEY
        ]
        self.assertTrue(state["state"])

    def test_hub_data_and_identity_use_last_sanitized_values(self):
        instance = self.coordinator()
        instance.data["hub"] = deepcopy(instance.api.hub)
        self.assertEqual(instance.hub_data, instance.api.hub)
        self.assertEqual(instance.hub_id, FABRICATED_HUB_ID)

        instance.data["hub"] = None
        self.assertEqual(instance.hub_data, {})
        self.assertEqual(instance.hub_id, "hub-expected")

    def test_hub_failure_preserves_last_values(self):
        api = FakeApi()
        api.hub_error = True
        instance = self.coordinator(api=api)
        previous_hub = deepcopy(api.hub)
        instance.data["hub"] = previous_hub

        refreshed = _run_immediate(instance._async_update_data())

        self.assertEqual(refreshed["hub"], previous_hub)
        self.assertIn("hub", refreshed["errors"])

    def test_raw_health_response_is_not_retained(self):
        api = FakeApi()
        marker = "fabricated-private-health-payload"
        api.health = {"status": "ok", "diagnostics": {"marker": marker}}
        instance = self.coordinator(api=api)

        refreshed = _run_immediate(instance._async_update_data())

        self.assertEqual(refreshed["health"], {"reachable": True})
        self.assertNotIn(marker, repr(refreshed))

    def test_refresh_generations_require_successful_relevant_responses(self):
        api = FakeApi(
            {
                "trigger": [
                    {
                        "id": "trigger-fabricated",
                        "gritLockEnabled": True,
                        "gritLockState": True,
                    }
                ]
            }
        )
        instance = self.coordinator(api=api)
        self.assertEqual(instance.refresh_sequence, 0)
        self.assertEqual(instance.hub_update_sequence, 0)
        self.assertEqual(instance.gritlock_update_sequence, 0)

        first = _run_immediate(instance._async_update_data())
        instance.data = first

        self.assertEqual(instance.refresh_sequence, 1)
        self.assertEqual(instance.hub_update_sequence, 1)
        self.assertEqual(instance.gritlock_update_sequence, 1)
        self.assertEqual(api.hub_calls, 1)

        api.hub_error = True
        api.collection_errors.add("trigger")
        second = _run_immediate(instance._async_update_data())

        self.assertEqual(instance.refresh_sequence, 2)
        self.assertEqual(instance.hub_update_sequence, 1)
        self.assertEqual(instance.gritlock_update_sequence, 1)
        self.assertEqual(api.hub_calls, 2)
        self.assertEqual(second["hub"], first["hub"])
        self.assertIn("hub", second["errors"])
        self.assertIn("trigger", second["errors"])
        # Failed trigger poll must preserve prior inventory for participation.
        self.assertEqual(
            second["devices"]["trigger"],
            first["devices"]["trigger"],
        )

    def gritlock_coordinator(self, count=2):
        devices = _device_map()
        devices["trigger"] = [
            {"id": f"trigger-{index}", "gritLockEnabled": True}
            for index in range(count)
        ]
        instance = self.coordinator(devices=devices)
        instance.set_mqtt_connected(True)
        instance._clear_gritlock_startup_snapshot()
        return instance

    def send_gritlock(self, instance, trigger_id, gte, gls):
        return self.send(
            instance,
            device_type="trigger",
            device_id=trigger_id,
            message_type="gl-d",
            payload={"gle": gte, "gls": gls},
        )

    def settle_gritlock(self, instance, *, now: float | None = None):
        burst = instance._gritlock_live_burst
        self.assertIsNotNone(burst)
        return instance._settle_gritlock_burst(burst, force=True, now=now)

    def test_rest_gritlock_state_is_not_authoritative(self):
        devices = _device_map()
        devices["trigger"] = [
            {
                "id": "trigger-0",
                "gritLockEnabled": True,
                "gritLockState": True,
            }
        ]
        instance = self.coordinator(devices=devices)
        self.assertIsNone(instance.gritlock_state)

    def test_dion_live_participant_modes_and_sparse_unlock(self):
        instance = self.gritlock_coordinator(9)
        for index in range(7):
            self.assertTrue(
                self.send_gritlock(instance, f"trigger-{index}", 1, 1)
            )
        for index in range(7, 9):
            self.assertTrue(
                self.send_gritlock(instance, f"trigger-{index}", 0, 1)
            )
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset(f"trigger-{index}" for index in range(9)),
        )

        for index in range(9):
            self.assertTrue(
                self.send_gritlock(instance, f"trigger-{index}", 0, 0)
            )
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, False)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset(f"trigger-{index}" for index in range(9)),
        )

    def test_all_gte_zero_bursts_support_both_states(self):
        for expected in (True, False):
            with self.subTest(expected=expected):
                instance = self.gritlock_coordinator(6)
                for index in range(6):
                    self.assertTrue(
                        self.send_gritlock(
                            instance,
                            f"trigger-{index}",
                            0,
                            int(expected),
                        )
                    )
                self.assertTrue(self.settle_gritlock(instance))
                self.assertIs(instance.gritlock_state, expected)
                self.assertEqual(
                    len(instance.gritlock_participating_trigger_ids),
                    6,
                )

    def test_two_trigger_all_gte_zero_unlock_is_supported(self):
        instance = self.gritlock_coordinator(2)
        self.send_gritlock(instance, "trigger-0", 0, 0)
        self.send_gritlock(instance, "trigger-1", 0, 0)
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, False)
        self.assertIsNot(instance.gritlock_state, None)

    def test_complete_selected_participant_disagreement_is_unknown(self):
        instance = self.gritlock_coordinator(2)
        self.send_gritlock(instance, "trigger-0", 1, 1)
        self.send_gritlock(instance, "trigger-1", 1, 1)
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, True)

        self.send_gritlock(instance, "trigger-0", 1, 1)
        self.send_gritlock(instance, "trigger-1", 1, 0)
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIsNone(instance.gritlock_state)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_DISAGREEMENT,
        )

    def test_invalid_or_incomplete_burst_preserves_prior_state(self):
        instance = self.gritlock_coordinator(1)
        self.send_gritlock(instance, "trigger-0", 0, 0)
        self.settle_gritlock(instance)
        before = instance._gritlock_state_observation

        self.assertFalse(
            self.send_gritlock(instance, "trigger-0", "0", 1)
        )
        self.assertIs(instance._gritlock_state_observation, before)
        self.assertIs(instance.gritlock_state, False)

    def test_duplicate_trigger_keeps_newest_valid_observation(self):
        instance = self.gritlock_coordinator(1)
        self.send_gritlock(instance, "trigger-0", 0, 1)
        first_sequence = instance.mqtt_receive_sequence
        self.send_gritlock(instance, "trigger-0", 0, 0)
        burst = instance._gritlock_live_burst
        self.assertEqual(len(burst.observations), 1)
        self.assertGreater(
            burst.observations["trigger-0"].receive_sequence,
            first_sequence,
        )
        self.settle_gritlock(instance)
        self.assertIs(instance.gritlock_state, False)

    def test_gritlock_observation_memory_is_bounded(self):
        instance = self.gritlock_coordinator(65)
        self.send_gritlock(instance, "trigger-0", 0, 0)
        self.assertTrue(self.settle_gritlock(instance))
        prior = instance._gritlock_state_observation
        self.assertIs(instance.gritlock_state, False)

        for index in range(64):
            self.assertTrue(
                self.send_gritlock(instance, f"trigger-{index}", 0, 1)
            )
        self.assertFalse(self.send_gritlock(instance, "trigger-64", 0, 1))
        burst = instance._gritlock_live_burst
        self.assertEqual(len(burst.observations), 64)
        self.assertTrue(burst.overflowed)
        self.assertFalse(self.settle_gritlock(instance))
        self.assertIs(instance._gritlock_state_observation, prior)
        self.assertIs(instance.gritlock_state, False)
        self.assertIsNone(instance._gritlock_live_burst)

    def test_rest_metadata_cannot_redefine_active_live_burst(self):
        instance = self.gritlock_coordinator(2)
        self.send_gritlock(instance, "trigger-0", 0, 0)
        burst = instance._gritlock_live_burst
        instance.data["devices"]["trigger"][0]["gritLockEnabled"] = False
        instance.data["devices"]["trigger"][1]["gritLockEnabled"] = True
        self.assertIs(instance._gritlock_live_burst, burst)
        self.assertFalse(self.settle_gritlock(instance))
        self.assertIsNone(instance.gritlock_state)

        self.send_gritlock(instance, "trigger-1", 0, 0)
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, False)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset({"trigger-1"}),
        )

    def test_settle_uses_latest_rest_inventory_for_participation(self):
        """ADR 0001: participation is evaluated at settle time; latest wins."""
        instance = self.gritlock_coordinator(3)
        self.send_gritlock(instance, "trigger-0", 0, 1)
        self.send_gritlock(instance, "trigger-1", 0, 1)
        burst = instance._gritlock_live_burst
        self.assertEqual(set(burst.observations), {"trigger-0", "trigger-1"})

        instance.data["devices"]["trigger"][0]["gritLockEnabled"] = False
        instance.data["devices"]["trigger"][2]["gritLockEnabled"] = False
        self.assertEqual(set(burst.observations), {"trigger-0", "trigger-1"})
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset({"trigger-1"}),
        )

    def test_incomplete_quiet_settle_keeps_burst_for_later_gl_d(self):
        """Missing REST participants must not discard in-flight gl-d evidence."""
        instance = self.gritlock_coordinator(3)
        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            return_value=10.0,
        ):
            self.send_gritlock(instance, "trigger-0", 0, 1)
            self.send_gritlock(instance, "trigger-1", 0, 1)
        burst = instance._gritlock_live_burst
        self.assertIsNotNone(burst)
        # Natural settle (force=False) must keep the burst open.
        self.assertFalse(
            instance._settle_gritlock_burst(burst, force=False, now=10.5)
        )
        self.assertIs(instance._gritlock_live_burst, burst)
        self.assertEqual(
            set(burst.observations),
            {"trigger-0", "trigger-1"},
        )

        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            return_value=11.0,
        ):
            self.send_gritlock(instance, "trigger-2", 0, 1)
        self.assertTrue(self.settle_gritlock(instance, now=11.5))
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset({"trigger-0", "trigger-1", "trigger-2"}),
        )

    def test_empty_trigger_inventory_does_not_confirm_subset(self):
        """Empty trigger list (failed poll) must not confirm from a gl-d subset."""
        instance = self.gritlock_coordinator(3)
        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            return_value=20.0,
        ):
            self.send_gritlock(instance, "trigger-0", 0, 1)
            self.send_gritlock(instance, "trigger-1", 0, 1)
        burst = instance._gritlock_live_burst
        # Failed trigger poll previously replaced inventory with [].
        instance.data["devices"]["trigger"] = []
        # Without usable REST participants, live settle must not confirm
        # from the partial observation set alone.
        self.assertFalse(
            instance._settle_gritlock_burst(burst, force=True, now=20.5)
        )
        self.assertIsNone(instance.gritlock_state)

    def test_rest_inventory_shrink_resettles_open_burst_without_new_mqtt(self):
        """Latest REST inventory can complete an open burst after quiet exit."""
        instance = self.gritlock_coordinator(3)
        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            return_value=30.0,
        ):
            self.send_gritlock(instance, "trigger-0", 0, 1)
            self.send_gritlock(instance, "trigger-1", 0, 1)
        burst = instance._gritlock_live_burst
        self.assertFalse(
            instance._settle_gritlock_burst(burst, force=False, now=30.5)
        )
        self.assertIs(instance._gritlock_live_burst, burst)

        # Simulate a successful trigger poll that shrinks participants to the
        # already-observed set, then re-kicks settle (as _async_update_data does).
        instance.data["devices"]["trigger"][2]["gritLockEnabled"] = False
        self.assertTrue(
            instance._settle_gritlock_burst(burst, force=False, now=31.0)
        )
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset({"trigger-0", "trigger-1"}),
        )

    def test_later_unrelated_status_does_not_overwrite_live_state(self):
        instance = self.gritlock_coordinator(1)
        self.send_gritlock(instance, "trigger-0", 0, 0)
        self.settle_gritlock(instance)
        observation = instance._gritlock_state_observation

        self.assertTrue(
            self.send(
                instance,
                device_type="trigger",
                device_id="trigger-0",
                message_type="sts",
                payload={"gls": 1, "online": True},
            )
        )
        self.assertIs(instance._gritlock_state_observation, observation)
        self.assertIs(instance.gritlock_state, False)

    def test_successful_observation_notifies_listeners_once(self):
        instance = self.gritlock_coordinator(2)
        before = instance.listener_updates
        self.send_gritlock(instance, "trigger-0", 0, 1)
        self.send_gritlock(instance, "trigger-1", 0, 1)
        self.assertEqual(instance.listener_updates, before + 2)
        self.assertTrue(self.settle_gritlock(instance))
        self.assertEqual(instance.listener_updates, before + 3)

    def test_inter_frame_quiet_boundary_is_deterministic(self):
        instance = self.gritlock_coordinator(2)
        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            side_effect=(
                10.0,
                10.0,
                10.1,
                10.1,
                10.5,
                10.5,
                10.6,
                10.6,
            ),
        ):
            self.send_gritlock(instance, "trigger-0", 0, 1)
            self.send_gritlock(instance, "trigger-1", 0, 1)
            self.assertTrue(self.settle_gritlock(instance, now=10.2))
            self.assertIs(instance.gritlock_state, True)
            self.send_gritlock(instance, "trigger-0", 0, 0)
            self.send_gritlock(instance, "trigger-1", 0, 0)
        self.assertIs(instance.gritlock_state, True)
        self.assertTrue(self.settle_gritlock(instance, now=10.7))
        self.assertIs(instance.gritlock_state, False)

    def test_gritlock_rejection_log_is_generic(self):
        instance = self.gritlock_coordinator(1)
        trigger_id = "fabricated-sensitive-trigger"
        instance.data["devices"]["trigger"][0]["id"] = trigger_id
        with self.assertLogs(coordinator_module._LOGGER, level="DEBUG") as logs:
            self.assertFalse(
                self.send_gritlock(instance, trigger_id, "invalid", 1)
            )
        combined = " ".join(logs.output)
        self.assertNotIn(trigger_id, combined)
        self.assertIn("message rejected", combined)
    def test_reconnect_discards_unsettled_prior_connection_burst(self):
        instance = self.gritlock_coordinator(2)
        self.send_gritlock(instance, "trigger-0", 0, 1)
        obsolete = instance._gritlock_live_burst
        self.assertIsNotNone(obsolete)

        self.assertTrue(instance.set_mqtt_connected(False))
        self.assertTrue(instance.set_mqtt_connected(True))
        instance._clear_gritlock_startup_snapshot()
        self.assertIsNone(instance._gritlock_live_burst)
        self.assertIsNone(instance.gritlock_state)

        # Exercise the defensive stale-reference branch independently of the
        # normal disconnect cleanup.
        instance._gritlock_live_burst = obsolete
        self.send_gritlock(instance, "trigger-1", 0, 0)
        current = instance._gritlock_live_burst
        self.assertIsNot(current, obsolete)
        self.assertEqual(
            current.connection_generation,
            instance.mqtt_connection_generation,
        )
        self.assertEqual(set(current.observations), {"trigger-1"})
        self.assertFalse(
            instance._settle_gritlock_burst(obsolete, force=True)
        )
        self.send_gritlock(instance, "trigger-0", 0, 0)
        self.assertTrue(self.settle_gritlock(instance))
        self.assertIs(instance.gritlock_state, False)
    def test_rest_refresh_re_sanitizes_preserved_state(self):
        devices = _device_map()
        devices["gate"][0][coordinator_module.MQTT_STATE_KEY] = {
            "position": 25,
            "last_message_type": "position",
            "last_received_at": datetime.now(timezone.utc),
            "raw_payload": {"private": "never-retain"},
            "unexpected": "never-retain",
            "_ordering": {"unbounded-category": {"source_sequence": 3}},
        }
        instance = self.coordinator(
            devices=devices,
            api=FakeApi({"gate": [{"id": "device-gate"}]}),
        )
        refreshed = _run_immediate(instance._async_update_data())
        state = refreshed["devices"]["gate"][0][
            coordinator_module.MQTT_STATE_KEY
        ]
        self.assertEqual(state["position"], 25)
        self.assertNotIn("last_message_type", state)
        self.assertNotIn("raw_payload", state)
        self.assertNotIn("unexpected", state)
        self.assertNotIn("_ordering", state)

    def test_rest_refresh_retains_order_marker_and_rejects_stale_mqtt(self):
        api = FakeApi(
            {"gate": [{"id": "device-gate", "open": True, "position": 100}]}
        )
        instance = self.coordinator(api=api)
        self.assertTrue(
            self.send(instance, payload={"position": 20, "open": False, "seq": 10})
        )

        refreshed = _run_immediate(instance._async_update_data())
        instance.data = refreshed
        state = self.mqtt_state(instance)
        self.assertEqual(state["position"], 20)
        self.assertFalse(state["open"])
        self.assertEqual(state["_ordering"]["gate"]["source_sequence"], 10)
        self.assertFalse(
            self.send(instance, payload={"position": 10, "open": False, "seq": 9})
        )
        self.assertFalse(self.mqtt_state(instance)["open"])
        self.assertEqual(self.mqtt_state(instance)["position"], 20)
        self.assertTrue(
            self.send(instance, payload={"position": 90, "open": True, "seq": 11})
        )
        self.assertEqual(self.mqtt_state(instance)["position"], 90)

    def test_rest_refresh_never_transfers_across_device_type(self):
        instance = self.coordinator(
            api=FakeApi({"solenoid": [{"id": "device-gate"}]})
        )
        self.assertTrue(self.send(instance, payload={"online": True}))
        refreshed = _run_immediate(instance._async_update_data())
        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            refreshed["devices"]["solenoid"][0],
        )

    def test_rest_refresh_skips_ambiguous_identity(self):
        devices = _device_map()
        devices["gate"].append(
            {
                "deviceId": "device-gate",
                coordinator_module.MQTT_STATE_KEY: {"online": False},
            }
        )
        devices["gate"][0][coordinator_module.MQTT_STATE_KEY] = {
            "online": True
        }
        instance = self.coordinator(
            devices=devices,
            api=FakeApi({"gate": [{"id": "device-gate"}]}),
        )
        refreshed = _run_immediate(instance._async_update_data())
        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            refreshed["devices"]["gate"][0],
        )

    def test_rest_refresh_drops_removed_device_state(self):
        instance = self.coordinator(api=FakeApi({"gate": []}))
        self.assertTrue(self.send(instance, payload={"online": True}))
        refreshed = _run_immediate(instance._async_update_data())
        self.assertEqual(refreshed["devices"]["gate"], [])
        self.assertNotIn("mqtt", refreshed)

    def test_additional_message_type_components_are_accepted_not_retained(self):
        instance = self.coordinator()
        private_suffix = "diagnostic/person-specific-value"
        self.assertTrue(
            self.send(
                instance,
                message_type=f"status/{private_suffix}",
                payload={"online": True},
            )
        )
        state = self.mqtt_state(instance)
        self.assertTrue(state["online"])
        self.assertNotIn("last_message_type", state)
        self.assertNotIn(private_suffix, repr(state))

    def test_rejection_logs_do_not_disclose_message_details(self):
        instance = self.coordinator()
        broker = "broker-private.example"
        username = "fabricated-user"
        password = "fabricated-password"
        complete_topic = "grit/private-hub/gate/private-device/status"
        hub_id = "hub-expected"
        device_id = "device-gate"
        payload_value = "fabricated-payload-secret"
        with self.assertLogs(
            coordinator_module._LOGGER.name, level=logging.DEBUG
        ) as captured:
            instance.handle_mqtt_message(
                hub_id,
                "gate",
                device_id,
                complete_topic,
                {
                    "unknown": payload_value,
                    "broker": broker,
                    "username": username,
                    "password": password,
                },
            )
        combined = "\n".join(captured.output)
        for sensitive in (
            broker,
            username,
            password,
            complete_topic,
            hub_id,
            device_id,
            payload_value,
        ):
            self.assertNotIn(sensitive, combined)
        self.assertIn("message rejected", combined)


class CoordinatorReconciliationTests(unittest.IsolatedAsyncioTestCase):
    """Exercise reconciliation with fake REST/MQTT inputs only."""

    def setUp(self):
        connect_patch = mock.patch.object(
            socket.socket,
            "connect",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connect_ex_patch = mock.patch.object(
            socket.socket,
            "connect_ex",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connection_patch = mock.patch.object(
            socket,
            "create_connection",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connect_patch.start()
        connect_ex_patch.start()
        connection_patch.start()
        self.addCleanup(connect_patch.stop)
        self.addCleanup(connect_ex_patch.stop)
        self.addCleanup(connection_patch.stop)

    def coordinator(self, api, devices=None):
        instance = coordinator_module.GritHubCoordinator(
            object(),
            api,
            30,
            expected_mqtt_hub_id="hub-expected",
        )
        instance.data = {
            "devices": deepcopy(devices or _device_map()),
            "hub": None,
            "health": None,
            "errors": {},
        }

        if api.auto_telemetry and api.telemetry_hook is None:
            def emit_startup_status(device_type, device_id):
                if instance._startup_hydration is None:
                    return
                if device_type == "gate":
                    position = 0
                    for gate in instance.data["devices"].get("gate", []):
                        if device_id not in coordinator_module._device_identifiers(
                            gate
                        ):
                            continue
                        prior = gate.get(coordinator_module.MQTT_STATE_KEY, {})
                        if isinstance(prior.get("position"), (int, float)):
                            position = prior["position"]
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "gate",
                        device_id,
                        "sts",
                        {"p": str(position), "sts": 1},
                    )
                elif device_type == "trigger":
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        device_id,
                        "sts",
                        {"gls": 0, "sts": 1},
                    )

            api.telemetry_hook = emit_startup_status
        return instance

    async def wait_until_idle(self, instance):
        async def wait_loop():
            await asyncio.sleep(0)
            for _attempt in range(100):
                if instance._reconciliation_task is None:
                    return
                await asyncio.sleep(0)
            self.fail("reconciliation did not become idle")

        await asyncio.wait_for(wait_loop(), timeout=1)

    async def wait_for_rfid_event_idle(self, instance):
        async def wait_loop():
            for _attempt in range(200):
                if not instance._rfid_event_tasks:
                    return
                await asyncio.sleep(0)
            self.fail("RFID event refresh did not become idle")

        await asyncio.wait_for(wait_loop(), timeout=1)

    async def test_startup_individual_rest_hydrates_rfid_state(self):
        api = FakeApi(
            {
                "gate": [
                    {
                        "id": "device-gate",
                        "gateClosed": 50,
                        "gateOpen": 70,
                    }
                ],
                "rfid": [
                    {
                        "id": "device-rfid",
                        "state": False,
                        "lockout": True,
                        "onlineStatus": False,
                    }
                ],
            }
        )
        api.rfid_details["device-rfid"] = {
            "id": "device-rfid",
            "state": True,
            "onlineStatus": True,
        }
        instance = self.coordinator(api)

        refreshed = await instance._async_update_data()
        instance.data = refreshed

        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            refreshed["devices"]["gate"][0],
        )
        rfid = refreshed["devices"]["rfid"][0]
        self.assertNotIn("state", rfid)
        self.assertNotIn("lockout", rfid)
        self.assertTrue(instance.rfid_enabled("device-rfid"))
        self.assertTrue(rfid["onlineStatus"])
        self.assertEqual(api.rfid_detail_calls, ["device-rfid"])
    async def test_periodic_individual_rest_replaces_rfid_state(self):
        api = FakeApi(
            {
                "gate": [
                    {
                        "id": "device-gate",
                        "position": 10,
                        "open": False,
                    }
                ],
                "rfid": [{"id": "device-rfid", "state": False}],
            }
        )
        api.rfid_details["device-rfid"] = {
            "id": "device-rfid",
            "state": True,
            "onlineStatus": True,
        }
        instance = self.coordinator(api)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"position": 90, "open": True, "seq": 4},
            )
        )
        self.assertFalse(
            instance.handle_mqtt_message(
                "hub-expected",
                "rfid",
                "device-rfid",
                "s",
                {"state": True, "seq": 4},
            )
        )

        first = await instance._async_update_data()
        instance.data = first
        self.assertTrue(instance.rfid_enabled("device-rfid"))
        first_generation = instance.rfid_state_generation("device-rfid")

        api.rfid_details["device-rfid"] = {
            "id": "device-rfid",
            "state": False,
            "onlineStatus": True,
        }
        refreshed = await instance._async_update_data()
        instance.data = refreshed
        gate_state = refreshed["devices"]["gate"][0][
            coordinator_module.MQTT_STATE_KEY
        ]

        self.assertEqual(gate_state["position"], 90)
        self.assertTrue(gate_state["open"])
        self.assertFalse(instance.rfid_enabled("device-rfid"))
        self.assertGreater(
            instance.rfid_state_generation("device-rfid"),
            first_generation,
        )
        self.assertEqual(
            api.rfid_detail_calls,
            ["device-rfid", "device-rfid"],
        )
    async def test_temporary_rfid_detail_failure_preserves_last_valid_state(self):
        api = FakeApi(
            {
                "gate": [{"id": "device-gate", "name": "Test gate"}],
                "rfid": [{"id": "device-rfid"}],
            }
        )
        api.rfid_details["device-rfid"] = {
            "id": "device-rfid",
            "state": False,
            "onlineStatus": True,
        }
        instance = self.coordinator(api)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"position": 90, "open": True},
            )
        )

        first = await instance._async_update_data()
        instance.data = first
        first_generation = instance.rfid_state_generation("device-rfid")
        api.rfid_detail_errors.add("device-rfid")
        failed_refresh = await instance._async_update_data()
        instance.data = failed_refresh

        gate_state = failed_refresh["devices"]["gate"][0][
            coordinator_module.MQTT_STATE_KEY
        ]
        self.assertEqual(gate_state["position"], 90)
        self.assertTrue(gate_state["open"])
        self.assertFalse(instance.rfid_enabled("device-rfid"))
        self.assertEqual(
            instance.rfid_state_generation("device-rfid"),
            first_generation,
        )
        self.assertIn("rfid_state", failed_refresh["errors"])
    async def test_successful_rest_omission_does_not_reappend_mqtt_gate(self):
        api = FakeApi({"gate": [], "rfid": []})
        instance = self.coordinator(api)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"position": 90, "open": True},
            )
        )
        self.assertFalse(
            instance.handle_mqtt_message(
                "hub-expected",
                "rfid",
                "device-rfid",
                "st",
                {"state": True},
            )
        )

        refreshed = await instance._async_update_data()

        self.assertEqual(refreshed["devices"]["gate"], [])
        self.assertEqual(refreshed["devices"]["rfid"], [])
        self.assertIsNotNone(instance.last_complete_inventory)
        self.assertNotIn(
            ("gate", "device-gate"),
            instance.last_complete_inventory,
        )
    async def test_targeted_reconciliation_preserves_gate_mqtt_state(self):
        api = FakeApi()
        instance = self.coordinator(api)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"position": 85, "open": True},
            )
        )
        instance.set_mqtt_connected(True)

        self.assertTrue(instance.start_state_reconciliation())
        await self.wait_until_idle(instance)

        self.assertEqual(
            api.telemetry_calls,
            [("gate", "device-gate"), ("rfid", "device-rfid")],
        )
        gate_state = instance.data["devices"]["gate"][0][
            coordinator_module.MQTT_STATE_KEY
        ]
        self.assertEqual(gate_state["position"], 85)
        self.assertTrue(gate_state["open"])
        self.assertIsNone(instance.rfid_enabled("device-rfid"))
    async def test_targeted_rfid_status_updates_diagnostics_not_state(self):
        for raw in (0, 1):
            with self.subTest(raw=raw):
                instance = self.coordinator(FakeApi())
                reader = instance.data["devices"]["rfid"][0]
                reader[coordinator_module.RFID_ENABLED_KEY] = True
                reader[coordinator_module.RFID_STATE_GENERATION_KEY] = 1

                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "rfid",
                        "device-rfid",
                        "sts",
                        {
                            "s": raw,
                            "sts": 1,
                            "av": "test-version",
                            "rssi": -60,
                        },
                    )
                )

                self.assertTrue(instance.rfid_enabled("device-rfid"))
                state = instance.data["devices"]["rfid"][0][
                    coordinator_module.MQTT_STATE_KEY
                ]
                self.assertNotIn("locked", state)
                self.assertTrue(state["online"])
                self.assertEqual(state["firmware_version"], "test-version")
                self.assertEqual(state["rssi"], -60)
    async def test_command_confirmation_rejects_stale_then_accepts_fresh_mqtt(self):
        api = FakeApi()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"open": True, "seq": 5},
            )
        )
        boundary = instance.mqtt_receive_sequence

        stale_confirmation = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=boundary,
                timeout=0.02,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertFalse(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"open": True, "seq": 5},
            )
        )
        self.assertFalse(await stale_confirmation)

        boundary = instance.mqtt_receive_sequence
        fresh_confirmation = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=boundary,
                timeout=0.1,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"open": True, "seq": 6},
            )
        )
        self.assertTrue(await asyncio.wait_for(fresh_confirmation, timeout=1))
        self.assertEqual(
            api.telemetry_calls,
            [("gate", "device-gate"), ("gate", "device-gate")],
        )

    async def test_command_confirmation_accepts_already_applied_newer_mqtt(self):
        api = FakeApi()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        boundary = instance.mqtt_receive_sequence

        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"open": True},
            )
        )
        observed_sequence = instance.mqtt_receive_sequence
        self.assertEqual(observed_sequence, boundary + 1)

        self.assertTrue(
            await instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=boundary,
                timeout=0.1,
            )
        )
        self.assertEqual(instance.mqtt_receive_sequence, observed_sequence)
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])

    async def test_duplicate_command_telemetry_requests_are_coalesced(self):
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        boundary = instance.mqtt_receive_sequence

        confirmations = [
            asyncio.create_task(
                instance.async_confirm_device_state(
                    "gate",
                    "device-gate",
                    True,
                    after_sequence=boundary,
                    timeout=0.2,
                )
            )
            for _ in range(2)
        ]
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)
        await asyncio.sleep(0)
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])

        api.telemetry_release.set()
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"open": True},
            )
        )
        self.assertEqual(
            await asyncio.wait_for(asyncio.gather(*confirmations), timeout=1),
            [True, True],
        )
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])
    async def test_immediate_gate_retry_does_not_join_cancelling_request(self):
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        async def request():
            await instance._async_request_target_telemetry(
                "gate", "device-gate", cancel_if_unshared=True
            )

        first = asyncio.create_task(request())
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)
        first.cancel()
        retry = asyncio.create_task(request())
        api.telemetry_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(retry, timeout=1)
        self.assertEqual(len(api.telemetry_calls), 2)

    async def test_gate_deadline_releases_unshared_telemetry(self):
        api = FakeApi()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0.03):
                await instance.async_confirm_device_state(
                    "gate", "device-gate", True, after_sequence=0, timeout=5.0
                )
        await asyncio.sleep(0)
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])
        self.assertEqual(api.telemetry_active, 0)
        api.telemetry_release.set()
        await instance.async_confirm_device_state(
            "gate", "device-gate", True, after_sequence=0, timeout=0.02
        )
        self.assertEqual(len(api.telemetry_calls), 2)

    async def test_one_waiter_timeout_does_not_cancel_shared_telemetry(self):
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        boundary = instance.mqtt_receive_sequence
        short = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=boundary,
                timeout=0.01,
            )
        )
        long = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=boundary,
                timeout=0.2,
            )
        )
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)
        self.assertFalse(await asyncio.wait_for(short, timeout=1))
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])
        self.assertEqual(api.telemetry_active, 1)

        api.telemetry_release.set()
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "st",
                {"state": True},
            )
        )
        self.assertTrue(await asyncio.wait_for(long, timeout=1))
        await asyncio.sleep(0)
        self.assertEqual(api.telemetry_active, 0)
        self.assertEqual(instance._telemetry_request_tasks, {})

    async def test_disconnect_ends_gate_confirmation_without_clearing_state(self):
        api = FakeApi()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "st",
                {"state": True},
            )
        )
        boundary = instance.mqtt_receive_sequence
        confirmation = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                False,
                after_sequence=boundary,
                timeout=0.2,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertTrue(instance.set_mqtt_connected(False))

        self.assertFalse(await asyncio.wait_for(confirmation, timeout=1))
        self.assertTrue(
            instance.data["devices"]["gate"][0][
                coordinator_module.MQTT_STATE_KEY
            ]["open"]
        )
        self.assertEqual(instance._mqtt_state_waiters, set())
    async def test_disconnect_reconnect_invalidates_blocked_confirmation(self):
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        boundary = instance.mqtt_receive_sequence
        confirmation = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=boundary,
                timeout=0.2,
            )
        )
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)

        self.assertTrue(instance.set_mqtt_connected(False))
        self.assertTrue(instance.set_mqtt_connected(True))
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "st",
                {"state": True},
            )
        )
        api.telemetry_release.set()

        self.assertFalse(await asyncio.wait_for(confirmation, timeout=1))
        self.assertEqual(api.telemetry_active, 0)
        self.assertEqual(instance._mqtt_state_waiters, set())

    async def test_stop_cancels_command_telemetry_without_background_work(self):
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)
        confirmation = asyncio.create_task(
            instance.async_confirm_device_state(
                "gate",
                "device-gate",
                True,
                after_sequence=instance.mqtt_receive_sequence,
                timeout=0.2,
            )
        )
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)

        await asyncio.wait_for(
            instance.async_stop_state_reconciliation(),
            timeout=1,
        )
        confirmation_result = await asyncio.gather(
            confirmation,
            return_exceptions=True,
        )

        self.assertIsInstance(
            confirmation_result[0],
            asyncio.CancelledError,
        )
        self.assertEqual(api.telemetry_cancelled, 1)
        self.assertEqual(api.telemetry_active, 0)
        self.assertEqual(instance._telemetry_request_tasks, {})
        self.assertEqual(instance._mqtt_state_waiters, set())

    async def test_gate_mqtt_received_during_rest_refresh_wins(self):
        class BlockingApi(FakeApi):
            def __init__(self):
                super().__init__(
                    {
                        "gate": [
                            {
                                "id": "device-gate",
                                "position": 20,
                                "open": False,
                            }
                        ],
                        "rfid": [{"id": "device-rfid"}],
                    }
                )
                self.refresh_entered = asyncio.Event()
                self.refresh_release = asyncio.Event()

            async def get_collection(self, device_type):
                if device_type == "rfid":
                    self.refresh_entered.set()
                    await self.refresh_release.wait()
                return await super().get_collection(device_type)

        api = BlockingApi()
        instance = self.coordinator(api)
        refresh_task = asyncio.create_task(instance._async_update_data())
        await asyncio.wait_for(api.refresh_entered.wait(), timeout=1)

        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "s",
                {"position": 92, "open": True, "seq": 8},
            )
        )
        instance.data["devices"]["gate"][0][
            coordinator_module.MQTT_STATE_KEY
        ]["last_received_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc)
        api.refresh_release.set()
        refreshed = await asyncio.wait_for(refresh_task, timeout=1)

        state = refreshed["devices"]["gate"][0][
            coordinator_module.MQTT_STATE_KEY
        ]
        self.assertEqual(state["position"], 92)
        self.assertTrue(state["open"])
        self.assertEqual(state["source_sequence"], 8)
        self.assertFalse(
            refreshed["devices"]["rfid"][0][
                coordinator_module.RFID_ENABLED_KEY
            ]
        )
    async def test_reconciliation_targets_only_unique_documented_ids(self):
        devices = _device_map()
        devices["gate"] = [
            {"id": "gate-one"},
            {"deviceId": "alias-is-not-documented-for-this-route"},
            {"id": "duplicate"},
            {"id": "duplicate"},
            {"id": "same-id", "deviceId": "ignored-alias"},
            {"id": "conflict-one", "deviceId": "conflict-two"},
            {"serialNumber": "serial-is-not-a-mesh-id"},
        ]
        devices["rfid"] = [{"id": "rfid-one"}]
        devices["solenoid"] = [{"id": "solenoid-one"}]
        api = FakeApi()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        self.assertTrue(instance.start_state_reconciliation())
        await self.wait_until_idle(instance)

        self.assertEqual(
            api.telemetry_calls,
            [
                ("gate", "gate-one"),
                ("gate", "same-id"),
                ("gate", "conflict-one"),
                ("rfid", "rfid-one"),
            ],
        )

    async def test_reconciliation_enforces_concurrency_bound(self):
        devices = _device_map()
        devices["gate"] = [
            {"id": f"gate-{index}"} for index in range(6)
        ]
        devices["rfid"] = []
        api = FakeApi()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        self.assertTrue(instance.start_state_reconciliation())

        async def wait_for_four_started():
            for _attempt in range(100):
                if len(api.telemetry_calls) == 4:
                    return
                await asyncio.sleep(0)
            self.fail("four telemetry requests did not start")

        await asyncio.wait_for(wait_for_four_started(), timeout=1)
        self.assertEqual(api.telemetry_max_active, 4)
        self.assertEqual(len(api.telemetry_calls), 4)

        api.telemetry_release.set()
        await self.wait_until_idle(instance)
        self.assertEqual(len(api.telemetry_calls), 6)
        self.assertEqual(api.telemetry_max_active, 4)
        self.assertEqual(api.telemetry_active, 0)

    async def test_reconciliation_caps_target_count(self):
        devices = _device_map()
        devices["gate"] = [
            {"id": f"gate-{index}"} for index in range(70)
        ]
        devices["rfid"] = []
        api = FakeApi()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        with self.assertLogs(
            coordinator_module._LOGGER.name,
            level="WARNING",
        ) as logs:
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)

        self.assertEqual(
            len(api.telemetry_calls),
            coordinator_module._RECONCILIATION_MAX_TARGETS,
        )
        self.assertIn(
            "reconciliation was incomplete",
            "\n".join(logs.output),
        )

    async def test_reconciliation_pass_timeout_cancels_requests(self):
        devices = _device_map()
        devices["rfid"] = []
        api = FakeApi()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RECONCILIATION_PASS_TIMEOUT",
            0.01,
        ), self.assertLogs(
            coordinator_module._LOGGER.name,
            level="WARNING",
        ) as logs:
            self.assertTrue(instance.start_state_reconciliation())
            task = instance._reconciliation_task
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=1)

        self.assertEqual(api.telemetry_cancelled, 1)
        self.assertEqual(api.telemetry_active, 0)
        self.assertIn(
            "reconciliation was incomplete",
            "\n".join(logs.output),
        )

    async def test_unexpected_target_failure_does_not_orphan_sibling_request(self):
        api = FakeApi()
        api.telemetry_unexpected_errors.add(("gate", "device-gate"))
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with self.assertLogs(
            coordinator_module._LOGGER.name,
            level="WARNING",
        ) as logs:
            self.assertTrue(instance.start_state_reconciliation())
            task = instance._reconciliation_task
            self.assertIsNotNone(task)

            async def wait_for_both_targets() -> None:
                for _ in range(100):
                    if len(api.telemetry_calls) == 2:
                        return
                    await asyncio.sleep(0)
                self.fail("both telemetry requests did not start")

            await asyncio.wait_for(wait_for_both_targets(), timeout=1)
            self.assertFalse(task.done())
            self.assertEqual(api.telemetry_active, 1)
            api.telemetry_release.set()
            await self.wait_until_idle(instance)

        combined = "\n".join(logs.output)
        self.assertIn("reconciliation was incomplete", combined)
        self.assertNotIn("fabricated unexpected telemetry failure", combined)
        self.assertNotIn("device-gate", combined)
        self.assertNotIn("device-rfid", combined)
        self.assertEqual(api.telemetry_active, 0)
        self.assertIsNone(instance._reconciliation_task)

    async def test_overlapping_requests_are_limited_to_one_followup(self):
        devices = _device_map()
        devices["rfid"] = []
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        self.assertTrue(instance.start_state_reconciliation())
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)
        for _request in range(10):
            self.assertFalse(instance.start_state_reconciliation())
        api.telemetry_release.set()
        await self.wait_until_idle(instance)

        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")] * 2)
        self.assertIsNone(instance._reconciliation_task)

    async def test_disconnect_cancels_active_reconciliation(self):
        devices = _device_map()
        devices["rfid"] = []
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        self.assertTrue(instance.start_state_reconciliation())
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)
        self.assertTrue(instance.set_mqtt_connected(False))
        await self.wait_until_idle(instance)

        self.assertEqual(api.telemetry_cancelled, 1)
        self.assertEqual(api.telemetry_active, 0)
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])
        self.assertIsNone(instance._reconciliation_task)

    async def test_stop_cancels_active_reconciliation_and_disables_restart(self):
        devices = _device_map()
        devices["rfid"] = []
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        self.assertTrue(instance.start_state_reconciliation())
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)
        await asyncio.wait_for(
            instance.async_stop_state_reconciliation(),
            timeout=1,
        )

        self.assertEqual(api.telemetry_cancelled, 1)
        self.assertEqual(api.telemetry_active, 0)
        self.assertFalse(instance.start_state_reconciliation())
        self.assertIsNone(instance._reconciliation_task)

    async def test_reconnect_during_cancellation_starts_replacement_pass(self):
        devices = _device_map()
        devices["rfid"] = []
        api = FakeApi()
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)
        self.assertTrue(instance.start_state_reconciliation())
        await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)

        self.assertTrue(instance.set_mqtt_connected(False))
        self.assertTrue(instance.set_mqtt_connected(True))
        self.assertFalse(instance.start_state_reconciliation())
        api.telemetry_release.set()
        await self.wait_until_idle(instance)

        self.assertEqual(
            api.telemetry_calls,
            [("gate", "device-gate"), ("gate", "device-gate")],
        )
        self.assertTrue(instance.mqtt_connected)

    async def test_failed_reconciliation_names_inventory_slot_once_without_ids(self):
        api = FakeApi()
        api.telemetry_errors.add(("gate", "device-gate"))
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with self.assertLogs(coordinator_module._LOGGER.name, level="WARNING") as logs:
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
        calls_after_failure = list(api.telemetry_calls)
        for _attempt in range(5):
            await asyncio.sleep(0)

        combined = "\n".join(logs.output)
        self.assertIn("reconciliation was incomplete", combined)
        self.assertNotIn("device-gate", combined)
        self.assertNotIn("device-rfid", combined)
        self.assertEqual(api.telemetry_calls, calls_after_failure)
        self.assertIn("gate #1", combined)

    def gritlock_instance(
        self,
        count: int = 2,
        api: FakeApi | None = None,
        *,
        enabled_trigger_ids: set[str] | None = None,
    ):
        devices = _device_map()
        devices["trigger"] = [
            {"id": f"trigger-{index}", "gritLockEnabled": True}
            for index in range(count)
        ]
        if enabled_trigger_ids is not None:
            for device in devices["trigger"]:
                device["gritLockEnabled"] = device["id"] in enabled_trigger_ids
        instance = self.coordinator(api or FakeApi(), devices)
        instance.set_mqtt_connected(True)
        instance._clear_gritlock_startup_snapshot()
        return instance

    @staticmethod
    def emit_gritlock(instance, frames):
        for trigger_id, gte, gls in frames:
            if not instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                trigger_id,
                "gl-d",
                {"gle": gte, "gls": gls},
            ):
                raise AssertionError("fabricated GRITLock frame was rejected")

    async def settle_gritlock(self, instance, frames):
        # Keep one simulated burst together even when the test runner pauses
        # between frames. Shorten only the final wait.
        self.emit_gritlock(instance, frames)
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            0.001,
        ):
            task = instance._gritlock_settle_task
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=1)

    async def test_gritlock_evidence_source_and_live_unconfirmed_count(self):
        instance = self.gritlock_instance(2)
        self.assertIsNone(instance.gritlock_evidence_source)
        self.assertIsNone(instance.gritlock_live_unconfirmed_trigger_count())

        self.emit_gritlock(instance, (("trigger-0", 1, 1),))
        self.assertEqual(instance.gritlock_live_unconfirmed_trigger_count(), 1)
        self.assertIsNone(instance.gritlock_evidence_source)

        await self.settle_gritlock(
            instance,
            (("trigger-1", 1, 1),),
        )
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_evidence_source,
            coordinator_module._GRITLOCK_SOURCE_LIVE,
        )
        self.assertIsNone(instance.gritlock_live_unconfirmed_trigger_count())

    async def test_dion_sparse_unlock_confirms_on_continuous_channel(self):
        instance = self.gritlock_instance(9, enabled_trigger_ids={"trigger-8"})
        boundary_connection = instance.mqtt_connection_generation
        boundary_sequence = instance.mqtt_receive_sequence
        confirmation = asyncio.create_task(
            instance.async_wait_for_gritlock_state(
                False,
                after_connection_generation=boundary_connection,
                after_receive_sequence=boundary_sequence,
                timeout=0.2,
            )
        )
        await asyncio.sleep(0)
        await self.settle_gritlock(
            instance,
            (("trigger-8", 0, 0),),
        )
        self.assertTrue(await asyncio.wait_for(confirmation, timeout=1))
        self.assertIs(instance.gritlock_state, False)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset({"trigger-8"}),
        )

    async def test_dion_mixed_lock_confirms_from_gte_one_subset(self):
        instance = self.gritlock_instance(
            9,
            enabled_trigger_ids={f"trigger-{index}" for index in range(7)},
        )
        connection = instance.mqtt_connection_generation
        boundary = instance.mqtt_receive_sequence
        confirmation = asyncio.create_task(
            instance.async_wait_for_gritlock_state(
                True,
                after_connection_generation=connection,
                after_receive_sequence=boundary,
                timeout=0.2,
            )
        )
        frames = tuple(
            (f"trigger-{index}", 1, 1) for index in range(7)
        ) + (
            # Non-participants may report any state without affecting confirmation.
            ("trigger-7", 0, 0),
            ("trigger-8", 0, 0),
        )
        await self.settle_gritlock(instance, frames)
        self.assertTrue(await asyncio.wait_for(confirmation, timeout=1))
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_participating_trigger_ids,
            frozenset(f"trigger-{index}" for index in range(7)),
        )

    async def test_jeff_six_trigger_lock_and_unlock_confirm(self):
        instance = self.gritlock_instance(6)
        for expected in (True, False):
            with self.subTest(expected=expected):
                connection = instance.mqtt_connection_generation
                boundary = instance.mqtt_receive_sequence
                confirmation = asyncio.create_task(
                    instance.async_wait_for_gritlock_state(
                        expected,
                        after_connection_generation=connection,
                        after_receive_sequence=boundary,
                        timeout=0.2,
                    )
                )
                await self.settle_gritlock(
                    instance,
                    tuple(
                        (f"trigger-{index}", 0, int(expected))
                        for index in range(6)
                    ),
                )
                self.assertTrue(
                    await asyncio.wait_for(confirmation, timeout=1)
                )
                self.assertIs(instance.gritlock_state, expected)

    async def test_matching_observation_before_waiter_registration_is_seen(self):
        instance = self.gritlock_instance(1)
        connection = instance.mqtt_connection_generation
        boundary = instance.mqtt_receive_sequence
        await self.settle_gritlock(
            instance,
            (("trigger-0", 0, 0),),
        )
        self.assertTrue(
            await instance.async_wait_for_gritlock_state(
                False,
                after_connection_generation=connection,
                after_receive_sequence=boundary,
                timeout=0.1,
            )
        )
        self.assertEqual(instance._mqtt_state_waiters, set())

    async def test_precommand_matching_observation_cannot_confirm(self):
        instance = self.gritlock_instance(1)
        await self.settle_gritlock(
            instance,
            (("trigger-0", 0, 1),),
        )
        boundary = instance.mqtt_receive_sequence
        self.assertFalse(
            await instance.async_wait_for_gritlock_state(
                True,
                after_connection_generation=instance.mqtt_connection_generation,
                after_receive_sequence=boundary,
                timeout=0.01,
            )
        )
        self.assertIs(instance.gritlock_state, True)

    async def test_startup_status_cannot_confirm_command(self):
        devices = _device_map()
        devices["trigger"] = [
            {"id": "trigger-0", "gritLockEnabled": True}
        ]
        instance = self.coordinator(FakeApi(), devices)
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.001,
        ):
            instance.set_mqtt_connected(True)
            connection = instance.mqtt_connection_generation
            boundary = instance.mqtt_receive_sequence
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-0",
                    "sts",
                    {"gls": 1},
                )
            )
            startup_task = instance._gritlock_startup_task
            self.assertIsNotNone(startup_task)
            await asyncio.wait_for(startup_task, timeout=1)

        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_STARTUP,
        )
        self.assertFalse(
            await instance.async_wait_for_gritlock_state(
                True,
                after_connection_generation=connection,
                after_receive_sequence=boundary,
                timeout=0.01,
            )
        )
    async def test_opposite_and_disagreement_fail_confirmation(self):
        for frames in (
            (("trigger-0", 0, 0),),
            (("trigger-0", 1, 1), ("trigger-1", 1, 0)),
        ):
            with self.subTest(frames=frames):
                instance = self.gritlock_instance(2)
                connection = instance.mqtt_connection_generation
                boundary = instance.mqtt_receive_sequence
                confirmation = asyncio.create_task(
                    instance.async_wait_for_gritlock_state(
                        True,
                        after_connection_generation=connection,
                        after_receive_sequence=boundary,
                        timeout=0.2,
                    )
                )
                await self.settle_gritlock(instance, frames)
                self.assertFalse(
                    await asyncio.wait_for(confirmation, timeout=1)
                )

    async def leave_stale_unlock_then_lock(self, instance):
        """Repeat one unlock after consensus, then lock all but that Trigger."""
        unlocked = tuple((f"trigger-{i}", 1, 0) for i in range(3))
        await self.settle_gritlock(instance, unlocked)
        self.assertIs(instance.gritlock_state, False)
        # A repeated report opens a new burst that waits for the other two.
        await self.settle_gritlock(instance, (("trigger-2", 1, 0),))
        self.assertIs(instance.gritlock_state, False)
        boundary = instance.mqtt_receive_sequence
        await self.settle_gritlock(
            instance, (("trigger-0", 1, 1), ("trigger-1", 1, 1))
        )
        self.assertIsNone(instance.gritlock_state)
        return boundary

    async def test_late_trigger_resolves_disagreement(self):
        instance = self.gritlock_instance(3)
        await self.leave_stale_unlock_then_lock(instance)

        await self.settle_gritlock(instance, (("trigger-2", 1, 1),))
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance.gritlock_evidence_source,
            coordinator_module._GRITLOCK_SOURCE_LIVE,
        )

    async def test_late_trigger_confirms_command_after_disagreement(self):
        instance = self.gritlock_instance(3)
        boundary = await self.leave_stale_unlock_then_lock(instance)
        confirmation = asyncio.create_task(
            instance.async_wait_for_gritlock_state(
                True,
                after_connection_generation=instance.mqtt_connection_generation,
                after_receive_sequence=boundary,
                timeout=0.5,
            )
        )
        await asyncio.sleep(0)
        self.assertFalse(confirmation.done())
        await self.settle_gritlock(instance, (("trigger-2", 1, 1),))
        self.assertTrue(await asyncio.wait_for(confirmation, timeout=1))

    async def test_carried_reports_cannot_confirm_a_newer_command(self):
        instance = self.gritlock_instance(3)
        await self.leave_stale_unlock_then_lock(instance)
        boundary = instance.mqtt_receive_sequence

        await self.settle_gritlock(instance, (("trigger-2", 1, 1),))
        self.assertIs(instance.gritlock_state, True)
        self.assertFalse(
            await instance.async_wait_for_gritlock_state(
                True,
                after_connection_generation=instance.mqtt_connection_generation,
                after_receive_sequence=boundary,
                timeout=0.01,
            )
        )

    async def test_new_command_split_across_recovered_consensus(self):
        instance = self.gritlock_instance(3)
        await self.leave_stale_unlock_then_lock(instance)
        boundary = instance.mqtt_receive_sequence
        confirmation = asyncio.create_task(instance.async_wait_for_gritlock_state(
            True, after_connection_generation=instance.mqtt_connection_generation,
            after_receive_sequence=boundary, timeout=0.5,
        ))
        await self.settle_gritlock(instance, (("trigger-2", 1, 1),))
        self.assertFalse(confirmation.done())
        await self.settle_gritlock(instance, (("trigger-0", 1, 1), ("trigger-1", 1, 1)))
        self.assertTrue(await asyncio.wait_for(confirmation, timeout=1))

    async def test_poll_during_settlement_invalidates_carried_lock(self):
        for contradicted in (0, 2):
            with self.subTest(contradicted=contradicted):
                await self.check_poll_during_settlement(contradicted)

    async def check_poll_during_settlement(self, contradicted):
        instance = self.gritlock_instance(3)
        boundary = await self.leave_stale_unlock_then_lock(instance)
        self.emit_gritlock(instance, (("trigger-2", 1, 1),))
        instance.api.collections["trigger"] = [
            {"id": f"trigger-{n}", "gritLockEnabled": True, "gritLockState": n != contradicted}
            for n in range(3)
        ]
        await instance._async_update_data()
        await asyncio.wait_for(instance._gritlock_settle_task, timeout=1)
        self.assertIsNone(instance.gritlock_state)
        self.assertFalse(await instance.async_wait_for_gritlock_state(
            True, after_connection_generation=instance.mqtt_connection_generation,
            after_receive_sequence=boundary, timeout=0.01,
        ))

    async def test_superseded_report_is_not_carried_after_disagreement(self):
        instance = self.gritlock_instance(3)
        await self.leave_stale_unlock_then_lock(instance)
        # A later Hub poll replaced trigger-0's live report with "unlocked".
        instance._trigger_lock_reports.pop("trigger-0")
        instance.data["devices"]["trigger"][0]["gritLockState"] = False

        await self.settle_gritlock(instance, (("trigger-2", 1, 1),))
        self.assertIsNone(instance.gritlock_state)

    async def test_timeout_preserves_last_valid_state(self):
        instance = self.gritlock_instance(1)
        await self.settle_gritlock(
            instance,
            (("trigger-0", 0, 0),),
        )
        observation = instance._gritlock_state_observation
        self.assertFalse(
            await instance.async_wait_for_gritlock_state(
                False,
                after_connection_generation=instance.mqtt_connection_generation,
                after_receive_sequence=instance.mqtt_receive_sequence,
                timeout=0.01,
            )
        )
        self.assertIs(instance._gritlock_state_observation, observation)
        self.assertIs(instance.gritlock_state, False)

    async def test_disconnect_and_reconnect_fail_prior_wait(self):
        for reconnect in (False, True):
            with self.subTest(reconnect=reconnect):
                instance = self.gritlock_instance(1)
                confirmation = asyncio.create_task(
                    instance.async_wait_for_gritlock_state(
                        True,
                        after_connection_generation=(
                            instance.mqtt_connection_generation
                        ),
                        after_receive_sequence=instance.mqtt_receive_sequence,
                        timeout=0.2,
                    )
                )
                await asyncio.sleep(0)
                instance.set_mqtt_connected(False)
                if reconnect:
                    instance.set_mqtt_connected(True)
                self.assertFalse(
                    await asyncio.wait_for(confirmation, timeout=1)
                )
                self.assertIsNone(instance.gritlock_state)

    async def test_command_wait_cancellation_propagates_and_cleans_up(self):
        instance = self.gritlock_instance(1)
        confirmation = asyncio.create_task(
            instance.async_wait_for_gritlock_state(
                True,
                after_connection_generation=instance.mqtt_connection_generation,
                after_receive_sequence=instance.mqtt_receive_sequence,
                timeout=1,
            )
        )
        for _attempt in range(20):
            if instance._mqtt_state_waiters:
                break
            await asyncio.sleep(0)
        self.assertTrue(instance._mqtt_state_waiters)
        confirmation.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await confirmation
        self.assertEqual(instance._mqtt_state_waiters, set())

    async def test_rest_refresh_cannot_mutate_active_live_burst(self):
        api = FakeApi(
            {
                "trigger": [
                    {"id": "trigger-0", "gritLockEnabled": False},
                    {"id": "trigger-1", "gritLockEnabled": True},
                ]
            }
        )
        instance = self.gritlock_instance(2, api)
        self.emit_gritlock(instance, (("trigger-0", 0, 0),))
        burst = instance._gritlock_live_burst
        refreshed = await instance._async_update_data()
        instance.data = refreshed
        self.assertIs(instance._gritlock_live_burst, burst)
        self.assertEqual(set(burst.observations), {"trigger-0"})
        self.assertFalse(instance._settle_gritlock_burst(burst, force=True))
        self.assertIsNone(instance.gritlock_state)

    async def test_external_burst_publishes_only_after_natural_quiet(self):
        instance = self.gritlock_instance(2)
        before = instance.listener_updates
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            0.001,
        ):
            self.emit_gritlock(
                instance,
                (("trigger-0", 1, 1), ("trigger-1", 1, 1)),
            )
            self.assertIsNone(instance.gritlock_state)
            self.assertEqual(instance.listener_updates, before + 2)
            task = instance._gritlock_settle_task
            await asyncio.wait_for(task, timeout=1)
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(instance.listener_updates, before + 3)

    async def test_unload_cancels_burst_and_releases_waiters(self):
        instance = self.gritlock_instance(1)
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            1.0,
        ):
            self.emit_gritlock(instance, (("trigger-0", 0, 1),))
            settle_task = instance._gritlock_settle_task
            confirmation = asyncio.create_task(
                instance.async_wait_for_gritlock_state(
                    True,
                    after_connection_generation=(
                        instance.mqtt_connection_generation
                    ),
                    after_receive_sequence=instance.mqtt_receive_sequence,
                    timeout=1,
                )
            )
            await asyncio.sleep(0)
            await asyncio.wait_for(
                instance.async_stop_state_reconciliation(),
                timeout=1,
            )
            self.assertFalse(await asyncio.wait_for(confirmation, timeout=1))
            self.assertTrue(settle_task.done())
        self.assertIsNone(instance._gritlock_live_burst)
        self.assertIsNone(instance._gritlock_state_observation)
        self.assertEqual(instance._mqtt_state_waiters, set())

    async def test_mqtt_state_waiter_collection_is_bounded(self):
        instance = self.gritlock_instance(1)
        placeholders = {
            asyncio.get_running_loop().create_future()
            for _ in range(coordinator_module._MAX_MQTT_STATE_WAITERS)
        }
        instance._mqtt_state_waiters.update(placeholders)
        try:
            self.assertFalse(
                await instance.async_wait_for_gritlock_state(
                    True,
                    after_connection_generation=(
                        instance.mqtt_connection_generation
                    ),
                    after_receive_sequence=instance.mqtt_receive_sequence,
                    timeout=0.1,
                )
            )
        finally:
            for future in placeholders:
                future.cancel()
            instance._mqtt_state_waiters.clear()
    async def test_rfid_mqtt_state_cannot_confirm_a_rest_command(self):
        api = FakeApi()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "st",
                    {"state": True},
                )
            )
            await self.wait_for_rfid_event_idle(instance)
        self.assertFalse(
            await instance.async_confirm_device_state(
                "rfid",
                "device-rfid",
                True,
                after_sequence=instance.mqtt_receive_sequence,
                timeout=0.01,
            )
        )
        self.assertEqual(api.telemetry_calls, [])
    async def test_exact_rfid_s_st_and_sts_schedule_authoritative_refresh(self):
        for message_type in ("s", "st", "sts"):
            with self.subTest(message_type=message_type):
                api = FakeApi()
                api.rfid_details["device-rfid"] = {
                    "id": "device-rfid",
                    "state": False,
                    "onlineStatus": True,
                }
                instance = self.coordinator(api)
                reader = instance.data["devices"]["rfid"][0]
                reader[coordinator_module.RFID_ENABLED_KEY] = True
                reader[coordinator_module.RFID_STATE_GENERATION_KEY] = 7
                instance._rfid_state_request_sequence = 7
                instance.set_mqtt_connected(True)
                payload = {
                    "s": 1,
                    "scr": "FABRICATED_ACTIVITY",
                }
                if message_type == "st":
                    payload["rssi"] = -57
                if message_type == "sts":
                    payload["sts"] = 1
                    payload["rssi"] = -60

                with mock.patch.object(
                    coordinator_module,
                    "_RFID_EVENT_DEBOUNCE",
                    0,
                ):
                    self.assertTrue(
                        instance.handle_mqtt_message(
                            "hub-expected",
                            "rfid",
                            "device-rfid",
                            message_type,
                            payload,
                        )
                    )
                    self.assertEqual(len(instance._rfid_event_tasks), 1)
                    self.assertTrue(instance.rfid_enabled("device-rfid"))
                    self.assertEqual(
                        instance.rfid_state_generation("device-rfid"),
                        7,
                    )
                    self.assertNotIn("FABRICATED_ACTIVITY", repr(instance.data))
                    state = instance.data["devices"]["rfid"][0][
                        coordinator_module.MQTT_STATE_KEY
                    ]
                    self.assertIn("last_received_at", state)
                    if message_type == "st":
                        self.assertEqual(state["rssi"], -57)
                    if message_type == "sts":
                        self.assertEqual(state["rssi"], -60)
                        self.assertTrue(state["online"])
                    await self.wait_for_rfid_event_idle(instance)

                self.assertEqual(api.rfid_detail_calls, ["device-rfid"])
                self.assertFalse(instance.rfid_enabled("device-rfid"))
                self.assertGreater(
                    instance.rfid_state_generation("device-rfid"),
                    7,
                )
                self.assertGreaterEqual(instance.listener_updates, 1)

    async def test_malformed_ordering_does_not_suppress_rfid_invalidation(self):
        api = FakeApi()
        api.rfid_details["device-rfid"] = {
            "id": "device-rfid",
            "state": False,
        }
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 1, "seq": "invalid"},
                )
            )
            await self.wait_for_rfid_event_idle(instance)

        self.assertEqual(api.rfid_detail_calls, ["device-rfid"])
        self.assertFalse(instance.rfid_enabled("device-rfid"))

    async def test_rfid_compound_types_do_not_schedule_event_refresh(self):
        instance = self.coordinator(FakeApi())
        instance.set_mqtt_connected(True)

        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "rfid",
                "device-rfid",
                "st/detail",
                {"rssi": -59},
            )
        )
        self.assertEqual(instance._rfid_event_tasks, {})
        self.assertEqual(instance.api.rfid_detail_calls, [])
        state = instance.data["devices"]["rfid"][0][
            coordinator_module.MQTT_STATE_KEY
        ]
        self.assertIn("last_received_at", state)

    async def test_rfid_s_without_state_fields_updates_last_received(self):
        api = FakeApi()
        api.rfid_details["device-rfid"] = {
            "id": "device-rfid",
            "state": False,
        }
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            before = datetime.now(timezone.utc)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 0, "scr": "FABRICATED_ACTIVITY"},
                )
            )
            state = instance.data["devices"]["rfid"][0][
                coordinator_module.MQTT_STATE_KEY
            ]
            received = state["last_received_at"]
            after = datetime.now(timezone.utc)
            self.assertEqual(received.tzinfo, timezone.utc)
            self.assertLessEqual(before, received)
            self.assertLessEqual(received, after)
            self.assertNotIn("state", state)
            await self.wait_for_rfid_event_idle(instance)

        self.assertEqual(api.rfid_detail_calls, ["device-rfid"])

    async def test_rfid_s_and_st_within_debounce_are_coalesced(self):
        api = FakeApi()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            for message_type in ("s", "st", "s", "st"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "rfid",
                        "device-rfid",
                        message_type,
                        {"s": 0, "scr": "FABRICATED_ACTIVITY"},
                    )
                )
            self.assertEqual(len(instance._rfid_event_tasks), 1)
            self.assertEqual(api.rfid_detail_calls, [])
            await self.wait_for_rfid_event_idle(instance)

        self.assertEqual(api.rfid_detail_calls, ["device-rfid"])
        self.assertEqual(instance._rfid_event_tasks, {})

    async def test_rfid_event_during_inflight_read_adds_only_one_trailing_read(self):
        api = FakeApi()
        api.rfid_detail_entered = asyncio.Event()
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 0},
                )
            )
            await asyncio.wait_for(api.rfid_detail_entered.wait(), timeout=1)
            for message_type in ("st", "s", "st"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "rfid",
                        "device-rfid",
                        message_type,
                        {"s": 1},
                    )
                )
            self.assertEqual(len(instance._rfid_event_tasks), 1)
            self.assertEqual(
                instance._rfid_event_trailing,
                {"device-rfid"},
            )
            api.rfid_detail_release.set()
            await self.wait_for_rfid_event_idle(instance)

        self.assertEqual(
            api.rfid_detail_calls,
            ["device-rfid", "device-rfid"],
        )
        self.assertEqual(instance._rfid_event_tasks, {})

    async def test_rfid_event_entry_limit_fails_closed(self):
        devices = _device_map()
        devices["rfid"] = [
            {"id": f"reader-{index:03d}"} for index in range(65)
        ]
        instance = self.coordinator(FakeApi(), devices)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            10,
        ):
            results = [
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    f"reader-{index:03d}",
                    "s",
                    {"s": 0},
                )
                for index in range(65)
            ]
            self.assertEqual(results[:64], [True] * 64)
            self.assertFalse(results[64])
            self.assertEqual(
                len(instance._rfid_event_tasks),
                coordinator_module._MAX_RFID_EVENT_REFRESHES,
            )
            tasks = tuple(instance._rfid_event_tasks.values())
            self.assertTrue(instance.set_mqtt_connected(False))
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)

        self.assertEqual(instance._rfid_event_tasks, {})
        self.assertEqual(instance._rfid_event_in_flight, set())
        self.assertEqual(instance._rfid_event_trailing, set())
        self.assertEqual(instance.api.rfid_detail_calls, [])

    async def test_failed_rfid_event_read_preserves_or_leaves_unknown_state(self):
        for prior_enabled in (True, None):
            with self.subTest(prior_enabled=prior_enabled):
                api = FakeApi()
                api.rfid_detail_errors.add("device-rfid")
                instance = self.coordinator(api)
                if prior_enabled is not None:
                    reader = instance.data["devices"]["rfid"][0]
                    reader[coordinator_module.RFID_ENABLED_KEY] = prior_enabled
                    reader[coordinator_module.RFID_STATE_GENERATION_KEY] = 3
                instance.set_mqtt_connected(True)

                with mock.patch.object(
                    coordinator_module,
                    "_RFID_EVENT_DEBOUNCE",
                    0,
                ):
                    self.assertTrue(
                        instance.handle_mqtt_message(
                            "hub-expected",
                            "rfid",
                            "device-rfid",
                            "s",
                            {"s": 0, "scr": "FABRICATED_ACTIVITY"},
                        )
                    )
                    await self.wait_for_rfid_event_idle(instance)

                self.assertIs(
                    instance.rfid_enabled("device-rfid"),
                    prior_enabled,
                )
                self.assertEqual(api.rfid_detail_calls, ["device-rfid"])

    async def test_event_reads_share_global_rfid_concurrency_limit(self):
        devices = _device_map()
        devices["rfid"] = [
            {"id": f"reader-{index}"} for index in range(5)
        ]
        api = FakeApi()
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            for index in range(4):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "rfid",
                        f"reader-{index}",
                        "s",
                        {"s": 0},
                    )
                )

            async def wait_for_four_reads():
                for _attempt in range(100):
                    if api.rfid_detail_active == 4:
                        return
                    await asyncio.sleep(0)
                self.fail("event reads did not reach concurrency bound")

            await asyncio.wait_for(wait_for_four_reads(), timeout=1)
            confirmation = asyncio.create_task(
                instance.async_confirm_rfid_state(
                    "reader-4",
                    False,
                    after_generation=0,
                    timeout=0.5,
                )
            )
            for _attempt in range(10):
                await asyncio.sleep(0)
            self.assertEqual(api.rfid_detail_active, 4)
            self.assertEqual(len(api.rfid_detail_calls), 4)
            api.rfid_detail_release.set()
            self.assertTrue(await asyncio.wait_for(confirmation, timeout=1))
            await self.wait_for_rfid_event_idle(instance)

        self.assertEqual(api.rfid_detail_max_active, 4)
        self.assertEqual(len(api.rfid_detail_calls), 5)
        self.assertEqual(api.rfid_detail_active, 0)

    async def test_older_event_read_cannot_overwrite_newer_command_read(self):
        class OrderedApi(FakeApi):
            def __init__(self):
                super().__init__()
                self.first_entered = asyncio.Event()
                self.first_release = asyncio.Event()
                self.calls = 0

            async def get_rfid_device(self, device_id):
                self.rfid_detail_calls.append(str(device_id))
                self.calls += 1
                if self.calls == 1:
                    self.first_entered.set()
                    await self.first_release.wait()
                    return {"id": device_id, "state": False}
                return {"id": device_id, "state": True}

        api = OrderedApi()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 0},
                )
            )
            await asyncio.wait_for(api.first_entered.wait(), timeout=1)
            self.assertTrue(
                await instance.async_confirm_rfid_state(
                    "device-rfid",
                    True,
                    after_generation=0,
                    timeout=0.2,
                )
            )
            newer_generation = instance.rfid_state_generation("device-rfid")
            api.first_release.set()
            await self.wait_for_rfid_event_idle(instance)

        self.assertTrue(instance.rfid_enabled("device-rfid"))
        self.assertEqual(
            instance.rfid_state_generation("device-rfid"),
            newer_generation,
        )
        self.assertEqual(
            api.rfid_detail_calls,
            ["device-rfid", "device-rfid"],
        )

    async def test_mqtt_disconnect_cancels_pending_rfid_event_refresh(self):
        instance = self.coordinator(FakeApi())
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            10,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 0},
                )
            )
            tasks = tuple(instance._rfid_event_tasks.values())
            self.assertTrue(instance.set_mqtt_connected(False))
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)

        self.assertEqual(instance._rfid_event_tasks, {})
        self.assertEqual(instance._rfid_event_in_flight, set())
        self.assertEqual(instance._rfid_event_trailing, set())
        self.assertEqual(instance.api.rfid_detail_calls, [])

    async def test_unload_cancels_pending_and_inflight_rfid_event_refreshes(self):
        devices = _device_map()
        devices["rfid"] = [
            {"id": "reader-inflight"},
            {"id": "reader-pending"},
        ]
        api = FakeApi()
        api.rfid_detail_entered = asyncio.Event()
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api, devices)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "reader-inflight",
                    "s",
                    {"s": 0},
                )
            )
            await asyncio.wait_for(api.rfid_detail_entered.wait(), timeout=1)
        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            10,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "reader-pending",
                    "st",
                    {"s": 1},
                )
            )
            await asyncio.wait_for(
                instance.async_stop_state_reconciliation(),
                timeout=1,
            )

        self.assertEqual(api.rfid_detail_cancelled, 1)
        self.assertEqual(api.rfid_detail_active, 0)
        self.assertEqual(instance._rfid_event_tasks, {})
        self.assertEqual(instance._rfid_event_in_flight, set())
        self.assertEqual(instance._rfid_event_trailing, set())
        self.assertEqual(instance._rfid_read_tasks, set())

    async def test_command_confirmation_satisfies_pending_rfid_events(self):
        instance = self.coordinator(FakeApi())
        reader = instance.data["devices"]["rfid"][0]
        reader[coordinator_module.RFID_ENABLED_KEY] = True
        reader[coordinator_module.RFID_STATE_GENERATION_KEY] = 1
        instance._rfid_state_request_sequence = 1
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            10,
        ):
            for message_type in ("s", "st"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "rfid",
                        "device-rfid",
                        message_type,
                        {"s": 0, "scr": "FABRICATED_ACTIVITY"},
                    )
                )
            tasks = tuple(instance._rfid_event_tasks.values())
            self.assertTrue(
                await instance.async_confirm_rfid_state(
                    "device-rfid",
                    False,
                    after_generation=1,
                    timeout=0.2,
                )
            )
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)

        self.assertFalse(instance.rfid_enabled("device-rfid"))
        self.assertEqual(
            instance.api.rfid_detail_calls,
            ["device-rfid"],
        )
        self.assertEqual(instance._rfid_event_tasks, {})
        self.assertEqual(instance._rfid_event_trailing, set())

    async def test_reconnect_replaces_cancelled_rfid_event_refresh(self):
        api = FakeApi()
        api.rfid_detail_entered = asyncio.Event()
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        with mock.patch.object(
            coordinator_module,
            "_RFID_EVENT_DEBOUNCE",
            0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 0},
                )
            )
            cancelled_task = instance._rfid_event_tasks["device-rfid"]
            self.assertTrue(instance.set_mqtt_connected(False))
            self.assertTrue(cancelled_task.cancelling())
            self.assertTrue(instance.set_mqtt_connected(True))
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "st",
                    {"s": 1},
                )
            )
            replacement_task = instance._rfid_event_tasks["device-rfid"]
            self.assertIsNot(replacement_task, cancelled_task)
            await asyncio.wait_for(api.rfid_detail_entered.wait(), timeout=1)
            instance._finish_rfid_event_refresh(
                "device-rfid", cancelled_task
            )
            self.assertEqual(
                instance._rfid_event_in_flight,
                {"device-rfid"},
            )
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "rfid",
                    "device-rfid",
                    "s",
                    {"s": 0},
                )
            )
            self.assertEqual(
                instance._rfid_event_trailing,
                {"device-rfid"},
            )
            api.rfid_detail_release.set()
            await asyncio.gather(cancelled_task, return_exceptions=True)
            await self.wait_for_rfid_event_idle(instance)

        self.assertEqual(
            instance.api.rfid_detail_calls,
            ["device-rfid", "device-rfid"],
        )
        self.assertEqual(instance._rfid_event_tasks, {})

    async def test_rfid_detail_reads_match_only_exact_unique_ids(self):
        api = FakeApi(
            {
                "rfid": [
                    {"id": "reader-one", "lockout": False},
                    {"id": "reader-two"},
                    {"id": "reader-three"},
                    {"id": "duplicate"},
                    {"id": "duplicate"},
                    {"name": "Missing identity"},
                ]
            }
        )
        api.rfid_details.update(
            {
                "reader-one": {
                    "id": "reader-one",
                    "state": True,
                    "onlineStatus": True,
                },
                "reader-three": {
                    "id": "different-reader",
                    "state": False,
                    "onlineStatus": True,
                },
            }
        )
        api.rfid_detail_errors.add("reader-two")
        instance = self.coordinator(api)

        refreshed = await instance._async_update_data()
        instance.data = refreshed

        self.assertEqual(
            api.rfid_detail_calls,
            ["reader-one", "reader-two", "reader-three"],
        )
        self.assertTrue(instance.rfid_enabled("reader-one"))
        self.assertIsNone(instance.rfid_enabled("reader-two"))
        self.assertIsNone(instance.rfid_enabled("reader-three"))
        self.assertIsNone(instance.rfid_enabled("duplicate"))
        self.assertIn("rfid_state", refreshed["errors"])
        for reader in refreshed["devices"]["rfid"]:
            self.assertNotIn("lockout", reader)

    async def test_rfid_detail_reads_are_limited_and_concurrency_bounded(self):
        readers = [{"id": f"reader-{index:03d}"} for index in range(70)]
        api = FakeApi({"rfid": readers})
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api)

        refresh = asyncio.create_task(instance._async_update_data())

        async def wait_for_concurrency_limit():
            for _attempt in range(100):
                if api.rfid_detail_max_active == 4:
                    return
                await asyncio.sleep(0)
            self.fail("RFID detail reads did not reach bounded concurrency")

        await asyncio.wait_for(wait_for_concurrency_limit(), timeout=1)
        self.assertEqual(api.rfid_detail_active, 4)
        self.assertEqual(len(api.rfid_detail_calls), 4)
        api.rfid_detail_release.set()
        refreshed = await asyncio.wait_for(refresh, timeout=1)

        self.assertEqual(len(api.rfid_detail_calls), 64)
        self.assertEqual(api.rfid_detail_max_active, 4)
        self.assertEqual(api.rfid_detail_active, 0)
        self.assertIn("rfid_state", refreshed["errors"])
        self.assertIsNone(
            next(
                reader
                for reader in refreshed["devices"]["rfid"]
                if reader["id"] == "reader-069"
            ).get(coordinator_module.RFID_ENABLED_KEY)
        )

    async def test_overlapping_rfid_work_shares_global_concurrency_bound(self):
        api = FakeApi()
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api)
        first_devices = {
            "rfid": [{"id": f"first-{index}"} for index in range(4)]
        }
        second_devices = {
            "rfid": [{"id": f"second-{index}"} for index in range(4)]
        }
        first = asyncio.create_task(
            instance._async_refresh_rfid_states(first_devices)
        )
        second = asyncio.create_task(
            instance._async_refresh_rfid_states(second_devices)
        )

        async def wait_for_limit():
            for _attempt in range(100):
                if api.rfid_detail_active == 4:
                    return
                await asyncio.sleep(0)
            self.fail("overlapping RFID reads did not reach concurrency bound")

        await asyncio.wait_for(wait_for_limit(), timeout=1)
        self.assertEqual(api.rfid_detail_max_active, 4)
        self.assertEqual(len(api.rfid_detail_calls), 4)
        api.rfid_detail_release.set()
        self.assertEqual(
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1),
            [True, True],
        )
        self.assertEqual(len(api.rfid_detail_calls), 8)
        self.assertEqual(api.rfid_detail_max_active, 4)
        self.assertEqual(api.rfid_detail_active, 0)
    async def test_rfid_detail_batch_timeout_cancels_active_reads(self):
        api = FakeApi({"rfid": [{"id": "reader-timeout"}]})
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api)

        with mock.patch.object(
            coordinator_module,
            "_RFID_STATE_REFRESH_TIMEOUT",
            0.01,
        ):
            refreshed = await asyncio.wait_for(
                instance._async_update_data(),
                timeout=1,
            )

        self.assertIn("rfid_state", refreshed["errors"])
        self.assertEqual(api.rfid_detail_cancelled, 1)
        self.assertEqual(api.rfid_detail_active, 0)
        self.assertEqual(instance._rfid_read_tasks, set())
    async def test_stop_cancels_rfid_detail_reads_without_background_work(self):
        api = FakeApi({"rfid": [{"id": "reader-blocked"}]})
        api.rfid_detail_entered = asyncio.Event()
        api.rfid_detail_release = asyncio.Event()
        instance = self.coordinator(api)
        refresh = asyncio.create_task(instance._async_update_data())
        await asyncio.wait_for(api.rfid_detail_entered.wait(), timeout=1)

        await asyncio.wait_for(
            instance.async_stop_state_reconciliation(),
            timeout=1,
        )
        outcome = await asyncio.gather(refresh, return_exceptions=True)

        self.assertIsInstance(outcome[0], asyncio.CancelledError)
        self.assertEqual(api.rfid_detail_cancelled, 1)
        self.assertEqual(api.rfid_detail_active, 0)
        self.assertEqual(instance._rfid_read_tasks, set())
        self.assertFalse(instance.start_state_reconciliation())

    async def test_rfid_confirmation_requires_fresh_matching_individual_read(self):
        api = FakeApi({"rfid": [{"id": "device-rfid"}]})
        api.rfid_details["device-rfid"] = [
            {"id": "device-rfid", "state": False, "onlineStatus": True},
            {"id": "device-rfid", "state": True, "onlineStatus": True},
            {"id": "device-rfid", "state": False, "onlineStatus": True},
        ]
        instance = self.coordinator(api)
        first = await instance._async_update_data()
        instance.data = first
        boundary = instance.rfid_state_generation("device-rfid")

        self.assertTrue(
            await instance.async_confirm_rfid_state(
                "device-rfid",
                True,
                after_generation=boundary,
                timeout=0.1,
            )
        )
        self.assertTrue(instance.rfid_enabled("device-rfid"))
        next_boundary = instance.rfid_state_generation("device-rfid")
        self.assertFalse(
            await instance.async_confirm_rfid_state(
                "device-rfid",
                True,
                after_generation=next_boundary,
                timeout=0.1,
            )
        )
        self.assertFalse(instance.rfid_enabled("device-rfid"))
        self.assertEqual(
            api.rfid_detail_calls,
            ["device-rfid", "device-rfid", "device-rfid"],
        )

    async def test_stale_rfid_detail_cannot_overwrite_newer_confirmation(self):
        class OrderedApi(FakeApi):
            def __init__(self):
                super().__init__()
                self.first_entered = asyncio.Event()
                self.first_release = asyncio.Event()
                self.calls = 0

            async def get_rfid_device(self, device_id):
                self.calls += 1
                if self.calls == 1:
                    self.first_entered.set()
                    await self.first_release.wait()
                    return {"id": device_id, "state": False}
                return {"id": device_id, "state": True}

        api = OrderedApi()
        instance = self.coordinator(api)
        stale_devices = deepcopy(instance.data["devices"])
        stale_read = asyncio.create_task(
            instance._async_refresh_rfid_states(stale_devices)
        )
        await asyncio.wait_for(api.first_entered.wait(), timeout=1)
        boundary = instance.rfid_state_generation("device-rfid")

        self.assertFalse(
            await instance.async_confirm_rfid_state(
                "device-rfid",
                False,
                after_generation=boundary,
                timeout=0.1,
            )
        )
        self.assertTrue(instance.rfid_enabled("device-rfid"))
        newer_generation = instance.rfid_state_generation("device-rfid")
        api.first_release.set()
        self.assertTrue(await asyncio.wait_for(stale_read, timeout=1))

        instance._preserve_rfid_rest_state(stale_devices, instance.data["devices"])
        self.assertTrue(instance.rfid_enabled("device-rfid"))
        self.assertEqual(
            instance.rfid_state_generation("device-rfid"),
            newer_generation,
        )
    async def test_normal_polling_does_not_request_mesh_telemetry(self):
        api = FakeApi(
            {
                "gate": [{"id": "device-gate"}],
                "rfid": [{"id": "device-rfid"}],
            }
        )
        instance = self.coordinator(api)
        instance.set_mqtt_connected(True)

        for _poll in range(2):
            refreshed = await instance._async_update_data()
            instance.data = refreshed
            await asyncio.sleep(0)

        self.assertEqual(instance.update_interval.total_seconds(), 30)
        self.assertEqual(api.rfid_detail_calls, ["device-rfid", "device-rfid"])
        self.assertEqual(api.telemetry_calls, [])
        self.assertIsNone(instance._reconciliation_task)
        await instance.async_stop_state_reconciliation()
        self.assertFalse(instance.start_state_reconciliation())

class CollectorStateReconciliationTests(unittest.IsolatedAsyncioTestCase):
    """Exercise collector individual-detail authority without network I/O."""

    def setUp(self):
        for attribute in ("connect", "connect_ex"):
            patcher = mock.patch.object(
                socket.socket,
                attribute,
                side_effect=AssertionError("network connection is forbidden"),
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            socket,
            "create_connection",
            side_effect=AssertionError("network connection is forbidden"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def coordinator(self, api, *, duplicate=False):
        devices = {
            device_type: [] for device_type in coordinator_module.DEVICE_TYPES
        }
        devices["collector"] = [
            {
                "id": "collector-fabricated",
                "name": "Fabricated Collector",
                "state": False,
            }
        ]
        if duplicate:
            devices["collector"].append(
                {"id": "collector-fabricated", "name": "Duplicate"}
            )
        instance = coordinator_module.GritHubCoordinator(
            object(),
            api,
            30,
            expected_mqtt_hub_id="hub-expected",
        )
        instance.data = {
            "devices": devices,
            "hub": None,
            "health": None,
            "errors": {},
        }
        self.addAsyncCleanup(instance.async_stop_state_reconciliation)
        return instance

    @staticmethod
    def detail(
        state,
        *,
        changing=False,
        changing_to=None,
        online=True,
        identifier="collector-fabricated",
    ):
        return {
            "id": identifier,
            "state": state,
            "stateChanging": changing,
            "stateChangingTo": state if changing_to is None else changing_to,
            "isOnline": online,
        }

    async def test_settled_collector_omits_target_but_pending_requires_it(self):
        key = "collector-fabricated"
        api = FakeApi({"collector": [{"id": key}]})
        instance = self.coordinator(api)
        detail = self.detail(False)
        del detail["stateChangingTo"]
        api.collector_details[key] = detail
        instance.data = await instance._async_update_data()
        self.assertIs(instance.collector_online(key), True)
        self.assertIs(instance.collector_display_state(key), False)
        detail.update(state=True, stateChanging=True)
        instance.data = await instance._async_update_data()
        self.assertIn("collector_state", instance.data["errors"])
        self.assertIs(instance.collector_display_state(key), False)

    async def test_startup_and_periodic_reads_replace_collection_state(self):
        api = FakeApi(
            {
                "collector": [
                    {
                        "id": "collector-fabricated",
                        "state": False,
                    }
                ]
            }
        )
        api.collector_details["collector-fabricated"] = self.detail(True)
        instance = self.coordinator(api)

        refreshed = await instance._async_update_data()
        instance.data = refreshed
        collector = refreshed["devices"]["collector"][0]
        self.assertTrue(instance.collector_state("collector-fabricated"))
        self.assertNotIn("state", collector)
        self.assertEqual(api.collector_detail_calls, ["collector-fabricated"])

        api.collector_details["collector-fabricated"] = self.detail(False)
        refreshed = await instance._async_update_data()
        instance.data = refreshed
        self.assertFalse(instance.collector_state("collector-fabricated"))
        self.assertEqual(
            api.collector_detail_calls,
            ["collector-fabricated", "collector-fabricated"],
        )

    async def test_newer_mqtt_supplements_then_rest_supersedes_it(self):
        api = FakeApi()
        instance = self.coordinator(api)
        instance._collector_state_request_sequence = 0
        instance._mqtt_receive_sequence = 0
        self.assertTrue(
            instance._apply_current_collector_detail(
                "collector-fabricated",
                self.detail(True),
                1,
            )
        )
        instance._collector_state_request_sequence = 1
        self.assertTrue(instance.collector_display_state("collector-fabricated"))

        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "collector",
                "collector-fabricated",
                "st",
                {"s": False},
            )
        )
        self.assertFalse(instance.collector_display_state("collector-fabricated"))

        generation, detail = await instance._async_read_collector_detail(
            "collector-fabricated"
        )
        detail["state"] = True
        detail["stateChangingTo"] = True
        self.assertTrue(
            instance._apply_current_collector_detail(
                "collector-fabricated",
                detail,
                generation,
            )
        )
        self.assertTrue(instance.collector_display_state("collector-fabricated"))
    async def test_failed_and_offline_reads_preserve_last_valid_state(self):
        api = FakeApi(
            {"collector": [{"id": "collector-fabricated", "state": False}]}
        )
        api.collector_details["collector-fabricated"] = self.detail(True)
        instance = self.coordinator(api)
        instance.data = await instance._async_update_data()
        first_generation = instance.collector_state_generation(
            "collector-fabricated"
        )

        api.collector_detail_errors.add("collector-fabricated")
        failed = await instance._async_update_data()
        instance.data = failed
        self.assertTrue(instance.collector_state("collector-fabricated"))
        self.assertEqual(
            instance.collector_state_generation("collector-fabricated"),
            first_generation,
        )
        self.assertIn("collector_state", failed["errors"])

        api.collector_detail_errors.clear()
        api.collector_details["collector-fabricated"] = self.detail(
            False,
            online=False,
        )
        instance.data = await instance._async_update_data()
        self.assertTrue(instance.collector_state("collector-fabricated"))
        self.assertFalse(instance.collector_online("collector-fabricated"))

    async def test_exact_identity_and_strict_detail_are_required(self):
        api = FakeApi()
        instance = self.coordinator(api)
        api.collector_details["collector-fabricated"] = self.detail(
            True,
            identifier="different-fabricated-collector",
        )
        self.assertFalse(
            await instance.async_confirm_collector_state(
                "collector-fabricated",
                True,
                after_generation=0,
                timeout=1,
            )
        )
        self.assertIsNone(instance.collector_state("collector-fabricated"))

        duplicate = self.coordinator(FakeApi(), duplicate=True)
        self.assertFalse(
            await duplicate._async_refresh_collector_states(
                duplicate.data["devices"]
            )
        )
        self.assertEqual(duplicate.api.collector_detail_calls, [])

    async def test_fresh_settled_detail_confirms_and_stale_state_does_not(self):
        api = FakeApi()
        instance = self.coordinator(api)
        self.assertTrue(
            instance._apply_collector_detail(
                instance.data["devices"],
                "collector-fabricated",
                self.detail(True),
                1,
                0,
            )
        )
        instance._collector_state_request_sequence = 1
        api.collector_details["collector-fabricated"] = self.detail(False)

        self.assertFalse(
            await instance.async_confirm_collector_state(
                "collector-fabricated",
                True,
                after_generation=1,
                timeout=1,
            )
        )
        self.assertEqual(api.collector_detail_calls, ["collector-fabricated"])

        api.collector_details["collector-fabricated"] = self.detail(True)
        self.assertTrue(
            await instance.async_confirm_collector_state(
                "collector-fabricated",
                True,
                after_generation=2,
                timeout=1,
            )
        )

    async def test_detail_arriving_during_command_boundary_can_confirm(self):
        api = FakeApi()
        instance = self.coordinator(api)
        boundary = instance.collector_state_generation("collector-fabricated")
        generation, detail = await instance._async_read_collector_detail(
            "collector-fabricated"
        )
        self.assertTrue(
            instance._apply_current_collector_detail(
                "collector-fabricated",
                detail,
                generation,
            )
        )
        calls_before_confirmation = list(api.collector_detail_calls)

        self.assertTrue(
            await instance.async_confirm_collector_state(
                "collector-fabricated",
                False,
                after_generation=boundary,
                timeout=1,
            )
        )
        self.assertEqual(api.collector_detail_calls, calls_before_confirmation)

    async def test_matching_transition_polls_until_settled(self):
        api = FakeApi()
        api.collector_details["collector-fabricated"] = [
            self.detail(False, changing=True, changing_to=True),
            self.detail(True, changing=False, changing_to=True),
        ]
        instance = self.coordinator(api)

        with mock.patch.object(
            coordinator_module,
            "_COLLECTOR_CONFIRM_INTERVAL",
            0,
        ):
            confirmed = await instance.async_confirm_collector_state(
                "collector-fabricated",
                True,
                after_generation=0,
                timeout=1,
            )

        self.assertTrue(confirmed)
        self.assertEqual(
            api.collector_detail_calls,
            ["collector-fabricated", "collector-fabricated"],
        )
        self.assertTrue(instance.collector_state("collector-fabricated"))

    async def test_contradictory_transition_and_settled_state_fail_closed(self):
        for detail in (
            self.detail(False, changing=True, changing_to=False),
            self.detail(False, changing=False, changing_to=True),
            self.detail(True, changing=False, changing_to=True, online=False),
        ):
            with self.subTest(detail=detail):
                api = FakeApi()
                api.collector_details["collector-fabricated"] = detail
                instance = self.coordinator(api)
                self.assertFalse(
                    await instance.async_confirm_collector_state(
                        "collector-fabricated",
                        True,
                        after_generation=0,
                        timeout=1,
                    )
                )
                self.assertEqual(
                    api.collector_detail_calls,
                    ["collector-fabricated"],
                )

    async def test_api_failure_and_transition_timeout_fail_closed(self):
        api = FakeApi()
        api.collector_detail_errors.add("collector-fabricated")
        instance = self.coordinator(api)
        self.assertFalse(
            await instance.async_confirm_collector_state(
                "collector-fabricated",
                True,
                after_generation=0,
                timeout=1,
            )
        )

        blocked_api = FakeApi()
        blocked_api.collector_detail_entered = asyncio.Event()
        blocked_api.collector_detail_release = asyncio.Event()
        blocked = self.coordinator(blocked_api)
        confirmation = asyncio.create_task(
            blocked.async_confirm_collector_state(
                "collector-fabricated",
                False,
                after_generation=0,
                timeout=0.01,
            )
        )
        await asyncio.wait_for(
            blocked_api.collector_detail_entered.wait(),
            timeout=1,
        )
        self.assertFalse(await asyncio.wait_for(confirmation, timeout=1))
        self.assertEqual(blocked_api.collector_detail_cancelled, 1)
        self.assertEqual(blocked._rfid_read_tasks, set())

    async def test_confirmation_cancellation_propagates_and_cleans_up(self):
        api = FakeApi()
        api.collector_detail_entered = asyncio.Event()
        api.collector_detail_release = asyncio.Event()
        instance = self.coordinator(api)
        confirmation = asyncio.create_task(
            instance.async_confirm_collector_state(
                "collector-fabricated",
                True,
                after_generation=0,
                timeout=1,
            )
        )
        await asyncio.wait_for(api.collector_detail_entered.wait(), timeout=1)
        confirmation.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(confirmation, timeout=1)
        self.assertEqual(api.collector_detail_cancelled, 1)
        self.assertEqual(instance._rfid_read_tasks, set())

if __name__ == "__main__":
    unittest.main()
