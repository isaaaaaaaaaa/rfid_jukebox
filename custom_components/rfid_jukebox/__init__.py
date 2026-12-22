"""The RFID Jukebox integration."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    ServiceCall,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.hass_dict import HassKey

from .bookmarks import BookmarkStore, player_position
from .chapters import async_skip
from .const import (
    CONF_MA_FILESYSTEM,
    CONF_MA_USERNAME,
    CONF_MEDIA_PLAYER,
    CONF_TAG_SENSOR,
    DEFAULT_MAPPING_FILE_PATH,
    DOMAIN,
    MediaType,
)
from .helpers import MappingStore, TagMapping, get_config

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.SELECT, Platform.TEXT]
NO_TAG_STATES = {"", "none", STATE_UNKNOWN}

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
MAP_TAG_SCHEMA = vol.Schema(
    {
        vol.Required("tag_id"): cv.string,
        vol.Optional("media_type", default=MediaType.PLAYLIST): vol.Coerce(MediaType),
        vol.Required("media_name"): cv.string,
        vol.Optional("alias"): cv.string,
    }
)

SKIP_SCHEMA = vol.Schema({vol.Required("entity_id"): cv.entity_id})

# One store for all owls, so they share tags and never overwrite each other's
MAPPING_STORE: HassKey[MappingStore] = HassKey(DOMAIN)
BOOKMARKS: HassKey[BookmarkStore] = HassKey(f"{DOMAIN}_bookmarks")
# How long to wait for a book to start before restoring its bookmark
BOOKMARK_WAIT = 15.0
BOOKMARK_POLL = 0.5
# Don't seek for differences smaller than this (seconds)
BOOKMARK_TOLERANCE = 5.0

type JukeboxConfigEntry = ConfigEntry[RFIDJukebox]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what all jukeboxes share."""
    hass.data[MAPPING_STORE] = MappingStore(
        hass, hass.config.path(DEFAULT_MAPPING_FILE_PATH)
    )
    bookmarks = BookmarkStore(hass)
    await bookmarks.async_load()
    hass.data[BOOKMARKS] = bookmarks

    async def async_handle_map_tag(call: ServiceCall) -> None:
        await async_map_tag(
            hass,
            call.data["tag_id"],
            TagMapping(
                call.data["media_type"],
                call.data["media_name"],
                call.data.get("alias", ""),
            ),
        )

    hass.services.async_register(
        DOMAIN, "map_tag", async_handle_map_tag, schema=MAP_TAG_SCHEMA
    )

    async def async_handle_next(call: ServiceCall) -> None:
        await async_skip(hass, call.data["entity_id"], forward=True)

    async def async_handle_previous(call: ServiceCall) -> None:
        await async_skip(hass, call.data["entity_id"], forward=False)

    hass.services.async_register(DOMAIN, "next", async_handle_next, schema=SKIP_SCHEMA)
    hass.services.async_register(
        DOMAIN, "previous", async_handle_previous, schema=SKIP_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: JukeboxConfigEntry) -> bool:
    """Set up one jukebox."""
    # Reloading an entry also picks up manual edits to the mapping file
    await hass.data[MAPPING_STORE].async_load()

    jukebox = RFIDJukebox(hass, entry)
    entry.runtime_data = jukebox
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    jukebox.async_start()

    entry.async_on_unload(entry.add_update_listener(update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: JukeboxConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def update_listener(hass: HomeAssistant, entry: JukeboxConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_map_tag(hass: HomeAssistant, tag_id: str | None, mapping: TagMapping) -> None:
    """Map a tag to a media item for all jukeboxes."""
    if not tag_id or not mapping.name:
        _LOGGER.error(
            "Cannot map tag. Tag ID or Media Name is missing. Tag: '%s', Media: '%s'",
            tag_id,
            mapping.name,
        )
        return

    mapping.alias = mapping.alias or tag_id
    _LOGGER.info("Mapping tag '%s' to %s '%s'", tag_id, mapping.type, mapping.name)
    if not await hass.data[MAPPING_STORE].async_set(tag_id, mapping):
        return

    entry: JukeboxConfigEntry
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            entry.runtime_data.async_forget_tag(tag_id)


class RFIDJukebox:
    """One owl: a tag sensor paired with a media player."""

    def __init__(self, hass: HomeAssistant, entry: JukeboxConfigEntry) -> None:
        """Initialize the RFID Jukebox."""
        self.hass = hass
        self.entry = entry
        config = get_config(entry)
        self.tag_sensor: str = config[CONF_TAG_SENSOR]
        self.media_player: str = config[CONF_MEDIA_PLAYER]
        self.ma_filesystem: str | None = config.get(CONF_MA_FILESYSTEM)
        self.ma_username: str = (config.get(CONF_MA_USERNAME) or "").strip()
        self.last_tag: str | None = None
        self.current_tag: str | None = None
        # What the current tag plays, to bookmark books when it leaves
        self.current_mapping: TagMapping | None = None
        # What the mapping controls show in the UI
        self.draft = TagMapping()
        self._listeners: set[Callable[[], None]] = set()

    @callback
    def async_start(self) -> None:
        """Start listening to the tag sensor."""
        self.entry.async_on_unload(
            async_track_state_change_event(
                self.hass, self.tag_sensor, self.async_tag_changed_handler
            )
        )

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call the listener when the draft changes. Returns the unsubscribe function."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def async_forget_tag(self, tag_id: str) -> None:
        """Make the next scan of this tag start its media from the beginning."""
        if self.current_tag == tag_id:
            self.current_tag = None

    async def async_tag_changed_handler(self, event: Event[EventStateChangedData]) -> None:
        """Handle state changes for the RFID tag sensor."""
        new_state = event.data["new_state"]
        # An offline owl tells us nothing about the tag
        if new_state is None or new_state.state == STATE_UNAVAILABLE:
            return

        tag = new_state.state
        _LOGGER.debug("%s changed to: %s", self.tag_sensor, tag)

        if tag.lower() in NO_TAG_STATES:
            # current_tag is kept, so the same tag can resume later
            if self.current_tag and self._player_state == STATE_PLAYING:
                self._save_bookmark()
                await self._async_call_player("media_pause")
            return

        mapping = self.hass.data[MAPPING_STORE].get(tag)
        if tag != self.last_tag:
            self.last_tag = tag
            self.draft = mapping or TagMapping()
            for listener in list(self._listeners):
                listener()

        is_same_tag = tag == self.current_tag
        if not is_same_tag:
            # E.g. a book paused by its tag, then another tag scanned
            self._save_bookmark()
            self.current_mapping = mapping
        self.current_tag = tag
        if is_same_tag and self._player_state == STATE_PAUSED:
            await self._async_call_player("media_play")
        elif is_same_tag and self._player_state == STATE_PLAYING:
            # E.g. the owl lost Wi-Fi for a second: don't restart the story
            return
        elif mapping is None:
            _LOGGER.warning("Unmapped tag scanned: %s", tag)
        elif not mapping.name:
            _LOGGER.warning("No media name found for tag: %s", tag)
        else:
            await self._async_play(mapping)

    def _save_bookmark(self) -> None:
        """Remember where this owl is in the current book, if one is playing or paused."""
        mapping = self.current_mapping
        if mapping is None or mapping.type is not MediaType.AUDIOBOOK:
            return
        if self._player_state not in (STATE_PLAYING, STATE_PAUSED):
            return
        position = player_position(self.hass.states.get(self.media_player))
        if position is None:
            return
        _LOGGER.debug("Bookmark %s in '%s' at %.0fs", self.media_player, mapping.name, position)
        self.hass.data[BOOKMARKS].set(self.media_player, mapping.name.strip(), position)

    async def _async_restore_bookmark(self, mapping: TagMapping) -> None:
        """Seek to this owl's own position in the book.

        Music Assistant resumes from one position per book (synced with Audible),
        so each owl keeps its own.
        """
        target = self.hass.data[BOOKMARKS].get(self.media_player, mapping.name.strip())
        position: float | None = None
        for _ in range(int(BOOKMARK_WAIT / BOOKMARK_POLL)):
            if self.current_mapping is not mapping:
                return  # Another tag took over while the book was starting
            state = self.hass.states.get(self.media_player)
            if state is not None and state.state == STATE_PLAYING:
                position = player_position(state)
                if position is not None:
                    break
            await asyncio.sleep(BOOKMARK_POLL)
        if position is None:
            _LOGGER.warning("%s did not start the book, bookmark not restored", self.media_player)
            return
        if abs(position - target) <= BOOKMARK_TOLERANCE:
            return
        _LOGGER.debug("Restoring %s in '%s' at %.0fs (was %.0fs)", self.media_player, mapping.name, target, position)
        try:
            await self.hass.services.async_call(
                "media_player",
                "media_seek",
                {"entity_id": self.media_player, "seek_position": target},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not restore the bookmark on %s: %s", self.media_player, err)

    @property
    def _player_state(self) -> str | None:
        state = self.hass.states.get(self.media_player)
        return state.state if state else None

    async def _async_play(self, mapping: TagMapping) -> None:
        """Start a mapped media from the beginning."""
        media_id = mapping.name.strip()
        if mapping.type is MediaType.FOLDER and not mapping.is_uri:
            if not self.ma_filesystem:
                _LOGGER.error("Music Assistant filesystem ID is not configured.")
                return
            # Music Assistant expects "<filesystem>://folder/<path>"
            path = media_id.replace("\\", "/").lstrip("/")
            media_id = f"{self.ma_filesystem}://folder/{path}"

        _LOGGER.info(
            "Playing %s '%s' on %s (shuffle %s)",
            mapping.type,
            media_id,
            self.media_player,
            "on" if mapping.should_shuffle else "off",
        )
        try:
            # Set before playing, so the queue loads shuffled (first track included)
            await self.hass.services.async_call(
                "media_player",
                "shuffle_set",
                {"entity_id": self.media_player, "shuffle": mapping.should_shuffle},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not set shuffle on %s: %s", self.media_player, err)
        try:
            await self.hass.services.async_call(
                "music_assistant",
                "play_media",
                {
                    "entity_id": self.media_player,
                    "media_id": media_id,
                    "media_type": mapping.type.value,
                    # Books resume from this user's own position
                    **({"username": self.ma_username} if self.ma_username else {}),
                },
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.error(
                "Error playing %s '%s': %s. Check that it exists in Music Assistant.",
                mapping.type,
                media_id,
                err,
            )
            return
        if mapping.type is MediaType.AUDIOBOOK:
            await self._async_restore_bookmark(mapping)

    async def _async_call_player(self, service: str) -> None:
        """Call a media_player service on this owl's player."""
        await self.hass.services.async_call(
            "media_player", service, {"entity_id": self.media_player}, blocking=True
        )
