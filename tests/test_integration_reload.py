"""Runs only where Home Assistant is available: pip install pytest-homeassistant-custom-component."""
import asyncio
import time
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from aioring import (  # noqa: E402
    NoBaseStationError, RingAlarmConnection, RingApi, RingAuth, RingError, Token)
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

PANEL = {"zid": "panel", "deviceType": "security-panel", "name": "Alarm", "mode": "none"}
CAMERA = {"id": 1, "kind": "cam", "description": "Cam", "alerts": {"connection": "online"}}
OPTIONS = {"device_types": ["alarm_panel", "cameras"]}


@pytest.fixture
def ring(monkeypatch):
    """Fake Ring: counts alarm connections and token refreshes."""
    calls = {"start": 0, "refresh": 0, "stop": 0, "start_errors": [], "camera_error": None,
             "retry_gate": None}

    async def start(self, timeout=20):
        calls["start"] += 1
        if calls["start"] > 1 and calls["retry_gate"]:
            await calls["retry_gate"].wait()
        if calls["start_errors"]:
            raise calls["start_errors"].pop(0)
        self.devices = {"panel": dict(PANEL)}
        self.connected = True

    async def stop(self):
        calls["stop"] += 1

    async def refresh(self):
        calls["refresh"] += 1
        self._set_token(Token(f"access-{calls['refresh']}", "r", time.time() + 14400))
        return self.token

    async def devices(self):
        await self._auth.access_token()  # as every real request does
        if calls["camera_error"]:
            raise calls["camera_error"]
        return {"stickup_cams": [dict(CAMERA)]}

    async def locations(self):
        return [{"location_id": "loc", "name": "Home"}]

    async def nothing(self, *_):
        return []

    monkeypatch.setattr(RingAlarmConnection, "start", start)
    monkeypatch.setattr(RingAlarmConnection, "stop", stop)
    monkeypatch.setattr(RingAuth, "refresh", refresh)
    monkeypatch.setattr(RingApi, "get_devices", devices)
    monkeypatch.setattr(RingApi, "get_locations", locations)
    monkeypatch.setattr(RingApi, "get_active_dings", nothing)
    monkeypatch.setattr(RingApi, "get_history", nothing)
    return calls


@pytest.fixture
def new_entry(hass, enable_custom_integrations, ring, monkeypatch):
    import custom_components  # the test helper's own package, so add this repo's folder to it
    repo = str(Path(__file__).parents[1] / "custom_components")
    monkeypatch.setattr(custom_components, "__path__", [*custom_components.__path__, repo])
    entry = MockConfigEntry(domain="ring_plus", options=OPTIONS, data={
        "username": "u", "hardware_id": "h",
        "token": {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 14400}})
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def entry(hass, new_entry):
    entry = new_entry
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


async def test_alarm_silent_at_startup_is_added_later(hass, new_entry, ring):
    ring["start_errors"] = [RingError("timeout"), RingError("timeout")]
    ring["retry_gate"] = asyncio.Event()
    assert await hass.config_entries.async_setup(new_entry.entry_id)
    assert hass.states.get("camera.cam") is not None  # the rest works meanwhile
    assert hass.states.get("alarm_control_panel.alarm") is None
    ring["retry_gate"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    # setup, failed background attempt, successful one, then the reload
    assert ring["start"] == 4
    assert hass.states.get("alarm_control_panel.alarm").state == "disarmed"
    assert hass.states.get("camera.cam").state != "unavailable"


@pytest.mark.parametrize("errors", [
    [NoBaseStationError("none")], [RingError("timeout"), NoBaseStationError("none")]])
async def test_location_without_alarm_is_not_retried(hass, new_entry, ring, errors):
    ring["start_errors"] = list(errors)
    assert await hass.config_entries.async_setup(new_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ring["start"] == len(errors)
    assert new_entry.state is ConfigEntryState.LOADED


async def test_unload_cancels_background_retry(hass, new_entry, ring):
    ring["start_errors"] = [RingError("timeout")]
    ring["retry_gate"] = asyncio.Event()  # never set: the hub stays silent
    assert await hass.config_entries.async_setup(new_entry.entry_id)
    assert ring["start"] == 2 and ring["stop"] == 0
    assert await hass.config_entries.async_unload(new_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ring["start"] == 2 and ring["stop"] == 1
    assert new_entry.state is ConfigEntryState.NOT_LOADED


async def test_camera_failure_closes_alarm_connection(hass, new_entry, ring):
    ring["camera_error"] = RuntimeError("down")
    assert not await hass.config_entries.async_setup(new_entry.entry_id)
    assert new_entry.state is ConfigEntryState.SETUP_RETRY
    assert ring["start"] == ring["stop"] == 1
