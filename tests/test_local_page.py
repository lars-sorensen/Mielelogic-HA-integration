"""The laundry's own status page: parsing, signing in and the finish time."""

import datetime as dt
from http.cookies import SimpleCookie

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from yarl import URL

from custom_components.mielelogic.const import (
    CONF_LOCAL_PAGE,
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

from .test_integration import DETAILS, LAUNDRY, entry, machine, mock_all, tt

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
    # In use without a time left: still running.
    runs.update(LocalStatus({}, frozenset({5})), now + dt.timedelta(minutes=5))
    assert runs
    assert runs.current(now + dt.timedelta(minutes=16)) == []
    assert not runs


def local_entry() -> MockConfigEntry:
    e = entry()
    return MockConfigEntry(
        domain=e.domain, version=2, unique_id=e.unique_id, data=dict(e.data),
        options={CONF_LOCAL_PAGE: True},
    )


def mock_laundry(aioclient_mock, html, landing=None, booked=True, transactions=None, **kwargs):
    reserved = machine(5, 2, "Reserved until", "19:00", name="Stor vask")
    mock_all(
        aioclient_mock,
        [machine(4, 2, "Reserved until", "19:00", name="Stor vask"), reserved],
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
    """Never read without the option, nor when you are not washing."""
    mock_laundry(aioclient_mock, page())
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await tick(hass, freezer, 3)
    assert page_calls(aioclient_mock) == []
    freezer.move_to("2026-12-25T14:30:00+01:00")
    hass.config_entries.async_update_entry(e, options={CONF_LOCAL_PAGE: True})
    await hass.async_block_till_done()
    await tick(hass, freezer, 6)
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
    assert page_calls(aioclient_mock) == []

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
    assert len(page_calls(aioclient_mock)) == before  # the wash is over: leave the page alone


async def test_options_flow_saves_switch(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker
) -> None:
    mock_laundry(aioclient_mock, page())
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    flow = await hass.config_entries.options.async_init(e.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], {CONF_LOCAL_PAGE: True})
    await hass.async_block_till_done()
    assert e.options[CONF_LOCAL_PAGE] is True
    assert e.options["scan_minutes"] == 5


async def test_few_reads_per_wash(
    hass: HomeAssistant, at_noon, aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 50 minute wash during a reservation, and nothing before it is paid."""
    mock_laundry(aioclient_mock, page())
    e = local_entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await tick(hass, freezer, 10)
    assert page_calls(aioclient_mock) == []  # reserved, but not washing

    paid = [{**PAID[0], "TransactionTime": "2026-12-25T12:11:00"}]
    reads = 0
    for minutes in range(50, 0, -1):
        html = page(row(5, "Storvask", "PWM 907", "Optaget,K", left(minutes)))
        mock_laundry(aioclient_mock, html, transactions=paid)
        await tick(hass, freezer)
        reads += str([c[1] for c in page_calls(aioclient_mock)]).count("/fwd/")
    assert 5 <= reads <= 15
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "on"
