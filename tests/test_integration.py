"""End-to-end tests with MieleLogic mocked at the HTTP level."""

import datetime as dt
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.mielelogic.api import API_BASE, AUTH_URL
from custom_components.mielelogic.const import (
    CONF_LAUNDRY,
    CONF_LAUNDRY_NAME,
    CONF_SCOPE,
    DOMAIN,
    EVENT_FREE_WINDOW,
    EVENT_LAUNDRY_FINISHED,
)

LAUNDRY = 3444
STATES = f"{API_BASE}/Country/DA/Laundry/{LAUNDRY}/laundrystates"
TIMETABLE = f"{API_BASE}/country/DA/laundry/{LAUNDRY}/timetable"
RESERVATIONS = f"{API_BASE}/reservations"
TRANSACTIONS = f"{API_BASE}/accounts/transactions"
DETAILS = f"{API_BASE}/accounts/Details"

TOKEN = {"access_token": "abc", "refresh_token": "ref", "expires_in": 899, "token_type": "bearer"}


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


def machine(number, color, text1, text2="", name="Klatvask"):
    return {
        "LaundryNumber": LAUNDRY, "MachineNumber": number, "MachineColor": color,
        "MachineSymbol": 0, "UnitName": name, "Text1": text1, "Text2": text2,
        "GroupNumber": 1, "MachineType": "58",
    }


def tt(*slots_by_machine):
    return {
        "ResultOK": True,
        "MachineTimeTables": {
            str(n): {"MachineNumber": n, "MachineName": f"M{n}", "TimeTable": slots}
            for n, slots in slots_by_machine
        },
    }


def slot(start, end, status="Available"):
    return {"Start": start, "End": end, "Status": status}


def mock_all(aioclient_mock, states, timetable, reservations=None, transactions=None):
    aioclient_mock.clear_requests()
    aioclient_mock.post(AUTH_URL, json=TOKEN)
    aioclient_mock.get(STATES, json={"ResultOK": True, "ResultText": "", "MachineStates": states})
    aioclient_mock.get(TIMETABLE, json=timetable)
    aioclient_mock.get(
        RESERVATIONS,
        json={"ResultOK": True, "MaxUserReservations": 2, "Reservations": reservations or []},
    )
    aioclient_mock.get(TRANSACTIONS, json={"ResultOK": True, "Transactions": transactions or []})


def entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=f"lars_{LAUNDRY}",
        data={
            CONF_USERNAME: "lars", CONF_PASSWORD: "pw", CONF_SCOPE: "DA",
            CONF_LAUNDRY: LAUNDRY, CONF_LAUNDRY_NAME: "Vaskeriet",
        },
    )


async def test_config_flow(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(AUTH_URL, json=TOKEN)
    aioclient_mock.get(
        DETAILS,
        json={"ResultOK": True, "AccessibleLaundries": [{"LaundryNumber": LAUNDRY, "Name": "Vaskeriet"}]},
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.mielelogic.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: " lars ", CONF_PASSWORD: "pw", CONF_SCOPE: "DA"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LAUNDRY] == LAUNDRY
    assert result["data"][CONF_USERNAME] == "lars"


async def test_config_flow_bad_login(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(AUTH_URL, status=400, json={"error": "invalid_grant"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "lars", CONF_PASSWORD: "bad", CONF_SCOPE: "DA"}
    )
    assert result["errors"] == {"base": "invalid_auth"}


async def test_full_cycle(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-12-20T17:00:00+01:00")
    timetable = tt(
        (1, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00", "Reserved"),
             slot("2026-12-20T19:00:00", "2026-12-20T21:00:00", "Reserved")]),
        (2, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00"),
             slot("2026-12-20T19:00:00", "2026-12-20T21:00:00", "Reserved")]),
    )
    mock_all(aioclient_mock, [machine(1, 1, "Idle"), machine(2, 1, "Idle")], timetable)
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()

    status = hass.states.get("sensor.klatvask_1_status")
    assert status is not None and status.state == "idle"
    nxt = hass.states.get("sensor.vaskeriet_next_available_klatvask")
    assert nxt is not None
    assert dt.datetime.fromisoformat(nxt.state) == dt.datetime.fromisoformat("2026-12-20T16:00:00+00:00")

    windows = []
    finished = []
    hass.bus.async_listen(EVENT_FREE_WINDOW, lambda ev: windows.append(ev.data))
    hass.bus.async_listen(EVENT_LAUNDRY_FINISHED, lambda ev: finished.append(ev.data))

    # Machine 1 starts; my payment shows up; someone cancels 19-21 on machine 1.
    timetable2 = tt(
        (1, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00", "Reserved"),
             slot("2026-12-20T19:00:00", "2026-12-20T21:00:00")]),
        (2, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00"),
             slot("2026-12-20T19:00:00", "2026-12-20T21:00:00", "Reserved")]),
    )
    mock_all(
        aioclient_mock,
        [machine(1, 2, "Time left", "45 min")],  # delta: only machine 1
        timetable2,
        transactions=[{"SerialNumber": str(LAUNDRY), "MachineNumber": 1,
                       "TransactionTime": "2026-12-20T17:04:30"}],
    )
    freezer.tick(dt.timedelta(minutes=5, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.klatvask_2_status").state == "idle"  # kept despite delta
    assert hass.states.get("binary_sensor.klatvask_1_my_laundry").state == "on"
    assert hass.states.get("sensor.klatvask_1_status").attributes["is_mine"] is True
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "on"
    finish = hass.states.get("sensor.vaskeriet_my_laundry_finishes")
    assert dt.datetime.fromisoformat(finish.state) == dt.datetime.fromisoformat("2026-12-20T16:50:00+00:00")
    assert [(w["machine"], w["start"]) for w in windows] == [(1, "2026-12-20T19:00:00+01:00")]
    # Calm polling while there is long to go, fast near the end.
    assert e.runtime_data.update_interval == dt.timedelta(minutes=5)
    mock_all(aioclient_mock, [machine(1, 2, "Time left", "12 min")], timetable2)
    freezer.tick(dt.timedelta(minutes=5, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert e.runtime_data.update_interval == dt.timedelta(minutes=1)

    # Done.
    mock_all(aioclient_mock, [machine(1, 1, "Idle")], timetable2)
    freezer.tick(dt.timedelta(minutes=1, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert finished and finished[0]["machine"] == 1
    assert hass.states.get("binary_sensor.vaskeriet_my_laundry_running").state == "off"


async def test_token_renewed_on_401(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from custom_components.mielelogic.api import MieleLogicAuthError, MieleLogicClient

    aioclient_mock.post(AUTH_URL, json=TOKEN)
    client = MieleLogicClient(async_get_clientsession(hass), "lars", "pw")
    aioclient_mock.get(STATES, status=401)
    with pytest.raises(MieleLogicAuthError):
        await client.async_get_laundry_states(LAUNDRY)
    # first login + refresh after 401
    posts = [c for c in aioclient_mock.mock_calls if c[0] == "POST"]
    assert len(posts) == 2


async def test_auth_failure_starts_reauth(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(AUTH_URL, status=400, json={"error": "invalid_grant"})
    e = entry()
    e.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(e.entry_id)
    assert e.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_watchdog(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-12-20T17:00:00+01:00")
    full = tt(
        (1, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00", "Reserved"),
             slot("2026-12-21T09:00:00", "2026-12-21T11:00:00", "Reserved")]),
    )
    mock_all(aioclient_mock, [machine(1, 1, "Idle")], full)
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()

    # The user who presses the switch has one phone with the HA app.
    from homeassistant.core import Context
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    lars = await hass.auth.async_create_user("Lars", group_ids=["system-admin"])
    linnea = await hass.auth.async_create_user("Linnea", group_ids=["system-admin"])
    MockConfigEntry(
        domain="mobile_app", data={"user_id": lars.id, "device_name": "Lars - iPhone"}
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="mobile_app", data={"user_id": linnea.id, "device_name": "Linnea - iPhone"}
    ).add_to_hass(hass)
    for name in ("mobile_app_lars_iphone", "mobile_app_linnea_iphone"):
        hass.services.async_register("notify", name, lambda call: None)

    found = []
    hass.bus.async_listen("mielelogic_watchdog_found", lambda ev: found.append(ev.data))
    switch = "switch.vaskeriet_watchdog_find_free_time"
    assert hass.states.get(switch).state == "off"
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch}, blocking=True,
        context=Context(user_id=lars.id),
    )
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == "on"
    assert not found
    assert e.runtime_data.update_interval == dt.timedelta(minutes=2)

    # Someone cancels tomorrow 09-11.
    freed = tt(
        (1, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00", "Reserved"),
             slot("2026-12-21T09:00:00", "2026-12-21T11:00:00")]),
    )
    mock_all(aioclient_mock, [machine(1, 1, "Idle")], freed)
    freezer.tick(dt.timedelta(minutes=2, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(found) == 1
    assert found[0]["start"] == "2026-12-21T09:00:00+01:00"
    assert found[0]["user_id"] == lars.id
    assert found[0]["notify"] == ["mobile_app_lars_iphone"]
    assert hass.states.get(switch).state == "off"
    assert hass.states.get(switch).attributes["found"]["machine"] == 1


async def test_blueprints_installed(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    import shutil
    from pathlib import Path

    from homeassistant.setup import async_setup_component

    target = Path(hass.config.path("blueprints", "automation", DOMAIN))
    shutil.rmtree(target, ignore_errors=True)
    assert await async_setup_component(hass, DOMAIN, {})
    assert sorted(p.name for p in target.glob("*.yaml")) == [
        "free_window.yaml", "laundry_done.yaml", "reservation_reminder.yaml", "watchdog.yaml",
    ]
    (target / "mine.yaml").write_text("x")
    (target / "watchdog.yaml").write_text("old")
    from custom_components.mielelogic.blueprints import async_install_blueprints

    await async_install_blueprints(hass)
    assert (target / "mine.yaml").read_text() == "x"
    assert (target / "watchdog.yaml").read_text() != "old"
    shutil.rmtree(target, ignore_errors=True)


async def test_outage_never_looks_like_free_machines(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """MieleLogic failing, or answering without data, hides machines and windows."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    freezer.move_to("2026-12-20T17:00:00+01:00")
    timetable = tt((1, [slot("2026-12-20T17:00:00", "2026-12-20T19:00:00")]))
    mock_all(aioclient_mock, [machine(1, 1, "Idle")], timetable)
    e = entry()
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.vaskeriet_mielelogic_connection").state == "on"
    assert hass.states.get("sensor.klatvask_1_status").state == "idle"

    # MieleLogic keeps answering "Push" without machine states.
    aioclient_mock.clear_requests()
    aioclient_mock.post(AUTH_URL, json=TOKEN)
    aioclient_mock.get(STATES, json={"ResultOK": True, "ResultText": "Push", "MachineStates": []})
    aioclient_mock.get(TIMETABLE, json=timetable)
    aioclient_mock.get(RESERVATIONS, json={"ResultOK": True, "Reservations": []})
    with patch("custom_components.mielelogic.api.PUSH_RETRY_DELAY", 0):
        for _ in range(4):
            freezer.tick(dt.timedelta(minutes=5, seconds=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    # Still fine for a while, but after 15 minutes the old "Ledig" is gone.
    assert hass.states.get("sensor.klatvask_1_status").state == "unavailable"
    assert hass.states.get("sensor.vaskeriet_next_available_klatvask").state == "unavailable"
    conn = hass.states.get("binary_sensor.vaskeriet_mielelogic_connection")
    assert conn.state == "off"
    assert conn.attributes["machine_states_from"].startswith("2026-12-20T17:00")

    # Requests failing outright: everything unavailable, connection off.
    aioclient_mock.clear_requests()
    aioclient_mock.post(AUTH_URL, json=TOKEN)
    aioclient_mock.get(STATES, status=503)
    freezer.tick(dt.timedelta(minutes=10, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.klatvask_1_status").state == "unavailable"
    conn = hass.states.get("binary_sensor.vaskeriet_mielelogic_connection")
    assert conn.state == "off" and "503" in conn.attributes["last_error"]

    # Back again.
    mock_all(aioclient_mock, [machine(1, 2, "Time left", "30 min")], timetable)
    freezer.tick(dt.timedelta(minutes=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.klatvask_1_status").state == "running"
    assert hass.states.get("binary_sensor.vaskeriet_mielelogic_connection").state == "on"
