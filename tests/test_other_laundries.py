"""Laundries set up differently from the one this was written at."""

import datetime as dt

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.mielelogic.local_page import (
    LocalPageError,
    machine_kind,
    page_labels,
    parse_status,
)

from .test_integration import (
    DETAILS,
    LAUNDRY,
    RESERVATIONS,
    TIMETABLE,
    entry,
    machine,
    mock_all,
    slot,
    tt,
)
from .test_local_page import CARD, left, page, row


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    return


@pytest.mark.parametrize(
    ("model", "code", "group", "kind"),
    [
        ("PWM 907", "", "", "washer"), ("PW 6080", "", "", "washer"), ("WS5425", "", "", "washer"),
        ("PDR 514 ROP", "", "", "dryer"), ("PT 7186", "", "", "dryer"), ("T 5190", "", "", "dryer"),
        ("Ny model", "59", "", "dryer"), ("Ny model", "", "Vask 60", "washer"),
        ("Rulle", "", "Rulle", "other"), ("Program 7", "", "", "other"),
    ],
)
def test_machine_kind(model: str, code: str, group: str, kind: str) -> None:
    assert machine_kind(model, code, group) == kind


def test_page_in_other_words() -> None:
    """English headings, columns in another order, Norwegian states."""
    head = "<tr><th>Status<th>Serial No.<th>No.<th>Group<th>Text</tr>"
    rows = (
        f'<tr><td title="Time left: 12 min. - {CARD} (1)">In use<td>{LAUNDRY}<td>1<td>A<td>PW 6080</tr>'
        f'<tr><td title="Gjenstående tid: 9 min. - 555 (1)">Opptatt<td>{LAUNDRY}<td>2<td><td>PT 7186</tr>'
        f'<tr><td title="Reservert til 17:00">Standby<td>{LAUNDRY}<td>3<td>B<td>Rulle 3</tr>'
        f'<tr><td title="Ledig">Standby<td>{LAUNDRY}<td>9<td><td>XKM RS</tr>'
    )
    status = parse_status(f"<table>{head}{rows}</table>", LAUNDRY, [CARD])
    assert status is not None
    assert {n: (m.kind, m.status, m.remaining) for n, m in status.machines.items()} == {
        1: ("washer", "running", 12), 2: ("dryer", "running", 9), 3: ("other", "reserved", None),
    }
    assert set(status.mine) == {1} and status.others == {2}
    assert status.unknown_models == {"Rulle 3"}


def test_page_of_another_laundry_is_an_error() -> None:
    html = page(row(1, "Vask", "PWM 907", "Optaget", left(9)))
    with pytest.raises(LocalPageError):
        parse_status(html, LAUNDRY + 1, [CARD])


def test_labels_hold_no_content() -> None:
    html = "<table><tr><td>Maskin nr.:<td>Navn:<td>Kort 12345:<td>Anna<td>17:00</tr></table>"
    assert page_labels(html) == ["Maskin nr.:", "Navn:"]


@pytest.mark.parametrize("answer", ["empty", "404"])
async def test_laundry_without_booking(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, answer: str
) -> None:
    mock_all(aioclient_mock, [machine(1, 1, "Idle")], tt())
    if answer == "404":
        # The first match wins, so take the old answers away.
        for url in (TIMETABLE, RESERVATIONS):
            aioclient_mock._mocks = [m for m in aioclient_mock._mocks if str(m._url) != url]
            aioclient_mock.get(url, status=404)
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.vaskeriet_mielelogic_connection").state == "on"
    assert hass.states.get("sensor.vaskeriet_my_reservations").state == "0"


async def test_two_accounts_at_one_laundry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog: pytest.LogCaptureFixture
) -> None:
    mock_all(
        aioclient_mock, [machine(1, 1, "Idle")],
        tt((1, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00")])),
    )
    aioclient_mock.get(
        DETAILS, json={"AccessibleLaundries": [{"LaundryNumber": str(LAUNDRY), "Name": "Vaskeriet"}]}
    )
    first = entry()
    first.add_to_hass(hass)
    assert await hass.config_entries.async_setup(first.entry_id)
    # Nothing changes for the account that was there already.
    entities, devices = er.async_get(hass), dr.async_get(hass)
    assert entities.async_get("sensor.klatvask_1_status").unique_id == f"{LAUNDRY}_1_status"
    assert devices.async_get_device({("mielelogic", f"{LAUNDRY}_1")})
    before = len(er.async_entries_for_config_entry(entities, first.entry_id))

    flow = await hass.config_entries.flow.async_init(
        "mielelogic", context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"username": "anna", "password": "pw", "scope": "DA"}
    )
    await hass.async_block_till_done()
    assert result["title"] == "MieleLogic Vaskeriet (anna)"
    second = result["result"]
    assert len(er.async_entries_for_config_entry(entities, second.entry_id)) == before
    assert "does not generate unique IDs" not in caplog.text
    assert hass.states.get("sensor.klatvask_1_status").state == "idle"
    assert second.runtime_data.data.machines.keys() == first.runtime_data.data.machines.keys()


async def test_laundry_without_a_page_is_asked_rarely(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer
) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to(dt.datetime(2026, 12, 25, 12, tzinfo=dt.UTC))
    mock_all(aioclient_mock, [machine(1, 1, "Idle")], tt())
    aioclient_mock.get(DETAILS, json={"AccessibleLaundries": [{"LaundryNumber": str(LAUNDRY)}]})
    e = entry()
    e.add_to_hass(hass)
    hass.config_entries.async_update_entry(e, options={"local_page": True})
    assert await hass.config_entries.async_setup(e.entry_id)
    for _ in range(12):
        freezer.tick(dt.timedelta(minutes=10))
        await e.runtime_data.async_refresh()
    assert e.runtime_data.connected
    assert "no link" in e.runtime_data.local_error
    assert len([c for c in aioclient_mock.mock_calls if "Details" in str(c[1])]) == 1
