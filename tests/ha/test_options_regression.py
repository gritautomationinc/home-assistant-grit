"""Verify a saved interval reaches both readers in a loaded HA entry."""
import os

if os.environ.get("GRIT_HUB_HA_SMOKE") == "1":
    from unittest.mock import patch

    import pytest
    from test_setup_smoke import _entry, _mqtt_start_smoke, _mqtt_stop_smoke, hub_server_fixture

    from custom_components.grit_hub.const import CONF_SCAN_INTERVAL
    from custom_components.grit_hub.mqtt_live import GritLiveMqtt


    @pytest.mark.asyncio
    async def test_saved_interval_reaches_running_readers(hass, hub_server):
        entry = _entry(hass, hub_server)
        with (
            patch.object(GritLiveMqtt, "start", _mqtt_start_smoke),
            patch.object(GritLiveMqtt, "stop", _mqtt_stop_smoke),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            try:
                await hass.async_block_till_done()
                flow = hass.config_entries.options
                form = await flow.async_init(entry.entry_id)
                assert form["step_id"] == "init"
                await flow.async_configure(form["flow_id"], {CONF_SCAN_INTERVAL: 15})
                await hass.async_block_till_done()
                assert entry.options[CONF_SCAN_INTERVAL] == 15
                coordinator = entry.runtime_data.coordinator
                actual = (coordinator.update_interval.total_seconds(), coordinator._meter_interval)
                assert actual == (15, 15)
            finally:
                await hass.config_entries.async_unload(entry.entry_id)
                await hass.async_block_till_done()
