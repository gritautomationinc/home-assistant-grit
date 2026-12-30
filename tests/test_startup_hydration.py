"""Network-free startup hydration tests for gates and GRITLock."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import socket
import unittest
from unittest import mock

from tests import test_coordinator_mqtt as coordinator_tests
from tests import test_entities_mqtt as entity_tests


coordinator_module = coordinator_tests.coordinator_module
COVER_MODULE = entity_tests.COVER_MODULE
LOCK_MODULE = entity_tests.LOCK_MODULE


class StartupHydrationTests(unittest.IsolatedAsyncioTestCase):
    """Drive actual coordinator and entity code using fabricated responses."""

    def setUp(self) -> None:
        retry_window = mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_RETRY_WINDOW", 0.35)
        retry_window.start()
        self.addCleanup(retry_window.stop)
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

    def coordinator(self, devices):
        api = coordinator_tests.FakeApi()
        api.auto_telemetry = False
        instance = coordinator_module.GritHubCoordinator(
            object(),
            api,
            30,
            expected_mqtt_hub_id="hub-expected",
        )
        instance.data = {
            "devices": deepcopy(devices),
            "hub": None,
            "health": None,
            "errors": {},
        }
        instance.last_update_success = True
        self.addAsyncCleanup(instance.async_stop_state_reconciliation)
        return instance, api

    @staticmethod
    async def wait_until_idle(instance) -> None:
        for _pass in range(4):
            task = instance._reconciliation_task
            if task is None:
                return
            await asyncio.wait_for(asyncio.shield(task), timeout=1)
        raise AssertionError("startup reconciliation did not finish")

    @staticmethod
    async def wait_for_gritlock_startup(instance) -> None:
        task = instance._gritlock_startup_task
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=1)

    async def test_repeated_reconnects_retry_but_do_not_repeat_identical_warnings(self):
        instance, api = self.coordinator({
            "gate": [{"id": "gate-one"}],
            "trigger": [{"id": "trigger-one"}],
        })

        async def reconnect():
            instance.set_mqtt_connected(False)
            instance.set_mqtt_connected(True)
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            # Lock and missing gate share the startup retry instead of racing timers.
            self.assertIsNone(instance._gate_retry)
            handle = instance._startup_request_retry
            callback = handle._callback
            handle.cancel()
            callback()
            await self.wait_for_retry_completion(instance)

        with (
            mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
            mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
            mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0),
            self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs,
        ):
            await reconnect()
            await reconnect()
            self.assertEqual(api.telemetry_calls.count(("gate", "gate-one")), 4)
            self.assertEqual(api.telemetry_calls.count(("trigger", "trigger-one")), 4)
            first = "\n".join(logs.output)
            self.assertEqual(first.count("reconciliation was incomplete"), 1)
            self.assertEqual(first.count("GRITLock startup state hydration"), 1)
            instance.data["devices"]["gate"].append({"id": "gate-two"})
            await reconnect()
            self.assertIn("gate #2", logs.output[-1])
            with mock.patch.object(coordinator_module, "_STARTUP_WARNING_INTERVAL", 0):
                await reconnect()
            combined = "\n".join(logs.output)
            self.assertEqual(combined.count("reconciliation was incomplete"), 3)
            self.assertEqual(combined.count("GRITLock startup state hydration"), 2)

    async def test_gate_warning_waits_for_retry_and_late_mqtt_logs_recovery_once(self):
        instance, api = self.coordinator({"gate": [{"id": "private"}]})
        instance.set_mqtt_connected(True)
        with (
            mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
            self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs,
        ):
            instance.start_state_reconciliation()
            await self.wait_until_idle(instance)
            self.assertIn("DEBUG:", logs.output[-1])
            self.assertIn("gate #1", logs.output[-1])
            self.assertNotIn("WARNING:", str(logs.output))
            instance._gate_retry.cancel()
            instance._retry_missing_gates()
            await self.wait_until_idle(instance)
            self.assertIn("WARNING:", logs.output[-1])
            self.assertIn("reconciliation was incomplete (gate #1)", logs.output[-1])
            for _ in range(2):
                instance.handle_mqtt_message("hub-expected", "gate", "private", "tel", {"open": False})
        self.assertEqual(sum("INFO:" in line and "recovered (gate #1)" in line
                             for line in logs.output), 1)
        self.assertNotIn("private", str(logs.output))

    async def test_gate_delay_does_not_hide_failed_requests(self):
        instance, api = self.coordinator({
            "gate": [{"id": "slow"}, {"id": "failed"}], "rfid": [{"id": "reader"}],
        })
        instance.set_mqtt_connected(True)
        api.telemetry_errors.add(("rfid", "reader"))
        async def snapshot(kind, key):
            if key == "failed":
                raise coordinator_module.GritHubApiError("private failure")
            return {}
        api.get_display_snapshot = snapshot
        with (
            mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
            self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs,
        ):
            instance.start_state_reconciliation()
            await self.wait_until_idle(instance)
        self.assertIn("gate #2, rfid #1", logs.output[-1])
        self.assertNotIn("gate #1", str(logs.output))
        self.assertNotIn("private", str(logs.output))

    async def wait_for_retry_completion(self, instance) -> None:
        await self.wait_until_idle(instance)
        if instance._startup_retry_inflight:
            await self.wait_for_gritlock_startup(instance)
        # Allow the independent passive collector completion callback to run.
        await asyncio.sleep(0)

    async def wait_for_startup_retry(self, instance) -> None:
        for _ in range(100):
            await asyncio.sleep(0)
            if instance._startup_request_retry is None:
                await self.wait_for_retry_completion(instance)
                return
        self.fail("startup retry timer did not fire")

    async def test_broker_startup_retries_transient_request_failures(self):
        devices = {"gate": [{"id": "one"}], "rfid": [{"id": "reader"}],
                   "trigger": [{"id": "trigger"}],
                   "airquality": [{"id": "air", "controlType": "inline"}]}
        instance, api = self.coordinator(devices)
        attempts = {}
        async def request(kind, key):
            target = (kind, key)
            attempts[target] = attempts.get(target, 0) + 1
            if attempts[target] == 1:
                raise coordinator_module.GritHubApiError("not ready")
            if kind == "gate":
                instance.handle_mqtt_message("hub-expected", kind, key, "tel", {"open": False})
        api.request_device_telemetry = request
        api.get_display_snapshot = mock.AsyncMock(return_value={})
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 0),
              mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_startup_retry(instance)
        self.assertEqual(attempts, {("gate", "one"): 2, ("rfid", "reader"): 2,
                                    ("trigger", "trigger"): 2, ("airquality", "air"): 2})
        self.assertNotIn("WARNING:", str(logs.output))
        self.assertIsNone(instance._gate_retry)
        self.assertEqual(instance._missing_gates, set())

    async def test_broker_startup_warns_after_one_retry_if_failure_persists(self):
        instance, api = self.coordinator({"rfid": [{"id": "private-reader"}]})
        api.telemetry_errors.add(("rfid", "private-reader"))
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 0),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_startup_retry(instance)
        self.assertEqual(api.telemetry_calls, [("rfid", "private-reader")] * 2)
        self.assertEqual(sum("WARNING:" in line for line in logs.output), 1)
        self.assertIn("rfid #1", logs.output[-1])
        self.assertNotIn("private-reader", str(logs.output))

    async def test_disconnect_cancels_broker_startup_retry(self):
        instance, api = self.coordinator({"rfid": [{"id": "reader"}]})
        api.telemetry_errors.add(("rfid", "reader"))
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.start_state_reconciliation(startup=True)
            for _ in range(100):
                if any("startup reconciliation pending retry" in line for line in logs.output):
                    break
                await asyncio.sleep(0)
            else:
                self.fail("startup retry was not pending")
            await self.wait_until_idle(instance)
            self.assertIsNotNone(instance._startup_request_retry)
            instance.set_mqtt_connected(False)
            self.assertIsNone(instance._startup_request_retry)
        self.assertEqual(api.telemetry_calls, [("rfid", "reader")])
        self.assertNotIn("WARNING:", str(logs.output))

    async def test_manual_refresh_not_blocked_by_startup_grace(self):
        instance, api = self.coordinator({"rfid": [{"id": "reader"}]})
        api.telemetry_errors.add(("rfid", "reader"))
        instance.set_mqtt_connected(True)
        with mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            self.assertIsNotNone(instance._startup_request_retry)
            api.telemetry_errors.clear()
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            self.assertFalse(instance._startup_retry_device_failed)
        self.assertEqual(api.telemetry_calls, [("rfid", "reader")] * 2)

    async def test_manual_failure_during_startup_grace_defers_warning(self):
        instance, api = self.coordinator({"rfid": [{"id": "r"}]})
        api.telemetry_errors.add(("rfid", "r"))
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            self.assertIsNotNone(instance._startup_request_retry)
            self.assertTrue(instance._startup_retry_device_failed)
            api.telemetry_errors.clear()
            self.fire_timer(instance._startup_request_retry)
            await self.wait_for_retry_completion(instance)
        self.assertEqual(api.telemetry_calls, [("rfid", "r")] * 3)

    async def test_queued_startup_retry_does_not_warn_before_real_retry(self):
        instance, api = self.coordinator({"rfid": [{"id": "r"}]})
        first_manual, second_manual = asyncio.Event(), asyncio.Event()
        release_first, release_second = asyncio.Event(), asyncio.Event()
        calls = 0
        async def request(_kind, _key):
            nonlocal calls
            calls += 1
            if calls == 2:
                first_manual.set()
                await release_first.wait()
            elif calls == 3:
                second_manual.set()
                await release_second.wait()
            if calls <= 3:
                raise coordinator_module.GritHubApiError("not ready")
        api.request_device_telemetry = request
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            instance.start_state_reconciliation()
            await asyncio.wait_for(first_manual.wait(), 1)
            instance.start_state_reconciliation()
            release_first.set()
            await asyncio.wait_for(second_manual.wait(), 1)
            self.fire_timer(instance._startup_request_retry)
            self.assertTrue(instance._reconcile_again_startup_retry)
            release_second.set()
            await self.wait_for_retry_completion(instance)
        self.assertEqual(calls, 4)
        self.assertFalse(instance._startup_retry_inflight)

    async def test_gate_only_startup_retry_survives_final_manual_pass(self):
        instance, api = self.coordinator({"gate": [{"id": "g"}]})
        api.get_display_snapshot = mock.AsyncMock(return_value={})
        first_manual, second_manual = asyncio.Event(), asyncio.Event()
        release_first, release_second = asyncio.Event(), asyncio.Event()
        calls = 0
        async def request(_kind, _key):
            nonlocal calls
            calls += 1
            if calls == 2:
                first_manual.set()
                await release_first.wait()
            elif calls == 3:
                second_manual.set()
                await release_second.wait()
        api.request_device_telemetry = request
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            instance.start_state_reconciliation()
            await asyncio.wait_for(first_manual.wait(), 1)
            instance.start_state_reconciliation()
            release_first.set()
            await asyncio.wait_for(second_manual.wait(), 1)
            self.fire_timer(instance._startup_request_retry)
            self.assertTrue(instance._reconcile_again_startup_retry)
            release_second.set()
            await self.wait_for_retry_completion(instance)
        self.assertEqual(calls, 4)
        self.assertEqual(sum("WARNING:" in x for x in logs.output), 1)
        self.assertIn("gate #1", logs.output[-1])

    async def test_gate_only_startup_retry_stays_targeted_when_idle(self):
        instance, api = self.coordinator({"gate": [{"id": "known"}, {"id": "missing"}],
                                         "rfid": [{"id": "r"}]})
        api.get_display_snapshot = mock.AsyncMock(side_effect=lambda kind, key: {"open": True} if key == "known" else {})
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            self.assertEqual(instance._missing_gates, {("gate", "missing")})
            api.telemetry_calls.clear()
            self.fire_timer(instance._startup_request_retry)
            await self.wait_for_retry_completion(instance)
        self.assertEqual(api.telemetry_calls, [("gate", "missing")])
        self.assertIn("gate #2", logs.output[-1])

    async def test_trailing_manual_preserves_latest_gate_diagnostic(self):
        for recover in (False, True):
            with self.subTest(recover=recover):
                instance, api = self.coordinator({"gate": [{"id": "g"}], "rfid": [{"id": "r"}]})
                entered, release = asyncio.Event(), asyncio.Event()
                counts = {"gate": 0, "rfid": 0}
                async def request(kind, key):
                    counts[kind] += 1
                    if kind == "rfid" and counts[kind] == 1:
                        raise coordinator_module.GritHubApiError("not ready")
                    if kind == "gate" and counts[kind] == 2:
                        entered.set()
                        await release.wait()
                    if kind == "gate" and counts[kind] == 3 and recover:
                        instance.handle_mqtt_message("hub-expected", kind, key, "tel", {"open": True})
                api.request_device_telemetry = request
                api.get_display_snapshot = mock.AsyncMock(return_value={})
                instance.set_mqtt_connected(True)
                with (mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
                      mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
                      self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
                    instance.start_state_reconciliation(startup=True)
                    await self.wait_until_idle(instance)
                    self.fire_timer(instance._startup_request_retry)
                    await asyncio.wait_for(entered.wait(), 1)
                    instance.start_state_reconciliation()
                    release.set()
                    await self.wait_for_retry_completion(instance)
                self.assertEqual(counts, {"gate": 3, "rfid": 3})
                warnings = [x for x in logs.output if "WARNING:" in x]
                if recover:
                    self.assertEqual(warnings, [])
                else:
                    self.assertEqual(len(warnings), 1)
                    self.assertIn("gate #1", warnings[0])

    async def test_manual_telemetry_runs_while_retry_collector_is_still_open(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_RETRY_WINDOW", 0.5),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60)):
            instance.set_mqtt_connected(True)
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            self.fire_timer(instance._startup_request_retry)
            await self.wait_until_idle(instance)
            self.assertTrue(instance._startup_retry_inflight)
            self.assertIsNotNone(instance._gritlock_startup_snapshot)
            self.assertIsNone(instance._startup_hydration)
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            self.assertEqual(api.telemetry_calls, [("trigger", "t")] * 3)
            self.assertIsNotNone(instance._gritlock_startup_snapshot)
            await self.wait_for_retry_completion(instance)
            self.assertFalse(instance._startup_retry_inflight)

    async def test_broker_startup_retries_pass_timeout(self):
        instance, api = self.coordinator({"rfid": [{"id": "reader"}]})
        attempts = 0
        async def request(_kind, _key):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                await asyncio.Event().wait()
        api.request_device_telemetry = request
        instance.set_mqtt_connected(True)
        with (mock.patch.object(coordinator_module, "_RECONCILIATION_PASS_TIMEOUT", 0.02),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 0),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_startup_retry(instance)
        self.assertEqual(attempts, 2)
        self.assertNotIn("WARNING:", str(logs.output))

    async def test_lock_only_startup_timeout_retries_status_not_command(self):
        instance, api = self.coordinator({"trigger": [{"id": "trigger-one", "gritLockEnabled": True}]})
        api.telemetry_hook = lambda kind, key: instance.handle_mqtt_message(
            "hub-expected", kind, key, "sts", {"gle": 1, "gls": 1}
        )
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 0),
              mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0.05),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            await self.wait_for_startup_retry(instance)
            self.assertIs(instance.gritlock_state, True)
            await asyncio.sleep(0.08)
        self.assertEqual(api.telemetry_calls, [("trigger", "trigger-one")])
        self.assertIsNone(instance._gritlock_warning_timer)

    async def test_retry_accepts_fresh_tel_without_confirming_lock_command(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_QUIET_TIME", 0.01),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            generation = instance.mqtt_connection_generation
            boundary = instance.mqtt_receive_sequence
            self.assertIsNone(instance.gritlock_state)
            api.telemetry_hook = lambda kind, key: self.assertTrue(instance.handle_mqtt_message(
                "hub-expected", kind, key, "tel", {"gle": 1,"gls": 1}
            ))
            self.fire_timer(instance._startup_request_retry)
            await self.wait_for_retry_completion(instance)
            self.assertIs(instance.gritlock_state, True)
            self.assertEqual(instance.gritlock_evidence_source, coordinator_module._GRITLOCK_SOURCE_STARTUP)
            self.assertFalse(await instance.async_wait_for_gritlock_state(
                True, after_connection_generation=generation, after_receive_sequence=boundary,
                timeout=0.01,
            ))
            self.fire_timer(instance._gritlock_warning_timer)
        self.assertEqual(api.telemetry_calls, [("trigger", "t")])
        self.assertIsNone(instance._startup_request_retry)
        self.assertIsNone(instance._gritlock_startup_snapshot)

    async def test_lock_retry_does_not_reopen_collector_over_live_evidence(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            self.assertTrue(instance.handle_mqtt_message("hub-expected", "trigger", "t", "gl-d", {"gle": 1,"gls": 1}))
            self.assertTrue(instance._settle_gritlock_burst(instance._gritlock_live_burst, force=True))
            original = instance._gritlock_state_observation
            def request(kind, key):
                self.assertIsNone(instance._gritlock_startup_snapshot)
                instance.handle_mqtt_message("hub-expected", kind, key, "tel", {"gle": 1,"gls": 0})
            api.telemetry_hook = request
            self.fire_timer(instance._startup_request_retry)
            await self.wait_until_idle(instance)
            self.assertIs(instance._gritlock_state_observation, original)
            self.assertIs(instance.gritlock_state, True)
            self.fire_timer(instance._gritlock_warning_timer)
        self.assertEqual(api.telemetry_calls, [("trigger", "t")])

    async def test_live_observation_during_retry_clears_passive_collector(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            def request(kind, key):
                self.assertIsNotNone(instance._gritlock_startup_snapshot)
                self.assertTrue(instance.handle_mqtt_message("hub-expected", kind, key, "tel", {"gle": 1,"gls": 0}))
                self.assertTrue(instance.handle_mqtt_message("hub-expected", kind, key, "gl-d", {"gle": 1,"gls": 1}))
                self.assertIsNone(instance._gritlock_startup_snapshot)
                self.assertTrue(instance._settle_gritlock_burst(instance._gritlock_live_burst, force=True))
                instance.handle_mqtt_message("hub-expected", kind, key, "tel", {"gle": 1,"gls": 0})
            api.telemetry_hook = request
            self.fire_timer(instance._startup_request_retry)
            await self.wait_until_idle(instance)
            self.assertEqual(instance.gritlock_evidence_source, coordinator_module._GRITLOCK_SOURCE_LIVE)
            self.assertIs(instance.gritlock_state, True)
            self.fire_timer(instance._gritlock_warning_timer)

    async def test_due_startup_warning_waits_for_real_live_consensus_settlement(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            api.telemetry_hook = lambda kind, key: self.assertTrue(instance.handle_mqtt_message(
                "hub-expected", kind, key, "gl-d", {"gle": 1, "gls": 1}
            ))
            self.fire_timer(instance._startup_request_retry)
            self.fire_timer(instance._gritlock_warning_timer)
            await self.wait_until_idle(instance)
            self.assertIsNone(instance.gritlock_state)
            self.assertTrue(instance._gritlock_warning_settle_waited)
            self.assertTrue(instance._gritlock_warning_due)
            # Wait for the actual existing live quiet-settle task, not a forced settle.
            await asyncio.wait_for(asyncio.shield(instance._gritlock_settle_task), timeout=1)
            self.assertEqual(instance.gritlock_evidence_source, coordinator_module._GRITLOCK_SOURCE_LIVE)
            self.assertIs(instance.gritlock_state, True)
            if instance._gritlock_warning_timer is not None:
                self.fire_timer(instance._gritlock_warning_timer)
        self.assertFalse(instance._gritlock_warning_due)

    async def test_due_warning_after_incomplete_live_consensus_is_bounded(self):
        instance, api = self.coordinator({"trigger": [
            {"id": "one", "gritLockEnabled": True}, {"id": "two", "gritLockEnabled": True}
        ]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            def request(kind, key):
                if key == "one":
                    instance.handle_mqtt_message("hub-expected", kind, key, "gl-d", {"gle": 1, "gls": 1})
            api.telemetry_hook = request
            self.fire_timer(instance._startup_request_retry)
            self.fire_timer(instance._gritlock_warning_timer)
            await self.wait_until_idle(instance)
            self.assertEqual(logs.output, [])
            self.assertTrue(instance._gritlock_warning_settle_waited)
            # Simulate the bounded grace expiring even while live consensus is pending.
            self.fire_timer(instance._gritlock_warning_timer)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("GRITLock startup state hydration", logs.output[0])
        self.assertIsNone(instance.gritlock_state)
        self.assertFalse(instance._gritlock_warning_due)
        self.assertIsNone(instance._gritlock_warning_timer)

    async def test_pending_device_retry_and_lock_timeout_share_one_pass(self):
        instance, api = self.coordinator({"rfid": [{"id": "reader"}],
                                         "trigger": [{"id": "t", "gritLockEnabled": True}]})
        api.telemetry_errors.add(("rfid", "reader"))
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.set_mqtt_connected(True)
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            self.assertTrue(instance._startup_retry_device_failed)
            self.assertTrue(instance._startup_retry_lock_needed)
            self.assertIsNotNone(instance._startup_request_retry)
            api.telemetry_errors.clear()
            api.telemetry_hook = lambda kind, key: instance.handle_mqtt_message(
                "hub-expected", kind, key, "sts", {"gle": 1, "gls": 1}
            ) if kind == "trigger" else None
            # Invoke the scheduled callback deterministically; no physical/live call.
            handle = instance._startup_request_retry
            callback = handle._callback
            handle.cancel()
            callback()
            await self.wait_for_retry_completion(instance)
        self.assertEqual(api.telemetry_calls.count(("rfid", "reader")), 2)
        self.assertEqual(api.telemetry_calls.count(("trigger", "t")), 2)
        self.assertIs(instance.gritlock_state, True)
        self.assertNotIn("WARNING:", str(logs.output))

    async def test_reconnect_before_previous_task_runs_starts_new_pass(self):
        instance, api = self.coordinator({"rfid": [{"id": "reader"}]})
        instance.set_mqtt_connected(True)
        self.assertTrue(instance.start_state_reconciliation(startup=True))
        old_task = instance._reconciliation_task
        instance.set_mqtt_connected(False)
        instance.set_mqtt_connected(True)
        self.assertFalse(instance.start_state_reconciliation(startup=True))
        api.telemetry_errors.add(("rfid", "reader"))
        await asyncio.gather(old_task, return_exceptions=True)
        await self.wait_until_idle(instance)
        self.assertEqual(api.telemetry_calls, [("rfid", "reader")])
        self.assertIsNotNone(instance._startup_request_retry)

    async def test_gate_warning_cannot_race_pending_startup_retry(self):
        instance, api = self.coordinator({"gate": [{"id": "g"}],
                                         "trigger": [{"id": "t", "gritLockEnabled": True}]})
        api.get_display_snapshot = mock.AsyncMock(return_value={})
        with (mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0),
              mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs):
            instance.set_mqtt_connected(True)
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            self.assertIsNone(instance._gate_retry)
            self.assertNotIn("WARNING:", str(logs.output))
            handle = instance._startup_request_retry
            callback = handle._callback
            handle.cancel()
            callback()
            await self.wait_until_idle(instance)
        self.assertIn("reconciliation was incomplete (gate #1)", logs.output[-1])
        self.assertEqual(api.telemetry_calls.count(("gate", "g")), 2)

    async def test_disagreement_after_partial_lock_recovery_still_warns(self):
        devices = {"trigger": [{"id": "one"}, {"id": "two"}]}
        instance, _api = self.coordinator(devices)
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0.05),
              self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            instance.handle_mqtt_message("hub-expected", "trigger", "one", "sts", {"gle": 1, "gls": 1})
            self.assertIs(instance.gritlock_state, True)
            instance.handle_mqtt_message("hub-expected", "trigger", "two", "sts", {"gle": 1, "gls": 0})
            self.assertIsNone(instance.gritlock_state)
            self.assertIsNotNone(instance._gritlock_warning_timer)
            handle = instance._startup_request_retry
            callback = handle._callback
            handle.cancel()
            callback()
            await self.wait_until_idle(instance)
            await asyncio.sleep(0.08)
        self.assertIn("GRITLock startup state hydration", logs.output[-1])

    @staticmethod
    def fire_timer(handle):
        # Deterministically deliver a previously scheduled callback without wall-clock waits.
        callback = handle._callback
        handle.cancel()
        callback()

    async def test_latched_lock_retry_runs_despite_transient_known_state(self):
        instance, api = self.coordinator({"trigger": [{"id": "one"}, {"id": "two"}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs):
            instance.set_mqtt_connected(True)
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            instance.handle_mqtt_message("hub-expected", "trigger", "one", "sts", {"gle": 1, "gls": 1})
            self.assertIs(instance.gritlock_state, True)
            self.fire_timer(instance._startup_request_retry)
            await self.wait_until_idle(instance)
            self.assertEqual(api.telemetry_calls.count(("trigger", "one")), 2)
            self.assertEqual(api.telemetry_calls.count(("trigger", "two")), 2)
            instance.handle_mqtt_message("hub-expected", "trigger", "two", "sts", {"gle": 1, "gls": 0})
            self.assertIsNone(instance.gritlock_state)
            self.fire_timer(instance._gritlock_warning_timer)
        self.assertIn("GRITLock startup state hydration", logs.output[-1])

    async def test_retry_queued_at_final_pass_is_not_discarded(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        first_manual = asyncio.Event()
        second_manual = asyncio.Event()
        release_first = asyncio.Event()
        release_second = asyncio.Event()
        calls = 0
        async def request(kind, key):
            nonlocal calls
            calls += 1
            if calls == 2:
                first_manual.set()
                await release_first.wait()
            elif calls == 3:
                second_manual.set()
                await release_second.wait()
            elif calls == 4:
                instance.handle_mqtt_message("hub-expected", kind, key, "sts", {"gle": 1, "gls": 1})
        api.request_device_telemetry = request
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            instance.start_state_reconciliation()
            await asyncio.wait_for(first_manual.wait(), 1)
            self.assertFalse(instance.start_state_reconciliation())
            release_first.set()
            await asyncio.wait_for(second_manual.wait(), 1)
            self.fire_timer(instance._startup_request_retry)
            self.assertTrue(instance._startup_retry_inflight)
            self.fire_timer(instance._gritlock_warning_timer)
            self.assertTrue(instance._gritlock_warning_due)
            release_second.set()
            await self.wait_for_retry_completion(instance)
        self.assertEqual(calls, 4)
        self.assertIs(instance.gritlock_state, True)
        self.assertFalse(instance._startup_retry_inflight)
        self.assertFalse(instance._gritlock_warning_due)

    async def test_overdue_warning_waits_for_actual_retry_completion(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 60),
              self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs):
            instance.set_mqtt_connected(True)
            instance.start_state_reconciliation(startup=True)
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            # Simulate overdue timer callbacks being dispatched without an event-loop yield.
            self.fire_timer(instance._startup_request_retry)
            self.fire_timer(instance._gritlock_warning_timer)
            self.assertEqual(logs.output, [])
            self.assertTrue(instance._startup_retry_inflight)
            self.assertTrue(instance._gritlock_warning_due)
            await self.wait_for_retry_completion(instance)
        self.assertEqual(api.telemetry_calls, [("trigger", "t")] * 2)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("GRITLock startup state hydration", logs.output[0])

    async def test_lock_warning_waits_for_late_recovery(self):
        devices = {"trigger": [{"id": "trigger-one", "gritLockEnabled": True}]}
        instance, _api = self.coordinator(devices)
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0.05),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            self.assertIsNone(instance.gritlock_state)
            instance.handle_mqtt_message("hub-expected", "trigger", "trigger-one", "sts", {"gle": 1, "gls": 1})
            self.assertIs(instance.gritlock_state, True)
            await asyncio.sleep(0.08)
        self.assertIsNone(instance._gritlock_warning_timer)

    async def test_lock_warning_eventually_reports_persistent_unknown(self):
        instance, _api = self.coordinator({"trigger": [{"id": "trigger-one", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0.05),
              self.assertLogs(coordinator_module._LOGGER.name, "WARNING") as logs):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            self.assertEqual(logs.output, [])
            handle = instance._startup_request_retry
            callback = handle._callback
            handle.cancel()
            callback()
            await self.wait_for_retry_completion(instance)
            await asyncio.sleep(0.08)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("GRITLock startup state hydration", logs.output[0])
        self.assertIsNone(instance.gritlock_state)

    async def test_lock_warning_cancelled_on_disconnect(self):
        instance, _api = self.coordinator({"trigger": [{"id": "trigger-one", "gritLockEnabled": True}]})
        with (mock.patch.object(coordinator_module, "_GRITLOCK_STARTUP_WINDOW", 0),
              mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0.05),
              self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING")):
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)
            self.assertIsNotNone(instance._gritlock_warning_timer)
            instance.set_mqtt_connected(False)
            await asyncio.sleep(0.08)
        self.assertIsNone(instance._gritlock_warning_timer)

    async def test_reconnect_retries_only_missing_gate_until_display_recovers(self):
        instance, api = self.coordinator({
            "gate": [{"id": "one"}, {"id": "two"}], "trigger": [{"id": "t"}],
        })
        instance.set_mqtt_connected(True)
        instance.display_snapshots["gate", "two"] = {"open": True}
        instance.set_mqtt_connected(False)
        instance.set_mqtt_connected(True)
        api.get_display_snapshot = mock.AsyncMock(
            side_effect=lambda kind, key: {"open": False} if key == "one" else {}
        )
        with mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0):
            instance.start_state_reconciliation()
            await self.wait_until_idle(instance)
            self.assertEqual(instance._missing_gates, {("gate", "two")})
            instance.handle_mqtt_message("hub-expected", "gate", "two", "tel", {"position": 90})
            self.assertEqual(instance._missing_gates, {("gate", "two")})
            api.telemetry_calls.clear()
            api.get_display_snapshot = mock.AsyncMock(return_value={"open": True})
            instance._gate_retry.cancel()
            with self.assertLogs(coordinator_module._LOGGER.name, "INFO") as logs:
                instance._retry_missing_gates()
                await self.wait_until_idle(instance)
            self.assertIn("recovered (gate #2)", logs.output[-1])
            self.assertNotIn("WARNING:", str(logs.output))
        self.assertEqual(api.telemetry_calls, [("gate", "two")])
        api.get_display_snapshot.assert_awaited_once_with("gate", "two")
        gate = COVER_MODULE.GritHubGateCover(instance, "gate", {"id": "two"})
        self.assertIs(gate.is_closed, False)
        self.assertNotIn("open", gate.mqtt_state)
        self.assertIsNone(instance._gate_retry)

    async def test_position_response_finishes_request_but_keeps_retry(self):
        instance, api = self.coordinator({"gate": [{"id": "one"}]})
        instance.set_mqtt_connected(True)
        api.telemetry_hook = lambda kind, key: instance.handle_mqtt_message(
            "hub-expected", kind, key, "sts", {"p": 80, "sts": 1}
        )
        instance.start_state_reconciliation()
        await self.wait_until_idle(instance)
        self.assertEqual(instance._missing_gates, {("gate", "one")})
        timer = instance._gate_retry
        await instance.async_stop_state_reconciliation()
        self.assertTrue(timer.cancelled())

    async def test_late_gate_report_and_disconnect_stop_retries(self):
        instance, api = self.coordinator({"gate": [{"id": "one"}, {"id": "two"}]})
        instance.set_mqtt_connected(True)
        with mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0):
            instance.start_state_reconciliation()
            await self.wait_until_idle(instance)
            instance.handle_mqtt_message("hub-expected", "gate", "one", "tel", {"open": False})
            self.assertEqual(instance._missing_gates, {("gate", "two")})
            timer = instance._gate_retry
            instance.set_mqtt_connected(False)
            self.assertTrue(timer.cancelled())
            self.assertFalse(instance._missing_gates)

    async def test_unverified_inventory_cannot_retire_devices_on_later_error(self):
        instance, api = self.coordinator({})
        api.hub["id"] = "hub-expected"
        api.collections["gate"] = [{"id": "g"}]
        instance.data = await instance._async_update_data()
        self.assertEqual(instance.platform_inventory["gate"], {"g"})
        api.hub_error = True
        api.collections["gate"] = []
        instance.data = await instance._async_update_data()
        api.hub_error = False
        api.collection_errors.add("gate")
        instance.data = await instance._async_update_data()
        self.assertEqual(instance.platform_inventory["gate"], {"g"})

    async def test_offline_tool_and_retry_failed_seed(self):
        instance, api = self.coordinator({})
        api.collections["trigger"] = [{"id": "t", "onlineStatus": False}]
        instance._tool_snapshot = {"t": None}
        instance.data = await instance._async_update_data()
        self.assertNotIn("t", instance._tool_snapshot)
        self.assertIsNone(instance.tool_running({"id": "t", "state": True, "onlineStatus": False}))

    async def test_telemetry_pass_includes_air_filter(self):
        instance, api = self.coordinator({
            "airquality": [{"id": "filter", "controlType": "ir"}, {"id": "monitor"}],
        })
        instance.set_mqtt_connected(True)
        self.assertTrue(instance.start_state_reconciliation())
        await self.wait_until_idle(instance)
        self.assertEqual(api.telemetry_calls, [("airquality", "filter")])
        await instance.async_stop_state_reconciliation()

    async def test_missing_gate_and_filter_reports_use_display_only_snapshots(self):
        gates = [{"id": str(i), "gateClosed": 50, "gateOpen": 90} for i in range(4)]
        air = {"id": "filter", "controlType": "ir"}
        instance, api = self.coordinator({"gate": gates, "airquality": [air]})
        api.get_display_snapshot = mock.AsyncMock(side_effect=lambda kind, key:
            {"open": True} if kind == "gate" else {"state": False})
        instance.set_mqtt_connected(True)
        with mock.patch.object(coordinator_module, "_RECONCILIATION_RESPONSE_TIMEOUT", 0):
            instance.start_state_reconciliation()
            await self.wait_until_idle(instance)
        for row in gates:
            gate = COVER_MODULE.GritHubGateCover(instance, "gate", row)
            self.assertFalse(gate.is_closed)
            self.assertEqual(gate.extra_state_attributes["state_source"], "hub_snapshot")
            self.assertFalse(gate.mqtt_state)
        switch = entity_tests.SWITCH_MODULE.GritHubAirFilterSwitch(instance, air)
        self.assertIs(switch.is_on, False)
        self.assertFalse(switch.mqtt_state)
        self.assertIn(("airquality", "filter"), api.telemetry_calls)
        instance.handle_mqtt_message("hub-expected", "gate", "3", "mv-d", {"p": 50, "s": 0})
        instance.handle_mqtt_message("hub-expected", "airquality", "filter", "st", {"s": 1})
        self.assertTrue(gate.is_closed)
        self.assertTrue(switch.is_on)
        self.assertNotIn("state_source", gate.extra_state_attributes)
        self.assertIsNone(switch.extra_state_attributes)
        instance.set_mqtt_connected(False)
        self.assertFalse(instance.display_snapshots)

    async def test_request_waits_for_readiness_and_gate_sts_hydrates(self):
        devices = coordinator_tests._device_map()
        devices["rfid"] = []
        instance, api = self.coordinator(devices)

        self.assertFalse(instance.start_state_reconciliation())
        self.assertEqual(api.telemetry_calls, [])

        def respond(device_type, device_id):
            session = instance._startup_hydration
            self.assertIsNotNone(session)
            self.assertTrue(instance.mqtt_connected)
            self.assertIn((device_type, device_id), session.requested_targets)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "gate",
                    device_id,
                    "sts",
                    {"p": "0", "sts": 1, "state": False},
                )
            )

        api.telemetry_hook = respond
        instance.set_mqtt_connected(True)
        self.assertTrue(instance.start_state_reconciliation())
        await self.wait_until_idle(instance)

        gate = instance.data["devices"]["gate"][0]
        entity = COVER_MODULE.GritHubGateCover(instance, "gate", gate)
        self.assertEqual(api.telemetry_calls, [("gate", "device-gate")])
        self.assertTrue(entity.is_closed)
        self.assertTrue(entity.available)

    async def test_gate_move_completion_uses_reported_state_and_servo_angles(self):
        instance, _ = self.coordinator({"gate": [
            {"id": "g", "gateClosed": 55, "gateOpen": 104}
        ]})
        instance.set_mqtt_connected(True)
        cover = COVER_MODULE.GritHubGateCover(instance, "gate", instance.data["devices"]["gate"][0])
        for payload, opened in (
            ({"s": 0, "p": 79}, False),
            ({"s": 1, "p": 104}, True),
            ({"s": 0, "p": 81}, False),
        ):
            before = instance.mqtt_receive_sequence
            instance.handle_mqtt_message("hub-expected", "gate", "g", "mv-d", payload)
            self.assertEqual(cover.is_closed, not opened)
            self.assertTrue(await instance.async_confirm_device_state(
                "gate", "g", opened, after_sequence=before, timeout=0.1
            ))

    async def test_calibration_does_not_expand_command_confirmation_topics(self):
        instance, _ = self.coordinator({"gate": [
            {"id": "g", "gateClosed": 50, "gateOpen": 70}
        ]})
        instance.set_mqtt_connected(True)
        for topic in ("s", "mv", "req-tel", "cfg"):
            with self.subTest(topic=topic):
                before = instance.mqtt_receive_sequence
                instance.handle_mqtt_message("hub-expected", "gate", "g", topic, {"p": 70})
                self.assertFalse(await instance.async_confirm_device_state(
                    "gate", "g", True, after_sequence=before, timeout=0.01
                ))

    async def test_position_alone_cannot_confirm_a_gate_command(self):
        for closed, opened, position, expected in ((36, 96, 67, True), (50, 96, 73, False), (53, 104, 104, True), (53, 104, 53, False)):
            instance, _ = self.coordinator({"gate": [
                {"id": "g", "gateClosed": closed, "gateOpen": opened}
            ]})
            instance.set_mqtt_connected(True)
            cover = COVER_MODULE.GritHubGateCover(instance, "gate", instance.data["devices"]["gate"][0])
            instance.handle_mqtt_message("hub-expected", "gate", "g", "st", {"p": position})
            self.assertIsNone(cover.is_closed)
            self.assertFalse(await instance.async_confirm_device_state(
                "gate", "g", expected, after_sequence=0, timeout=0.01
            ))
            before = instance.mqtt_receive_sequence
            instance.handle_mqtt_message("hub-expected", "gate", "g", "st", {"p": position, "open": expected})
            self.assertTrue(await instance.async_confirm_device_state(
                "gate", "g", expected, after_sequence=before, timeout=0.1
            ))

    async def test_display_only_report_preserves_matching_explicit_evidence(self):
        for explicit, position, opposite in ((True, 74, 70), (False, 70, 74)):
            with self.subTest(explicit=explicit):
                instance, _ = self.coordinator({"gate": [
                    {"id": "g", "gateClosed": 50, "gateOpen": 96}
                ]})
                instance.set_mqtt_connected(True)
                instance.handle_mqtt_message("hub-expected", "gate", "g", "mv-d", {"open": explicit})
                boundary = instance.mqtt_receive_sequence
                instance.handle_mqtt_message("hub-expected", "gate", "g", "st", {"p": position})
                self.assertTrue(await instance.async_confirm_device_state(
                    "gate", "g", explicit, after_sequence=0, timeout=0.05
                ))
                self.assertFalse(await instance.async_confirm_device_state(
                    "gate", "g", explicit, after_sequence=boundary, timeout=0.01
                ))
                instance.handle_mqtt_message("hub-expected", "gate", "g", "st", {"p": opposite})
                self.assertFalse(await instance.async_confirm_device_state(
                    "gate", "g", not explicit, after_sequence=0, timeout=0.01
                ))

    async def test_direct_rssi_still_rejects_out_of_order_gate_messages(self):
        for topic, observation in (("st", {"p": 96}), ("tel", {"p": 96}), ("s", {"s": 1})):
            with self.subTest(topic=topic):
                instance, _ = self.coordinator({"gate": [{"id": "g", "gateClosed": 50, "gateOpen": 96}]})
                instance.set_mqtt_connected(True)
                instance.handle_mqtt_message("hub-expected", "gate", "g", "st", {"rssi": -71, "seq": 10})
                boundary = instance.mqtt_receive_sequence
                instance.handle_mqtt_message("hub-expected", "gate", "g", topic, {
                    **observation, "rssi": -80, "seq": 9,
                })
                self.assertFalse(await instance.async_confirm_device_state(
                    "gate", "g", True, after_sequence=boundary, timeout=0.01
                ))
                self.assertEqual(instance.mqtt_receive_sequence, boundary)

    async def test_incomparable_rssi_keeps_independent_gate_observation(self):
        from tests import test_mqtt_live as live
        instance, _ = self.coordinator({"gate": [{"id": "g", "gateClosed": 50, "gateOpen": 96}]})
        instance.set_mqtt_connected(True)
        fake = live.FakeClient()
        harness = live.GritLiveMqttTests()
        client = harness._new_client(instance.handle_mqtt_message)
        with harness._paho_patch(live.FakeClientFactory([fake])):
            self.assertTrue(client.start())
        self.addCleanup(client.stop)
        harness._connect_and_acknowledge(fake)
        def send(topic, data):
            fake.on_message(fake, None, live.FakeMessage(data, f"grit/hub-expected/gate/g/{topic}"))
        send("st", b'{"rssi":-71,"seq":10}')
        before = instance.mqtt_receive_sequence
        send("tel", b'{"open":true,"p":96,"r":[85,43,62,78]}')
        self.assertTrue(await instance.async_confirm_device_state(
            "gate", "g", True, after_sequence=before, timeout=0.05
        ))
        send("st", b'{"rssi":-80,"seq":9}')
        state = instance.data["devices"]["gate"][0][coordinator_module.MQTT_STATE_KEY]
        self.assertEqual(state["position"], 96)
        self.assertEqual(state["rssi"], -71)
        self.assertEqual(state["_ordering"]["rssi"]["source_sequence"], 10)
        # A newer compact sample must not make the next direct message
        # ineligible when it is newer than the previous direct sample.
        send("tel", b'{"r":[85,43,62,78],"seq":14}')
        send("st", b'{"open":false,"p":50,"rssi":-70,"seq":12}')
        send("st", b'{"open":true,"rssi":-80,"seq":11}')
        send("st", b'{"online":true,"rssi":-80,"seq":11}')
        state = instance.data["devices"]["gate"][0][coordinator_module.MQTT_STATE_KEY]
        self.assertEqual(state["position"], 50)
        self.assertIs(state["open"], False)
        self.assertNotIn("online", state)
        self.assertEqual(state["rssi"], -62)
        self.assertEqual(state["_ordering"]["rssi"]["source_sequence"], 14)

    async def test_offline_diagnostics_are_independent_across_detail_errors(self):
        for kind in ("collector", "rfid"):
            with self.subTest(kind=kind):
                rows = [{"id": "one"}, {"id": "two"}]
                instance, api = self.coordinator({kind: rows})
                api.collections[kind] = rows
                sensors = [entity_tests.BINARY_SENSOR_MODULE.GritHubDeviceMqttOnlineBinarySensor(
                    instance, "entry", kind, row
                ) for row in rows]
                instance.data = await instance._async_update_data()
                self.assertIs(sensors[1].is_on, True)
                getattr(api, kind + "_detail_errors").add("two")
                getattr(api, kind + "_details")["one"] = {
                    "id": "one", "state": False, "onlineStatus": False,
                    "stateChanging": False, "stateChangingTo": False,
                }
                instance.data = await instance._async_update_data()
                self.assertIs(sensors[0].is_on, False)
                self.assertIsNone(sensors[1].is_on)

    async def test_newest_rfid_detail_wins_during_partial_poll(self):
        for online in (False, None):
            with self.subTest(online=online):
                rows = [{"id": "one"}, {"id": "two"}]
                instance, api = self.coordinator({"rfid": rows})
                api.collections["rfid"] = rows
                instance.data = await instance._async_update_data()
                sensor = entity_tests.BINARY_SENSOR_MODULE.GritHubDeviceMqttOnlineBinarySensor(
                    instance, "entry", "rfid", rows[0]
                )
                self.assertIs(sensor.is_on, True)
                api.rfid_detail_errors.add("two")
                api.rfid_detail_entered = asyncio.Event()
                api.rfid_detail_release = asyncio.Event()
                poll = asyncio.create_task(instance._async_update_data())
                await asyncio.wait_for(api.rfid_detail_entered.wait(), timeout=1)
                detail = {"id": "one", "state": True}
                if online is not None:
                    detail["onlineStatus"] = online
                instance._rfid_state_request_sequence += 1
                newer = instance._rfid_state_request_sequence
                instance._apply_current_rfid_detail("one", detail, newer)
                api.rfid_detail_release.set()
                instance.data = await asyncio.wait_for(poll, timeout=1)
                self.assertEqual(instance.rfid_state_generation("one"), newer)
                self.assertIs(sensor.is_on, online)

    async def test_gate_snapshot_expires_offline(self):
        row = {"id": "g", "onlineStatus": True}
        instance, api = self.coordinator({"gate": [row]})
        instance.set_mqtt_connected(True)
        cover = COVER_MODULE.GritHubGateCover(instance, "gate", row)
        instance.display_snapshots["gate", "g"] = {"open": False}
        self.assertTrue(cover.is_closed)
        instance.handle_mqtt_message("hub-expected", "gate", "g", "sts", {"p": 104})
        self.assertTrue(cover.is_closed)
        api.collections["gate"] = [dict(row, onlineStatus=False)]
        instance.data = await instance._async_update_data()
        self.assertIsNone(cover.is_closed)
        self.assertFalse(instance.display_snapshots)

    async def test_partial_inventory_failure_cannot_supply_offline_diagnostic(self):
        instance, api = self.coordinator({"trigger": [{"id": "t", "onlineStatus": False}]})
        sensor = entity_tests.BINARY_SENSOR_MODULE.GritHubDeviceMqttOnlineBinarySensor(
            instance, "entry", "trigger", instance.data["devices"]["trigger"][0]
        )
        self.assertIs(sensor.is_on, False)
        api.collection_errors.add("trigger")
        instance.data = await instance._async_update_data()
        self.assertFalse(sensor.available)
        api.collection_errors.clear()
        api.collections["trigger"] = [{"id": "t", "onlineStatus": True}]
        instance.data = await instance._async_update_data()
        self.assertTrue(sensor.is_on)

    async def test_multiple_gates_partially_hydrate_and_state_is_preserved(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = [{"id": "gate-one"}, {"id": "gate-two"}]
        devices["rfid"] = []
        instance, api = self.coordinator(devices)

        def respond(device_type, device_id):
            if device_type == "gate" and device_id == "gate-one":
                instance.handle_mqtt_message(
                    "hub-expected",
                    "gate",
                    device_id,
                    "tel",
                    {"open": True, "sts": 1},
                )

        api.telemetry_hook = respond
        instance.set_mqtt_connected(True)
        with (
            mock.patch.object(
                coordinator_module,
                "_RECONCILIATION_RESPONSE_TIMEOUT",
                0.01,
            ),
            self.assertLogs(coordinator_module._LOGGER.name, "DEBUG") as logs,
        ):
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)

        first = instance.data["devices"]["gate"][0]
        second = instance.data["devices"]["gate"][1]
        self.assertTrue(first[coordinator_module.MQTT_STATE_KEY]["open"])
        self.assertNotIn(coordinator_module.MQTT_STATE_KEY, second)
        combined = "\n".join(logs.output)
        self.assertIn("DEBUG:", combined)
        self.assertNotIn("WARNING:", combined)
        self.assertIn("gate #2", combined)
        self.assertNotIn("gate #1", combined)
        for private_detail in ("gate-one", "gate-two", "grit/", "100"):
            self.assertNotIn(private_detail, combined)

        api.telemetry_hook = lambda *_args: None
        with mock.patch.object(
            coordinator_module,
            "_RECONCILIATION_RESPONSE_TIMEOUT",
            0.01,
        ):
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
        self.assertTrue(
            instance.data["devices"]["gate"][0][
                coordinator_module.MQTT_STATE_KEY
            ]["open"]
        )

    async def test_req_tel_is_not_state_but_live_movement_topics_remain(self):
        devices = coordinator_tests._device_map()
        instance, _api = self.coordinator(devices)
        self.assertFalse(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "req-tel",
                {"p": "100"},
            )
        )
        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            instance.data["devices"]["gate"][0],
        )
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "mv-d",
                {"p": 65, "s": 0},
            )
        )
        self.assertFalse(
            instance.data["devices"]["gate"][0][
                coordinator_module.MQTT_STATE_KEY
            ]["open"]
        )
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "gate",
                "device-gate",
                "mv-d",
                {"p": 90, "s": 0},
            )
        )
        self.assertFalse(
            instance.data["devices"]["gate"][0][
                coordinator_module.MQTT_STATE_KEY
            ]["open"]
        )

    async def _hydrate_gritlock(self, locked: bool, topic: str):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False},
            {"id": "trigger-two", "gritLockEnabled": False},
        ]
        instance, api = self.coordinator(devices)

        def respond(device_type, device_id):
            instance.handle_mqtt_message(
                "hub-expected",
                device_type,
                device_id,
                topic,
                {"gls": int(locked), "sts": 1},
            )

        api.telemetry_hook = respond
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance.set_mqtt_connected(True)
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
        return instance, api

    async def _status_before_refresh_completes(self, locked):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
        ]
        instance, api = self.coordinator(devices)
        api.telemetry_entered = asyncio.Event()
        api.telemetry_release = asyncio.Event()

        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance.set_mqtt_connected(True)
            startup_task = instance._gritlock_startup_task
            self.assertTrue(instance.start_state_reconciliation())
            await asyncio.wait_for(api.telemetry_entered.wait(), timeout=1)

            for trigger_id in ("trigger-one", "trigger-two"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": int(locked), "sts": 1},
                    )
                )
            self.assertIsNone(instance.gritlock_state)
            listener_updates = instance.listener_updates
            await self.wait_for_gritlock_startup(instance)

        entity = LOCK_MODULE.GritHubSystemLock(instance)
        self.assertIs(instance.gritlock_state, locked)
        self.assertIs(entity.is_locked, locked)
        self.assertTrue(entity.available)
        self.assertEqual(instance.listener_updates, listener_updates + 1)
        self.assertIsNone(instance._gritlock_startup_snapshot)
        self.assertEqual(api.telemetry_active, 2)

        api.telemetry_release.set()
        await self.wait_until_idle(instance)
        if startup_task is not None:
            await asyncio.wait_for(asyncio.shield(startup_task), timeout=1)
        self.assertIs(instance.gritlock_state, locked)
        return instance, api

    async def test_locked_status_before_refresh_completion_hydrates(self):
        await self._status_before_refresh_completes(True)

    async def test_unlocked_status_before_refresh_completion_hydrates(self):
        await self._status_before_refresh_completes(False)

    async def test_ready_status_before_individual_request_is_accepted(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
        ]
        instance, api = self.coordinator(devices)
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance.set_mqtt_connected(True)

            self.assertEqual(api.telemetry_calls, [])
            for trigger_id in ("trigger-one", "trigger-two"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": 1},
                    )
                )
            self.assertIsNone(instance.gritlock_state)
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)
        self.assertTrue(instance.start_state_reconciliation())
        await self.wait_until_idle(instance)
        self.assertEqual(
            api.telemetry_calls,
            [
                ("trigger", "trigger-one"),
                ("trigger", "trigger-two"),
            ],
        )
        self.assertTrue(instance.gritlock_state)

    async def test_pre_readiness_status_is_rejected(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True}
        ]
        instance, _api = self.coordinator(devices)

        self.assertFalse(
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-one",
                "sts",
                {"gls": 1},
            )
        )
        self.assertIsNone(instance.gritlock_state)
        self.assertIsNone(instance._gritlock_startup_snapshot)

    async def test_tel_without_gls_cannot_replace_valid_status(self):
        instance, api = await self._status_before_refresh_completes(True)

        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-one",
                "tel",
                {"sts": 1, "rssi": -40},
            )
        )
        self.assertTrue(instance.gritlock_state)
        self.assertIsNone(instance._gritlock_startup_snapshot)

        api.telemetry_errors.update(
            {
                ("trigger", "trigger-one"),
                ("trigger", "trigger-two"),
            }
        )
        with self.assertLogs(
            coordinator_module._LOGGER.name,
            "WARNING",
        ) as logs:
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
        self.assertTrue(instance.gritlock_state)
        self.assertIn(
            "device state reconciliation was incomplete",
            "\n".join(logs.output),
        )

    async def test_gls_is_independent_of_stale_diagnostic_ordering(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True}
        ]
        instance, _api = self.coordinator(devices)

        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-one",
                "sts",
                {"sts": 1, "sequence": 5},
            )
        )
        before_sequence = instance.mqtt_receive_sequence
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance.set_mqtt_connected(True)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"sts": 1, "gls": 1, "sequence": 5},
                )
            )
            self.assertEqual(
                instance.mqtt_receive_sequence,
                before_sequence + 1,
            )
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)
        self.assertIsNone(instance._gritlock_startup_snapshot)

    async def test_invalid_gls_and_unrelated_status_are_ignored(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False},
            {"id": "trigger-two", "gritLockEnabled": False},
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            for invalid in (None, "1", 2, -1, [], {}):
                self.assertFalse(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        "trigger-one",
                        "sts",
                        {"gls": invalid},
                    )
                )
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 1},
                )
            )
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-two",
                    "tel",
                    {"sts": 1},
                )
            )
            snapshot = instance._gritlock_startup_snapshot
            self.assertIsNotNone(snapshot)
            self.assertEqual(
                {key: value[0] for key, value in snapshot.observations.items()},
                {"trigger-one": True},
            )
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)

    async def test_duplicate_status_replaces_only_same_trigger(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 1},
                )
            )
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 0},
                )
            )
            snapshot = instance._gritlock_startup_snapshot
            self.assertIsNotNone(snapshot)
            self.assertEqual(
                {key: value[0] for key, value in snapshot.observations.items()},
                {"trigger-one": False},
            )
            await self.wait_for_gritlock_startup(instance)

        self.assertFalse(instance.gritlock_state)

    async def test_complete_rest_participants_override_extra_reporter(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
            {"id": "trigger-other", "gritLockEnabled": False},
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-other",
                    "sts",
                    {"gls": 0},
                )
            )
            for trigger_id in ("trigger-one", "trigger-two"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": 1},
                    )
                )
            self.assertIsNone(instance.gritlock_state)
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)
        self.assertEqual(
            instance._gritlock_state_observation.participants,
            frozenset({"trigger-one", "trigger-two"}),

        )

    async def test_missing_rest_participant_falls_back_to_observed_reporters(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
        ]
        with (
            mock.patch.object(
                coordinator_module,
                "_GRITLOCK_STARTUP_QUIET_TIME",
                0.01,
            ),
            mock.patch.object(coordinator_module._LOGGER, "warning") as warning,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 1},
                )
            )
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)
        self.assertTrue(LOCK_MODULE.GritHubSystemLock(instance).available)
        self.assertEqual(
            instance._gritlock_state_observation.participants,
            frozenset({"trigger-one"}),
        )
        warning.assert_not_called()

    async def _hydrate_jeff_status_snapshot(self, locked: bool):
        reporters = tuple(f"trigger-{index}" for index in range(4))
        switch_trigger = "trigger-switch"
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": trigger_id, "gritLockEnabled": True}
            for trigger_id in (*reporters, switch_trigger)
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            for trigger_id in reporters:
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": int(locked), "sts": 1},
                    )
                )
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                switch_trigger,
                "sts",
                {"sts": 1},
            )
            snapshot = instance._gritlock_startup_snapshot
            self.assertIsNotNone(snapshot)
            self.assertTrue(snapshot.rest_participants_usable)
            self.assertEqual(set(snapshot.observations), set(reporters))
            listener_updates = instance.listener_updates
            await self.wait_for_gritlock_startup(instance)

        entity = LOCK_MODULE.GritHubSystemLock(instance)
        self.assertIs(instance.gritlock_state, locked)
        self.assertIs(entity.is_locked, locked)
        self.assertTrue(entity.available)
        self.assertEqual(instance.listener_updates, listener_updates + 1)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_STARTUP,
        )
        self.assertEqual(
            instance._gritlock_state_observation.participants,
            frozenset(reporters),
        )
        return instance

    async def test_jeff_status_reporters_promote_locked_after_quiet(self):
        await self._hydrate_jeff_status_snapshot(True)

    async def test_jeff_status_reporters_promote_unlocked_after_quiet(self):
        await self._hydrate_jeff_status_snapshot(False)

    async def test_invalid_rest_metadata_uses_observed_reporters(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one"},
            {"id": "trigger-two", "gritLockEnabled": "yes"},
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            snapshot = instance._gritlock_startup_snapshot
            self.assertIsNotNone(snapshot)
            self.assertFalse(snapshot.rest_participants_usable)
            for trigger_id in ("trigger-one", "trigger-two"):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": 1},
                    )
                )
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)
        self.assertEqual(
            instance._gritlock_state_observation.participants,
            frozenset({"trigger-one", "trigger-two"}),
        )

    async def test_latest_valid_observation_restarts_quiet_boundary(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False},
            {"id": "trigger-two", "gritLockEnabled": False},
        ]
        instance, _api = self.coordinator(devices)
        instance.set_mqtt_connected(True)
        startup_task = instance._gritlock_startup_task
        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            return_value=100.0,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 1},
                )
            )
        with mock.patch.object(
            coordinator_module.time,
            "monotonic",
            return_value=100.2,
        ):
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-two",
                    "sts",
                    {"gls": 1},
                )
            )

        snapshot = instance._gritlock_startup_snapshot
        self.assertIsNotNone(snapshot)
        self.assertFalse(
            instance._settle_gritlock_startup_snapshot(snapshot, now=100.449)
        )
        self.assertTrue(
            instance._settle_gritlock_startup_snapshot(snapshot, now=100.451)
        )
        if startup_task is not None:
            await asyncio.wait_for(asyncio.shield(startup_task), timeout=1)
        self.assertTrue(instance.gritlock_state)

    async def test_repeated_ready_signal_does_not_duplicate_startup_task(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        instance, _api = self.coordinator(devices)
        self.assertTrue(instance.set_mqtt_connected(True))
        startup_task = instance._gritlock_startup_task
        self.assertIsNotNone(startup_task)
        self.assertFalse(instance.set_mqtt_connected(True))
        self.assertIs(instance._gritlock_startup_task, startup_task)
        instance._clear_gritlock_startup_snapshot()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(startup_task, timeout=1)

    async def test_fallback_snapshot_is_bounded(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": f"trigger-{index}", "gritLockEnabled": False}
            for index in range(coordinator_module._MAX_GRITLOCK_OBSERVATIONS)
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            for index in range(coordinator_module._MAX_GRITLOCK_OBSERVATIONS):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        f"trigger-{index}",
                        "sts",
                        {"gls": 1},
                    )
                )
            snapshot = instance._gritlock_startup_snapshot
            self.assertIsNotNone(snapshot)
            self.assertEqual(
                len(snapshot.observations),
                coordinator_module._MAX_GRITLOCK_OBSERVATIONS,
            )
            await self.wait_for_gritlock_startup(instance)
        self.assertTrue(instance.gritlock_state)

        overflow_devices = deepcopy(devices)
        overflow_devices["trigger"].append(
            {"id": "trigger-overflow", "gritLockEnabled": False}
        )
        overflow_instance, _api = self.coordinator(overflow_devices)
        overflow_instance.set_mqtt_connected(True)
        snapshot = overflow_instance._gritlock_startup_snapshot
        self.assertIsNotNone(snapshot)
        self.assertFalse(snapshot.fallback_usable)
        self.assertEqual(snapshot.observations, {})
        self.assertFalse(
            overflow_instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-overflow",
                "sts",
                {"gls": 1},
            )
        )

    async def test_complete_startup_disagreement_invalidates_authority(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False},
            {"id": "trigger-two", "gritLockEnabled": False},
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            instance._clear_gritlock_startup_snapshot()
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "gl-d",
                    {"gle": 0, "gls": 1},
                )
            )
            burst = instance._gritlock_live_burst
            self.assertTrue(
                instance._settle_gritlock_burst(burst, force=True)
            )
            self.assertIs(instance.gritlock_state, True)

            instance._begin_gritlock_startup_snapshot()
            for trigger_id, locked in (
                ("trigger-one", 1),
                ("trigger-two", 0),
            ):
                self.assertTrue(
                    instance.handle_mqtt_message(
                        "hub-expected",
                        "trigger",
                        trigger_id,
                        "sts",
                        {"gls": locked},
                    )
                )
            await self.wait_for_gritlock_startup(instance)

        self.assertIsNone(instance.gritlock_state)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_DISAGREEMENT,
        )
        self.assertTrue(LOCK_MODULE.GritHubSystemLock(instance).available)
    async def test_trigger_status_hydrates_exact_locked_and_unlocked_states(self):
        for locked, topic in ((True, "sts"), (False, "tel")):
            with self.subTest(locked=locked, topic=topic):
                instance, api = await self._hydrate_gritlock(locked, topic)
                entity = LOCK_MODULE.GritHubSystemLock(instance)
                self.assertIs(instance.gritlock_state, locked)
                self.assertIs(entity.is_locked, locked)
                self.assertTrue(entity.available)
                self.assertEqual(
                    api.telemetry_calls,
                    [
                        ("trigger", "trigger-one"),
                        ("trigger", "trigger-two"),
                    ],
                )

    async def test_multiple_gates_independently_hydrate(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = [{"id": "gate-one"}, {"id": "gate-two"}]
        devices["rfid"] = []
        instance, api = self.coordinator(devices)

        states = {"gate-one": False, "gate-two": True}

        def respond(device_type, device_id):
            if device_type == "gate":
                instance.handle_mqtt_message(
                    "hub-expected",
                    device_type,
                    device_id,
                    "sts",
                    {"state": states[device_id], "sts": 1},
                )

        api.telemetry_hook = respond
        instance.set_mqtt_connected(True)
        self.assertTrue(instance.start_state_reconciliation())
        await self.wait_until_idle(instance)

        states = {
            gate["id"]: gate[coordinator_module.MQTT_STATE_KEY]["open"]
            for gate in instance.data["devices"]["gate"]
        }
        self.assertEqual(states, {"gate-one": False, "gate-two": True})

    async def test_missing_gate_does_not_suppress_complete_gritlock_status(self):
        devices = coordinator_tests._device_map()
        devices["rfid"] = []
        devices["trigger"] = [{"id": "trigger-one"}]
        instance, api = self.coordinator(devices)

        def respond(device_type, device_id):
            if device_type == "trigger":
                instance.handle_mqtt_message(
                    "hub-expected",
                    device_type,
                    device_id,
                    "sts",
                    {"gls": 1, "sts": 1},
                )

        api.telemetry_hook = respond
        instance.set_mqtt_connected(True)
        with (
            mock.patch.object(
                coordinator_module,
                "_RECONCILIATION_RESPONSE_TIMEOUT",
                0.01,
            ),
            mock.patch.object(
                coordinator_module,
                "_GRITLOCK_STARTUP_QUIET_TIME",
                0.01,
            ),
            self.assertNoLogs(coordinator_module._LOGGER.name, "WARNING"),
        ):
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)

        self.assertNotIn(
            coordinator_module.MQTT_STATE_KEY,
            instance.data["devices"]["gate"][0],
        )
        entity = LOCK_MODULE.GritHubSystemLock(instance)
        self.assertTrue(instance.gritlock_state)
        self.assertTrue(entity.is_locked)
        self.assertTrue(entity.available)

    async def test_invalid_trigger_status_stays_unknown_and_unavailable(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [{"id": "trigger-one"}]
        instance, api = self.coordinator(devices)
        api.telemetry_hook = lambda device_type, device_id: (
            instance.handle_mqtt_message(
                "hub-expected",
                device_type,
                device_id,
                "sts",
                {"gls": 2, "sts": 1},
            )
        )
        with (
            mock.patch.object(
                coordinator_module,
                "_GRITLOCK_STARTUP_WINDOW",
                0.01,
            ),
            mock.patch.object(coordinator_module, "_STARTUP_LOCK_WARNING_GRACE", 0),
            mock.patch.object(coordinator_module, "_STARTUP_REQUEST_RETRY_DELAY", 0),
            self.assertLogs(coordinator_module._LOGGER.name, "WARNING"),
        ):
            instance.set_mqtt_connected(True)
            self.assertTrue(instance.start_state_reconciliation())
            await self.wait_until_idle(instance)
            await self.wait_for_gritlock_startup(instance)
            await self.wait_for_startup_retry(instance)

        entity = LOCK_MODULE.GritHubSystemLock(instance)
        self.assertIsNone(instance.gritlock_state)
        self.assertIsNone(entity.is_locked)
        self.assertTrue(entity.available)

    async def test_startup_snapshot_cannot_cross_command_boundary(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": False}
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            connection = instance.mqtt_connection_generation
            boundary = instance.mqtt_receive_sequence
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 1},
                )
            )
            await self.wait_for_gritlock_startup(instance)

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
        self.assertIs(instance.gritlock_state, True)
    async def test_reconnect_rejects_prior_state_and_accepts_ready_status(self):
        instance, _api = await self._hydrate_gritlock(False, "sts")
        self.assertTrue(instance.set_mqtt_connected(False))
        self.assertIsNone(instance.gritlock_state)
        self.assertIsNone(instance._gritlock_startup_snapshot)

        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_QUIET_TIME",
            0.01,
        ):
            self.assertTrue(instance.set_mqtt_connected(True))
            self.assertIsNone(instance.gritlock_state)
            self.assertTrue(
                instance.handle_mqtt_message(
                    "hub-expected",
                    "trigger",
                    "trigger-one",
                    "sts",
                    {"gls": 1},
                )
            )
            await self.wait_for_gritlock_startup(instance)

        self.assertTrue(instance.gritlock_state)

    async def test_startup_timeout_still_accepts_late_trigger_status(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
            {"id": "trigger-two", "gritLockEnabled": True},
        ]
        with mock.patch.object(
            coordinator_module,
            "_GRITLOCK_STARTUP_WINDOW",
            0.01,
        ):
            instance, _api = self.coordinator(devices)
            instance.set_mqtt_connected(True)
            await self.wait_for_gritlock_startup(instance)

        self.assertIsNone(instance.gritlock_state)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-one",
                "sts",
                {"gle": 1, "gls": 1},
            )
        )
        self.assertIsNone(instance.gritlock_state)
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-two",
                "sts",
                {"gle": 1, "gls": 1},
            )
        )
        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_STATUS,
        )

    async def test_gritlock_startup_handles_mqtt_connect_before_reconciliation(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        devices["trigger"] = [
            {"id": "trigger-one", "gritLockEnabled": True},
        ]
        instance, _api = self.coordinator(devices)
        instance._reconciliation_enabled = False
        instance.set_mqtt_connected(True)
        await self.wait_for_gritlock_startup(instance)
        self.assertIsNone(instance._gritlock_startup_snapshot)
        self.assertIsNone(instance.gritlock_state)

        instance._reconciliation_enabled = True
        self.assertTrue(
            instance.handle_mqtt_message(
                "hub-expected",
                "trigger",
                "trigger-one",
                "sts",
                {"gle": 1, "gls": 0},
            )
        )
        self.assertIs(instance.gritlock_state, False)

    async def test_rest_gritlock_state_seeds_unknown_state(self):
        devices = coordinator_tests._device_map()
        devices["gate"] = []
        devices["rfid"] = []
        instance, api = self.coordinator(devices)
        api.collections["trigger"] = [
            {
                "id": "trigger-one",
                "gritLockEnabled": True,
                "gritLockState": True,
            },
            {
                "id": "trigger-two",
                "gritLockEnabled": True,
                "gritLockState": True,
            },
        ]
        instance.data = await instance._async_update_data()

        self.assertIs(instance.gritlock_state, True)
        self.assertEqual(
            instance._gritlock_state_observation.source,
            coordinator_module._GRITLOCK_SOURCE_REST_SEED,
        )

    async def test_unload_cancels_pending_response_wait_without_restart(self):
        devices = coordinator_tests._device_map()
        devices["rfid"] = []
        instance, api = self.coordinator(devices)
        request_completed = asyncio.Event()

        def no_response(_device_type, _device_id):
            request_completed.set()

        api.telemetry_hook = no_response
        instance.set_mqtt_connected(True)
        self.assertTrue(instance.start_state_reconciliation())
        await asyncio.wait_for(request_completed.wait(), timeout=1)
        self.assertIsNotNone(instance._startup_hydration)

        await asyncio.wait_for(
            instance.async_stop_state_reconciliation(),
            timeout=1,
        )

        self.assertIsNone(instance._startup_hydration)
        self.assertIsNone(instance._gritlock_startup_snapshot)
        self.assertIsNone(instance._gritlock_startup_task)
        self.assertIsNone(instance._reconciliation_task)
        self.assertEqual(instance._telemetry_request_tasks, {})
        self.assertFalse(instance.start_state_reconciliation())


if __name__ == "__main__":
    unittest.main()
