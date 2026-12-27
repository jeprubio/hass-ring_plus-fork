"""Runs only where Home Assistant is available: pip install pytest-homeassistant-custom-component."""
import time
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from aioring import RingAlarmConnection, RingApi, RingAuth, Token  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

PANEL = {"zid": "panel", "deviceType": "security-panel", "name": "Alarm", "mode": "none"}
CAMERA = {"id": 1, "kind": "cam", "description": "Cam", "alerts": {"connection": "online"}}
OPTIONS = {"device_types": ["alarm_panel", "cameras"]}


@pytest.fixture
def ring(monkeypatch):
    """Fake Ring: counts alarm connections and token refreshes."""
    calls = {"start": 0, "refresh": 0}

    async def start(self, timeout=20):
        calls["start"] += 1
        self.devices = {"panel": dict(PANEL)}
        self.connected = True

    async def refresh(self):
        calls["refresh"] += 1
        self._set_token(Token(f"access-{calls['refresh']}", "r", time.time() + 14400))
        return self.token

    async def devices(self):
        await self._auth.access_token()  # as every real request does
        return {"stickup_cams": [dict(CAMERA)]}

    async def locations(self):
        return [{"location_id": "loc", "name": "Home"}]

    async def nothing(self, *_):
        return []

    monkeypatch.setattr(RingAlarmConnection, "start", start)
    monkeypatch.setattr(RingAuth, "refresh", refresh)
    monkeypatch.setattr(RingApi, "get_devices", devices)
    monkeypatch.setattr(RingApi, "get_locations", locations)
    monkeypatch.setattr(RingApi, "get_active_dings", nothing)
    monkeypatch.setattr(RingApi, "get_history", nothing)
    return calls


@pytest.fixture
async def entry(hass, enable_custom_integrations, ring, monkeypatch):
    import custom_components  # the test helper's own package, so add this repo's folder to it
    repo = str(Path(__file__).parents[1] / "custom_components")
    monkeypatch.setattr(custom_components, "__path__", [*custom_components.__path__, repo])
    entry = MockConfigEntry(domain="ring_plus", options=OPTIONS, data={
        "username": "u", "hardware_id": "h",
        "token": {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 14400}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("alarm_control_panel.alarm").state == "disarmed"
    return entry


async def test_token_refresh_keeps_entities_available(hass, entry, ring):
    unavailable = []
    hass.bus.async_listen("state_changed", lambda e: unavailable.append(e.data["entity_id"])
                          if (new := e.data["new_state"]) and new.state == "unavailable" else None)
    for expected in (1, 2):
        entry.runtime_data.api._auth.token.expires_at = 0
        await entry.runtime_data.cameras.async_refresh()
        await hass.async_block_till_done()
        assert ring["refresh"] == expected
        assert entry.data["token"]["access_token"] == f"access-{expected}"  # still saved
    assert unavailable == []
    assert ring["start"] == 1


async def test_changed_options_reload(hass, entry, ring):
    hass.config_entries.async_update_entry(entry, options={"device_types": ["alarm_panel"]})
    await hass.async_block_till_done()
    assert ring["start"] == 2 and entry.state is ConfigEntryState.LOADED


async def test_new_login_reloads(hass, entry, ring):
    token = {"access_token": "new", "refresh_token": "new", "expires_at": time.time() + 14400}
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": token})
    await hass.async_block_till_done()
    assert ring["start"] == 2
    assert entry.runtime_data.api._auth.token.access_token == "new"
