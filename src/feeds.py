"""The change-handler contract shared by the MOTU endpoints, the panel and the
controllers that connect them.

The MOTU endpoints (motu._Endpoint) and the panel (raw_panel.RawPanel) each
keep a ChangeHandlers and take handlers with add_change_handler(), optionally
for given feeds only. For each change they call on_change() on the handlers
subscribed to its feed, in the order they were added, naming the feed it came
from.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Protocol

# Change feeds, passed as on_change(feed=...).
FEED_PANEL_EVENTS = "panel_events"  # HWC event: data = {"hwcid": str, "value": str}
FEED_PANEL_MAP = (
    "panel_map"  # controls that became available: data = {"hwcids": frozenset[int]}
)
FEED_DATASTORE = "datastore"  # MOTU datastore diff: path -> value
FEED_METERS = "meters"  # MOTU meters diff: path -> samples


class ChangeHandler(Protocol):
    """Receives changes from one or more feeds."""

    async def on_change(
        self, data: dict, *, feed: str, origin: str | None = None
    ) -> None:
        """Handle data changed on feed.

        origin optionally identifies what triggered the change, so receivers
        can avoid echoing a write back to its originator.
        """
        ...


class ChangeHandlers:
    """The handlers of one source. A change goes to the handlers subscribed to
    its feed and to the handlers added without feeds, in the order they were
    added.

    It is itself a ChangeHandler. A handler that raises stops the ones after
    it, and the error reaches the source."""

    def __init__(self) -> None:
        # The handlers added without feeds, in the order added.
        self._every_feed_handlers: list[ChangeHandler] = []
        # Per feed, the handlers subscribed to it and the every-feed handlers,
        # in the order added, built when a handler is added so that dispatch
        # only looks one up.
        self._handlers_by_feed: dict[str, list[ChangeHandler]] = {}

    def add(
        self, handler: ChangeHandler, *, feeds: Collection[str] | None = None
    ) -> None:
        """Subscribe handler to feeds, or to every feed if feeds is None."""
        if feeds is None:
            self._every_feed_handlers.append(handler)
            for subscribed in self._handlers_by_feed.values():
                subscribed.append(handler)
            return
        if isinstance(feeds, str):
            raise TypeError("feeds must be a collection of feed names, not a string")
        if not feeds:
            raise ValueError("feeds must name at least one feed")
        for feed in dict.fromkeys(feeds):
            self._handlers_by_feed.setdefault(
                feed, list(self._every_feed_handlers)
            ).append(handler)

    def handles(self, feed: str) -> bool:
        """Whether any handler receives the changes of feed."""
        return bool(self._handlers_by_feed.get(feed, self._every_feed_handlers))

    async def on_change(
        self, data: dict, *, feed: str, origin: str | None = None
    ) -> None:
        for handler in self._handlers_by_feed.get(feed, self._every_feed_handlers):
            await handler.on_change(data, feed=feed, origin=origin)
