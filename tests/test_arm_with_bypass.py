"""Runs only where Home Assistant is available: pip install pytest-homeassistant-custom-component."""
import json
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol  # noqa: E402
from aioring import RingAlarmConnection, RingError  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import service  # noqa: E402
from homeassistant.util.yaml import load_yaml_dict  # noqa: E402
from test_integration_reload import entry, new_entry, ring  # noqa: E402, F401

PANEL = "alarm_control_panel.alarm"
SENSORS = {
    "door": {"deviceType": "sensor.contact", "name": "Door", "faulted": True},
    "garage": {"deviceType": "sensor.tilt", "faulted": True},  # no name
    "window": {"deviceType": "sensor.contact", "name": "Window", "faulted": False},
    "motion": {"deviceType": "sensor.motion", "name": "Motion", "faulted": True},
}


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def set_mode(self, zid, mode, bypass=None):
        calls.append((zid, mode, bypass))

    monkeypatch.setattr(RingAlarmConnection, "set_mode", set_mode)
    return calls


async def arm(hass, mode="away"):
    result = await hass.services.async_call(
        "ring_plus", "arm_with_bypass", {"entity_id": PANEL, "mode": mode},
        blocking=True, return_response=True)
    return result[PANEL]


@pytest.mark.parametrize(("mode", "ring_mode"), [("away", "all"), ("home", "some")])
async def test_bypasses_only_open_doors_and_windows(hass, entry, sent, mode, ring_mode):  # noqa: F811
    entry.runtime_data.alarms["loc"].devices.update(SENSORS)
    assert await arm(hass, mode) == {"bypassed": ["Door", "garage"]}
    assert sent == [("panel", ring_mode, ["door", "garage"])]


async def test_arms_normally_when_everything_is_closed(hass, entry, sent):  # noqa: F811
    assert await arm(hass) == {"bypassed": []}
    assert sent == [("panel", "all", [])]


async def test_normal_arming_never_bypasses(hass, entry, sent):  # noqa: F811
    entry.runtime_data.alarms["loc"].devices.update(SENSORS)
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": PANEL}, blocking=True)
    assert sent == [("panel", "all", None)]


async def test_errors_and_bad_modes_are_reported(hass, entry, monkeypatch):  # noqa: F811
    async def fail(self, *_):
        raise RingError("not connected")

    monkeypatch.setattr(RingAlarmConnection, "set_mode", fail)
    with pytest.raises(HomeAssistantError, match="not connected"):
        await arm(hass)
    with pytest.raises(vol.Invalid):
        await arm(hass, "disarm")


def test_action_description_is_valid_and_translated():
    folder = Path(__file__).parents[1] / "custom_components" / "ring_plus"
    described = service._SERVICES_SCHEMA(load_yaml_dict(str(folder / "services.yaml")))
    options = described["arm_with_bypass"]["fields"]["mode"]["selector"]["select"]["options"]
    assert options == ["home", "away"]
    for name in ("strings.json", "translations/en.json"):
        texts = json.loads((folder / name).read_text())
        assert set(texts["services"]["arm_with_bypass"]["fields"]) == {"mode"}
        assert set(texts["selector"]["arm_mode"]["options"]) == set(options)
