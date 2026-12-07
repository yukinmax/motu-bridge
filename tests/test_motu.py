"""MOTU endpoints over the fake HTTP client."""

import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import motu
from fakes import RecordingHandler
from helpers import EQ_GAIN_PATH, METER_PATH, MUTE_PATH

NOT_MODIFIED = motu._HttpResult(304, "Not Modified")


def _ok(body: dict, etag: str = "1") -> motu._HttpResult:
    return motu._HttpResult(200, "OK", etag, body)


@pytest.fixture
def datastore(http, recorder) -> motu.DataStore:
    ds = motu.DataStore(
        http,
        host="motu",
        port=80,
        refresh_timeout=None,
        refresh_retries=None,
        mutate_timeout=2,
        mutate_retries=0,
    )
    ds.add_change_handler(recorder)
    return ds


@pytest.fixture
def meters(http, recorder) -> motu.Meters:
    ms = motu.Meters(
        http, host="motu", port=80, refresh_timeout=None, refresh_retries=None
    )
    ms.add_change_handler(recorder)
    return ms


# ---------------------------------------------------------------------------
# dict_diff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "diff"),
    [
        pytest.param(
            {"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4}, {"b": 3, "c": 4}, id="changed"
        ),
        pytest.param({"a": 1, "b": 2}, {"a": 1}, {}, id="unchanged"),
        pytest.param({}, {"a": 1}, {"a": 1}, id="new"),
    ],
)
def test_dict_diff(old, new, diff):
    assert motu.dict_diff(old, new) == diff


# ---------------------------------------------------------------------------
# HTTPClient, over a local aiohttp server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statuses", "result", "etags_sent"),
    [
        pytest.param([200], _ok({"a": 1}, "7"), ["5"], id="ok"),
        pytest.param(
            [304], motu._HttpResult(304, "Not Modified", "7"), ["5"], id="304"
        ),
        pytest.param(
            [500, 200], _ok({"a": 1}, "7"), ["5", None], id="retry-drops-etag"
        ),
        pytest.param([500, 500], None, ["5", None], id="gives-up"),
    ],
)
async def test_http_client_request(statuses, result, etags_sent):
    """The server answers with `statuses` in order and records the If-None-Match
    header of each attempt. The client sends ETag 5 and may retry once."""
    seen = []

    async def handler(request):
        seen.append(request.headers.get("If-None-Match"))
        status = statuses[len(seen) - 1]
        if status == 200:
            return web.json_response({"a": 1}, headers={"ETag": "7"})
        return web.Response(status=status, headers={"ETag": "7"})

    app = web.Application()
    app.router.add_get("/datastore", handler)
    http = motu.HTTPClient(retry_interval=0, connector_limit=1)
    async with TestServer(app) as server:
        await http.start()
        try:
            url = str(server.make_url("/datastore"))
            assert await http.request(url, etag="5", retries=1) == result
        finally:
            await http.close()
    assert seen == etags_sent


async def test_http_client_request_ends_when_closed_between_attempts(caplog):
    """A close() after a failed attempt ends the request with None instead of
    retrying."""
    attempts = 0

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        await http.close()
        return web.Response(status=500)

    app = web.Application()
    app.router.add_get("/datastore", handler)
    http = motu.HTTPClient(retry_interval=0, connector_limit=1)
    async with TestServer(app) as server:
        await http.start()
        url = str(server.make_url("/datastore"))
        with caplog.at_level(logging.INFO, logger="motu"):
            assert await http.request(url) is None
    assert attempts == 1
    assert f"HTTP request to {url} ended; the session was closed" in caplog.messages


# ---------------------------------------------------------------------------
# Change handlers
# ---------------------------------------------------------------------------


async def _set_in_datastore(datastore, _http) -> None:
    await datastore.set(MUTE_PATH, 1.0)


async def _refresh_datastore(datastore, http) -> None:
    http.responses = [_ok({"a": 1})]
    await datastore.refresh()


async def _refresh_meters(meters, http) -> None:
    http.responses = [_ok({f"{METER_PATH}/0": [1, 2]})]
    await meters.refresh()


@pytest.mark.parametrize(
    ("source", "change", "feed"),
    [
        pytest.param("datastore", _set_in_datastore, "datastore", id="datastore-set"),
        pytest.param(
            "datastore", _refresh_datastore, "datastore", id="datastore-refresh"
        ),
        pytest.param("meters", _refresh_meters, "meters", id="meters-refresh"),
    ],
)
async def test_a_second_change_handler_gets_the_change(
    request, http, recorder, source, change, feed
):
    second = RecordingHandler()
    endpoint = request.getfixturevalue(source)
    endpoint.add_change_handler(second)
    await change(endpoint, http)
    assert [c[1] for c in recorder.changes] == [feed]
    assert second.changes == recorder.changes


# ---------------------------------------------------------------------------
# DataStore
# ---------------------------------------------------------------------------


async def test_datastore_set_patches_and_notifies(datastore, http, recorder):
    assert await datastore.set(MUTE_PATH, 1.0, origin="7") == 1.0
    assert http.requests == [
        {
            "url": "http://motu:80/datastore",
            "params": {"client": datastore.client_id},
            "method": "PATCH",
            "data": f'json={{"{MUTE_PATH}": 1.0}}'.encode(),
            "retries": 0,
            "attempt_timeout": 2,
        }
    ]
    assert datastore.data == {MUTE_PATH: 1.0}
    assert recorder.changes == [({MUTE_PATH: 1.0}, "datastore", "7")]


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        pytest.param(0.1, 0.1, id="float32-rounds-back"),
        pytest.param(27.000161, 27.00016, id="float32-step"),
        pytest.param(0.562341, 0.562341, id="level"),
        pytest.param(3.981072, 3.981072, id="level-max"),
        pytest.param(4e-7, 0.0, id="below-resolution"),
        pytest.param(-1, -1, id="int-unchanged"),
        pytest.param(True, True, id="bool-unchanged"),
        pytest.param("1:0", "1:0", id="string-unchanged"),
        pytest.param(1e39, 1e39, id="beyond-float32"),
    ],
)
def test_device_value(value, stored):
    assert motu.device_value(value) == stored
    assert type(motu.device_value(value)) is type(stored)


async def test_datastore_set_stores_the_device_value(datastore, http, recorder):
    """The write, the local copy and the change carry what the MOTU stores."""
    assert await datastore.set(EQ_GAIN_PATH, 27.000161, origin="7") == 27.00016
    assert http.requests[0]["data"] == f'json={{"{EQ_GAIN_PATH}": 27.00016}}'.encode()
    assert datastore.data == {EQ_GAIN_PATH: 27.00016}
    assert recorder.changes == [({EQ_GAIN_PATH: 27.00016}, "datastore", "7")]


async def test_datastore_set_rejected(datastore, http, recorder):
    http.responses = [None]
    assert await datastore.set(MUTE_PATH, 1.0) is None
    assert datastore.data == {}
    assert recorder.changes == []


async def test_datastore_refresh_diffs_and_sends_etags(datastore, http, recorder):
    http.responses = [
        _ok({"a": 1, "b": 2}, "1"),
        _ok({"a": 1, "b": 3}, "2"),
        NOT_MODIFIED,
    ]
    assert await datastore.refresh(handle_changes=False) == {"a": 1, "b": 2}
    assert await datastore.refresh(diff_check=True) == {"b": 3}
    assert await datastore.refresh() is None
    assert [r["etag"] for r in http.requests] == [None, "1", "2"]
    assert datastore.data == {"a": 1, "b": 3}
    assert recorder.changes == [({"b": 3}, "datastore", None)]


async def test_datastore_refresh_failure_drops_the_etag(datastore, http):
    http.responses = [_ok({"a": 1}, "1"), None]
    await datastore.refresh()
    assert await datastore.refresh() is None
    assert datastore.etag is None


# ---------------------------------------------------------------------------
# Meters
# ---------------------------------------------------------------------------


def test_meters_peaks_and_previous_levels(meters):
    """Peaks are each channel's maximum over the level slots. current_index
    follows the slot in the latest diff; previous_levels is the slot before it."""
    meters.data = {f"{METER_PATH}/0": [1, 9, 0], f"{METER_PATH}/1": [5, 2, 0]}
    assert meters._update_peaks() == {f"{METER_PATH}/peaks": [5, 9, 0]}
    assert meters.previous_levels is None
    meters._set_current_index({f"{METER_PATH}/peaks": [], f"{METER_PATH}/1": [5, 2, 0]})
    assert meters.current_index == 1
    assert meters.previous_levels == [1, 9, 0]


def test_meters_previous_levels_wrap(meters):
    meters.data = {f"{METER_PATH}/{motu.METER_SLOTS - 1}": [7]}
    meters.current_index = 0
    assert meters.previous_levels == [7]


@pytest.mark.parametrize(
    ("data", "idle"),
    [
        pytest.param({}, False, id="no-peaks"),
        pytest.param({f"{METER_PATH}/peaks": []}, False, id="empty"),
        pytest.param({f"{METER_PATH}/peaks": [0, 0]}, True, id="silent"),
        pytest.param({f"{METER_PATH}/peaks": [0, 3]}, False, id="signal"),
    ],
)
def test_meters_idle(meters, data, idle):
    meters.data = data
    assert meters.idle is idle


async def test_meters_refresh_adds_peaks_and_notifies(meters, http, recorder):
    http.responses = [_ok({f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [3, 0]})]
    diff = await meters.refresh()
    assert diff == {
        f"{METER_PATH}/0": [1, 2],
        f"{METER_PATH}/1": [3, 0],
        f"{METER_PATH}/peaks": [3, 2],
    }
    assert meters.current_index == 0
    assert http.requests[0]["params"] == {
        "meters": METER_PATH,
        "client": meters.client_id,
    }
    assert recorder.changes == [(diff, "meters", None)]
