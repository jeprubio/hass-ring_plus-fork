import asyncio
import json
from contextlib import asynccontextmanager

import aiohttp
import pytest

from aioring.alarm import RingAlarmConnection
from aioring.exceptions import RingError

GRACE = 0.2
DEVICE_LIST = {"channel": "message", "msg": {"msg": "DeviceInfoDocGetList", "body": [
    {"general": {"v2": {"zid": "panel", "deviceType": "security-panel"}}}]}}


class FakeWs:
    """Answers the device list request, then stays open until drop() is called."""

    def __init__(self, fail_send=False, close_early=False):
        self.closed = False
        self.fail_send = fail_send
        self.close_early = close_early
        self._frames = asyncio.Queue()

    async def send_str(self, _):
        if self.fail_send:
            raise aiohttp.ClientConnectionResetError("Cannot write to closing transport")
        if self.close_early:
            return self.drop()
        self._frames.put_nowait(aiohttp.WSMessage(
            aiohttp.WSMsgType.TEXT, json.dumps(DEVICE_LIST), None))

    def drop(self, error=None):
        self._frames.put_nowait(error)

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        frame = await self._frames.get()
        if frame is None:
            raise StopAsyncIteration
        if isinstance(frame, Exception):
            raise frame
        return frame


class FakeRing:
    """Stands in for both the HTTP session and the API; `script` holds upcoming failures."""

    def __init__(self):
        self.script = []
        self.always = None
        self.attempts = 0
        self.ws = None

    async def get_ws_ticket(self, _):
        self.attempts += 1
        self.step = self.script.pop(0) if self.script else self.always
        if self.step == "ticket":
            raise RuntimeError("400, message='Bad Request'")
        return {"host": "h", "ticket": "t", "assets": [{"kind": "base_station_v1", "uuid": "a"}]}

    @asynccontextmanager
    async def ws_connect(self, *_, **__):
        self.ws = FakeWs(fail_send=self.step == "send", close_early=self.step == "close")
        try:
            yield self.ws
        finally:
            self.ws.closed = True


@pytest.fixture
def fast_retry(monkeypatch):
    monkeypatch.setattr("aioring.alarm.RETRY_DELAY", 0.01)


async def _connected():
    ring = FakeRing()
    conn = RingAlarmConnection(ring, ring, "loc", disconnect_grace=GRACE)
    await conn.start()
    states = []
    conn.add_listener(lambda: states.append(conn.connected))
    return ring, conn, states


def test_short_drop_with_failed_retries_stays_connected(fast_retry):
    async def run():
        ring, conn, states = await _connected()
        ring.script = ["ticket", "send", "ticket"]
        ring.ws.drop()
        await asyncio.sleep(GRACE * 2)
        assert ring.attempts == 5
        assert states == [True]  # only the refreshed device list, never a disconnect
        await conn.stop()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["ticket", "send", "close"])
def test_long_outage_disconnects_once_then_recovers(fast_retry, failure):
    async def run():
        ring, conn, states = await _connected()
        ring.always = failure
        ring.ws.drop()
        await asyncio.sleep(GRACE / 2)
        assert conn.connected and states == []
        await asyncio.sleep(GRACE)
        assert not conn.connected and states == [False]
        assert ring.attempts <= 7  # backing off, also when the socket closes cleanly
        ring.always = None
        await asyncio.sleep(GRACE * 4)
        assert conn.connected and states == [False, True]
        await conn.stop()
    asyncio.run(run())


def test_grace_expires_during_backoff_sleep(monkeypatch):
    monkeypatch.setattr("aioring.alarm.RETRY_DELAY", 60)

    async def run():
        ring, conn, states = await _connected()
        ring.ws.drop()
        await asyncio.sleep(GRACE * 1.5)
        assert ring.attempts == 1 and states == [False]
        await conn.stop()
    asyncio.run(run())


def test_backoff_resets_after_healthy_session(fast_retry):
    async def run():
        ring, conn, _ = await _connected()
        ring.script = ["ticket"] * 3
        ring.ws.drop()
        await asyncio.sleep(GRACE)
        assert conn.connected
        before = ring.attempts
        ring.ws.drop(ConnectionResetError("boom"))
        await asyncio.sleep(0.05)  # inherited backoff would be 0.16 s
        assert ring.attempts == before + 1
        await conn.stop()
    asyncio.run(run())


def test_stop_during_grace_does_not_notify(fast_retry):
    async def run():
        ring, conn, states = await _connected()
        ring.always = "ticket"
        ring.ws.drop()
        await asyncio.sleep(GRACE / 4)
        await conn.stop()
        await asyncio.sleep(GRACE * 1.5)
        assert states == []
    asyncio.run(run())


def test_command_on_dying_socket_raises_ring_error():
    async def run():
        conn = RingAlarmConnection(None, None, "loc")
        conn._ws = FakeWs(fail_send=True)
        with pytest.raises(RingError):
            await conn.set_mode("panel", "all")
        conn._ws.closed = True
        with pytest.raises(RingError):
            await conn.set_mode("panel", "all")
    asyncio.run(run())


def test_start_can_be_retried_after_timeout(fast_retry):
    async def run():
        ring = FakeRing()
        ring.always = "ticket"
        conn = RingAlarmConnection(ring, ring, "loc", disconnect_grace=GRACE)
        with pytest.raises(RingError):
            await conn.start(timeout=0.05)
        attempts = ring.attempts
        await asyncio.sleep(0.1)
        assert ring.attempts == attempts  # nothing left running
        ring.always = None
        await conn.start(timeout=1)
        assert conn.connected and "panel" in conn.devices
        await conn.stop()
    asyncio.run(run())
