"""Ring Alarm websocket connection (plain WebSocket, as in ring-client-api).

GET clap/tickets -> wss://{host}/ws?authcode={ticket}&ack=false. Frames are JSON
envelopes {"channel": ..., "msg": {...}}; we send channel "message".
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

import aiohttp

from .api import RingApi
from .devices import flatten_doc
from .exceptions import NoBaseStationError, RingError

_LOGGER = logging.getLogger(__name__)

RETRY_DELAY = 1  # seconds, doubled after each attempt until device data arrives
MAX_RETRY_DELAY = 300
# Only report a disconnect when we have not recovered within this many seconds.
DISCONNECT_GRACE = 60

UpdateCallback = Callable[[], None]
# (zid, impulse_type, data), e.g. ("panel-zid", "security-panel.not-ready", {"devices": [...]})
ImpulseCallback = Callable[[str, str, dict[str, Any]], None]


class RingAlarmConnection:
    def __init__(self, session: aiohttp.ClientSession, api: RingApi, location_id: str,
                 disconnect_grace: float = DISCONNECT_GRACE) -> None:
        self._session = session
        self._api = api
        self.location_id = location_id
        self.devices: dict[str, dict[str, Any]] = {}  # zid -> flattened state
        self.asset_id: str | None = None
        self.connected = False  # stays True during short drops, see DISCONNECT_GRACE
        self._disconnect_grace = disconnect_grace
        self._disconnect_timer: asyncio.TimerHandle | None = None
        self._retry_delay = RETRY_DELAY
        self._listeners: list[UpdateCallback] = []
        self._impulse_listeners: list[ImpulseCallback] = []
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task | None = None
        self._seq = 1
        self._ready = asyncio.Event()
        self._last_error: Exception | None = None

    def add_listener(self, cb: UpdateCallback) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    def add_impulse_listener(self, cb: ImpulseCallback) -> Callable[[], None]:
        """Listen for one-off device events (impulses) such as a blocked arm attempt."""
        self._impulse_listeners.append(cb)
        return lambda: self._impulse_listeners.remove(cb)

    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    async def start(self, timeout: float = 20) -> None:
        """Connect and wait for the first device list.

        Raises NoBaseStationError if there is no alarm here, RingError if it did not answer.
        May be called again after a failure.
        """
        self._last_error = None
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError as err:
            await self.stop()
            if isinstance(self._last_error, NoBaseStationError):
                raise self._last_error from err
            raise RingError("Timed out waiting for Ring Alarm device list") from err

    async def stop(self) -> None:
        self._cancel_disconnect_timer()
        if self._task:
            self._task.cancel()
            self._task = None
        if self._ws and not self._ws.closed:
            await self._ws.close()

    def _cancel_disconnect_timer(self) -> None:
        if self._disconnect_timer:
            self._disconnect_timer.cancel()
            self._disconnect_timer = None

    def _mark_connected(self) -> None:
        """Device data arrived, so the connection really works (an open socket is not enough)."""
        self._cancel_disconnect_timer()
        self._retry_delay = RETRY_DELAY
        self.connected = True

    def _mark_disconnected(self) -> None:
        self._disconnect_timer = None
        self.connected = False
        self._notify()

    async def _run(self) -> None:
        while True:
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._last_error = err
                _LOGGER.warning("Ring alarm connection failed: %s", err)
            # One timer per outage: failed retries must not extend the grace period.
            if self.connected and not self._disconnect_timer:
                self._disconnect_timer = asyncio.get_running_loop().call_later(
                    self._disconnect_grace, self._mark_disconnected)
            delay = self._retry_delay
            self._retry_delay = min(delay * 2, MAX_RETRY_DELAY)
            await asyncio.sleep(delay)

    async def _connect_once(self) -> None:
        ticket = await self._api.get_ws_ticket(self.location_id)
        found = ticket.get("assets") or []
        # Match by prefix, as ring-client-api does: other models use a different suffix than "_v1".
        assets = [a for a in found if (a.get("kind") or "").startswith("base_station")]
        if not assets:
            kinds = ", ".join(sorted({str(a.get("kind")) for a in found})) or "none"
            raise NoBaseStationError(
                f"No Ring Alarm base station at this location (asset kinds found: {kinds})")
        self._last_error = None
        self.asset_id = assets[0]["uuid"]
        url = f"wss://{ticket['host']}/ws?authcode={ticket['ticket']}&ack=false"
        async with self._session.ws_connect(url, heartbeat=30) as ws:
            self._ws = ws
            await self._send({"msg": "DeviceInfoDocGetList", "dst": self.asset_id})
            async for frame in ws:
                if frame.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    envelope = json.loads(frame.data)
                except ValueError:
                    continue
                if self._handle(envelope.get("channel"), envelope.get("msg")):
                    break  # hub disconnected; reconnect

    def _handle(self, channel: str | None, msg: Any) -> bool:
        """Process a message. Returns True if we should reconnect."""
        if not isinstance(msg, dict):
            return False
        if msg.get("datatype") == "HubDisconnectionEventType":
            return True
        if msg.get("msg") == "DeviceInfoDocGetList" or (
                channel == "DataUpdate" and msg.get("datatype") == "DeviceInfoDocType"):
            impulses = []
            for doc in msg.get("body") or []:
                state = flatten_doc(doc)
                if zid := state.get("zid"):
                    self.devices.setdefault(zid, {}).update(state)
                    if channel == "DataUpdate":
                        impulses += [(zid, i["impulseType"], i.get("data") or {})
                                     for i in (doc.get("impulse") or {}).get("v1") or []
                                     if isinstance(i, dict) and i.get("impulseType")]
            self._mark_connected()
            self._ready.set()
            self._notify()
            for impulse in impulses:
                for cb in list(self._impulse_listeners):
                    cb(*impulse)
        return False

    async def _send(self, message: dict[str, Any]) -> None:
        if not self._ws or self._ws.closed:
            raise RingError("Ring Alarm websocket not connected")
        message["seq"] = self._seq
        self._seq += 1
        try:
            await self._ws.send_str(json.dumps({"channel": "message", "msg": message}))
        except (aiohttp.ClientError, ConnectionError) as err:
            raise RingError(f"Ring Alarm websocket send failed: {err}") from err

    async def _command(self, zid: str, command_type: str, data: dict | None = None) -> None:
        # ring-client-api always sends a data object (default {}); the hub may ignore
        # commands without one, so never omit it.
        body: dict[str, Any] = {"commandType": command_type, "data": data or {}}
        await self._send({
            "msg": "DeviceInfoSet", "datatype": "DeviceInfoSetType", "dst": self.asset_id,
            "body": [{"zid": zid, "command": {"v1": [body]}}],
        })

    async def set_mode(self, panel_zid: str, mode: str, bypass: list[str] | None = None) -> None:
        """mode: 'none' (disarm), 'some' (home), 'all' (away)."""
        await self._command(panel_zid, "security-panel.switch-mode",
                            {"mode": mode, "bypass": bypass or []})

    async def sound_siren(self, panel_zid: str) -> None:
        await self._command(panel_zid, "security-panel.sound-siren")

    async def silence_siren(self, panel_zid: str) -> None:
        await self._command(panel_zid, "security-panel.silence-siren")
