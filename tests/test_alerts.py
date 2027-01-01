"""Notices of people: what the DVR says, which cameras tell, when, and what reaches the phone."""
from __future__ import annotations

import asyncio
from datetime import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.intelbras_dvr import alerts as module
from custom_components.intelbras_dvr.alerts import PersonAlerts, within
from custom_components.intelbras_dvr.const import DATA_ALERTS, DOMAIN
from custom_components.intelbras_dvr.dvr import EventsError, IntelbrasClient

LOGIN = {"username": "dvr-user", "password": "dvr-pass"}
DATA = {"host": "10.0.50.2", "channels": 4, **LOGIN}
# As captured from an MHDX: parts of a multipart answer, channels 0-based.
STREAM = (
    "--myboundary\r\nContent-Type: text/plain\r\nContent-Length:9\r\n\r\nHeartbeat\r\n\r\n"
    "--myboundary\r\n\r\nCode=SmartMotionHuman;action=Start;index=2;data={\r\n"
    '   "object" : [ { "HumanID" : 0, "Rect" : [ 888, 629, 1018, 1007 ] } ]\r\n}\r\n\r\n'
    "--myboundary\r\n\r\nCode=SmartMotionHuman;action=Stop;index=2\r\n\r\n"
    "--myboundary\r\n\r\nCode=VideoMotion;action=Start;index=1;data={\r\n}\r\n\r\n"
    "--myboundary\r\n\r\nCode=SmartMotionHuman;action=Start;index=0;data={\r\n}\r\n\r\n"
)


def _camera(on=True, start=None, end=None, pause=5):
    return {"on": on, "start": start, "end": end, "pause": pause}


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def alerts(hass: HomeAssistant, entry):
    """Alerts that never reach a DVR."""
    client = IntelbrasClient(DATA["host"], **LOGIN)

    async def quiet(_ready, _person):
        await asyncio.Event().wait()

    with (
        patch.object(client, "watch_people", side_effect=quiet),
        patch.object(PersonAlerts, "_photo", AsyncMock(return_value=b"jpeg")),
    ):
        made = PersonAlerts(hass, entry, client)
        yield made
        made.async_stop()


async def _seen(hass, alerts, *channels) -> None:
    for channel in channels:
        alerts._on_person(channel)
    await hass.async_block_till_done(wait_background_tasks=False)
    await asyncio.sleep(0)
    for task in list(alerts.entry._background_tasks):
        if task is not alerts._task:
            await task


@respx.mock
async def test_only_arriving_people_count() -> None:
    respx.get(url__startswith="http://10.0.50.2/cgi-bin/eventManager.cgi").respond(text=STREAM)
    seen, ready = [], []
    with pytest.raises(EventsError):
        await IntelbrasClient("10.0.50.2", **LOGIN).watch_people(lambda: ready.append(1), seen.append)
    assert seen == [3, 1]
    assert ready == [1]


@respx.mock
async def test_refused_login_is_not_insisted_on() -> None:
    route = respx.get(url__startswith="http://10.0.50.2/").respond(401)
    client = IntelbrasClient("10.0.50.2", **LOGIN)
    for _ in range(3):
        with pytest.raises(EventsError):
            await client.watch_people(lambda: None, lambda _channel: None)
    assert route.call_count == 1


@respx.mock
async def test_dead_line_is_an_events_error() -> None:
    respx.get(url__startswith="http://10.0.50.2/").mock(side_effect=httpx.ReadTimeout("silent"))
    with pytest.raises(EventsError):
        await IntelbrasClient("10.0.50.2", **LOGIN).watch_people(lambda: None, lambda _channel: None)


@pytest.mark.parametrize(
    ("start", "end", "now", "inside"),
    [
        (None, None, "03:00", True),
        ("08:00", "18:00", "12:00", True),
        ("08:00", "18:00", "18:00", False),
        ("22:00", "06:00", "23:30", True),
        ("22:00", "06:00", "05:59", True),
        ("22:00", "06:00", "06:00", False),
        ("22:00", "06:00", "12:00", False),
        ("07:00", "07:00", "12:00", True),
    ],
)
def test_hours(start, end, now, inside) -> None:
    assert within(start, end, time.fromisoformat(now)) is inside


async def test_only_chosen_cameras_tell(hass: HomeAssistant, alerts) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    await alerts.async_set({"1": _camera(on=False), "2": _camera()}, None)
    await _seen(hass, alerts, 1, 2, 3)
    assert [call.data["data"]["group"] for call in calls] == [f"{DOMAIN}_2"]


async def test_pause_between_notices_is_per_camera(hass: HomeAssistant, alerts) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    await alerts.async_set({"1": _camera(pause=5), "2": _camera(pause=1)}, None)
    with patch.object(module.time, "monotonic", return_value=1000.0) as now:
        await _seen(hass, alerts, 1, 1, 2)
        assert len(calls) == 2
        now.return_value = 1000.0 + 61
        await _seen(hass, alerts, 1, 2)
        assert len(calls) == 3
        now.return_value = 1000.0 + 301
        await _seen(hass, alerts, 1)
        assert len(calls) == 4


async def test_outside_the_hours_nothing_is_sent(hass: HomeAssistant, alerts, freezer) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    await alerts.async_set({"1": _camera(start="22:00", end="06:00")}, None)
    midday = dt_util.now().replace(hour=12, minute=0, second=0)
    freezer.move_to(midday)
    await _seen(hass, alerts, 1)
    assert not calls
    freezer.move_to(midday.replace(hour=23))
    await _seen(hass, alerts, 1)
    assert len(calls) == 1


async def test_what_reaches_the_phone(hass: HomeAssistant, alerts, freezer) -> None:
    hass.config.language = "pt-BR"
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    other = async_mock_service(hass, "notify", "mobile_app_other")
    async_mock_service(hass, "notify", "email")
    await alerts.async_set({"3": _camera()}, ["mobile_app_phone", "email"])
    freezer.move_to(dt_util.now().replace(month=3, day=4, hour=14, minute=32, second=10))
    await _seen(hass, alerts, 3)
    assert not other
    sent = calls[0].data
    assert sent["title"] == "Pessoa · Canal 3"
    assert sent["message"] == "Às 14:32. Toque para ver a gravação."
    day = dt_util.now().date().isoformat()
    at = 14 * 3600 + 32 * 60 + 10 - 3
    assert sent["data"]["url"] == f"/intelbras-dvr?channel=3&day={day}&at={at}"
    assert sent["data"]["image"].startswith("/api/intelbras_dvr/photo/")
    assert sent["data"]["actions"][0]["uri"] == "/intelbras-dvr?channel=3"


async def test_notice_goes_without_a_photo(hass: HomeAssistant, alerts) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    with patch.object(PersonAlerts, "_photo", AsyncMock(return_value=None)):
        assert await alerts.async_notify(1, None, None) == 1
    assert "image" not in calls[0].data["data"]


async def test_dvr_is_only_heard_while_some_camera_tells(hass: HomeAssistant, alerts) -> None:
    await alerts.async_start()
    assert alerts._task is None
    await alerts.async_set({"1": _camera()}, None)
    task = alerts._task
    assert task and not task.done()
    await alerts.async_set({"1": _camera(), "2": _camera()}, None)
    assert alerts._task is task
    await alerts.async_set({"1": _camera(on=False)}, None)
    assert alerts._task is None


async def test_listening_comes_back_after_a_drop(hass: HomeAssistant, entry, caplog) -> None:
    client = IntelbrasClient(DATA["host"], **LOGIN)
    back = asyncio.Event()
    tries = 0

    async def watch(ready, _person):
        nonlocal tries
        tries += 1
        if tries < 3:
            raise EventsError("gone")
        ready()
        back.set()
        await asyncio.Event().wait()

    alerts = PersonAlerts(hass, entry, client)
    with patch.object(client, "watch_people", side_effect=watch), patch.object(module, "RETRY_FIRST", 0):
        await alerts.async_set({"1": _camera()}, None)
        await asyncio.wait_for(back.wait(), 2)
        alerts.async_stop()
    assert caplog.text.count("person events stopped") == 1


async def test_choices_survive_and_go_with_the_entry(hass: HomeAssistant, entry, alerts) -> None:
    await alerts.async_set({"2": _camera(start="22:00", end="06:00", pause=15)}, ["mobile_app_phone"])
    again = PersonAlerts(hass, entry, alerts.client)
    await again.async_start()
    again.async_stop()
    assert again.settings == alerts.settings
    await module.async_remove_alerts(hass, entry.entry_id)
    empty = PersonAlerts(hass, entry, alerts.client)
    await empty.async_start()
    assert empty.settings == {"cameras": {}, "phones": None}


@pytest.fixture
async def served(hass: HomeAssistant, entry, alerts):
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "websocket_api", {})
    hass.data[DOMAIN] = {entry.entry_id: {"client": alerts.client, DATA_ALERTS: alerts}}
    module.async_setup_alerts(hass)
    return alerts


async def test_photo_needs_a_login(hass: HomeAssistant, served, hass_client, hass_client_no_auth) -> None:
    url = module.keep_photo(hass, b"jpeg")
    assert (await (await hass_client_no_auth()).get(url)).status == 401
    client = await hass_client()
    answer = await client.get(url)
    assert (answer.status, await answer.read(), answer.content_type) == (200, b"jpeg", "image/jpeg")
    assert (await client.get("/api/intelbras_dvr/photo/other.jpg")).status == 404
    for _ in range(module.PHOTOS_KEPT):
        module.keep_photo(hass, b"newer")
    assert (await client.get(url)).status == 404


async def test_commands(hass: HomeAssistant, served, hass_ws_client) -> None:
    calls = async_mock_service(hass, "notify", "mobile_app_phone")
    ws = await hass_ws_client()

    async def ask(**message):
        await ws.send_json_auto_id(message)
        return await ws.receive_json()

    got = (await ask(type="intelbras_dvr/alerts/get"))["result"]
    assert (got["channels"], got["cameras"], got["phones"]) == (4, {}, None)
    assert got["available"] == [{"id": "mobile_app_phone", "name": "phone"}]
    for bad in ({"0": {"on": True}}, {"1": {"on": True, "start": "25:00"}}, {"1": {"on": True, "pause": 0}}):
        assert not (await ask(type="intelbras_dvr/alerts/set", cameras=bad))["success"]
    assert (await ask(type="intelbras_dvr/alerts/set", cameras={"1": {"on": True}}))["success"]
    assert served.settings["cameras"] == {"1": _camera()}
    assert (await ask(type="intelbras_dvr/alerts/test", channel=2))["result"] == {"sent": 1}
    assert len(calls) == 1


async def test_only_admins_choose(hass: HomeAssistant, served, hass_ws_client, hass_read_only_access_token) -> None:
    ws = await hass_ws_client(hass, hass_read_only_access_token)
    await ws.send_json_auto_id({"type": "intelbras_dvr/alerts/get"})
    assert (await ws.receive_json())["error"]["code"] == "unauthorized"
