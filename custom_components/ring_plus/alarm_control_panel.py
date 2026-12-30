"""Ring Alarm panel."""
from __future__ import annotations

import voluptuous as vol
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity, AlarmControlPanelEntityFeature, AlarmControlPanelState)

from aioring import RingError
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform

from .entity import RingAlarmEntity

MODE_STATE = {"none": AlarmControlPanelState.DISARMED, "some": AlarmControlPanelState.ARMED_HOME,
              "all": AlarmControlPanelState.ARMED_AWAY}
ARM_MODES = {"home": "some", "away": "all"}
# Door and window sensors only: an active motion sensor must keep protecting the house.
BYPASSABLE = {"sensor.contact", "sensor.tilt", "sensor.zone"}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        RingAlarmPanel(conn, dev["zid"]) for conn, dev in entry.runtime_data.alarm_devices()
        if dev.get("deviceType") == "security-panel")
    entity_platform.async_get_current_platform().async_register_entity_service(
        "arm_with_bypass", {vol.Required("mode"): vol.In(ARM_MODES)},
        "async_arm_with_bypass", supports_response=SupportsResponse.OPTIONAL)


class RingAlarmPanel(RingAlarmEntity, AlarmControlPanelEntity):
    _attr_name = None
    _attr_code_arm_required = False
    _attr_supported_features = (AlarmControlPanelEntityFeature.ARM_HOME
                                | AlarmControlPanelEntityFeature.ARM_AWAY
                                | AlarmControlPanelEntityFeature.TRIGGER)

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        dev = self.device
        alarm = (dev.get("alarmInfo") or {}).get("state") or ""
        if alarm == "entry-delay":
            return AlarmControlPanelState.PENDING
        if alarm.endswith("-alarm") or alarm.startswith("panic"):
            return AlarmControlPanelState.TRIGGERED
        # A siren sounded on demand (alarm_trigger / siren entity) sets no alarmInfo.
        if (dev.get("siren") or {}).get("state") == "on":
            return AlarmControlPanelState.TRIGGERED
        if dev.get("transitionDelayEndTimestamp"):
            return (AlarmControlPanelState.PENDING if dev.get("mode") == "none"
                    else AlarmControlPanelState.ARMING)
        return MODE_STATE.get(dev.get("mode"))

    @property
    def extra_state_attributes(self):
        dev = self.device
        modes = dev.get("modes") or {}
        return {
            "siren": (dev.get("siren") or {}).get("state"),
            "bypassed_devices": len(dev.get("bypasses") or []),
            "entry_delay_home": (modes.get("some") or {}).get("entryDelay"),
            "entry_delay_away": (modes.get("all") or {}).get("entryDelay"),
            "exit_delay_home": (modes.get("some") or {}).get("transitionDelay"),
            "exit_delay_away": (modes.get("all") or {}).get("transitionDelay"),
        }

    async def _run(self, coro) -> None:
        try:
            await coro
        except RingError as err:
            raise HomeAssistantError(f"Ring Alarm command failed: {err}") from err

    async def async_alarm_disarm(self, code=None):
        await self._run(self._conn.set_mode(self._zid, "none"))

    async def async_alarm_arm_home(self, code=None):
        await self._run(self._conn.set_mode(self._zid, "some"))

    async def async_alarm_arm_away(self, code=None):
        await self._run(self._conn.set_mode(self._zid, "all"))

    async def async_arm_with_bypass(self, mode: str) -> dict[str, list[str]]:
        """Arm and leave the doors and windows that are open now unprotected."""
        is_open = {zid: dev.get("name") or zid for zid, dev in self._conn.devices.items()
                   if dev.get("deviceType") in BYPASSABLE and dev.get("faulted")}
        await self._run(self._conn.set_mode(self._zid, ARM_MODES[mode], list(is_open)))
        return {"bypassed": list(is_open.values())}

    async def async_alarm_trigger(self, code=None):
        """Sound the Ring Alarm siren (same as "Sound siren" in the Ring app)."""
        await self._run(self._conn.sound_siren(self._zid))
