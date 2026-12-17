"""REST API routes through Quart's test client, over the fake store."""

import json
import math
from dataclasses import dataclass

import pytest
from prometheus_client import REGISTRY

import api
from helpers import (
    CHAN1_MUTE_PATH,
    EQ_GAIN_PATH,
    ERR_SCALES,
    FORMAT_PATH,
    MUTE_PATH,
    PEAK_PATH,
    SEND_PATH,
    UNKNOWN_MUTE_PATH,
    err_no_such_path,
)

MOTU_URL = "/api/v1/motu"
MIX_URL = f"{MOTU_URL}/mix"

AUX1_SEND_PATH = "mix/chan/0/matrix/aux/1/send"
THRESHOLD_PATH = "mix/chan/0/gate/threshold"
OVERRIDE_PATH = "mix/monitor/0/override"
TALKBACK_DIM_PATH = "mix/talkback/dim"
EQ_GAIN_SPEC_PATH = "mix/ctrls/eq/mid1/gain"

MUTE_URL = f"{MOTU_URL}/{MUTE_PATH}"
SEND_URL = f"{MOTU_URL}/{SEND_PATH}"
AUX1_SEND_URL = f"{MOTU_URL}/{AUX1_SEND_PATH}"
EQ_GAIN_URL = f"{MOTU_URL}/{EQ_GAIN_PATH}"
PEAK_URL = f"{MOTU_URL}/{PEAK_PATH}"
FORMAT_URL = f"{MOTU_URL}/{FORMAT_PATH}"
THRESHOLD_URL = f"{MOTU_URL}/{THRESHOLD_PATH}"
OVERRIDE_URL = f"{MOTU_URL}/{OVERRIDE_PATH}"
TALKBACK_DIM_URL = f"{MOTU_URL}/{TALKBACK_DIM_PATH}"
CHAN1_MUTE_URL = f"{MOTU_URL}/{CHAN1_MUTE_PATH}"
UNKNOWN_MUTE_URL = f"{MOTU_URL}/{UNKNOWN_MUTE_PATH}"
EQ_GAIN_SPEC_URL = f"{MOTU_URL}/{EQ_GAIN_SPEC_PATH}"

ERR_NOT_FOUND = "The requested URL was not found on the server."
ERR_NOT_AN_OBJECT = (
    "Request body must be a JSON object (Content-Type: application/json)"
)
ERR_NOT_FINITE = "'value' must be a finite number"
ERR_NOT_A_BOOL = "'value' must be true or false"
ERR_NO_SCALE = "has no 'scale' option"
ERR_NOT_ON_OFF = "is not an on/off control"
ERR_NOT_LOADED = "MOTU data has not been loaded yet"
ERR_NOT_A_CHOICE = "'value' must be one of: 0 (RMS), 1 (Peak)"


@dataclass(frozen=True)
class Raw:
    """A request body sent as is, for JSON that json= can't produce."""

    data: str
    content_type: str | None = "application/json"


@pytest.fixture
def store(store, monkeypatch):
    """The fake store behind the app's datastore, so no request reaches a MOTU."""
    monkeypatch.setattr(api.motu_ds, "data", store.data)
    monkeypatch.setattr(api.motu_ds, "set", store.set)
    return store


@pytest.fixture
def client(store):  # noqa: ARG001
    return api.app.test_client()


def _http_requests(method: str, path: str, status: int) -> float:
    """The http_requests_total count for these labels, 0 if there is none yet."""
    labels = {"method": method, "path": path, "status": str(status)}
    return REGISTRY.get_sample_value("http_requests_total", labels) or 0.0


def _path(url: str) -> str:
    """The datastore path of a mixer URL."""
    return url.removeprefix(f"{MOTU_URL}/").split("?")[0]


def _reject_constant(constant: str):
    """NaN and Infinity are not JSON, so the API must send null instead."""
    raise ValueError(f"{constant} is not JSON")


async def request(client, method: str, url: str, body=None) -> tuple[int, dict]:
    """Status and strictly parsed JSON body; errors must be {"error": message}."""
    if isinstance(body, Raw):
        headers = {"Content-Type": body.content_type} if body.content_type else {}
        kwargs = {"data": body.data, "headers": headers}
    else:
        kwargs = {} if body is None else {"json": body}
    response = await client.open(url, method=method, **kwargs)
    assert response.mimetype == "application/json"
    data = json.loads(await response.get_data(), parse_constant=_reject_constant)
    if response.status_code >= 400:
        assert set(data) == {"error"}
    return response.status_code, data


# ---------------------------------------------------------------------------
# Success
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "response"),
    [
        pytest.param(MUTE_URL, {"value": False}, id="bool"),
        # A trailing slash in the URL is ignored.
        pytest.param(f"{MUTE_URL}/", {"value": False}, id="bool-trailing-slash"),
        pytest.param(PEAK_URL, {"value": 0}, id="enum"),
        pytest.param(EQ_GAIN_URL, {"value": -0.14, "unit": "dB"}, id="number"),
        pytest.param(
            OVERRIDE_URL,
            {"value": 1024.0, "unit": None},
            id="no-unit",
        ),
        pytest.param(FORMAT_URL, {"value": "1:0"}, id="read-only"),
        pytest.param(EQ_GAIN_SPEC_URL, {"value": "real:0:-20:20:dB"}, id="spec"),
        pytest.param(SEND_URL, {"value": 1.0, "scale": "linear"}, id="level"),
        pytest.param(f"{SEND_URL}?scale=db", {"value": 0.0, "scale": "db"}, id="db"),
        # The panel fader puts 0 dB at 750.
        pytest.param(
            f"{SEND_URL}?scale=fader", {"value": 750, "scale": "fader"}, id="fader"
        ),
        pytest.param(
            f"{AUX1_SEND_URL}?scale=db",
            {"value": None, "scale": "db"},
            id="db-silence-null",
        ),
        pytest.param(
            f"{TALKBACK_DIM_URL}?scale=db",
            {"value": 20 * math.log10(0.5), "scale": "db"},
            id="talkback-db",
        ),
        pytest.param(
            f"{SEND_URL}?format=db", {"value": 1.0, "scale": "linear"}, id="other-query"
        ),
    ],
)
async def test_get(client, url, response):
    assert await request(client, "GET", url) == (200, response)


@pytest.mark.parametrize(
    ("url", "body", "response", "stored"),
    [
        pytest.param(MUTE_URL, {"value": True}, {"value": True}, 1.0, id="bool"),
        pytest.param(
            MUTE_URL, {"value": True, "x": 1}, {"value": True}, 1.0, id="extra-key"
        ),
        pytest.param(PEAK_URL, {"value": 1}, {"value": 1}, 1.0, id="enum"),
        pytest.param(
            EQ_GAIN_URL,
            {"value": -20},
            {"value": -20.0, "unit": "dB"},
            -20,
            id="number",
        ),
        pytest.param(
            SEND_URL,
            {"value": 0.25},
            {"value": 0.25, "scale": "linear"},
            0.25,
            id="level",
        ),
        pytest.param(
            SEND_URL,
            {"value": -20, "scale": "db"},
            {"value": -20.0, "scale": "db"},
            0.1,
            id="db",
        ),
        pytest.param(
            SEND_URL,
            {"value": None, "scale": "db"},
            {"value": None, "scale": "db"},
            0.0,
            id="db-null-silence",
        ),
        pytest.param(
            f"{SEND_URL}?scale=fader",
            {"value": 12, "scale": "db"},
            {"value": 1000, "scale": "fader"},
            round(10**0.6, 6),
            id="response-scale",
        ),
        pytest.param(
            f"{SEND_URL}?scale=db",
            {"value": 1.0},
            {"value": 0.0, "scale": "db"},
            1.0,
            id="response-scale-only",
        ),
        pytest.param(
            SEND_URL,
            {"value": 0.5, "format": "db"},
            {"value": 0.5, "scale": "linear"},
            0.5,
            id="other-key",
        ),
        pytest.param(
            THRESHOLD_URL,
            {"value": 2},
            {"value": 1.0, "scale": "linear"},
            1.0,
            id="threshold-clamps",
        ),
    ],
)
async def test_put(client, store, url, body, response, stored):
    assert await request(client, "PUT", url, body) == (200, response)
    assert store.writes == [(_path(url), stored)]


@pytest.mark.parametrize(
    ("url", "body", "response", "stored"),
    [
        pytest.param(MUTE_URL, None, {"value": True}, 1.0, id="on"),
        pytest.param(CHAN1_MUTE_URL, None, {"value": False}, 0.0, id="off"),
        pytest.param(
            f"{MUTE_URL}?scale=db", None, {"value": True}, 1.0, id="query-ignored"
        ),
        pytest.param(
            MUTE_URL, Raw("{garbage"), {"value": True}, 1.0, id="body-ignored"
        ),
    ],
)
async def test_post(client, store, url, body, response, stored):
    assert await request(client, "POST", url, body) == (200, response)
    assert store.writes == [(_path(url), stored)]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url", "body", "path"),
    [
        pytest.param(
            "GET", UNKNOWN_MUTE_URL, None, UNKNOWN_MUTE_PATH, id="get-unknown"
        ),
        pytest.param("GET", f"{MIX_URL}/chan/0", None, "mix/chan/0", id="get-strip"),
        pytest.param(
            "GET",
            f"{MIX_URL}/aux/0/comp/enable",
            None,
            "mix/aux/0/comp/enable",
            id="get-missing-section",
        ),
        pytest.param(
            "PUT",
            UNKNOWN_MUTE_URL,
            {"value": True},
            UNKNOWN_MUTE_PATH,
            id="put-unknown",
        ),
    ],
)
async def test_errors_unknown_path(client, store, method, url, body, path):
    assert await request(client, method, url, body) == (
        404,
        {"error": err_no_such_path(path)},
    )
    assert not store.writes


@pytest.mark.parametrize(
    ("method", "url"),
    [
        pytest.param("POST", f"{MUTE_URL}/toggle", id="post-toggle-suffix"),
        pytest.param("GET", f"{MUTE_URL}/x/y", id="get-nested-suffix"),
    ],
)
async def test_errors_sub_path_of_control(client, store, method, url):
    """A path that continues past an existing control names that control."""
    path = url.removeprefix(f"{MOTU_URL}/")
    assert await request(client, method, url) == (
        404,
        {"error": f"{path} is not a sub-path of {MUTE_PATH}"},
    )
    assert not store.writes


@pytest.mark.parametrize(
    ("method", "url", "body", "status", "message"),
    [
        # Unknown routes
        pytest.param("GET", MIX_URL, None, 404, ERR_NOT_FOUND, id="get-mix-root"),
        pytest.param(
            "GET", "/api/nope", None, 404, ERR_NOT_FOUND, id="get-api-unknown"
        ),
        # Scales
        pytest.param(
            "GET", f"{SEND_URL}?scale=", None, 400, ERR_SCALES, id="get-empty-scale"
        ),
        pytest.param(
            "GET",
            f"{MUTE_URL}?scale=linear",
            None,
            400,
            ERR_NO_SCALE,
            id="get-bool-scale",
        ),
        pytest.param(
            "GET",
            f"{EQ_GAIN_URL}?scale=",
            None,
            400,
            ERR_NO_SCALE,
            id="get-number-scale",
        ),
        pytest.param(
            "PUT",
            f"{SEND_URL}?scale=",
            {"value": 1},
            400,
            ERR_SCALES,
            id="put-empty-scale",
        ),
        pytest.param(
            "PUT",
            f"{SEND_URL}?scale=volts",
            {"value": 1},
            400,
            ERR_SCALES,
            id="put-unknown-response-scale",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": "volts"},
            400,
            ERR_SCALES,
            id="put-unknown-scale",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": 5},
            400,
            ERR_SCALES,
            id="put-non-string-scale",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": True},
            400,
            ERR_SCALES,
            id="put-bool-scale",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": []},
            400,
            ERR_SCALES,
            id="put-list-scale",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": {}},
            400,
            ERR_SCALES,
            id="put-object-scale",
        ),
        pytest.param(
            "PUT",
            f"{EQ_GAIN_URL}?scale=db",
            {"value": 1},
            400,
            ERR_NO_SCALE,
            id="put-number-scale",
        ),
        pytest.param(
            "PUT",
            EQ_GAIN_URL,
            {"value": 1, "scale": "db"},
            400,
            ERR_NO_SCALE,
            id="put-number-body-scale",
        ),
        # Bodies
        pytest.param("PUT", MUTE_URL, None, 400, ERR_NOT_AN_OBJECT, id="no-body"),
        pytest.param(
            "PUT",
            MUTE_URL,
            Raw('{"value": true}', None),
            400,
            ERR_NOT_AN_OBJECT,
            id="no-type",
        ),
        pytest.param(
            "PUT", MUTE_URL, Raw("{nope"), 400, ERR_NOT_AN_OBJECT, id="invalid-json"
        ),
        pytest.param("PUT", MUTE_URL, Raw("null"), 400, ERR_NOT_AN_OBJECT, id="null"),
        pytest.param("PUT", MUTE_URL, [1], 400, ERR_NOT_AN_OBJECT, id="list"),
        pytest.param("PUT", MUTE_URL, "x", 400, ERR_NOT_AN_OBJECT, id="string"),
        pytest.param("PUT", MUTE_URL, {}, 400, "Missing field 'value'", id="no-value"),
        pytest.param(
            "PUT", MUTE_URL, {"muted": True}, 400, "Missing field 'value'", id="old-key"
        ),
        # Values
        pytest.param("PUT", MUTE_URL, {"value": 1}, 400, ERR_NOT_A_BOOL, id="bool-int"),
        pytest.param(
            "PUT", MUTE_URL, {"value": None}, 400, ERR_NOT_A_BOOL, id="bool-null"
        ),
        pytest.param(
            "PUT", SEND_URL, {"value": None}, 400, ERR_NOT_FINITE, id="linear-null"
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            {"value": None, "scale": "fader"},
            400,
            ERR_NOT_FINITE,
            id="fader-null",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            Raw('{"value": NaN, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="nan",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            Raw('{"value": Infinity, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="infinity",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            Raw('{"value": -Infinity, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="minus-infinity",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            Raw('{"value": -1e999, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="float-overflow",
        ),
        pytest.param(
            "PUT",
            EQ_GAIN_URL,
            Raw('{"value": 1%s}' % ("0" * 400)),
            400,
            ERR_NOT_FINITE,
            id="int-overflow",
        ),
        pytest.param(
            "PUT",
            SEND_URL,
            Raw('{"value": 1%s, "scale": "db"}' % ("0" * 400)),
            400,
            ERR_NOT_FINITE,
            id="level-int-overflow",
        ),
        pytest.param(
            "PUT", PEAK_URL, {"value": []}, 400, ERR_NOT_A_CHOICE, id="enum-list"
        ),
        pytest.param(
            "PUT", PEAK_URL, {"value": {}}, 400, ERR_NOT_A_CHOICE, id="enum-object"
        ),
        pytest.param(
            "PUT", FORMAT_URL, {"value": "2:0"}, 400, "is read-only", id="read-only"
        ),
        pytest.param(
            "PUT",
            EQ_GAIN_SPEC_URL,
            {"value": "x"},
            400,
            "is read-only",
            id="spec",
        ),
        # Toggle
        pytest.param("POST", SEND_URL, None, 400, ERR_NOT_ON_OFF, id="toggle-level"),
        pytest.param(
            "POST", FORMAT_URL, None, 400, "is read-only", id="toggle-read-only"
        ),
    ],
)
async def test_errors(client, store, method, url, body, status, message):
    code, response = await request(client, method, url, body)
    assert code == status
    assert message in response["error"]
    assert not store.writes


@pytest.mark.parametrize(
    ("method", "body", "status", "message"),
    [
        pytest.param("GET", None, 503, ERR_NOT_LOADED, id="get"),
        pytest.param("PUT", {"value": True}, 503, ERR_NOT_LOADED, id="put"),
        pytest.param("POST", None, 503, ERR_NOT_LOADED, id="post"),
        # The body is checked before the store.
        pytest.param("PUT", {}, 400, "Missing field 'value'", id="bad-body-first"),
    ],
)
async def test_errors_before_load(client, store, method, body, status, message):
    store.data.clear()
    assert await request(client, method, MUTE_URL, body) == (status, {"error": message})


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        pytest.param("PUT", MUTE_URL, {"value": True}, id="put"),
        pytest.param("POST", MUTE_URL, None, id="post"),
        pytest.param("PUT", SEND_URL, {"value": 0.5}, id="put-level"),
    ],
)
async def test_errors_rejected(client, store, method, url, body):
    store.reject = True
    before = dict(store.data)
    assert await request(client, method, url, body) == (
        502,
        {"error": f"MOTU did not accept the change to {_path(url)} (down)"},
    )
    assert store.data == before


@pytest.mark.parametrize(
    ("method", "body"),
    [
        pytest.param("PUT", {"value": True}, id="put"),
        pytest.param("POST", None, id="post"),
    ],
)
async def test_errors_unavailable_during_an_outage(client, store, method, body):
    """A write skipped during an outage is a 503, and changes nothing."""
    store.unreachable = True
    before = dict(store.data)
    assert await request(client, method, MUTE_URL, body) == (
        503,
        {"error": "MOTU is unreachable"},
    )
    assert not store.writes
    assert store.data == before
    assert await request(client, "GET", MUTE_URL) == (200, {"value": False})


async def test_errors_unexpected(client, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(api.motu_ds, "set", fail)
    status, response = await request(client, "PUT", MUTE_URL, {"value": True})
    assert status == 500
    assert "internal error" in response["error"]


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize(
    "url",
    [
        pytest.param(MUTE_URL, id="known"),
        pytest.param(f"{MIX_URL}/chan/99/matrix/mute", id="unknown"),
    ],
)
async def test_errors_method_not_allowed(client, method, url):
    response = await client.open(url, method=method, json={"value": True})
    assert (response.status_code, response.mimetype) == (405, "application/json")
    assert await response.get_json() == {
        "error": "The method is not allowed for the requested URL."
    }
    allow = {m.strip() for m in response.headers["Allow"].split(",")}
    assert {"GET", "PUT", "POST"} <= allow
    assert method not in allow


# ---------------------------------------------------------------------------
# Routes outside the API
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url", "status", "mimetype"),
    [
        pytest.param("GET", "/", 200, "text/html", id="home"),
        pytest.param("GET", "/metrics", 200, "text/plain", id="metrics"),
        pytest.param("GET", "/nope", 404, "text/html", id="not-found"),
        pytest.param("POST", "/", 405, "text/html", id="method-not-allowed"),
    ],
)
async def test_non_api_routes(client, method, url, status, mimetype):
    response = await client.open(url, method=method)
    assert (response.status_code, response.mimetype) == (status, mimetype)


@pytest.mark.parametrize(
    ("method", "urls", "write_fails", "path", "status", "count"),
    [
        pytest.param(
            "GET",
            [MUTE_URL, SEND_URL],
            False,
            api.MIX_ROUTE,
            200,
            2,
            id="route-template",
        ),
        pytest.param("GET", ["/nope"], False, "unmatched", 404, 1, id="not-found"),
        pytest.param("PUT", [MUTE_URL], True, api.MIX_ROUTE, 500, 1, id="server-error"),
        pytest.param(
            "GET",
            [api.METRICS_ROUTE],
            False,
            api.METRICS_ROUTE,
            200,
            0,
            id="metrics-excluded",
        ),
    ],
)
async def test_http_requests_are_counted(
    client, monkeypatch, method, urls, write_fails, path, status, count
):
    if write_fails:

        async def fail(*_args, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(api.motu_ds, "set", fail)
    body = {"value": True} if method == "PUT" else None
    before = _http_requests(method, path, status)
    for url in urls:
        response = await client.open(url, method=method, json=body)
        assert response.status_code == status
    assert _http_requests(method, path, status) - before == count
