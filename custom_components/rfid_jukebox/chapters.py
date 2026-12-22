"""Next/previous that skip chapters in an audiobook and tracks in anything else."""
from __future__ import annotations

from bisect import bisect_right
import logging
import math
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from music_assistant_client import MusicAssistantClient
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

_LOGGER = logging.getLogger(__name__)

MA_DOMAIN = "music_assistant"
# Attribute the Music Assistant media player sets to its queue id
ATTR_ACTIVE_QUEUE = "active_queue"
# Past this many seconds into a chapter, "previous" restarts it (like a CD player)
RESTART_THRESHOLD = 3.0
# A chapter starting within this many seconds counts as the current one
START_TOLERANCE = 1.0


def chapter_target(starts: list[float], position: float, forward: bool) -> float | None:
    """Return where to seek, or None to move to the next/previous queue item instead."""
    if not starts:
        return None
    if forward:
        index = bisect_right(starts, position + START_TOLERANCE)
        return starts[index] if index < len(starts) else None
    current = max(bisect_right(starts, position + START_TOLERANCE) - 1, 0)
    if position - starts[current] > RESTART_THRESHOLD:
        return starts[current]
    return starts[current - 1] if current > 0 else None


def _find_queue(
    hass: HomeAssistant, queue_id: str
) -> tuple[MusicAssistantClient, PlayerQueue] | None:
    """Find the Music Assistant client holding this queue."""
    for entry in hass.config_entries.async_entries(MA_DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        mass: MusicAssistantClient = entry.runtime_data.mass
        if (queue := mass.player_queues.get(queue_id)) is not None:
            return mass, queue
    return None


async def _chapter_starts(mass: MusicAssistantClient, item: QueueItem) -> list[float]:
    """Return the sorted chapter starts of the playing audiobook."""
    media_item = item.media_item
    if media_item is None:
        return []
    chapters = media_item.metadata.chapters
    if not chapters:
        # The queue may hold a light copy of the book: ask for the full one
        full_item = await mass.music.get_item_by_uri(media_item.uri)
        metadata = getattr(full_item, "metadata", None)
        chapters = metadata.chapters if metadata else None
    return sorted(chapter.start for chapter in chapters or [])


async def async_skip(hass: HomeAssistant, entity_id: str, forward: bool) -> None:
    """Skip a chapter in an audiobook, or a track in anything else."""
    state = hass.states.get(entity_id)
    queue_id = state.attributes.get(ATTR_ACTIVE_QUEUE) if state else None
    found = _find_queue(hass, queue_id) if isinstance(queue_id, str) else None
    if found is not None:
        mass, queue = found
        item = queue.current_item
        if item is not None and item.media_type == "audiobook":
            starts = await _chapter_starts(mass, item)
            target = chapter_target(starts, queue.corrected_elapsed_time, forward)
            _LOGGER.debug(
                "%s: %d chapters, at %.0fs, seeking to %s",
                entity_id,
                len(starts),
                queue.corrected_elapsed_time,
                target,
            )
            if target is not None:
                # Round up so the seek never lands just before the chapter start
                await mass.player_queues.seek(queue.queue_id, math.ceil(target))
                return

    await hass.services.async_call(
        "media_player",
        "media_next_track" if forward else "media_previous_track",
        {"entity_id": entity_id},
        blocking=True,
    )
