"""Real HA entry with simulated Hub events and MQTT readiness."""
import os

if os.environ.get("GRIT_HUB_HA_SMOKE") == "1":
    import asyncio
    from unittest.mock import patch

    import pytest
    from test_setup_smoke import _entry, _mqtt_start_smoke, _mqtt_stop_smoke, hub_server_fixture

    from custom_components.grit_hub.api import GritHubApiClient
    from custom_components.grit_hub.const import DEFAULT_SCAN_INTERVAL
    from custom_components.grit_hub.mqtt_live import GritLiveMqtt

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case,expected", [
        ("missing", "3.75"), ("repeat", "3.75"), ("stream", "7.25"),
        ("stop", "0"), ("empty_retry", "0"),
    ])
    async def test_startup_current_reaches_sensor(hass, hub_server, case, expected):
        from homeassistant.helpers import entity_registry
        from test_setup_smoke import _HUB_ID

        async def stream(self):
            yield "clientId", None
            await asyncio.Event().wait()

        entry = _entry(hass, hub_server)
        hub_server.app["collections"]["trigger"] = [
            {"id": "tool-one", "triggerType": "CT", "state": False, "onlineStatus": True}
        ]
        with (
            patch.object(GritLiveMqtt, "start", _mqtt_start_smoke),
            patch.object(GritLiveMqtt, "stop", _mqtt_stop_smoke),
            patch.object(GritHubApiClient, "events", stream),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            c = entry.runtime_data.coordinator
            try:
                await hass.async_block_till_done()
                assert c._streaming
                current = entity_registry.async_get(hass).async_get_entity_id(
                    "sensor", "grit_hub", f"grit_hub_{entry.entry_id}_trigger_tool-one_sensorCurrent"
                )
                assert hass.states.get(current).state == "0"
                times = []
                read = c.api.trigger_sample

                def start():
                    c.handle_mqtt_message(_HUB_ID, "trigger", "tool-one", "st", {"s": 1})

                async def sample(key):
                    times.append(asyncio.get_running_loop().time())
                    if len(times) == 1:
                        return False, {} if case == "missing" else {"sensorCurrent": 0}
                    if case == "repeat":
                        start()
                    elif case == "stream":
                        await c._handle_event("metric", {
                            "type": "power", "deviceId": key, "value": {"sensorCurrent": 7.25},
                        })
                    elif case == "stop":
                        c.handle_mqtt_message(_HUB_ID, "trigger", key, "st", {"s": 0})
                    elif case == "empty_retry":
                        return None, {}
                    return await read(key)

                with patch.object(c.api, "trigger_sample", side_effect=sample):
                    start()
                    task = c._meters["tool-one"]
                    if case == "stop":
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(task, 4)
                    else:
                        await asyncio.wait_for(task, 4)
                    assert hass.states.get(current).state == expected
                    assert len(times) == 2 and times[1] - times[0] >= 1.99
                    assert not c._meters
            finally:
                assert await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    async def test_events_inventory_power_and_fallback(hass, hub_server):
        queue = asyncio.Queue()
        closed = asyncio.Event()

        async def stream(self):
            try:
                yield "clientId", None
                while True:
                    message = await queue.get()
                    if message is None:
                        return
                    yield message
                    queue.task_done()
            finally:
                closed.set()

        async def send(event, payload):
            await queue.put((event, payload))
            await asyncio.wait_for(queue.join(), 4)

        entry = _entry(hass, hub_server)
        collections = hub_server.app["collections"]
        collections["trigger"] = [{"id": "tool-one", "triggerType": "AC", "state": True,
                                   "onlineStatus": True, "gritLockEnabled": True}]
        with (
            patch.object(GritLiveMqtt, "start", _mqtt_start_smoke),
            patch.object(GritLiveMqtt, "stop", _mqtt_stop_smoke),
            patch.object(GritHubApiClient, "events", stream),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            c = entry.runtime_data.coordinator
            try:
                await hass.async_block_till_done()
                assert c._streaming and c.update_interval is None
                assert c.refresh_sequence == 1
                seq = c.mqtt_receive_sequence
                await send("device_update", {"type": "gate", "id": "gate-one",
                           "data": {"id": "gate-one", "displayName": "Renamed",
                                    "open": True, "state": True, "private": "discard"}})
                gate = c.data["devices"]["gate"][0]
                assert gate["displayName"] == "Renamed"
                assert "private" not in gate and "open" not in gate and "state" not in gate
                await send("device_update", {"type": "gate", "id": "gate-one",
                           "data": {"id": "different", "displayName": "Invalid"}})
                assert gate["displayName"] == "Renamed"
                await send("device_connectivity", [{"id": "gate-one", "type": "gate",
                                                    "onlineStatus": False}])
                assert gate["onlineStatus"] is False
                await send("metric", {"type": "power", "deviceId": "tool-one",
                           "value": {"sensorCurrent": 6.25, "sensorMaxCurrent": 8,
                                     "sensorMinCurrent": -1, "private": 1}})
                assert c.tool_currents["tool-one"] == {"sensorCurrent": 6.25, "sensorMaxCurrent": 8}
                await send("metric", {"type": "power", "deviceId": "tool-one",
                                      "value": {"sensorCurrent": True}})
                assert c.tool_currents["tool-one"]["sensorCurrent"] == 6.25
                assert c.mqtt_receive_sequence == seq
                c.monitor_tools(refresh_idle=True)
                await asyncio.wait_for(asyncio.gather(*c._meters.values()), 3)
                assert c.tool_currents["tool-one"]["sensorCurrent"] == 3.75
                assert not c._meters
                c.data["errors"]["rfid_state"] = "reader unavailable"
                await send("keepAlive", None)
                assert c.refresh_sequence == 1
                collections["gate"] = []
                await send("device_delete", {"id": "gate-one", "type": "gate"})
                assert c.platform_inventory["gate"] == frozenset()
                await queue.put(None)
                await asyncio.wait_for(closed.wait(), 2)
                assert c.update_interval.total_seconds() == DEFAULT_SCAN_INTERVAL
            finally:
                assert await hass.config_entries.async_unload(entry.entry_id)
                assert c._event_task is None
                c.monitor_tools(refresh_idle=True)
                assert not c._meters
                assert c._update_task is None or c._update_task.done()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["collector", "trigger"])
    async def test_missing_detail_recovers_without_inventory_scan(hass, hub_server, kind):
        from custom_components.grit_hub.api import GritHubApiError

        tick = asyncio.Event()
        processed = asyncio.Event()

        async def stream(self):
            yield "clientId", None
            await tick.wait()
            yield "keepAlive", None
            processed.set()
            await asyncio.Event().wait()

        entry = _entry(hass, hub_server)
        hub_server.app["collections"]["trigger"] = [
            {"id": "tool-one", "triggerType": "AC", "onlineStatus": True}
        ]
        method = "get_collector_device" if kind == "collector" else "trigger_sample"
        with (
            patch.object(GritLiveMqtt, "start", _mqtt_start_smoke),
            patch.object(GritLiveMqtt, "stop", _mqtt_stop_smoke),
            patch.object(GritHubApiClient, "events", stream),
        ):
            with patch.object(GritHubApiClient, method, side_effect=GritHubApiError("offline")):
                assert await hass.config_entries.async_setup(entry.entry_id)
                c = entry.runtime_data.coordinator
                await hass.async_block_till_done()
                if c._meters:
                    await asyncio.wait_for(asyncio.gather(*c._meters.values()), 3)
            try:
                if kind == "collector":
                    assert c.collector_online("collector-one") is None
                    await c._handle_event("device_connectivity", [
                        {"type": "collector", "id": "collector-one", "onlineStatus": True}
                    ])
                    assert c.collector_online("collector-one") is True
                else:
                    row = c.data["devices"]["trigger"][0]
                    assert c.tool_running(row) is None
                    for _ in range(3):
                        await c._handle_event("metric", {"type": "power", "deviceId": "tool-one",
                                                        "value": {"sensorCurrent": 2}})
                    assert c.tool_running(row) is None
                    tick.set()
                    await asyncio.wait_for(processed.wait(), 3)
                    await asyncio.wait_for(asyncio.gather(*c._meters.values()), 3)
                    assert c.tool_running(row) is True
                assert c.refresh_sequence == 1
            finally:
                assert await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", [
        "collector", "reconnect", "rfid", "device_connectivity", "device_update", "refresh",
        "missed_collector", "missed_rfid", "missed_rfid_no_status",
    ])
    async def test_stream_recovery(hass, hub_server, case):
        from custom_components.grit_hub.api import GritHubApiError
        from custom_components.grit_hub.coordinator import MQTT_STATE_KEY

        tick = asyncio.Event()
        processed = asyncio.Event()

        reader = {"id": "rfid-one", "state": False, "onlineStatus": True}
        if case == "missed_rfid_no_status":
            reader.pop("onlineStatus")
            case = "missed_rfid"
        missed = case.startswith("missed_")
        reconnect = case == "reconnect" or missed
        dropped = asyncio.Event()

        async def stream(self):
            yield "clientId", None
            await tick.wait()
            if reconnect and not dropped.is_set():
                dropped.set()
                return
            yield "keepAlive", None
            processed.set()
            await asyncio.Event().wait()

        entry = _entry(hass, hub_server)
        rows = hub_server.app["collections"]
        rows["trigger"] = [{"id": "tool-one", "triggerType": "AC", "state": False, "onlineStatus": True}]
        rows["rfid"] = [{"id": "rfid-one"}]
        with (
            patch.object(GritLiveMqtt, "start", _mqtt_start_smoke),
            patch.object(GritLiveMqtt, "stop", _mqtt_stop_smoke),
            patch.object(GritHubApiClient, "events", stream),
            patch.object(GritHubApiClient, "get_rfid_device", return_value=reader),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            c = entry.runtime_data.coordinator
            try:
                await hass.async_block_till_done()
                if case == "refresh":
                    entered, release = asyncio.Event(), asyncio.Event()
                    original = c.api.get_collector_device

                    async def delayed(key):
                        entered.set()
                        await release.wait()
                        return await original(key)

                    with patch.object(c.api, "get_collector_device", delayed):
                        refresh = asyncio.create_task(c.async_refresh())
                        await asyncio.wait_for(entered.wait(), 3)
                        change = asyncio.create_task(c._handle_event("device_update", {
                            "type": "gate", "id": "gate-one",
                            "data": {"id": "gate-one", "displayName": "New name"}}))
                        await asyncio.sleep(0)
                        release.set()
                        await asyncio.wait_for(asyncio.gather(refresh, change), 4)
                    assert c.data["devices"]["gate"][0]["displayName"] == "New name"
                    return
                if reconnect:
                    case = case.removeprefix("missed_") if missed else "collector"
                if case in ("collector", "rfid"):
                    key = case + "-one"
                    state = c.collector_state if case == "collector" else c.rfid_enabled
                    assert state(key) is False
                    failures = (3 if reconnect else 1) - int(missed)
                    with patch.object(c.api, f"get_{case}_device", side_effect=[
                        *[GritHubApiError("timeout") for _ in range(failures)],
                        {"id": key, "state": True, "onlineStatus": True, "stateChanging": False},
                    ]) as read:
                        if not missed:
                            await c._handle_event("device_update", {
                                "type": case, "id": key, "data": {"id": key, "state": True}})
                            await asyncio.gather(*c._rfid_event_tasks.values())
                            assert read.await_count == 1
                        tick.set()
                        await asyncio.wait_for(processed.wait(), 10)
                        await asyncio.gather(*c._rfid_event_tasks.values())
                        assert state(key) is True
                        assert read.await_count == failures + 1
                else:
                    row = c.data["devices"]["trigger"][0]
                    row.setdefault(MQTT_STATE_KEY, {})["state"] = False

                    async def connectivity(online):
                        item = {"type": "trigger", "id": "tool-one", "onlineStatus": online}
                        await c._handle_event(case, [item] if case == "device_connectivity"
                                              else {**item, "data": item})

                    await connectivity(False)
                    await connectivity(True)
                    await asyncio.gather(*c._meters.values())
                    assert c.tool_running(row) is True
                    await connectivity(False)
                    row[MQTT_STATE_KEY]["state"] = False
                    await connectivity(True)
                    assert c.tool_running(row) is False
                    assert not c._meters
                assert c.refresh_sequence == (3 if reconnect else 1)
            finally:
                assert await hass.config_entries.async_unload(entry.entry_id)
