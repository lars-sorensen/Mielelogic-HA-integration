"""The laundry's own status page: parsing, signing in and the finish time."""

import datetime as dt
from http.cookies import SimpleCookie
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.mielelogic.api import AUTH_URL
from custom_components.mielelogic.const import (
    CONF_CLOSES,
    CONF_LOCAL_PAGE,
    CONF_OPENS,
    CONF_WATCHDOG_MAX_HOURS,
    EVENT_LAUNDRY_FINISHED,
    EVENT_LAUNDRY_SOON,
)
from custom_components.mielelogic.local_page import (
    LocalRun,
    LocalRuns,
    LocalStatus,
    local_cookie_jar,
    parse_status,
    status_links,
)

from .test_integration import (
    DETAILS,
    LAUNDRY,
    RESERVATIONS,
    STATES,
    TIMETABLE,
    TRANSACTIONS,
    entry,
    machine,
    mock_all,
    tt,
)

HOST = "http://laundry.example"
PAID = [
    {"SerialNumber": str(LAUNDRY), "MachineNumber": n, "TransactionTime": "2026-12-25T12:00:00"}
    for n in (5, 6)
]
LOGIN = f"{HOST}/login?session=SECRETCODE"
PAGE = f"{HOST}/fwd/200.200.200.101/?CP=1"
CARD = "1234567890"


def row(number, group, model, status, title):
    # Same shape as the real page: no </td>, line breaks inside a title.
    return (
        f'<TR><TD ALIGN=right><TD>   {number}<TD><A HREF="{HOST}/fwd/200.200.200.102">'
        f"200.200.200.102</A><TD>{LAUNDRY}<TD><B>{group}</B>"
        f'<TD title="Tilslutning: LAN (MAC) ">58<TD title="TronicID: 1, Kommunikation: JA\n'
        f'Service: E1  PWM1">{model}<TD title="Timer">195<TD title="">XKM ID:1'
        f'<TD title="{title}">{status}<TD></TR>\n'
    )


def page(*rows):
    return (
        "<html><body><table border=0><tr><td><a href=/>Teknisk Opsætning</a><td>x</table>"
        "<table><tr><td>Lokal tid: 25-12-2026<BR>"
        '<TABLE BORDER=1><TR><TD><TD>Nr:<TD>IP:<TD>SerieNr:<TD>Gruppe:<TD title="M1: LAN\n">Type:'
        '<TD>Tekst:<TD title="Driftstimer">DT:<TD>Version:<TD>Status:<TD>Server:</TR>'
        + "".join(rows)
        + "</TABLE><BR></tr></table></body></html>"
    )


def left(minutes, card=CARD):
    return f"Resttid: {minutes} min.  - {card} (99)"


def test_parse_keeps_only_own_runs() -> None:
    html = page(
        row(4, "Storvask", "PWM 907", "Standby", "Reserveret indtil i morgen kl.  9:00"),
        row(5, "Storvask", "PWM 907", "Optaget,3.Skyl,K", left(3)),
        row(6, "Storvask", "PWM 908", "Optaget,K", left(7)),
        row(1, "Klatvask", "PWM 907", "Optaget,K", left(20, "555")),
        row(2, "Klatvask", "PWM 907", "Optaget,K", ""),
    )
    status = parse_status(html, LAUNDRY, [CARD])
    assert status == LocalStatus(
        {5: LocalRun(5, "Storvask", "washer", 3), 6: LocalRun(6, "Storvask", "washer", 7)},
        frozenset({2}),
        frozenset({4}),
        others=frozenset({1}),
    )
    assert "555" not in repr(status) and CARD not in repr(status)


def test_parse_page_without_table() -> None:
    assert parse_status("<html><body>Log ind</body></html>", LAUNDRY, [CARD]) is None


async def test_cookies_are_sent_back_unquoted() -> None:
    jar = local_cookie_jar()
    jar.update_cookies(SimpleCookie("session=QUJD=="), URL(HOST))
    header = jar.filter_cookies(URL(PAGE)).output(header="", sep=";").strip()
    assert header == "session=QUJD=="


def test_only_status_links_are_followed() -> None:
    html = (
        "<a href=/fwd/200.200.200.101/screen>panel</a><a href='/fwd/200.200.200.101/?CP=1'>s</a>"
        "<a href=/fwd/200.200.200.101/Tech>t</a><a href=http://other.example/fwd/1.2.3.4/>o</a>"
        "<a href='/fwd/200.200.200.101/?CP=9'>x</a>"
    )
    assert status_links(html, LOGIN) == [PAGE]


def test_runs_survive_a_short_outage_only() -> None:
    now = dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.UTC)
    runs = LocalRuns()
    runs.update(LocalStatus({5: LocalRun(5, "Storvask", "washer", 10)}, frozenset()), now)
    assert runs.current(now + dt.timedelta(minutes=4))[0].remaining == 6
    assert runs.current(now + dt.timedelta(minutes=14))[0].remaining == 0
    # In use without a time left: still running, but not for ever.
    runs.update(LocalStatus({}, frozenset({5})), now + dt.timedelta(minutes=14))
    assert runs.current(now + dt.timedelta(minutes=30))
    assert runs.current(now + dt.timedelta(minutes=41)) == []
    assert not runs
    runs.update(LocalStatus({5: LocalRun(5, "Storvask", "washer", 10)}, frozenset()), now)
    assert runs.current(now + dt.timedelta(minutes=16)) == []


def local_entry() -> MockConfigEntry:
    e = entry()
    return MockConfigEntry(
        domain=e.domain, version=2, unique_id=e.unique_id, data=dict(e.data),
        options={CONF_LOCAL_PAGE: True},
    )


def mock_laundry(
    aioclient_mock, html, landing=None, booked=True, transactions=None, states=None, **kwargs
):
    reserved = machine(5, 2, "Reserved until", "19:00", name="Stor vask")
    mock_all(
        aioclient_mock,
        states or [machine(4, 2, "Reserved until", "19:00", name="Stor vask"), reserved],
        tt((4, []), (5, [])),
        reservations=[{"MachineNumber": 4, "Start": "2026-12-25T12:00:00",
                       "End": "2026-12-25T14:00:00"}] if booked else [],
        transactions=transactions,
    )
    aioclient_mock.get(DETAILS, json={
        "ResultOK": True, "Cards": [{"CardContent": CARD}],
        "AccessibleLaundries": [{"LaundryNumber": str(LAUNDRY), "LocalSignInUrl": LOGIN}],
    })
    aioclient_mock.get(LOGIN, text=landing or f"<a href='{PAGE}'>Startside</a>", **kwargs)
    aioclient_mock.get(PAGE, text=html)


async def tick(hass, freezer, minutes=1):
    for _ in range(minutes):
        freezer.tick(dt.timedelta(minutes=1, seconds=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


def page_calls(aioclient_mock):
    return [c for c in aioclient_mock.mock_calls if str(c[1]).startswith(HOST)]


@pytest.fixture
async def at_noon(hass: HomeAssistant, enable_custom_integrations, freezer: FrozenDateTimeFactory):
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-12-25T12:01:00+01:00")


async def test_finish_time_during_reservation(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    both = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(10)),
                row(6, "Storvask", "PWM 908", "Optaget,K", left(16)))
    mock_laundry(aioclient_mock, both, transactions=PAID)
    finished = []
    hass.bus.async_listen(EVENT_LAUNDRY_FINISHED, lambda ev: finished.append(ev.data["machine"]))
    soon = []
    hass.bus.async_listen(
        EVENT_LAUNDRY_SOON, lambda ev: soon.append((ev.data["machine"], ev.data["minutes_left"]))
    )
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    a_minute_later = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(9)),
                          row(6, "Storvask", "PWM 908", "Optaget,K", left(15)))
    mock_laundry(aioclient_mock, a_minute_later, transactions=PAID)
    await tick(hass, freezer)

    assert hass.states.get("sensor.stor_vask_5_status").state == "running"
    assert hass.states.get("sensor.stor_vask_5_time_remaining").state == "9"
    assert hass.states.get("sensor.stor_vask_4_status").state == "reserved"
    assert hass.states.get("sensor.storvask_6_status") is None  # no half-known device
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "on"
    finish = hass.states.get("sensor.vaskeriet_my_laundry_finishes")
    assert dt.datetime.fromisoformat(finish.state) == dt.datetime(2026, 12, 25, 11, 17, tzinfo=dt.UTC)
    assert [m["machine"] for m in finish.attributes["machines"]] == [5, 6]

    # Machine 5 is done; the API says "reserved" all along.
    one = page(row(5, "Storvask", "PWM 907", "Standby", "Reserveret indtil kl. 19:00"),
               row(6, "Storvask", "PWM 908", "Optaget,K", left(4)))
    mock_laundry(aioclient_mock, one, transactions=PAID)
    await tick(hass, freezer, 5)
    assert finished == [5]
    assert hass.states.get("sensor.stor_vask_5_status").state == "reserved"
    # The remembered session is used, not a new sign-in.
    assert {str(c[1]) for c in page_calls(aioclient_mock)} == {PAGE}

    mock_laundry(aioclient_mock, page(row(6, "Storvask", "PWM 908", "Standby", "Ledig ")))
    await tick(hass, freezer, 2)
    assert finished == [5, 6]
    # Every minute once, although the page was read every second minute.
    assert len(soon) == len(set(soon))
    assert {(6, m) for m in range(5, 31)} <= set(soon)
    assert hass.states.get("sensor.vaskeriet_my_laundry_finishes").state == "unknown"


async def test_page_failure_keeps_api_data_and_hides_link(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture,
) -> None:
    mock_laundry(aioclient_mock, "", transactions=PAID, status=500)
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 5)
    assert hass.states.get("sensor.stor_vask_5_status").state == "reserved"
    assert e.runtime_data.local_error == "sign-in returned 500"
    assert len(page_calls(aioclient_mock)) == 1  # backs off
    assert "status page" in caplog.text
    ours = [r.getMessage() for r in caplog.records if "mielelogic" in r.name]
    assert not any("SECRETCODE" in m or CARD in m for m in ours)


async def test_page_is_left_alone(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Never read without the option."""
    mock_laundry(aioclient_mock, page())
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await tick(hass, freezer, 3)
    assert page_calls(aioclient_mock) == []


async def test_wash_without_reservation(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A payment is enough, also on a machine the API leaves out."""
    paid = [{"SerialNumber": str(LAUNDRY), "MachineNumber": 6,
             "TransactionTime": "2026-12-25T12:04:00"}]
    mock_laundry(aioclient_mock, page(), booked=False)
    finished = []
    hass.bus.async_listen(EVENT_LAUNDRY_FINISHED, lambda ev: finished.append(ev.data["machine"]))
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await tick(hass, freezer, 3)

    running = page(row(6, "Storvask", "PWM 908", "Optaget,K", left(30)))
    mock_laundry(aioclient_mock, running, booked=False, transactions=paid)
    await tick(hass, freezer, 6)
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "on"
    assert hass.states.get("sensor.vaskeriet_my_laundry_finishes").state != "unknown"

    freezer.tick(dt.timedelta(minutes=15))
    done = page(row(6, "Storvask", "PWM 908", "Standby", "Ledig "))
    mock_laundry(aioclient_mock, done, booked=False, transactions=paid)
    await tick(hass, freezer, 3)
    assert finished == [6]
    before = len(page_calls(aioclient_mock))
    await tick(hass, freezer, 12)
    assert len(page_calls(aioclient_mock)) - before <= 3  # over: back to every 5 minutes


async def test_settings_page(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker
) -> None:
    """Settings from before the sections are kept, and stored flat as before."""
    mock_laundry(aioclient_mock, page())
    e = entry()
    e.add_to_hass(hass)
    hass.config_entries.async_update_entry(e, options={"scan_minutes": 7})
    assert await hass.config_entries.async_setup(e.entry_id)
    flow = await hass.config_entries.options.async_init(e.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "messages": {},
            "free_times": {"notify_min_minutes": 90.0},
            "watchdog": {CONF_WATCHDOG_MAX_HOURS: 12.0},
            "status_page": {CONF_LOCAL_PAGE: True, CONF_CLOSES: "22:30:00"},
            "updates": {},
        },
    )
    await hass.async_block_till_done()
    assert e.options == {
        "next_available_min_minutes": 70, "notify_min_minutes": 90, "notify_horizon_hours": 48,
        "watchdog_horizon_hours": 48, "watchdog_max_hours": 12,
        "local_page": True, "opens": "07:00:00", "closes": "22:30:00",
        "scan_minutes": 7, "done_minutes": 5, "reminder_minutes": 15,
    }
    e.runtime_data.start_watchdog()
    left = e.runtime_data.data.watchdog_until - dt_util.now()
    assert dt.timedelta(hours=11, minutes=59) < left <= dt.timedelta(hours=12)


@pytest.mark.parametrize(
    ("opens", "closes", "open_at"),
    [
        ("07:00:00", "21:00:00", {"07:00", "12:00", "20:59"}),
        ("06:30:00", "01:00:00", {"00:59", "07:00", "12:00", "20:59", "21:00"}),
        ("00:00:00", "00:00:00", {"00:59", "03:00", "07:00", "12:00", "20:59", "21:00"}),
    ],
)
async def test_opening_hours(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    opens: str, closes: str, open_at: set[str],
) -> None:
    mock_laundry(aioclient_mock, page())
    e = local_entry()
    e.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        e, options={**e.options, CONF_OPENS: opens, CONF_CLOSES: closes}
    )
    assert await hass.config_entries.async_setup(e.entry_id)
    times = ["00:59", "03:00", "07:00", "12:00", "20:59", "21:00"]
    today = dt_util.now()
    assert open_at == {
        t for t in times
        if e.runtime_data._laundry_open(today.replace(hour=int(t[:2]), minute=int(t[3:])))
    }


async def test_a_read_every_minute_of_a_wash(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 50 minute wash during a reservation, and few reads before it is paid."""
    mock_laundry(aioclient_mock, page())
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await tick(hass, freezer, 10)
    assert str([c[1] for c in page_calls(aioclient_mock)]).count("/fwd/") <= 3  # not washing

    paid = [{**PAID[0], "TransactionTime": "2026-12-25T12:11:00"}]
    reads = 0
    for minutes in range(50, 0, -1):
        html = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(minutes)))
        mock_laundry(aioclient_mock, html, transactions=paid)
        await tick(hass, freezer)
        reads += str([c[1] for c in page_calls(aioclient_mock)]).count("/fwd/")
    assert 45 <= reads <= 50
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "on"


# ------------------------------------------------------------ when things fail


@pytest.fixture
def events(hass: HomeAssistant):
    """(minute, kind, machine) of every 5-minute warning and every finish."""
    log = []

    def note(kind):
        def _add(ev):
            if kind == "done" or ev.data["minutes_left"] == 5:
                name = f"{ev.data['machine_name']} {ev.data['machine']}"
                log.append((dt_util.now().strftime("%H:%M"), kind, name))
        return _add

    hass.bus.async_listen(EVENT_LAUNDRY_SOON, note("soon"))
    hass.bus.async_listen(EVENT_LAUNDRY_FINISHED, note("done"))
    return log


async def run_until(hass, freezer, clock):
    """Tick on whole minutes, like the real clock."""
    end = dt.datetime.fromisoformat(f"2026-12-25T{clock}:00+01:00")
    while dt_util.now() < end:
        freezer.move_to(min(dt_util.now().replace(second=0, microsecond=0)
                            + dt.timedelta(minutes=1), end))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def start(hass, e):
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()


async def test_signs_in_again_when_the_session_ended(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    html = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(40)))
    mock_laundry(aioclient_mock, html, transactions=PAID)
    e = local_entry()
    await start(hass, e)
    assert e.runtime_data.local_error is None

    mock_laundry(aioclient_mock, "", landing=html, transactions=PAID)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if str(m._url) != PAGE]
    aioclient_mock.get(PAGE, status=401)
    await run_until(hass, freezer, "12:12")
    assert [str(c[1]) for c in page_calls(aioclient_mock)] [:2] == [PAGE, LOGIN]
    assert e.runtime_data.local_error is None


async def test_messages_come_on_time_while_everything_is_down(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    html = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(30)))
    mock_laundry(aioclient_mock, html, transactions=PAID)
    await start(hass, local_entry())
    aioclient_mock.clear_requests()
    aioclient_mock.post(AUTH_URL, status=503)
    for url in (STATES, TIMETABLE, RESERVATIONS, TRANSACTIONS, DETAILS, PAGE):
        aioclient_mock.get(url, status=503)
    await run_until(hass, freezer, "12:50")
    assert events[0] == ("12:26", "soon", "Stor vask 5")
    assert [e[1:] for e in events] == [("soon", "Stor vask 5"), ("done", "Stor vask 5")]
    assert "12:31" <= events[1][0] <= "12:41"


async def test_finish_is_announced_although_the_timetable_fails(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    mock_laundry(aioclient_mock, page(row(6, "Storvask", "PWM 908", "Optaget,K", left(3))),
                 transactions=PAID)
    await start(hass, local_entry())
    mock_laundry(aioclient_mock, page(row(6, "Storvask", "PWM 908", "Standby", "")),
                 transactions=PAID)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if str(m._url) != TIMETABLE]
    aioclient_mock.get(TIMETABLE, status=500)
    await run_until(hass, freezer, "12:15")
    assert [e[1:] for e in events] == [("soon", "Stor vask 6"), ("done", "Stor vask 6")]


async def test_reservation_text_does_not_end_a_wash_without_the_page(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    """The next reservation starts while yours runs, and only the API is used."""
    empty = tt((5, []))
    mock_all(aioclient_mock, [machine(5, 1, "Idle", name="Stor vask")], empty)
    await start(hass, entry())
    paid = [{**PAID[0], "TransactionTime": "2026-12-25T12:03:00"}]
    running = machine(5, 2, "Time left: 20 min.", name="Stor vask")
    mock_all(aioclient_mock, [running], empty, transactions=paid)
    await run_until(hass, freezer, "12:06")
    reserved = machine(5, 2, "Reserved until", "14:00", name="Stor vask")
    mock_all(aioclient_mock, [reserved], empty, transactions=paid)
    await run_until(hass, freezer, "12:40")
    assert [e[1:] for e in events] == [("soon", "Stor vask 5"), ("done", "Stor vask 5")]
    assert events[0][0] == "12:21" and "12:26" <= events[1][0] <= "12:28"


async def test_old_answers_do_not_move_the_finish_time(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    empty = tt((5, []))
    mock_all(aioclient_mock, [machine(5, 1, "Idle", name="Stor vask")], empty)
    await start(hass, entry())
    paid = [{**PAID[0], "TransactionTime": "2026-12-25T12:03:00"}]
    mock_all(aioclient_mock, [machine(5, 2, "Time left: 30 min.", name="Stor vask")], empty,
             transactions=paid)
    await run_until(hass, freezer, "12:06")
    finish = hass.states.get("sensor.vaskeriet_my_laundry_finishes").state
    mock_all(aioclient_mock, [], empty, transactions=paid)
    await run_until(hass, freezer, "12:32")
    assert hass.states.get("sensor.vaskeriet_my_laundry_finishes").state == finish
    assert events == [("12:31", "soon", "Stor vask 5")]


async def test_second_wash_and_dryer_get_their_own_messages(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    def show(washer, dryer):
        mock_laundry(aioclient_mock, page(
            row(5, "Storvask", "PWM 907", "Optaget,K", left(washer)),
            row(4, "", "PDR 514 ROP", "Optaget,K", left(dryer)),
        ), transactions=PAID)

    show(2, 30)
    await start(hass, local_entry())
    # Emptied and started again between two looks.
    for minute in range(2, 45):
        show(max(0, 42 - minute), max(0, 30 - minute))
        await run_until(hass, freezer, f"12:{minute:02}")
    assert [e for e in events if e[1] == "soon"] == [
        ("12:01", "soon", "Stor vask 5"),
        ("12:26", "soon", "Tørretumbler 4"),
        ("12:37", "soon", "Stor vask 5"),
    ]


async def test_odd_page_does_not_stop_the_rest(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture,
) -> None:
    mock_laundry(aioclient_mock, page(), transactions=PAID)
    e = local_entry()
    with patch("custom_components.mielelogic.local_page.parse_status",
               side_effect=ValueError(LOGIN)):
        await start(hass, e)
    assert e.runtime_data.local_error == "ValueError"
    assert hass.states.get("sensor.stor_vask_5_status").state == "reserved"
    ours = [r.getMessage() for r in caplog.records if "mielelogic" in r.name]
    assert not any("SECRETCODE" in m for m in ours)


async def test_machines_only_the_page_knows(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Read also when you don't wash; others' runs show up but are never yours."""
    html = page(
        row(6, "Storvask", "PWM 908", "Optaget,K", left(30, "555")),
        row(7, "", "PDR 514", "Standby", "Ledig "),
        row(8, "", "XKM", "Standby", "Ledig "),
    )
    mock_laundry(aioclient_mock, html, booked=False)
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.stor_vask_6_status").state == "running"
    assert hass.states.get("sensor.stor_vask_6_status").attributes["is_mine"] is False
    assert hass.states.get("sensor.stor_vask_6_finishes").state != "unknown"
    assert hass.states.get("sensor.torretumbler_7_status").state == "idle"
    assert hass.states.get("sensor.maskine_8_status") is None
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "off"

    booked = page(row(6, "Storvask", "PWM 908", "Standby", "Reserveret indtil i morgen kl.  9:00"))
    aioclient_mock.clear_requests()
    mock_laundry(aioclient_mock, booked, booked=False)
    before = len(page_calls(aioclient_mock))
    await tick(hass, freezer, 30)
    six = hass.states.get("sensor.stor_vask_6_status")
    assert (six.state, six.attributes["reserved_until"]) == ("reserved", "09:00")
    assert six.attributes["text"] == "Reserved until tomorrow 09:00"
    assert hass.states.get("sensor.stor_vask_6_finishes").state == "unknown"
    assert 4 <= len([c for c in page_calls(aioclient_mock)[before:] if "/fwd/" in str(c[1])]) <= 7

    aioclient_mock.clear_requests()
    mock_laundry(aioclient_mock, "<html>nej</html>", booked=False)
    await tick(hass, freezer, 30)
    assert hass.states.get("sensor.stor_vask_6_status").state == "unavailable"


def test_parse_every_machine() -> None:
    html = page(
        row(4, "Storvask", "PWM 907", "Standby", "Reserveret indtil i morgen kl.  9:00"),
        row(5, "Storvask", "PWM 907", "Standby", "Ledig indtil kl. 17:00"),
        row(6, "Storvask", "PWM 908", "Optaget,K", left(7, "555")),
        row(7, "", "PDR 514", "Fejl", ""),
    )
    status = parse_status(html, LAUNDRY, [CARD])
    assert (status.machines[4].status, status.machines[4].until) == ("reserved", "tomorrow 09:00")
    assert (status.machines[5].status, status.machines[5].until) == ("idle", "17:00")
    assert (status.machines[7].status, status.machines[7].until) == ("unknown", None)
    assert (status.machines[6].status, status.machines[6].remaining) == ("running", 7)
    assert not status.mine and "555" not in repr(status)


async def test_page_is_left_alone_when_closed(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Only a late wash of your own is worth a look after nine."""
    freezer.move_to("2026-12-25T21:01:00+01:00")
    html = page(row(6, "Storvask", "PWM 908", "Optaget,K", left(40)))
    mock_laundry(aioclient_mock, html, booked=False)
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await tick(hass, freezer, 40)
    assert page_calls(aioclient_mock) == []

    paid = [{**PAID[1], "TransactionTime": "2026-12-25T21:40:00"}]
    mock_laundry(aioclient_mock, html, booked=False, transactions=paid)
    await tick(hass, freezer, 20)
    assert page_calls(aioclient_mock)
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "on"

    freezer.move_to("2026-12-26T07:01:00+01:00")
    mock_laundry(aioclient_mock, html, booked=False)
    aioclient_mock.mock_calls.clear()
    await tick(hass, freezer, 16)
    assert page_calls(aioclient_mock)


async def test_dryer_that_stops_early(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    """The API's newer time left wins over the page's older one."""
    paid = [{**PAID[0], "MachineNumber": 3}]

    def show(minutes, api):
        text = ("Time left", f"{api} min.") if api else ("Idle", "")
        mock_laundry(
            aioclient_mock,
            page(row(3, "", "PDR 514 ROP", *(
                ("Optaget,K", left(minutes)) if minutes else ("Standby", "Ledig ")
            ))),
            booked=False, transactions=paid,
            states=[machine(3, 2 if api else 1, *text, name="Stor vask")],
        )

    show(14, 14)
    await start(hass, local_entry())
    show(13, 13)
    await run_until(hass, freezer, "12:02")
    # Dry: the time left drops at once, and a moment later the dryer stops.
    show(2, 2)
    await run_until(hass, freezer, "12:03")
    show(0, 0)
    await run_until(hass, freezer, "12:12")
    assert hass.states.get("sensor.stor_vask_3_status").state == "idle"
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "off"
    assert events == [("12:03", "soon", "Tørretumbler 3"), ("12:04", "done", "Tørretumbler 3")]


async def test_second_machine_shows_up_within_a_minute(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Started while another one of yours runs, on a machine the API leaves out."""
    washer = row(5, "Storvask", "PWM 907", "Optaget,K", left(40))
    mock_laundry(aioclient_mock, page(washer), transactions=PAID)
    await start(hass, local_entry())
    await run_until(hass, freezer, "12:05")
    dryer = row(7, "", "PDR 514", "Optaget,K", left(12))
    mock_laundry(aioclient_mock, page(washer, dryer), transactions=PAID)
    await run_until(hass, freezer, "12:06")
    machines = hass.states.get("sensor.vaskeriet_my_laundry_finishes").attributes["machines"]
    assert [m["machine"] for m in machines] == [5, 7]


async def test_paid_machine_that_somebody_else_runs_now(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    """You washed on it earlier; after a restart only the payment is known."""
    api = [machine(5, 2, "Time left", "6 min.", name="Stor vask")]
    theirs = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(6, "555")))
    mock_laundry(aioclient_mock, theirs, booked=False, transactions=PAID, states=api)
    await start(hass, local_entry())
    await run_until(hass, freezer, "12:03")
    assert hass.states.get("sensor.stor_vask_5_status").state == "running"
    assert hass.states.get("binary_sensor.stor_vask_5_my_laundry").state == "off"
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "off"
    assert events == []


async def test_somebody_else_starts_right_after_you(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    """The machine never looks free, but yours is over."""
    def show(minutes, card=CARD):
        mock_laundry(
            aioclient_mock, page(row(5, "Storvask", "PWM 907", "Optaget,K", left(minutes, card))),
            booked=False, transactions=PAID,
            states=[machine(5, 2, "Time left", f"{minutes} min.", name="Stor vask")],
        )

    show(1)
    await start(hass, local_entry())
    assert hass.states.get("binary_sensor.stor_vask_5_my_laundry").state == "on"
    show(60, "555")
    await run_until(hass, freezer, "12:04")
    assert hass.states.get("binary_sensor.stor_vask_5_my_laundry").state == "off"
    assert [e for e in events if e[1] == "done"] == [("12:02", "done", "Stor vask 5")]


async def test_closing_time_does_not_end_a_wash_without_the_page(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events,
) -> None:
    """The API only says "Closed until" from nine; the wash goes on to its end."""
    freezer.move_to("2026-12-25T20:50:00+01:00")
    paid = [{**PAID[0], "TransactionTime": "2026-12-25T20:20:00"}]
    mock_laundry(aioclient_mock, page(), booked=False, transactions=paid,
                 states=[machine(5, 2, "Time left", "20 min.", name="Stor vask")])
    await start(hass, entry())
    await run_until(hass, freezer, "20:51")
    mock_laundry(aioclient_mock, page(), booked=False, transactions=paid,
                 states=[machine(5, 2, "Closed until tomorrow ", "9:00", name="Stor vask")])
    await run_until(hass, freezer, "21:05")
    assert [e for e in events if e[1] == "done"] == []
    await run_until(hass, freezer, "21:20")
    assert [e[1:] for e in events if e[1] == "done"] == [("done", "Stor vask 5")]
    assert hass.states.get("sensor.stor_vask_5_status").state == "closed"
    assert hass.states.get("binary_sensor.stor_vask_5_running").state == "off"


def test_parse_closed_machine() -> None:
    html = page(row(6, "Storvask", "PWM 908", "Standby", "Lukket indtil i morgen kl.  9:00"))
    seen = parse_status(html, LAUNDRY, [CARD]).machines[6]
    assert (seen.status, seen.until) == ("closed", "tomorrow 09:00")


async def test_a_new_sign_in_leaves_the_old_cookie_behind(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The laundry's web server answers 401 to a sign-in with an ended session."""
    mock_laundry(aioclient_mock, page())
    e = local_entry()
    await start(hass, e)
    jar = e.runtime_data.local_page._session.cookie_jar
    jar.update_cookies(SimpleCookie("session=ENDED"), URL(HOST))

    async def refuse_old_cookie(method, url, data):
        code = 401 if jar.filter_cookies(URL(HOST)) else 200
        return AiohttpClientMockResponse(method, url, status=code, text=page())

    mock_laundry(aioclient_mock, "")
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if str(m._url) not in (LOGIN, PAGE)]
    aioclient_mock.get(LOGIN, side_effect=refuse_old_cookie)
    aioclient_mock.get(PAGE, status=401)
    await run_until(hass, freezer, "12:12")
    assert LOGIN in [str(c[1]) for c in page_calls(aioclient_mock)]
    assert e.runtime_data.local_error is None


async def test_one_message_when_the_page_stays_unreadable(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    sent = async_mock_service(hass, "notify", "telegram")
    e = local_entry()
    e.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        e, options={**e.options, "done_to": ["service:telegram"], CONF_CLOSES: "13:20:00"}
    )
    mock_laundry(aioclient_mock, page(), status=500)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    await run_until(hass, freezer, "12:29")
    assert sent == []
    await run_until(hass, freezer, "12:55")
    assert [c.data["title"] for c in sent] == ["⚠️ Can't read the time left"]

    # Read again, then failing until closing time: too short for a new message.
    mock_laundry(aioclient_mock, page())
    await run_until(hass, freezer, "13:06")
    assert e.runtime_data.local_error is None
    mock_laundry(aioclient_mock, "", status=500)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if str(m._url) != PAGE]
    aioclient_mock.get(PAGE, status=500)
    await run_until(hass, freezer, "14:30")
    assert e.runtime_data.local_error is not None
    assert len(sent) == 1


async def test_dryer_is_still_a_dryer_without_the_page(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory, events, hass_storage,
) -> None:
    """The API has it down as a washer; what the page once said is remembered."""
    idle = [machine(3, 1, "Idle", name="Stor vask")]
    mock_laundry(aioclient_mock, page(row(3, "", "PDR 514 ROP", "Standby", "Ledig ")),
                 booked=False, states=idle)
    e = local_entry()
    await start(hass, e)
    assert hass_storage[f"mielelogic.{e.entry_id}.dryers"]["data"] == [3]

    # After a reload the page is down, and only the API and a payment are left.
    paid = [{**PAID[0], "MachineNumber": 3, "TransactionTime": "2026-12-25T12:03:00"}]
    running = [machine(3, 2, "Time left", "10 min.", name="Stor vask")]
    mock_laundry(aioclient_mock, "", booked=False, states=running, transactions=paid, status=500)
    assert await hass.config_entries.async_reload(e.entry_id)
    await run_until(hass, freezer, "12:06")
    mock_laundry(aioclient_mock, "", booked=False, transactions=paid, status=500,
                 states=[machine(3, 1, "Idle", name="Stor vask")])
    await run_until(hass, freezer, "12:20")
    assert [e[1:] for e in events if e[1] == "done"] == [("done", "Tørretumbler 3")]

    assert await hass.config_entries.async_remove(e.entry_id)
    assert f"mielelogic.{e.entry_id}.dryers" not in hass_storage


async def test_signs_in_with_a_new_log_in_when_the_link_is_refused(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    mock_laundry(aioclient_mock, page())
    e = local_entry()
    await start(hass, e)
    asked = []

    async def refuse_once(method, url, data):
        asked.append(url)
        code = 401 if len(asked) == 1 else 200
        return AiohttpClientMockResponse(method, url, status=code, text=page())

    mock_laundry(aioclient_mock, "")
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if str(m._url) not in (LOGIN, PAGE)]
    aioclient_mock.get(LOGIN, side_effect=refuse_once)
    aioclient_mock.get(PAGE, status=401)
    await run_until(hass, freezer, "12:12")
    assert e.runtime_data.local_error is None
    logins = [c for c in aioclient_mock.mock_calls
              if str(c[1]) == AUTH_URL and c[2]["grant_type"] == "password"]
    assert len(logins) == 1
