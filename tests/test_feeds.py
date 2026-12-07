"""Which handlers of a change source get a change, and in what order."""

from typing import override

import pytest

from fakes import RecordingHandler
from feeds import ChangeHandler, ChangeHandlers


class FailingHandler(ChangeHandler):
    """A handler whose on_change raises."""

    @override
    async def on_change(self, data: dict, *, feed: str, origin=None) -> None:
        raise RuntimeError("boom")


@pytest.fixture
def log() -> list[str]:
    """The names of the handlers called, in order."""
    return []


@pytest.fixture
def handlers(log) -> ChangeHandlers:
    """Handlers added in this order: one for every feed, one for feed a, one for
    feeds a and b, and another for every feed."""
    handlers = ChangeHandlers()
    for name, feeds in [
        ("all-first", None),
        ("a-only", {"a"}),
        ("a-and-b", ["a", "b"]),
        ("all-last", None),
    ]:
        handlers.add(RecordingHandler(name, log), feeds=feeds)
    return handlers


@pytest.mark.parametrize(
    ("feed", "called"),
    [
        pytest.param("a", ["all-first", "a-only", "a-and-b", "all-last"], id="feed-a"),
        pytest.param("b", ["all-first", "a-and-b", "all-last"], id="feed-b"),
        pytest.param("c", ["all-first", "all-last"], id="feed-nobody-subscribed-to"),
    ],
)
async def test_a_change_goes_to_the_handlers_of_its_feed_in_order(
    handlers, log, feed, called
):
    await handlers.on_change({"x": 1}, feed=feed)
    assert log == called


async def test_a_handler_added_after_a_change_is_called_in_order(handlers, log):
    await handlers.on_change({"x": 1}, feed="c")
    handlers.add(RecordingHandler("c-only", log), feeds={"c"})
    log.clear()
    await handlers.on_change({"x": 1}, feed="c")
    assert log == ["all-first", "all-last", "c-only"]


@pytest.mark.parametrize(
    ("feeds", "feed", "handled"),
    [
        pytest.param({"a"}, "a", True, id="subscribed"),
        pytest.param({"a"}, "b", False, id="other-feed"),
        pytest.param(None, "b", True, id="every-feed"),
    ],
)
def test_handles_tells_whether_a_handler_gets_the_feed(feeds, feed, handled):
    handlers = ChangeHandlers()
    assert not handlers.handles(feed)
    handlers.add(RecordingHandler(), feeds=feeds)
    assert handlers.handles(feed) is handled


async def test_the_data_and_origin_are_passed_on(recorder):
    handlers = ChangeHandlers()
    handlers.add(recorder, feeds={"datastore"})
    await handlers.on_change({"a": 1}, feed="datastore", origin="7")
    assert recorder.changes == [({"a": 1}, "datastore", "7")]


async def test_a_failing_handler_stops_the_ones_after_it_and_raises(recorder):
    handlers = ChangeHandlers()
    handlers.add(FailingHandler())
    handlers.add(recorder)
    with pytest.raises(RuntimeError, match="boom"):
        await handlers.on_change({"a": 1}, feed="datastore")
    assert recorder.changes == []


@pytest.mark.parametrize(
    ("feeds", "error", "message"),
    [
        pytest.param("datastore", TypeError, "not a string", id="a-string"),
        pytest.param([], ValueError, "at least one feed", id="no-feeds"),
    ],
)
def test_feeds_must_name_at_least_one_feed(recorder, feeds, error, message):
    with pytest.raises(error, match=message):
        ChangeHandlers().add(recorder, feeds=feeds)
