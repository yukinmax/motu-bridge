"""REST API routes through Quart's test client, over the fake store."""

import json
import math
from dataclasses import dataclass

import pytest
from pytest import param

import api
from helpers import err_no_such_path

MOTU_URL = "/api/v1/motu"
MIX_URL = f"{MOTU_URL}/mix"

MUTE_PATH = "mix/chan/0/matrix/mute"
SEND_PATH = "mix/chan/0/matrix/aux/0/send"
AUX1_SEND_PATH = "mix/chan/0/matrix/aux/1/send"
EQ_GAIN_PATH = "mix/chan/0/eq/mid1/gain"
PEAK_PATH = "mix/chan/0/comp/peak"
FORMAT_PATH = "mix/chan/0/config/format"
THRESHOLD_PATH = "mix/chan/0/gate/threshold"
OVERRIDE_PATH = "mix/monitor/0/override"
TALKBACK_DIM_PATH = "mix/talkback/dim"
CHAN1_MUTE_PATH = "mix/chan/1/matrix/mute"
UNKNOWN_MUTE_PATH = "mix/chan/48/matrix/mute"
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
ERR_SCALES = "'scale' must be one of: linear, db, fader"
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
def client(store):
    return api.app.test_client()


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
        param(MUTE_URL, {"value": False}, id="bool"),
        param(PEAK_URL, {"value": 0}, id="enum"),
        param(EQ_GAIN_URL, {"value": -0.14, "unit": "dB"}, id="number"),
        param(
            OVERRIDE_URL,
            {"value": 1024.0, "unit": None},
            id="no-unit",
        ),
        param(FORMAT_URL, {"value": "1:0"}, id="read-only"),
        param(EQ_GAIN_SPEC_URL, {"value": "real:0:-20:20:dB"}, id="spec"),
        param(SEND_URL, {"value": 1.0, "scale": "linear"}, id="level"),
        param(f"{SEND_URL}?scale=db", {"value": 0.0, "scale": "db"}, id="db"),
        # The panel fader puts 0 dB at 750.
        param(f"{SEND_URL}?scale=fader", {"value": 750, "scale": "fader"}, id="fader"),
        param(
            f"{AUX1_SEND_URL}?scale=db",
            {"value": None, "scale": "db"},
            id="db-silence-null",
        ),
        param(
            f"{TALKBACK_DIM_URL}?scale=db",
            {"value": 20 * math.log10(0.5), "scale": "db"},
            id="talkback-db",
        ),
        param(
            f"{SEND_URL}?format=db", {"value": 1.0, "scale": "linear"}, id="other-query"
        ),
    ],
)
async def test_get(client, url, response):
    assert await request(client, "GET", url) == (200, response)


@pytest.mark.parametrize(
    ("url", "body", "response", "stored"),
    [
        param(MUTE_URL, {"value": True}, {"value": True}, 1.0, id="bool"),
        param(MUTE_URL, {"value": True, "x": 1}, {"value": True}, 1.0, id="extra-key"),
        param(PEAK_URL, {"value": 1}, {"value": 1}, 1.0, id="enum"),
        param(
            EQ_GAIN_URL,
            {"value": -20},
            {"value": -20.0, "unit": "dB"},
            -20,
            id="number",
        ),
        param(
            SEND_URL,
            {"value": 0.25},
            {"value": 0.25, "scale": "linear"},
            0.25,
            id="level",
        ),
        param(
            SEND_URL,
            {"value": -20, "scale": "db"},
            {"value": -20.0, "scale": "db"},
            0.1,
            id="db",
        ),
        param(
            SEND_URL,
            {"value": None, "scale": "db"},
            {"value": None, "scale": "db"},
            0.0,
            id="db-null-silence",
        ),
        param(
            f"{SEND_URL}?scale=fader",
            {"value": 12, "scale": "db"},
            {"value": 1000, "scale": "fader"},
            round(10**0.6, 6),
            id="response-scale",
        ),
        param(
            f"{SEND_URL}?scale=db",
            {"value": 1.0},
            {"value": 0.0, "scale": "db"},
            1.0,
            id="response-scale-only",
        ),
        param(
            SEND_URL,
            {"value": 0.5, "format": "db"},
            {"value": 0.5, "scale": "linear"},
            0.5,
            id="other-key",
        ),
        param(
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
        param(MUTE_URL, None, {"value": True}, 1.0, id="on"),
        param(CHAN1_MUTE_URL, None, {"value": False}, 0.0, id="off"),
        param(f"{MUTE_URL}?scale=db", None, {"value": True}, 1.0, id="query-ignored"),
        param(MUTE_URL, Raw("{garbage"), {"value": True}, 1.0, id="body-ignored"),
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
        param("GET", UNKNOWN_MUTE_URL, None, UNKNOWN_MUTE_PATH, id="get-unknown"),
        param("GET", f"{MIX_URL}/chan/0", None, "mix/chan/0", id="get-strip"),
        # The echoed path keeps the trailing slash from the URL.
        param("GET", f"{MUTE_URL}/", None, f"{MUTE_PATH}/", id="get-trailing-slash"),
        param(
            "GET",
            f"{MIX_URL}/aux/0/comp/enable",
            None,
            "mix/aux/0/comp/enable",
            id="get-missing-section",
        ),
        param(
            "PUT",
            UNKNOWN_MUTE_URL,
            {"value": True},
            UNKNOWN_MUTE_PATH,
            id="put-unknown",
        ),
        # POST .../toggle is not a sub-route; /toggle is echoed as part of the path.
        param(
            "POST",
            f"{MUTE_URL}/toggle",
            None,
            f"{MUTE_PATH}/toggle",
            id="post-unknown",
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
    ("method", "url", "body", "status", "message"),
    [
        # Unknown routes
        param("GET", MIX_URL, None, 404, ERR_NOT_FOUND, id="get-mix-root"),
        param("GET", "/api/nope", None, 404, ERR_NOT_FOUND, id="get-api-unknown"),
        # Scales
        param("GET", f"{SEND_URL}?scale=", None, 400, ERR_SCALES, id="get-empty-scale"),
        param(
            "GET",
            f"{MUTE_URL}?scale=linear",
            None,
            400,
            ERR_NO_SCALE,
            id="get-bool-scale",
        ),
        param(
            "GET",
            f"{EQ_GAIN_URL}?scale=",
            None,
            400,
            ERR_NO_SCALE,
            id="get-number-scale",
        ),
        param(
            "PUT",
            f"{SEND_URL}?scale=",
            {"value": 1},
            400,
            ERR_SCALES,
            id="put-empty-scale",
        ),
        param(
            "PUT",
            f"{SEND_URL}?scale=volts",
            {"value": 1},
            400,
            ERR_SCALES,
            id="put-unknown-response-scale",
        ),
        param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": "volts"},
            400,
            ERR_SCALES,
            id="put-unknown-scale",
        ),
        param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": 5},
            400,
            ERR_SCALES,
            id="put-non-string-scale",
        ),
        param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": True},
            400,
            ERR_SCALES,
            id="put-bool-scale",
        ),
        param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": []},
            400,
            ERR_SCALES,
            id="put-list-scale",
        ),
        param(
            "PUT",
            SEND_URL,
            {"value": 1, "scale": {}},
            400,
            ERR_SCALES,
            id="put-object-scale",
        ),
        param(
            "PUT",
            f"{EQ_GAIN_URL}?scale=db",
            {"value": 1},
            400,
            ERR_NO_SCALE,
            id="put-number-scale",
        ),
        param(
            "PUT",
            EQ_GAIN_URL,
            {"value": 1, "scale": "db"},
            400,
            ERR_NO_SCALE,
            id="put-number-body-scale",
        ),
        # Bodies
        param("PUT", MUTE_URL, None, 400, ERR_NOT_AN_OBJECT, id="no-body"),
        param(
            "PUT",
            MUTE_URL,
            Raw('{"value": true}', None),
            400,
            ERR_NOT_AN_OBJECT,
            id="no-type",
        ),
        param("PUT", MUTE_URL, Raw("{nope"), 400, ERR_NOT_AN_OBJECT, id="invalid-json"),
        param("PUT", MUTE_URL, Raw("null"), 400, ERR_NOT_AN_OBJECT, id="null"),
        param("PUT", MUTE_URL, [1], 400, ERR_NOT_AN_OBJECT, id="list"),
        param("PUT", MUTE_URL, "x", 400, ERR_NOT_AN_OBJECT, id="string"),
        param("PUT", MUTE_URL, {}, 400, "Missing field 'value'", id="no-value"),
        param(
            "PUT", MUTE_URL, {"muted": True}, 400, "Missing field 'value'", id="old-key"
        ),
        # Values
        param("PUT", MUTE_URL, {"value": 1}, 400, ERR_NOT_A_BOOL, id="bool-int"),
        param("PUT", MUTE_URL, {"value": None}, 400, ERR_NOT_A_BOOL, id="bool-null"),
        param("PUT", SEND_URL, {"value": None}, 400, ERR_NOT_FINITE, id="linear-null"),
        param(
            "PUT",
            SEND_URL,
            {"value": None, "scale": "fader"},
            400,
            ERR_NOT_FINITE,
            id="fader-null",
        ),
        param(
            "PUT",
            SEND_URL,
            Raw('{"value": NaN, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="nan",
        ),
        param(
            "PUT",
            SEND_URL,
            Raw('{"value": Infinity, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="infinity",
        ),
        param(
            "PUT",
            SEND_URL,
            Raw('{"value": -Infinity, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="minus-infinity",
        ),
        param(
            "PUT",
            SEND_URL,
            Raw('{"value": -1e999, "scale": "db"}'),
            400,
            ERR_NOT_FINITE,
            id="float-overflow",
        ),
        param(
            "PUT",
            EQ_GAIN_URL,
            Raw('{"value": 1%s}' % ("0" * 400)),
            400,
            ERR_NOT_FINITE,
            id="int-overflow",
        ),
        param(
            "PUT",
            SEND_URL,
            Raw('{"value": 1%s, "scale": "db"}' % ("0" * 400)),
            400,
            ERR_NOT_FINITE,
            id="level-int-overflow",
        ),
        param("PUT", PEAK_URL, {"value": []}, 400, ERR_NOT_A_CHOICE, id="enum-list"),
        param("PUT", PEAK_URL, {"value": {}}, 400, ERR_NOT_A_CHOICE, id="enum-object"),
        param("PUT", FORMAT_URL, {"value": "2:0"}, 400, "is read-only", id="read-only"),
        param(
            "PUT",
            EQ_GAIN_SPEC_URL,
            {"value": "x"},
            400,
            "is read-only",
            id="spec",
        ),
        # Toggle
        param("POST", SEND_URL, None, 400, ERR_NOT_ON_OFF, id="toggle-level"),
        param("POST", FORMAT_URL, None, 400, "is read-only", id="toggle-read-only"),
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
        param("GET", None, 503, ERR_NOT_LOADED, id="get"),
        param("PUT", {"value": True}, 503, ERR_NOT_LOADED, id="put"),
        param("POST", None, 503, ERR_NOT_LOADED, id="post"),
        # The body is checked before the store.
        param("PUT", {}, 400, "Missing field 'value'", id="bad-body-first"),
    ],
)
async def test_errors_before_load(client, store, method, body, status, message):
    store.data.clear()
    assert await request(client, method, MUTE_URL, body) == (status, {"error": message})


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        param("PUT", MUTE_URL, {"value": True}, id="put"),
        param("POST", MUTE_URL, None, id="post"),
        param("PUT", SEND_URL, {"value": 0.5}, id="put-level"),
    ],
)
async def test_errors_rejected(client, store, method, url, body):
    store.reject = True
    before = dict(store.data)
    assert await request(client, method, url, body) == (
        502,
        {"error": f"MOTU did not accept the change to {_path(url)}"},
    )
    assert store.data == before


async def test_errors_unexpected(client, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(api.motu_ds, "set", fail)
    status, response = await request(client, "PUT", MUTE_URL, {"value": True})
    assert status == 500
    assert "internal error" in response["error"]


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize(
    "url",
    [
        param(MUTE_URL, id="known"),
        param(f"{MIX_URL}/chan/99/matrix/mute", id="unknown"),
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
        param("GET", "/", 200, "text/html", id="home"),
        param("GET", "/metrics", 200, "text/plain", id="metrics"),
        param("GET", "/nope", 404, "text/html", id="not-found"),
        param("POST", "/", 405, "text/html", id="method-not-allowed"),
    ],
)
async def test_non_api_routes(client, method, url, status, mimetype):
    response = await client.open(url, method=method)
    assert (response.status_code, response.mimetype) == (status, mimetype)
