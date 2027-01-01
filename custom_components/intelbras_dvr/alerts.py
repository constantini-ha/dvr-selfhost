"""A notice on the phone, with a photo, when the DVR sees a person on a chosen camera.

The DVR does the detection and says it at once over one connection kept open, only while
some camera is turned on. Phones are the ones with the Home Assistant app.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime, time as clock
import logging
import secrets
import time
from typing import Any

import voluptuous as vol
from aiohttp import web

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, slugify

from .camera import rtsp_url
from .const import CONF_CHANNELS, DATA_ALERTS, DEFAULT_CHANNELS, DOMAIN, MAIN_SUBTYPE
from .dvr import EventsError, IntelbrasClient
from .playback import ffmpeg_binary, loaded_entry

_LOGGER = logging.getLogger(__name__)

PHOTOS = f"{DOMAIN}_photos"
PHOTOS_KEPT = 40
PHOTO_URL = f"/api/{DOMAIN}/photo"
# Main stream: connecting and waiting for a whole frame takes 3 to 5 s and 0.2 s of processor.
PHOTO_TIMEOUT = 12
# 1080N frames are half as wide as they should be.
PHOTO_SIZE = "1280:720"
PANEL_PATH = "/intelbras-dvr"
PHONE_PREFIX = "mobile_app_"
# Seconds shown before the person arrives when a notice is opened.
LEAD = 3
RETRY_FIRST = 5
RETRY_LAST = 60
PAUSES = (1, 5, 15, 30, 60)
DEFAULT_PAUSE = 5

TEXTS = {
    "en": {
        "title": "Person · {name}",
        "channel": "Channel {n}",
        "seen": "At {time}. Tap to watch the recording.",
        "test": "Test: notices of this camera arrive like this.",
        "live": "Live",
    },
    "pt": {
        "title": "Pessoa · {name}",
        "channel": "Canal {n}",
        "seen": "Às {time}. Toque para ver a gravação.",
        "test": "Teste: os avisos desta câmera chegam assim.",
        "live": "Ao vivo",
    },
    "es": {
        "title": "Persona · {name}",
        "channel": "Canal {n}",
        "seen": "A las {time}. Toca para ver la grabación.",
        "test": "Prueba: los avisos de esta cámara llegan así.",
        "live": "En vivo",
    },
}


def _hour(value: Any) -> str:
    return datetime.strptime(value, "%H:%M").strftime("%H:%M")


CAMERA_SCHEMA = vol.Schema(
    {
        vol.Required("on"): bool,
        # Both empty: the whole day.
        vol.Optional("start", default=None): vol.Any(None, _hour),
        vol.Optional("end", default=None): vol.Any(None, _hour),
        vol.Optional("pause", default=DEFAULT_PAUSE): vol.In(PAUSES),
    }
)


def within(start: str | None, end: str | None, now: clock) -> bool:
    """Whether `now` is inside the hours, which may cross midnight."""
    if not start or not end or start == end:
        return True
    moment = now.strftime("%H:%M")
    if start < end:
        return start <= moment < end
    return moment >= start or moment < end


def phones(hass: HomeAssistant) -> dict[str, str]:
    """The notify service of each phone with the app, and the phone's name."""
    names = {}
    for entry in hass.config_entries.async_entries("mobile_app"):
        name = entry.data.get("device_name") or entry.title
        names[PHONE_PREFIX + slugify(name)] = name
    return {
        service: names.get(service, service[len(PHONE_PREFIX) :].replace("_", " "))
        for service in sorted(hass.services.async_services_for_domain("notify"))
        if service.startswith(PHONE_PREFIX)
    }


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.alerts.{entry_id}")


class PersonAlerts:
    """The notices of one DVR."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: IntelbrasClient
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.settings: dict[str, Any] = {"cameras": {}, "phones": None}
        self._store = _store(hass, entry.entry_id)
        self._sent: dict[int, float] = {}
        self._task: asyncio.Task | None = None

    async def async_start(self) -> None:
        self.settings = {**self.settings, **(await self._store.async_load() or {})}
        self._listen()

    @callback
    def async_stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def async_set(
        self, cameras: dict[str, dict[str, Any]], chosen: list[str] | None
    ) -> None:
        self.settings = {"cameras": cameras, "phones": chosen}
        await self._store.async_save(self.settings)
        self._sent.clear()
        self._listen()

    @callback
    def _listen(self) -> None:
        wanted = any(camera["on"] for camera in self.settings["cameras"].values())
        if not wanted:
            self.async_stop()
        elif self._task is None or self._task.done():
            self._task = self.entry.async_create_background_task(
                self.hass, self._watch(), f"{DOMAIN} person alerts"
            )

    async def _watch(self) -> None:
        wait = RETRY_FIRST
        lost = False

        @callback
        def ready() -> None:
            nonlocal wait, lost
            wait = RETRY_FIRST
            if lost:
                _LOGGER.info("The DVR's person events are back")
            lost = False

        while True:
            try:
                await self.client.watch_people(ready, self._on_person)
            except EventsError as err:
                if not lost:
                    _LOGGER.warning("The DVR's person events stopped, trying again: %s", err)
                lost = True
            await asyncio.sleep(wait)
            wait = min(wait * 2, RETRY_LAST)

    @callback
    def _on_person(self, channel: int) -> None:
        camera = self.settings["cameras"].get(str(channel))
        now = dt_util.now()
        if not camera or not camera["on"]:
            return
        if not within(camera["start"], camera["end"], now.time()):
            return
        last = self._sent.get(channel)
        if last is not None and time.monotonic() - last < camera["pause"] * 60:
            return
        self._sent[channel] = time.monotonic()
        _LOGGER.debug("Person on channel %s", channel)
        self.entry.async_create_background_task(
            self.hass,
            self.async_notify(channel, self.settings["phones"], now),
            f"{DOMAIN} person notice",
        )

    def _texts(self) -> dict[str, str]:
        language = (self.hass.config.language or "en").split("-")[0]
        return TEXTS.get(language, TEXTS["en"])

    def _name(self, channel: int) -> str:
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "camera", DOMAIN, f"{self.entry.entry_id}_ch{channel}"
        )
        given = entity_id and registry.async_get(entity_id).name
        return given or self._texts()["channel"].format(n=channel)

    async def async_notify(
        self, channel: int, chosen: list[str] | None, moment: datetime | None
    ) -> int:
        """Send one notice; without a moment it is a test. Answers how many phones took it."""
        available = phones(self.hass)
        targets = [s for s in available if chosen is None or s in chosen]
        if not targets:
            return 0
        texts = self._texts()
        live = f"{PANEL_PATH}?channel={channel}"
        if moment is None:
            message, url = texts["test"], live
        else:
            message = texts["seen"].format(time=moment.strftime("%H:%M"))
            second = moment.hour * 3600 + moment.minute * 60 + moment.second
            url = f"{live}&day={moment.date().isoformat()}&at={max(0, second - LEAD)}"
        data: dict[str, Any] = {
            "group": f"{DOMAIN}_{channel}",
            "url": url,
            "clickAction": url,
            "actions": [{"action": "URI", "title": texts["live"], "uri": live}],
        }
        if photo := await self._photo(channel):
            data["image"] = keep_photo(self.hass, photo)
        sent = 0
        for service in targets:
            try:
                await self.hass.services.async_call(
                    "notify",
                    service,
                    {
                        "title": texts["title"].format(name=self._name(channel)),
                        "message": message,
                        "data": data,
                    },
                    blocking=True,
                )
                sent += 1
            except HomeAssistantError as err:
                _LOGGER.warning("Could not send the notice to %s: %s", available[service], err)
        return sent

    async def _photo(self, channel: int) -> bytes | None:
        """A whole frame of the main stream; the DVR's own still is only 352x240."""
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_binary(self.hass),
                "-hide_banner", "-loglevel", "quiet", "-nostdin",
                "-rtsp_transport", "tcp", "-timeout", "10000000",
                "-i", rtsp_url(self.entry, channel, MAIN_SUBTYPE),
                "-an", "-frames:v", "1", "-vf", f"scale={PHOTO_SIZE}", "-q:v", "5",
                "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return await self.client.snapshot(channel)
        try:
            photo, _ = await asyncio.wait_for(proc.communicate(), PHOTO_TIMEOUT)
        except asyncio.TimeoutError:
            photo = b""
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return photo or await self.client.snapshot(channel)


@callback
def keep_photo(hass: HomeAssistant, photo: bytes) -> str:
    """Keep the newest photos in memory for the phones to fetch; answers the address."""
    photos: OrderedDict[str, bytes] = hass.data.setdefault(PHOTOS, OrderedDict())
    token = secrets.token_urlsafe(24)
    photos[token] = photo
    while len(photos) > PHOTOS_KEPT:
        photos.popitem(last=False)
    return f"{PHOTO_URL}/{token}.jpg"


class PhotoView(HomeAssistantView):
    """The photo of a notice; the app asks with the user's own login."""

    url = PHOTO_URL + "/{token}.jpg"
    name = f"api:{DOMAIN}:photo"

    async def get(self, request: web.Request, token: str) -> web.Response:
        photo = request.app["hass"].data.get(PHOTOS, {}).get(token)
        if photo is None:
            raise web.HTTPNotFound
        return web.Response(
            body=photo, content_type="image/jpeg", headers={"Cache-Control": "no-store"}
        )


@callback
def async_setup_alerts(hass: HomeAssistant) -> None:
    """Register the view and the commands, once per Home Assistant run."""
    hass.http.register_view(PhotoView)
    websocket_api.async_register_command(hass, websocket_get_alerts)
    websocket_api.async_register_command(hass, websocket_set_alerts)
    websocket_api.async_register_command(hass, websocket_test_alert)


async def async_remove_alerts(hass: HomeAssistant, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()


def _loaded_alerts(hass, connection, msg) -> PersonAlerts | None:
    entry, _client = loaded_entry(hass, msg.get("entry_id"))
    alerts = entry and hass.data[DOMAIN][entry.entry_id].get(DATA_ALERTS)
    if not alerts:
        connection.send_error(msg["id"], "not_loaded", "DVR not loaded")
    return alerts or None


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/alerts/get", vol.Optional("entry_id"): str}
)
@websocket_api.require_admin
@callback
def websocket_get_alerts(hass, connection, msg):
    """The choices of each camera and the phones that can get notices."""
    if not (alerts := _loaded_alerts(hass, connection, msg)):
        return
    entry = alerts.entry
    connection.send_result(
        msg["id"],
        {
            "entry_id": entry.entry_id,
            "channels": entry.options.get(
                CONF_CHANNELS, entry.data.get(CONF_CHANNELS, DEFAULT_CHANNELS)
            ),
            "pauses": PAUSES,
            "available": [{"id": k, "name": v} for k, v in phones(hass).items()],
            **alerts.settings,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/alerts/set",
        vol.Required("cameras"): {vol.Match(r"^[1-9]\d?$"): CAMERA_SCHEMA},
        vol.Optional("phones", default=None): vol.Any(None, [str]),
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_set_alerts(hass, connection, msg):
    if alerts := _loaded_alerts(hass, connection, msg):
        await alerts.async_set(msg["cameras"], msg["phones"])
        connection.send_result(msg["id"], {"saved": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/alerts/test",
        vol.Required("channel"): vol.All(int, vol.Range(min=1)),
        vol.Optional("phones", default=None): vol.Any(None, [str]),
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_test_alert(hass, connection, msg):
    """Send a notice now, with the camera's picture, to see it arrive."""
    if alerts := _loaded_alerts(hass, connection, msg):
        sent = await alerts.async_notify(msg["channel"], msg["phones"], None)
        connection.send_result(msg["id"], {"sent": sent})
