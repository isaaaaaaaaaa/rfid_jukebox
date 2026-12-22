"""Where each owl stopped in each book, so sisters don't share a bookmark."""
from __future__ import annotations

from datetime import datetime

from homeassistant.const import STATE_PLAYING
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

STORAGE_VERSION = 1
# Seconds between saves of the store file
SAVE_DELAY = 5
# A book stopped this close to its end starts over next time
END_MARGIN = 60.0

type BookmarkData = dict[str, dict[str, float]]


def player_position(state: State | None) -> float | None:
    """Return the player's current position in seconds, if it reports one."""
    if state is None:
        return None
    position = state.attributes.get("media_position")
    if not isinstance(position, (int, float)):
        return None
    updated_at = state.attributes.get("media_position_updated_at")
    if state.state == STATE_PLAYING and isinstance(updated_at, datetime):
        position += (dt_util.utcnow() - updated_at).total_seconds()
    duration = state.attributes.get("media_duration")
    if isinstance(duration, (int, float)) and duration and position > duration - END_MARGIN:
        return 0.0
    return float(position)


class BookmarkStore:
    """Positions by owl (media player) and book, kept in HA's .storage."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the store."""
        self._store: Store[BookmarkData] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.bookmarks"
        )
        self._data: BookmarkData = {}

    async def async_load(self) -> None:
        """Load saved bookmarks."""
        self._data = await self._store.async_load() or {}

    def get(self, owl: str, book: str) -> float:
        """Return where this owl stopped in this book (0 if never played)."""
        return self._data.get(owl, {}).get(book, 0.0)

    def set(self, owl: str, book: str, position: float) -> None:
        """Remember where this owl stopped in this book."""
        self._data.setdefault(owl, {})[book] = round(position, 1)
        self._store.async_delay_save(lambda: self._data, SAVE_DELAY)
