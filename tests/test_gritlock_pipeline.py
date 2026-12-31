"""Network-free end-to-end GRITLock state-pipeline tests."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import socket
from typing import Callable
import unittest
from unittest import mock

from tests import test_coordinator_mqtt as coordinator_tests
from tests import test_entities_mqtt as entity_tests


coordinator_module = coordinator_tests.coordinator_module
LOCK_MODULE = entity_tests.LOCK_MODULE


class PipelineApi(coordinator_tests.FakeApi):
    """Fake REST client whose command hook emits fabricated MQTT frames."""

    def __init__(self, collections=None) -> None:
        super().__init__(collections)
        self.gritlock_calls: list[bool] = []
        self.command_hook: Callable[[bool], None] | None = None
        self.command_error = False

    async def set_gritlock(self, locked: bool) -> None:
        self.gritlock_calls.append(locked)
        if self.command_error:
            raise RuntimeError("fabricated command failure")
        if self.command_hook is not None:
            self.command_hook(locked)


class GritlockPipelineTests(unittest.IsolatedAsyncioTestCase):
    """Exercise actual parser, coordinator, and entity code together."""

    def setUp(self) -> None:
        for name in ("connect", "connect_ex"):
            patcher = mock.patch.object(
                socket.socket,
                name,
                side_effect=AssertionError("network connection is forbidden"),
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        connection_patcher = mock.patch.object(
            socket,
            "create_connection",
            side_effect=AssertionError("network connection is forbidden"),
        )
        connection_patcher.start()
        self.addCleanup(connection_patcher.stop)

    def coordinator(
        self,
        devices: dict[str, list[dict]],
        api: PipelineApi | None = None,
    ):
        instance = coordinator_module.GritHubCoordinator(
            object(),
            api or PipelineApi(),
            30,
            expected_mqtt_hub_id="hub-expected",
        )
        instance.last_update_success = True
        instance.data = {
            "devices": deepcopy(devices),
            "hub": None,
            "health": None,
            "errors": {},
        }
        return instance

    @staticmethod
    def emit(
        instance,
        frames: tuple[tuple[str, int, int], ...],
    ) -> None:
        for trigger_id, gle, gls in frames:
            accepted = instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                trigger_id,
                "gl-d",
                {"gle": gle, "gls": gls},
            )
            if not accepted:
                raise AssertionError("fabricated GRITLock frame was rejected")

    async def settle(
        self,
        instance,
        frames: tuple[tuple[str, int, int], ...],
    ) -> None:
        # Keep one simulated burst together even when the test runner pauses
        # between frames. Shorten only the final wait.
        self.emit(instance, frames)
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            0.001,
        ):
            task = instance._gritlock_settle_task
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=1)

    async def test_startup_without_mqtt_authority_is_unknown_and_unavailable(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {
                "id": "trigger-one",
                "gritLockEnabled": True,
                "gritLockState": True,
            }
        ]
        instance = self.coordinator(devices)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)

        self.assertIsNone(instance.gritlock_state)
        self.assertIsNone(entity.is_locked)
        self.assertTrue(entity.available)

    async def test_command_without_mqtt_confirmation_still_reaches_hub(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        entity = LOCK_MODULE.GritHubSystemLock(instance)

        with self.assertRaises(entity_tests.HomeAssistantError):
            await entity.async_lock()

        self.assertEqual(api.gritlock_calls, [True])
        self.assertIsNone(entity.is_locked)
        self.assertTrue(entity.available)

    async def test_dion_startup_manual_lock_and_unlock_command_pipeline(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False},
            {"id": "trigger-two", "gritLockEnabled": False},
            {"id": "trigger-three", "gritLockEnabled": False},
            {"id": "trigger-switch", "gritLockEnabled": False},
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.001,
        ):
            instance.set_mqtt_connected(True)
            entity = LOCK_MODULE.GritHubSystemLock(instance)
            for trigger_id in (
                "trigger-one",
                "trigger-two",
                "trigger-three",
            ):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": 0},
                    )
                )
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-switch",
                "sts",
                {"sts": 1},
            )
            startup_task = instance._gritlock_startup_task
            self.assertIsNotNone(startup_task)
            await asyncio.wait_for(startup_task, timeout=1)

        self.assertFalse(instance.gritlock_state)
        self.assertFalse(entity.is_locked)
        self.assertTrue(entity.available)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_STARTUP,
        )

        locked_frames = (
            ("trigger-one", 1, 1),
            ("trigger-two", 1, 1),
            ("trigger-three", 0, 0),
        )
        unlocked_frames = (
            ("trigger-one", 0, 0),
            ("trigger-two", 0, 0),
            ("trigger-three", 0, 0),
        )
        api.command_hook = lambda locked: self.emit(
            instance,
            locked_frames if locked else unlocked_frames,
        )
        listener_updates = instance.listener_updates
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            0.001,
        ):
            await entity.async_lock()
            self.assertTrue(instance.gritlock_state)
            self.assertTrue(entity.is_locked)
            await entity.async_unlock()

        self.assertEqual(api.gritlock_calls, [True, False])
        self.assertFalse(instance.gritlock_state)
        self.assertFalse(entity.is_locked)
        self.assertTrue(entity.available)
        self.assertGreater(instance.listener_updates, listener_updates)
        self.assertEqual(api.hub_calls, 0)

    async def test_jeff_six_trigger_lock_and_unlock_commands(self):
        trigger_ids = tuple(f"trigger-{index}" for index in range(6))
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": trigger_id, "gritLockEnabled": False}
            for trigger_id in trigger_ids
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)

        api.command_hook = lambda locked: self.emit(
            instance,
            tuple(
                (trigger_id, 0, int(locked))
                for trigger_id in trigger_ids
            ),
        )
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            0.001,
        ):
            await entity.async_lock()
            self.assertTrue(entity.is_locked)
            await entity.async_unlock()

        self.assertEqual(api.gritlock_calls, [True, False])
        self.assertFalse(instance.gritlock_state)
        self.assertFalse(entity.is_locked)
        self.assertTrue(entity.available)

    async def test_failed_command_preserves_prior_authoritative_unlocked_state(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(
            instance,
            (
                ("trigger-one", 1, 0),
                ("trigger-two", 1, 0),
            ),
        )
        self.assertFalse(entity.is_locked)
        self.assertEqual(
            instance.gritlock_evidence_source,
            coordinator_module._GRITLOCK_SOURCE_LIVE,
        )
        self.assertEqual(
            entity.extra_state_attributes.get("evidence_source"),
            coordinator_module._GRITLOCK_SOURCE_LIVE,
        )

        with (
            mock.patch.object(LOCK_MODULE, "HUB_CONFIRM_TIMEOUT", 0.01),
            self.assertRaisesRegex(
                entity_tests.HomeAssistantError,
                "could not be confirmed",
            ),
        ):
            await entity.async_lock()

        self.assertEqual(api.gritlock_calls, [True])
        self.assertFalse(instance.gritlock_state)
        self.assertFalse(entity.is_locked)
        self.assertTrue(entity.available)
        self.assertEqual(
            entity.extra_state_attributes.get("unconfirmed_trigger_count"),
            2,
        )
        self.assertNotIn("participants", entity.extra_state_attributes)
        self.assertNotIn("trigger-one", repr(entity.extra_state_attributes))

    async def test_individual_lock_requires_matching_live_trigger(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": key, "gritLockEnabled": True, "onlineStatus": True}
            for key in ("one", "two")
        ]
        instance = self.coordinator(devices)
        instance.set_mqtt_connected(True)
        instance.api.set_trigger_lock = mock.AsyncMock()
        entity = LOCK_MODULE.GritHubTriggerLock(instance, "test", devices["trigger"][0])
        self.emit(instance, (("one", 1, 1),))
        task = asyncio.create_task(entity.async_lock())
        await asyncio.sleep(0)
        self.emit(instance, (("two", 1, 1),))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.emit(instance, (("one", 1, 1),))
        await asyncio.wait_for(task, 1)
        instance.api.set_trigger_lock.assert_awaited_once_with("one", True)
        instance.set_mqtt_connected(False)

    async def test_explicit_idle_read_survives_unrelated_updates_until_stop(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [{"id": "one", "state": False}]
        instance = self.coordinator(devices)
        instance.set_mqtt_connected(True)
        instance.api.request = mock.AsyncMock(return_value={})
        instance.api.trigger_sample = mock.AsyncMock(return_value=(True, {"sensorCurrent": 4}))
        instance.monitor_tools(refresh_idle=True)
        instance.monitor_tools()
        self.assertIn("one", instance._meters)
        await asyncio.sleep(0)
        self.assertTrue(instance.tool_running(instance.data["devices"]["trigger"][0]))
        self.assertFalse(instance._idle_checks)
        await instance.async_stop_state_reconciliation()

    async def test_stream_retries_only_missing_startup_current_once(self):
        devices = coordinator_tests._device_map()
        samples = {
            "empty": [{}, {"sensorCurrent": 4}],
            "zero": [{"sensorCurrent": 0}, {"sensorCurrent": 5}],
            "stillzero": [{"sensorCurrent": 0}, {"sensorCurrent": 0}],
            "ready": [{"sensorCurrent": 2}],
            "stream": [{}],
            "stopped": [{}],
        }
        devices["trigger"] = [{"id": key, "state": False} for key in samples]
        instance = self.coordinator(devices)
        self.addAsyncCleanup(instance.async_stop_state_reconciliation)
        instance.set_mqtt_connected(True)
        instance._streaming = True
        instance.api.request = mock.AsyncMock(return_value={})

        async def sample(key):
            return True, samples[key].pop(0)

        instance.api.trigger_sample = mock.AsyncMock(side_effect=sample)
        for key in samples:
            instance.handle_mqtt_message("hub-expected", "trigger", key, "st", {"s": 1})
        instance.monitor_tools()
        await asyncio.sleep(0)
        # Simulate a power event arriving during the retry delay.
        instance.tool_currents["stream"] = {"sensorCurrent": 7}
        instance.handle_mqtt_message("hub-expected", "trigger", "stopped", "st", {"s": 0})
        instance.monitor_tools()
        await asyncio.wait_for(asyncio.gather(*instance._meters.values()), 4)
        instance.monitor_tools()
        self.assertFalse(instance._meters)
        self.assertFalse(any(samples.values()))
        self.assertEqual(instance.api.trigger_sample.await_count, 9)
        self.assertEqual(
            {key: row["sensorCurrent"] for key, row in instance.tool_currents.items()},
            {"empty": 4, "zero": 5, "stillzero": 0, "ready": 2, "stream": 7},
        )

    def test_metered_trigger_types(self):
        for kind in ("Laser 120v", "Laser 220v", "Solenoid", "CT"):
            self.assertTrue(coordinator_module.supports_current({"triggerType": kind}))
        for kind in ("USB", "SWITCH", "E-STOP"):
            self.assertFalse(coordinator_module.supports_current({"triggerType": kind}))
        self.assertFalse(coordinator_module.supports_current({"activationMethod": 1}))
        self.assertTrue(coordinator_module.supports_current({"activationMethod": 2}))

    async def test_session_values_are_scoped_and_cleared_on_legacy_reports(self):
        instance = self.coordinator(coordinator_tests._device_map())
        sample = {"deviceId": "one", "startedAt": "2026-12-14T23:59:00Z",
                  "endedAt": "2026-12-15T00:00:00Z", "estimatedKwh": 0, "peakA": False,
                  "estimatedCost": float("nan"), "unknown": "ignore"}
        instance.api.request = mock.AsyncMock(return_value={"lastSessions": [
            None, {**sample, "deviceType": "collector"}, {**sample, "deviceType": "trigger", "peakA": 2},
            {**sample, "deviceType": "gate", "endedAt": "invalid"},
        ]})
        await instance._read_daily_tools()
        self.assertEqual(len(instance.last_sessions), 2)
        self.assertEqual(instance.last_sessions["trigger", "one"]["peakA"], 2)
        self.assertEqual(instance.last_sessions["collector", "one"], {
            "startedAt": "2026-12-14T23:59:00+00:00", "endedAt": "2026-12-15T00:00:00+00:00",
            "estimatedKwh": 0,
        })
        instance.api.request.return_value = {"tools": []}
        await instance._read_daily_tools()
        self.assertEqual(instance.last_sessions, {})

    async def test_daily_report_errors_and_missing_tools_do_not_report_zero(self):
        instance = self.coordinator(coordinator_tests._device_map())
        instance.api.request = mock.AsyncMock(return_value={"tools": [
            {"toolId": "one", "runtimeHours": 0, "kwh": 1.25},
            {"toolId": "two", "runtimeHours": True, "kwh": -1}, None,
        ]})
        await instance._read_daily_tools()
        self.assertEqual(instance.daily_tools["one"], {"runtimeHours": 0, "kwh": 1.25})
        self.assertEqual(instance.daily_tools["two"], {})
        instance.api.request.side_effect = coordinator_module.GritHubApiError("denied")
        await instance._read_daily_tools()
        self.assertEqual(instance.daily_tools, {})
        instance.api.request.side_effect = None
        instance.api.request.return_value = {"tools": [{"toolId": "two", "kwh": 2}]}
        await instance._read_daily_tools()
        self.assertEqual(instance.daily_tools, {"two": {"kwh": 2}})

    async def test_update_status_accepts_empty_hub_families(self):
        instance = self.coordinator(coordinator_tests._device_map())
        instance.api.request = mock.AsyncMock(return_value={
            "systemUpdateAvailable": True, "gate": None, "collector": None,
            "gateway": {"count": 1}, "trigger": {"count": 1}, "xtndr": {"count": 1},
        })
        await instance._check_updates()
        self.assertEqual(instance.update_status, (True, {"gateway": 1, "trigger": 1, "xtndr": 1}))
        instance.api.request.return_value = {"systemUpdateAvailable": False, "gate": None}
        await instance._check_updates()
        self.assertEqual(instance.update_status, (False, {}))
        instance.api.request.return_value = {"systemUpdateAvailable": False, "gate": {}}
        await instance._check_updates()
        self.assertIsNone(instance.update_status)

    async def test_running_tools_cancel_late_samples_and_ignore_commands(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "one", "state": False}, {"id": "two", "triggerType": "SWITCH"},
            {"id": "usb", "state": True, "triggerType": "USB"},
            {"id": "wireless", "triggerType": "SWITCH"},
            {"id": "contact", "activationMethod": 1, "state": True},
        ]
        instance = self.coordinator(devices)
        instance.set_mqtt_connected(True)
        instance.api.request = mock.AsyncMock(return_value={
            "systemUpdateAvailable": True, "gateway": {"count": 1}, "gate": {"count": 2}
        })
        started = asyncio.Event()

        async def sample(key):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                return True, {"sensorCurrent": 9.5}

        instance.api.trigger_sample = mock.AsyncMock(side_effect=sample)
        def report(key, topic, state):
            instance.handle_mqtt_message("hub-expected", "trigger", key, topic, {"s": state})
            instance.monitor_tools()
        report("two", "st", 1)
        report("one", "s", 1)
        self.assertFalse(instance._meters)
        report("one", "st", 1)
        report("one", "st", 1)
        await asyncio.wait_for(started.wait(), 1)
        report("one", "st", 0)
        await asyncio.sleep(0)
        self.assertFalse(instance.tool_currents)
        self.assertFalse(instance._meters)
        instance.api.trigger_sample.assert_awaited_once_with("one")
        self.assertEqual(instance.update_status, (True, {"gate": 2, "gateway": 1}))
        instance.api.request.return_value = {"systemUpdateAvailable": False, "gate": {"count": -1}}
        await instance._check_updates()
        self.assertIsNone(instance.update_status)
        await instance.async_stop_state_reconciliation()

    async def test_gl_frames_do_not_confirm_gritlock_state(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)

        with (
            mock.patch.object(LOCK_MODULE, "HUB_CONFIRM_TIMEOUT", 0.01),
            self.assertRaisesRegex(
                entity_tests.HomeAssistantError,
                "missing 2 trigger confirmations",
            ),
        ):
            task = asyncio.create_task(entity.async_lock())
            await asyncio.sleep(0)
            for _ in range(6):
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "gl",
                    {"gls": 1, "gle": 1},
                )
            await task

    async def test_noop_timeout_keeps_last_authoritative_state(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(instance, (("trigger-one", 0, 0),))

        with (
            mock.patch.object(LOCK_MODULE, "HUB_CONFIRM_TIMEOUT", 0.01),
            self.assertRaisesRegex(
                entity_tests.HomeAssistantError,
                "could not be confirmed",
            ),
        ):
            await entity.async_unlock()

        self.assertEqual(api.gritlock_calls, [False])
        self.assertFalse(instance.gritlock_state)
        self.assertFalse(entity.is_locked)
        self.assertTrue(entity.available)

    async def test_noop_with_fresh_matching_observation_confirms(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(instance, (("trigger-one", 0, 1),))
        self.assertIs(entity.is_locked, True)

        api.command_hook = lambda _locked: self.emit(
            instance,
            (("trigger-one", 0, 1),),
        )
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_SETTLE_TIME",
            0.001,
        ):
            await entity.async_lock()

        self.assertEqual(api.gritlock_calls, [True])
        self.assertIs(entity.is_locked, True)

    async def test_fresh_opposite_observation_fails_and_is_displayed(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(instance, (("trigger-one", 0, 1),))

        api.command_hook = lambda _locked: self.emit(
            instance,
            (("trigger-one", 0, 0),),
        )
        with (
            mock.patch.object(
                coordinator_module,
                "_GRITLOCK_SETTLE_TIME",
                0.001,
            ),
            self.assertRaisesRegex(
                entity_tests.HomeAssistantError,
                "could not be confirmed",
            ),
        ):
            await entity.async_lock()

        self.assertEqual(api.gritlock_calls, [True])
        self.assertIs(entity.is_locked, False)
        self.assertTrue(entity.available)

    async def test_rest_failure_preserves_observed_state(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(instance, (("trigger-one", 0, 0),))
        observation = instance._gritlock_state_observation
        api.command_error = True

        with self.assertRaisesRegex(
            entity_tests.HomeAssistantError,
            "could not be confirmed",
        ):
            await entity.async_lock()

        self.assertEqual(api.gritlock_calls, [True])
        self.assertIs(instance._gritlock_state_observation, observation)
        self.assertIs(entity.is_locked, False)

    async def test_entity_command_cancellation_propagates(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        api = PipelineApi()
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(instance, (("trigger-one", 0, 0),))
        observation = instance._gritlock_state_observation

        command = asyncio.create_task(entity.async_lock())
        for _attempt in range(20):
            if instance._mqtt_state_waiters:
                break
            await asyncio.sleep(0)
        self.assertTrue(instance._mqtt_state_waiters)
        command.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await command

        self.assertEqual(api.gritlock_calls, [True])
        self.assertIs(instance._gritlock_state_observation, observation)
        self.assertEqual(instance._mqtt_state_waiters, set())
    async def test_rest_refresh_cannot_replace_settled_unlocked_state(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        api = PipelineApi(
            {
                "trigger": [
                    {
                        "id": "trigger-one",
                        "gritLockEnabled": True,
                        "gritLockState": True,
                    }
                ]
            }
        )
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        await self.settle(instance, (("trigger-one", 0, 0),))
        self.assertFalse(instance.gritlock_state)

        instance.data = await instance._async_update_data()

        self.assertFalse(instance.gritlock_state)

    def offline_shop(self):
        devices = coordinator_tests._device_map()
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True,
             "gritLockState": True, "onlineStatus": True},
            {"id": "trigger-two", "gritLockEnabled": True,
             "gritLockState": False, "onlineStatus": False},
        ]
        api = PipelineApi(devices)
        instance = self.coordinator(devices, api)
        instance.set_mqtt_connected(True)
        instance._maybe_seed_gritlock_state_from_rest(devices=devices)
        return instance, api

    async def test_command_count_excludes_earlier_reports_and_expires_on_new_lock_data(self):
        instance, api = self.offline_shop()
        api.collections["trigger"][1]["onlineStatus"] = True
        await instance._async_update_data()
        shop = LOCK_MODULE.GritHubSystemLock(instance)
        await self.settle(instance, (("trigger-one", 1, 1),))
        with (
            mock.patch.object(LOCK_MODULE, "HUB_CONFIRM_TIMEOUT", 0.01),
            self.assertRaisesRegex(entity_tests.HomeAssistantError, "missing 2"),
        ):
            await shop.async_lock()
        instance.handle_mqtt_message("hub-expected", "trigger", "trigger-two", "sts", {"rssi": -55})
        self.assertEqual(shop.extra_state_attributes["unconfirmed_trigger_count"], 2)
        await self.settle(instance, (("trigger-two", 1, 1),))
        self.assertIs(shop.is_locked, True)
        self.assertNotIn("unconfirmed_trigger_count", shop.extra_state_attributes)

    async def test_status_cannot_replace_polled_peer_under_live_authority(self):
        instance, _ = self.offline_shop()
        await self.settle(instance, (("trigger-one", 1, 1),))
        await instance._async_update_data()
        self.assertTrue(instance.handle_mqtt_message(
            "hub-expected", "trigger", "trigger-one", "sts", {"gls": 0, "rssi": -56}
        ))
        self.assertIs(instance.trigger_lock_state(instance.data["devices"]["trigger"][0]), True)
        self.assertIs(instance.gritlock_state, True)

    async def test_returning_status_fills_only_missing_reading_during_live_burst(self):
        instance, api = self.offline_shop()
        returning = api.collections["trigger"][1]
        returning["onlineStatus"] = True
        returning.pop("gritLockState")
        await instance._async_update_data()
        await self.settle(instance, (("trigger-one", 1, 1),))
        for tid, state in (("trigger-two", 1), ("trigger-one", 0)):
            self.assertTrue(instance.handle_mqtt_message(
                "hub-expected", "trigger", tid, "sts", {"gls": state}
            ))
        for row in instance.data["devices"]["trigger"]:
            self.assertIs(instance.trigger_lock_state(row), True)
        self.assertIsNone(instance.gritlock_state)
        self.assertEqual(instance.gritlock_live_unconfirmed_trigger_count(), 1)

    async def test_signal_does_not_delay_inventory_or_confirm_returning_trigger(self):
        instance, api = self.offline_shop()
        rows = api.collections["trigger"]
        rows.extend(dict(rows[0], id=f"peer-{i}") for i in range(3))
        await instance._async_update_data()
        sensors = [
            entity_tests.BINARY_SENSOR_MODULE.GritHubTriggerLockSensor(instance, "entry", row)
            for row in rows
        ]
        peers = [0, 2, 3, 4]
        await self.settle(instance, tuple((rows[i]["id"], 1, 1) for i in peers))
        self.assertFalse(sensors[1].available)
        for row in rows:
            row.pop("gritLockState")
        rows[1]["onlineStatus"] = True
        with mock.patch.object(instance, "async_set_updated_data") as reset_poll:
            for _ in range(3):
                self.assertTrue(instance.handle_mqtt_message(
                    "hub-expected", "trigger", "trigger-two", "sts", {"rssi": -55}
                ))
            reset_poll.assert_not_called()
        self.assertFalse(sensors[1].available)
        await instance._async_update_data()
        self.assertTrue(sensors[1].available)
        self.assertIsNone(sensors[1].is_on)
        self.assertIsNone(instance.gritlock_state)
        for i in peers:
            self.assertIs(sensors[i].is_on, False)
        shop = LOCK_MODULE.GritHubSystemLock(instance)
        shop._last_confirmation = (
            instance.mqtt_connection_generation, instance.last_gritlock_report_sequence, 0
        )
        await self.settle(instance, (("trigger-two", 1, 1),))
        self.assertNotIn("unconfirmed_trigger_count", shop.extra_state_attributes)
        self.assertTrue(all(sensor.is_on is False for sensor in sensors))
        for row in rows:
            row["gritLockState"] = True
        await instance._async_update_data()
        self.assertNotIn("unconfirmed_trigger_count", shop.extra_state_attributes)
        self.assertIs(shop.is_locked, True)
        self.assertTrue(all(sensor.is_on is False for sensor in sensors))
        self.assertEqual(api.gritlock_calls, [])

    async def test_broker_outage_does_not_restore_cached_trigger_or_shop_lock(self):
        instance, api = self.offline_shop()
        sensor = entity_tests.BINARY_SENSOR_MODULE.GritHubTriggerLockSensor(
            instance, "entry", api.collections["trigger"][0]
        )
        self.assertIs(sensor.is_on, False)
        instance.set_mqtt_connected(False)
        self.assertIsNone(sensor.is_on)
        await instance._async_update_data()
        self.assertIsNone(instance.gritlock_state)
        instance.set_mqtt_connected(True)
        self.assertIsNone(sensor.is_on)
        await instance._async_update_data()
        self.assertIs(sensor.is_on, False)
        self.assertIs(instance.gritlock_state, True)

    async def test_offline_lock_then_external_cycles(self):
        instance, api = self.offline_shop()
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        self.assertIs(entity.is_locked, True)
        api.command_hook = lambda locked: self.emit(
            instance, (("trigger-one", 1, int(locked)),)
        )
        with mock.patch.object(coordinator_module, "_GRITLOCK_SETTLE_TIME", 0.001), \
             mock.patch.object(LOCK_MODULE, "HUB_CONFIRM_TIMEOUT", 0.25):
            await entity.async_lock()
        self.assertEqual(entity.extra_state_attributes["unconfirmed_trigger_count"], 0)
        for locked in (False, True, False, True):
            await self.settle(instance, (("trigger-one", 1, int(locked)),))
            self.assertIs(entity.is_locked, locked)
        self.assertEqual(api.gritlock_calls, [True])

    async def test_returning_or_unknown_trigger_requires_confirmation(self):
        instance, api = self.offline_shop()
        api.collections["trigger"][1]["onlineStatus"] = True
        await instance._async_update_data()
        self.assertIsNone(instance.gritlock_state)
        for online in (True, None):
            instance.data["devices"]["trigger"][1]["onlineStatus"] = online
            await self.settle(instance, (("trigger-one", 1, 1),))
            self.assertIsNone(instance.gritlock_state)
            self.assertEqual(instance.gritlock_live_unconfirmed_trigger_count(), 1)
        await self.settle(instance, (("trigger-two", 1, 1),))
        self.assertIs(instance.gritlock_state, True)

    async def test_fresh_conflict_from_returning_trigger_prevents_confirmation(self):
        instance, api = self.offline_shop()
        await self.settle(instance, (("trigger-one", 1, 1), ("trigger-two", 1, 0)))
        self.assertIsNone(instance.gritlock_state)
        self.assertEqual(instance.gritlock_evidence_source, "disagreement")

    async def test_pre_poll_offline_report_does_not_block_next_command(self):
        instance, api = self.offline_shop()
        instance.data["devices"]["trigger"][1]["onlineStatus"] = True
        await self.settle(instance, (("trigger-two", 1, 1),))
        await instance._async_update_data()
        api.command_hook = lambda locked: self.emit(
            instance, (("trigger-one", 1, int(locked)),)
        )
        with (
            mock.patch.object(coordinator_module, "_GRITLOCK_SETTLE_TIME", 0.001),
            mock.patch.object(LOCK_MODULE, "HUB_CONFIRM_TIMEOUT", 0.25),
        ):
            await LOCK_MODULE.GritHubSystemLock(instance).async_lock()
        self.assertEqual(instance.gritlock_participating_trigger_ids, {"trigger-one"})

    async def test_offline_dissenter_allows_new_rest_seed(self):
        instance, api = self.offline_shop()
        instance.data["devices"]["trigger"][1]["onlineStatus"] = True
        await self.settle(instance, (("trigger-one", 1, 1), ("trigger-two", 1, 0)))
        self.assertIsNone(instance.gritlock_state)
        await instance._async_update_data()
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(instance.gritlock_evidence_source, "rest_seed")

    async def test_trigger_sensor_tracks_startup_status_and_respects_live(self):
        instance, api = self.offline_shop()
        sensor = entity_tests.BINARY_SENSOR_MODULE.GritHubTriggerLockSensor(
            instance, "entry", instance.data["devices"]["trigger"][0]
        )
        def status(locked):
            self.assertTrue(instance.handle_mqtt_message(
                "hub-expected", "trigger", "trigger-one", "sts", {"gls": locked}
            ))

        with mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_QUIET_TIME", 0.001):
            status(0)
            await asyncio.sleep(0.03)
        self.assertIs(instance.gritlock_state, False)
        self.assertIs(sensor.is_on, True)
        status(1)
        self.assertIs(sensor.is_on, False)
        await self.settle(instance, (("trigger-one", 1, 0),))
        status(1)
        self.assertIs(sensor.is_on, True)

    async def test_pending_report_does_not_survive_offline_then_rejoin(self):
        instance, api = self.offline_shop()
        instance.data["devices"]["trigger"][1]["onlineStatus"] = True
        await self.settle(instance, (("trigger-two", 1, 1),))
        await instance._async_update_data()
        api.collections["trigger"][1]["onlineStatus"] = True
        await instance._async_update_data()
        await self.settle(instance, (("trigger-one", 1, 1),))
        self.assertIsNone(instance.gritlock_state)
        self.assertEqual(instance.gritlock_live_unconfirmed_trigger_count(), 1)
        await self.settle(instance, (("trigger-two", 1, 1),))
        self.assertIs(instance.gritlock_state, True)

    async def test_offline_poll_preserves_remaining_and_inflight_reports(self):
        instance, api = self.offline_shop()
        instance.data["devices"]["trigger"][1]["onlineStatus"] = True
        self.emit(instance, (("trigger-one", 1, 1), ("trigger-two", 1, 0)))
        old = instance._gritlock_live_burst
        await instance._async_update_data()
        self.assertEqual(set(old.observations), {"trigger-one", "trigger-two"})
        self.assertEqual(set(instance._gritlock_live_burst.observations), {"trigger-one"})
        await instance._gritlock_settle_task
        self.assertIs(instance.gritlock_state, True)

        async def poll():
            self.emit(instance, (("trigger-one", 1, 1), ("trigger-two", 1, 0)))
            return api.health

        api.health_check = poll
        await instance._async_update_data()
        await instance._gritlock_settle_task
        self.assertEqual(instance.gritlock_evidence_source, "disagreement")

    async def test_departed_status_cannot_confirm_display_on_rejoin(self):
        for removed in (False, True):
            instance, api = self.offline_shop()
            instance._clear_gritlock_startup_snapshot()
            instance.data["devices"]["trigger"][1]["onlineStatus"] = True
            second = api.collections["trigger"][1]
            second["onlineStatus"] = True
            instance.handle_mqtt_message(
                "hub-expected", "trigger", "trigger-two", "sts", {"gls": 1}
            )
            if removed:
                api.collections["trigger"].pop()
            else:
                second["gritLockEnabled"] = False
            await instance._async_update_data()
            if removed:
                api.collections["trigger"].append(second)
            second["gritLockEnabled"] = True
            await instance._async_update_data()
            instance.handle_mqtt_message(
                "hub-expected", "trigger", "trigger-one", "sts", {"gls": 1}
            )
            self.assertIsNone(instance.gritlock_state)

    async def test_return_after_full_consensus_requires_new_evidence(self):
        instance, api = self.offline_shop()
        instance.data["devices"]["trigger"][1]["onlineStatus"] = True
        await self.settle(instance, (("trigger-one", 1, 1), ("trigger-two", 1, 1)))
        self.assertIs(instance.gritlock_state, True)
        await instance._async_update_data()
        api.collections["trigger"][1]["onlineStatus"] = True
        await instance._async_update_data()
        self.assertIsNone(instance.gritlock_state)

    async def test_offline_startup_report_cannot_replace_online_seed(self):
        instance, api = self.offline_shop()
        instance.data["devices"]["trigger"][1]["onlineStatus"] = True
        instance._begin_gritlock_startup_snapshot()
        self.assertTrue(instance.handle_mqtt_message(
            "hub-expected", "trigger", "trigger-two", "sts", {"gls": 0}
        ))
        await instance._async_update_data()
        snapshot = instance._gritlock_startup_snapshot
        instance._settle_gritlock_startup_snapshot(snapshot, now=snapshot.deadline_monotonic)
        self.assertIs(instance.gritlock_state, True)

    async def test_all_offline_cannot_confirm_or_seed(self):
        instance, api = self.offline_shop()
        api.collections["trigger"][0]["onlineStatus"] = False
        await instance._async_update_data()
        self.assertIsNone(instance.gritlock_state)
        await self.settle(instance, (("trigger-one", 1, 1),))
        self.assertIsNone(instance.gritlock_state)

    async def test_individual_lock_sensor_is_read_only_and_tracks_reports(self):
        instance, api = self.offline_shop()
        module = entity_tests.BINARY_SENSOR_MODULE
        first, second = instance.data["devices"]["trigger"]
        sensor = module.GritHubTriggerLockSensor(instance, "entry", first)
        unplugged = module.GritHubTriggerLockSensor(instance, "entry", second)
        self.assertFalse(unplugged.available)
        self.assertIsNone(unplugged.is_on)
        self.assertIs(sensor.is_on, False)
        await self.settle(instance, (("trigger-one", 1, 0),))
        self.assertIs(sensor.is_on, True)
        api.collection_errors.add("trigger")
        instance.data = await instance._async_update_data()
        self.assertFalse(sensor.available)
        api.collection_errors.clear()
        instance.data = await instance._async_update_data()
        self.assertIs(sensor.is_on, False)
        instance.data["devices"]["trigger"][0]["gritLockEnabled"] = False
        self.assertFalse(sensor.available)
        self.assertEqual(api.gritlock_calls, [])


if __name__ == "__main__":
    unittest.main()
