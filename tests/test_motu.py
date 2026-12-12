"""MOTU endpoints over the fake HTTP client."""

import asyncio
import logging
import time

import pytest

import motu
from fakes import RecordingHandler
from helpers import EQ_GAIN_PATH, METER_PATH, MUTE_PATH, WAIT_TIMEOUT

NOT_MODIFIED = motu._HttpResult(304, "Not Modified")


def _ok(body: dict, etag: str = "1") -> motu._HttpResult:
    return motu._HttpResult(200, "OK", etag, body)


async def _set_in_datastore(datastore, _http) -> None:
    await datastore.set(MUTE_PATH, 1.0)


async def _refresh_datastore(datastore, http) -> None:
    """The first refresh seeds the datastore, the second one changes it."""
    http.responses = [_ok({"a": 1}), _ok({"a": 2}, "2")]
    await datastore.refresh()
    await datastore.refresh()


async def _refresh_meters(meters, http) -> None:
    """The first refresh seeds the meters, the second one changes them."""
    http.responses = [
        _ok({f"{METER_PATH}/0": [1, 2]}),
        _ok({f"{METER_PATH}/0": [3, 4]}, "2"),
    ]
    await meters.refresh()
    await meters.refresh()


@pytest.fixture
def datastore(http, recorder) -> motu.DataStore:
    ds = motu.DataStore(
        http,
        host="motu",
        port=80,
        refresh_timeout=None,
        mutate_timeout=2,
        mutate_retries=0,
        mutate_retry_interval=0,
    )
    ds.add_change_handler(recorder)
    return ds


@pytest.fixture
def meters(http, recorder) -> motu.Meters:
    ms = motu.Meters(http, host="motu", port=80, refresh_timeout=None, idle_interval=0)
    ms.add_change_handler(recorder)
    return ms


@pytest.fixture
def motu_endpoint(request, motu_datastore, motu_meters) -> motu._Endpoint:
    """The fake-server endpoint named by an indirect "datastore" or "meters"
    parameter."""
    return motu_datastore if request.param == "datastore" else motu_meters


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
    ("statuses", "expected_status", "expected_body"),
    [
        pytest.param([200], 200, {"a": 1}, id="ok"),
        pytest.param([304], 304, None, id="304"),
        pytest.param([500, 200], 200, {"a": 1}, id="retry-drops-etag"),
        pytest.param([500, 500], None, None, id="gives-up"),
    ],
)
async def test_http_client_request(
    motu_server, motu_http, statuses, expected_status, expected_body
):
    """The server answers with `statuses` in order and records the If-None-Match
    header of each attempt. The client sends ETag 5 and may retry once, and a
    retry drops the ETag. A success carries the stored data and the server's
    ETag; giving up returns None."""
    motu_server.datastore = {"a": 1}
    motu_server.statuses = list(statuses)
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    result = await motu_http.request(url, etag="5", retries=1)
    expected = None
    if expected_status is not None:
        reason = "OK" if expected_status == 200 else "Not Modified"
        expected = motu._HttpResult(
            expected_status, reason, motu_server.etag, expected_body
        )
    assert result == expected
    etags_sent = ["5"] if len(statuses) == 1 else ["5", None]
    assert motu_server.etags_sent == etags_sent


async def test_http_client_request_ends_when_closed_between_attempts(
    motu_server, motu_http, caplog
):
    """A close() after a failed attempt ends the request with None instead of
    retrying."""

    async def close_client() -> None:
        await motu_http.close()

    motu_server.statuses = [500]
    motu_server.before_response = close_client
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    with caplog.at_level(logging.INFO, logger="motu"):
        assert await motu_http.request(url) is None
    assert motu_server.requests == [("GET", "/datastore")]
    assert f"HTTP request to {url} ended; the session was closed" in caplog.messages


@pytest.mark.parametrize(
    ("retries", "gives_up_logged"),
    [
        pytest.param(0, False, id="no-retries"),
        pytest.param(2, True, id="retries"),
    ],
)
async def test_http_client_request_waits_between_retries_and_logs_giving_up(
    motu_server, motu_http, caplog, retries, gives_up_logged
):
    """Every attempt fails. The client waits retry_interval before each retry,
    and logs an error for giving up only when it retried."""
    motu_server.statuses = [500] * (retries + 1)
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    started = time.perf_counter()
    with caplog.at_level(logging.WARNING, logger="motu"):
        result = await motu_http.request(url, retries=retries, retry_interval=0.05)
    assert result is None
    assert len(motu_server.requests) == retries + 1
    assert time.perf_counter() - started >= 0.05 * retries * 0.9
    assert (f"Maximum retries reached for {url}" in caplog.messages) is gives_up_logged


@pytest.mark.parametrize(
    ("motu_endpoint", "stored", "expected"),
    [
        pytest.param("datastore", {MUTE_PATH: 1.0}, {MUTE_PATH: 1.0}, id="datastore"),
        pytest.param(
            "meters",
            {f"{METER_PATH}/0": [1, 2]},
            {f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/peaks": [1, 2]},
            id="meters",
        ),
    ],
    indirect=["motu_endpoint"],
)
async def test_fake_motu_server_refresh_returns_the_stored_data(
    motu_server, motu_endpoint, stored, expected
):
    getattr(motu_server, motu_endpoint.base_path).update(stored)
    assert await motu_endpoint.refresh() == expected
    assert motu_endpoint.data == expected


@pytest.mark.parametrize(
    "change_during_long_poll",
    [
        pytest.param(False, id="unchanged-times-out"),
        pytest.param(True, id="changed-while-waiting"),
    ],
)
@pytest.mark.parametrize(
    ("motu_endpoint", "before", "after", "expected"),
    [
        pytest.param(
            "datastore",
            {MUTE_PATH: 0.0},
            {MUTE_PATH: 1.0},
            {MUTE_PATH: 1.0},
            id="datastore",
        ),
        pytest.param(
            "meters",
            {f"{METER_PATH}/0": [0, 0]},
            {f"{METER_PATH}/0": [1, 2]},
            {f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/peaks": [1, 2]},
            id="meters",
        ),
    ],
    indirect=["motu_endpoint"],
)
async def test_fake_motu_server_long_poll(
    motu_server, motu_endpoint, before, after, expected, change_during_long_poll
):
    """A refresh with the current ETag waits. It returns None when nothing
    changes before the long-poll timeout, and the change when one arrives."""
    motu_server.long_poll_timeout = 0.05
    getattr(motu_server, motu_endpoint.base_path).update(before)
    await motu_endpoint.refresh()

    async def change() -> None:
        await asyncio.sleep(0.01)
        await motu_server.change(motu_endpoint.base_path, after)

    task = asyncio.create_task(change()) if change_during_long_poll else None
    diff = await motu_endpoint.refresh()
    if task is not None:
        await task
    assert diff == (expected if change_during_long_poll else None)


async def test_fake_motu_server_write_is_stored(motu_server, motu_datastore):
    assert await motu_datastore.set(MUTE_PATH, 1.0) == 1.0
    assert motu_server.datastore == {MUTE_PATH: 1.0}


@pytest.mark.parametrize(
    ("statuses", "cancel", "ending"),
    [
        pytest.param([], True, asyncio.CancelledError, id="canceled"),
        pytest.param([500], False, motu.MotuRefreshError, id="request-failed"),
    ],
)
async def test_poll_ends_only_with_an_exception(
    motu_server, motu_datastore, caplog, statuses, cancel, ending
):
    """A failed request ends the poll in one attempt, without an error of its
    own, and a canceled poll ends canceled. Either way the poll logs that it
    stopped."""
    caplog.set_level(logging.INFO, logger="motu")
    motu_server.statuses = list(statuses)
    poll = asyncio.create_task(motu_datastore.poll())
    await asyncio.sleep(0)
    if cancel:
        poll.cancel()
    with pytest.raises(ending):
        async with asyncio.timeout(WAIT_TIMEOUT):
            await poll
    assert caplog.messages[-1] == (
        f"Stopped polling MOTU datastore ({motu_server.host}:{motu_server.port})"
    )
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


# ---------------------------------------------------------------------------
# Change handlers
# ---------------------------------------------------------------------------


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
            "retry_interval": 0,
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
    """The first refresh seeds the local copy without notifying anyone."""
    http.responses = [
        _ok({"a": 1, "b": 2}, "1"),
        _ok({"b": 3}, "2"),
        NOT_MODIFIED,
    ]
    assert await datastore.refresh() == {"a": 1, "b": 2}
    assert recorder.changes == []
    assert await datastore.refresh() == {"b": 3}
    assert await datastore.refresh() is None
    assert [r["etag"] for r in http.requests] == [None, "1", "2"]
    assert datastore.data == {"a": 1, "b": 3}
    assert recorder.changes == [({"b": 3}, "datastore", None)]


async def test_datastore_refresh_after_an_outage_notifies_only_the_changes(
    datastore, http, recorder
):
    """A failed refresh drops the ETag, so the next one fetches the full state,
    and only what differs from the local copy is passed on."""
    http.responses = [
        _ok({"a": 1, "b": 2}, "1"),
        None,
        _ok({"a": 1, "b": 3, "c": 4}, "5"),
    ]
    await datastore.refresh()
    with pytest.raises(motu.MotuRefreshError):
        await datastore.refresh()
    assert await datastore.refresh() == {"b": 3, "c": 4}
    assert [r["etag"] for r in http.requests] == [None, "1", None]
    assert datastore.data == {"a": 1, "b": 3, "c": 4}
    assert recorder.changes == [({"b": 3, "c": 4}, "datastore", None)]


async def test_datastore_refresh_failure_raises_and_drops_the_etag(datastore, http):
    http.responses = [_ok({"a": 1}, "1"), None]
    await datastore.refresh()
    with pytest.raises(motu.MotuRefreshError):
        await datastore.refresh()
    assert datastore.etag is None
    assert [r["retries"] for r in http.requests] == [0, 0]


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


async def test_meters_refresh_adds_peaks_and_notifies_after_the_first(
    meters, http, recorder
):
    """The first refresh seeds the meters, with their peaks, without notifying."""
    http.responses = [
        _ok({f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [3, 0]}),
        _ok({f"{METER_PATH}/1": [3, 5]}, "2"),
    ]
    assert await meters.refresh() == {
        f"{METER_PATH}/0": [1, 2],
        f"{METER_PATH}/1": [3, 0],
        f"{METER_PATH}/peaks": [3, 2],
    }
    assert meters.current_index == 0
    assert http.requests[0]["params"] == {
        "meters": METER_PATH,
        "client": meters.client_id,
    }
    assert recorder.changes == []
    diff = await meters.refresh()
    assert diff == {f"{METER_PATH}/1": [3, 5], f"{METER_PATH}/peaks": [3, 5]}
    assert meters.current_index == 1
    assert recorder.changes == [(diff, "meters", None)]
