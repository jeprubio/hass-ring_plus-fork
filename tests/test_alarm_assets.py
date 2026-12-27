import asyncio

import pytest

from aioring.alarm import RingAlarmConnection
from aioring.exceptions import NoBaseStationError, RingError


class SocketOpened(Exception):
    """Raised instead of connecting: asset selection succeeded."""


class FakeRing:
    def __init__(self, assets):
        self.assets = assets

    async def get_ws_ticket(self, _):
        return {"host": "h", "ticket": "t", "assets": self.assets}

    def ws_connect(self, *_, **__):
        raise SocketOpened


def _connect(assets):
    ring = FakeRing(assets)
    conn = RingAlarmConnection(ring, ring, "loc")
    try:
        asyncio.run(conn._connect_once())
    except SocketOpened:
        pass
    return conn.asset_id


# "base_station_other" is made up: we do not know the exact kind the Alarm Pro reports.
@pytest.mark.parametrize("kind", ["base_station_v1", "base_station_other"])
def test_any_base_station_kind_is_accepted(kind):
    assets = [{"kind": "beams_bridge_v1", "uuid": "bridge"}, {"kind": kind, "uuid": "hub"}]
    assert _connect(assets) == "hub"


@pytest.mark.parametrize(("assets", "kinds"), [
    ([{"kind": "floodlight_v2", "uuid": "secret-1"}, {"kind": "beams_bridge_v1", "uuid": "secret-2"}],
     "beams_bridge_v1, floodlight_v2"),
    ([{"kind": None, "uuid": "secret-1"}], "None"),
    ([], "none"),
    (None, "none"),
])
def test_missing_base_station_error_lists_kinds_only(assets, kinds):
    with pytest.raises(RingError) as err:
        _connect(assets)
    assert f"(asset kinds found: {kinds})" in str(err.value)
    assert "secret" not in str(err.value)


@pytest.mark.parametrize(("assets", "no_alarm"), [
    ([], True),
    ([{"kind": "base_station_v1", "uuid": "hub"}], False),  # it exists but does not answer
])
def test_start_tells_missing_alarm_from_silent_one(assets, no_alarm):
    async def run():
        ring = FakeRing(assets)
        conn = RingAlarmConnection(ring, ring, "loc")
        with pytest.raises(RingError) as err:
            await conn.start(timeout=0.05)
        assert isinstance(err.value, NoBaseStationError) is no_alarm
        assert conn._task is None
    asyncio.run(run())
