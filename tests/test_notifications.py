"""Messages chosen on the settings page."""

import datetime as dt

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .test_integration import entry, machine, mock_all, slot, tt


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    return


@pytest.fixture
async def home(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory):
    """Two people: Anna with a phone and a tablet, Bo with a phone."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    hass.config.language = "da"
    freezer.move_to("2026-12-20T17:00:00+01:00")
    mock_all(
        aioclient_mock,
        [machine(1, 1, "Idle"), machine(2, 1, "Idle")],
        tt((1, [slot("2026-12-21T09:00:00", "2026-12-21T11:00:00")])),
        reservations=[
            {"MachineNumber": n, "Start": "2026-12-20T18:00:00", "End": "2026-12-20T20:00:00"}
            for n in (1, 2)
        ],
    )
    anna = await hass.auth.async_create_user("Anna")
    bo = await hass.auth.async_create_user("Bo")
    await hass.auth.async_create_user("Uden telefon")
    phones = {}
    for name, user in (("Anna Phone", anna), ("Anna Tablet", anna), ("Bo Phone", bo)):
        phone = MockConfigEntry(domain="mobile_app", data={"user_id": user.id, "device_name": name})
        phone.add_to_hass(hass)
        phones[name] = phone.entry_id
    calls: list[ServiceCall] = []
    for service in ("anna_phone", "anna_tablet", "bo_phone"):
        hass.services.async_register("notify", f"mobile_app_{service}", calls.append)
    hass.services.async_register("notify", "telegram", calls.append)
    return {"anna": anna.id, "bo": bo.id, "phones": phones, "calls": calls}


async def setup(hass: HomeAssistant, **options) -> MockConfigEntry:
    e = entry()
    e.add_to_hass(hass)
    hass.config_entries.async_update_entry(e, options=options)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    return e


def sent(home) -> list[tuple[str, str]]:
    return [(c.service.removeprefix("mobile_app_"), c.data["message"]) for c in home["calls"]]


async def test_choosing_people_and_devices(hass: HomeAssistant, home) -> None:
    e = await setup(hass, done_to=["user:gone", f"user:{home['bo']}"])
    flow = await hass.config_entries.options.async_init(e.entry_id)
    fields = {k.schema: k for k in flow["data_schema"].schema["messages"].schema.schema}
    # Somebody who is gone must not block saving.
    assert fields["done_to"].description["suggested_value"] == [f"user:{home['bo']}"]
    selector = flow["data_schema"].schema["messages"].schema.schema["watchdog_to"]
    assert [o["label"] for o in selector.config["options"]] == [
        "🐕 Den, der tænder vagthunden", "👤 Anna", "👤 Bo",
        "📱 Anna Phone", "📱 Anna Tablet", "📱 Bo Phone", "🔔 telegram",
    ]
    to = [f"user:{home['anna']}", "service:telegram"]
    await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "messages": {"done_to": to, "done_minutes": 10.0},
            "free_times": {}, "watchdog": {}, "status_page": {}, "updates": {},
        },
    )
    await hass.async_block_till_done()
    assert e.options["done_to"] == to
    assert e.options["done_minutes"] == 10


async def test_done_messages(hass: HomeAssistant, home) -> None:
    e = await setup(
        hass, done_minutes=5, open_path="/lovelace",
        # Anna's phone is named twice, but gets one message.
        done_to=[f"user:{home['anna']}", f"phone:{home['phones']['Anna Phone']}", "service:telegram"],
    )
    run = {"machine": 1, "machine_name": "Klatvask", "config_entry_id": e.entry_id}
    for left in (6, 5, 4):
        hass.bus.async_fire(
            "mielelogic_laundry_soon",
            {**run, "minutes_left": left, "finish": "2026-12-20T17:05:00+01:00"},
        )
    hass.bus.async_fire("mielelogic_laundry_finished", run)
    hass.bus.async_fire("mielelogic_laundry_finished", {**run, "config_entry_id": "another"})
    await hass.async_block_till_done()
    everyone = ("anna_phone", "anna_tablet", "telegram")
    assert sent(home) == [(who, "Klatvask 1 er færdig ca. kl. 17:05.") for who in everyone] + [
        (who, "Klatvask 1 er færdig.") for who in everyone
    ]
    soon, done = home["calls"][0].data["data"], home["calls"][3].data["data"]
    assert soon["tag"] == done["tag"] and soon["url"] == "/lovelace"
    assert "data" not in home["calls"][2].data  # telegram knows no phone extras


async def test_one_reminder_for_a_booked_time(
    hass: HomeAssistant, home, freezer: FrozenDateTimeFactory
) -> None:
    await setup(hass, reminder_to=[f"phone:{home['phones']['Bo Phone']}"], reminder_minutes=20)
    for minute in (39, 40, 41, 50):
        freezer.move_to(f"2026-12-20T17:{minute}:00+01:00")
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert len(home["calls"]) == (minute >= 40)
    assert sent(home) == [("bo_phone", "Klatvask 1 og Klatvask 2 er jeres kl. 18:00 (om 20 min).")]


async def test_watchdog_message_books_and_cancels(hass: HomeAssistant, home) -> None:
    e = await setup(hass, watchdog_to=["starter"])
    e.runtime_data.start_watchdog(user_id=home["bo"])
    await e.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert sent(home) == [("bo_phone", "Klatvask 1 i morgen kl. 09:00–11:00 (2,0 t).")]
    button = home["calls"][0].data["data"]["actions"][1]
    assert button["title"] == "Book"

    booking = {"machine": 1, "start": "2026-12-21T09:00:00+01:00", "end": "2026-12-21T11:00:00+01:00"}
    booked = async_mock_service(hass, "mielelogic", "book", response=booking)
    cancelled = async_mock_service(hass, "mielelogic", "cancel")
    hass.bus.async_fire("mobile_app_notification_action", {"action": button["action"]})
    await hass.async_block_till_done()
    assert booked[0].data == {
        "config_entry_id": e.entry_id, "machine": 1, "start": "2026-12-21T09:00:00+01:00",
    }
    assert sent(home)[1:] == [("bo_phone", "Klatvask 1 i morgen kl. 09:00–11:00.")]

    undo = home["calls"][1].data["data"]["actions"][0]
    hass.bus.async_fire("mobile_app_notification_action", {"action": undo["action"]})
    await hass.async_block_till_done()
    assert len(cancelled) == 1
    assert sent(home)[2:] == [("bo_phone", "Klatvask 1 i morgen kl. 09:00 er givet fri igen.")]

    async_mock_service(hass, "mielelogic", "book", raise_exception=HomeAssistantError("taken"))
    hass.bus.async_fire("mobile_app_notification_action", {"action": button["action"]})
    await hass.async_block_till_done()
    assert home["calls"][3].data["title"] == "⚠️ Booking fejlede"


async def test_one_failing_phone_does_not_stop_the_others(hass: HomeAssistant, home) -> None:
    def fail(call: ServiceCall) -> None:
        raise HomeAssistantError("no push")

    hass.services.async_register("notify", "mobile_app_anna_phone", fail)
    e = await setup(hass, watchdog_to=[f"user:{home['anna']}"], notify_min_minutes=90)
    hass.config_entries.async_get_entry(e.entry_id).runtime_data.start_watchdog(
        dt_util.now() - dt.timedelta(minutes=1)
    )
    e.runtime_data._check_watchdog(dt_util.now(), [])
    await hass.async_block_till_done()
    text = "Der kom ingen ledig tid på mindst 1,5 t inden for de næste 48 timer."
    assert sent(home) == [("anna_tablet", text)]


async def test_nobody_chosen_sends_nothing(hass: HomeAssistant, home) -> None:
    e = await setup(hass)
    e.runtime_data.start_watchdog(user_id=home["bo"])
    await e.runtime_data.async_refresh()
    e.runtime_data.notifier.async_remind(dt_util.parse_datetime("2026-12-20T17:55:00+01:00"))
    await hass.async_block_till_done()
    assert home["calls"] == []


async def test_a_dryer_is_said_in_the_title(hass: HomeAssistant, home) -> None:
    e = await setup(hass, done_minutes=5, done_to=["service:telegram"])
    run = {"machine": 3, "machine_name": "Stor vask", "type": "dryer",
           "config_entry_id": e.entry_id}
    hass.bus.async_fire(
        "mielelogic_laundry_soon",
        {**run, "minutes_left": 5, "finish": "2026-12-20T17:05:00+01:00"},
    )
    hass.bus.async_fire("mielelogic_laundry_finished", run)
    await hass.async_block_till_done()
    assert [(c.data["title"], c.data["message"]) for c in home["calls"]] == [
        ("🧺 Tørretumbler snart færdig", "Tørretumbler 3 er færdig ca. kl. 17:05."),
        ("✅ Tørretumbler færdig", "Tørretumbler 3 er færdig."),
    ]
