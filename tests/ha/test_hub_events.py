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
