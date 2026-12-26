import datetime as dt
from zoneinfo import ZoneInfo

from custom_components.mielelogic.logic import (
    OwnershipTracker,
    Payment,
    free_windows,
    merge_machine_states,
    new_windows,
    next_available_by_type,
    parse_machine,
    parse_payments,
    parse_remaining,
)

TZ = ZoneInfo("Europe/Copenhagen")
LAUNDRY = 1234


def at(h, m=0, day=20):
    return dt.datetime(2026, 12, day, h, m, tzinfo=TZ)


def raw(number, color, text1, text2="", name="Klatvask", symbol=0):
    return {
        "LaundryNumber": LAUNDRY,
        "MachineNumber": number,
        "MachineColor": color,
        "MachineSymbol": symbol,
        "UnitName": name,
        "Text1": text1,
        "Text2": text2,
    }


def machines(*entries):
    merged, _ = merge_machine_states({}, {"MachineStates": list(entries)}, LAUNDRY)
    return merged


# ------------------------------------------------------------ parsing


def test_remaining_in_either_field():
    assert parse_remaining("Time left", "28 min") == 28
    assert parse_remaining("Resttid: 30 min.", "") == 30
    assert parse_remaining("Time left: 12 min.", "") == 12
    assert parse_remaining("Time left", "7") == 7
    assert parse_remaining("Ledig", "") is None


def test_status_prefers_color():
    assert parse_machine(raw(1, 1, "Time left", "3 min"), LAUNDRY).status == "idle"
    assert parse_machine(raw(1, 2, "Time left", "28 min"), LAUNDRY).status == "running"
    assert parse_machine(raw(1, 2, "Reserved until", "20:08"), LAUNDRY).status == "reserved"
    assert parse_machine(raw(1, 2, "Optaget", ""), LAUNDRY).status == "busy"
    assert parse_machine(raw(1, 0, "Lukket", ""), LAUNDRY).status == "closed"
    # Seen live at night: closed, with the color of a machine in use.
    assert parse_machine(raw(1, 2, "Closed until", "7:00"), LAUNDRY).status == "closed"
    assert not parse_machine(raw(1, 2, "Closed until tomorrow ", "7:00"), LAUNDRY).active
    assert parse_machine(raw(1, 1, "Closing", "21:00"), LAUNDRY).status == "idle"
    m = parse_machine(raw(1, None, "Ledig", ""), LAUNDRY)
    assert m.status == "idle"


def test_reserved_until_and_kind():
    m = parse_machine(raw(2, 2, "Reserved until", "7:05", name="Tørretumbler", symbol=1), LAUNDRY)
    assert m.reserved_until == "07:05"
    assert m.kind == "dryer"
    assert parse_machine({"Text1": "x"}, LAUNDRY) is None
    assert parse_machine(None, LAUNDRY) is None


def test_merge_keeps_machines_missing_from_a_delta():
    known = machines(raw(1, 1, "Idle"), raw(2, 1, "Idle"))
    merged, fresh = merge_machine_states(
        known, {"MachineStates": [raw(2, 2, "Time left", "40 min")]}, LAUNDRY
    )
    assert fresh
    assert set(merged) == {f"{LAUNDRY}_1", f"{LAUNDRY}_2"}
    assert merged[f"{LAUNDRY}_2"].remaining == 40
    same, fresh = merge_machine_states(merged, {"MachineStates": [], "ResultText": "Push"}, LAUNDRY)
    assert not fresh and same == merged
    same, fresh = merge_machine_states(merged, None, LAUNDRY)
    assert same == merged


def test_payments_use_local_time():
    payments = parse_payments(
        {"Transactions": [
            {"SerialNumber": "1234", "MachineNumber": 4, "TransactionTime": "2026-07-01T17:12:30"},
            None,
            {"MachineNumber": 1, "TransactionTime": "garbage"},
        ]},
        TZ,
    )
    assert len(payments) == 1
    # Summer time: 17:12 in Copenhagen is 15:12 UTC, not 16:12.
    assert payments[0].time.astimezone(dt.UTC).hour == 15


# ----------------------------------------------------------- ownership


def test_ownership_follows_run_start_and_payment():
    tracker = OwnershipTracker()
    key = f"{LAUNDRY}_4"
    tracker.update(machines(raw(4, 1, "Idle")), [], at(17, 0))
    # Machine starts; payment not visible yet.
    running = machines(raw(4, 2, "Time left", "60 min"))
    tracker.update(running, [], at(17, 5))
    assert not tracker.is_mine(key)
    # Payment appears on the next poll, timed 1 minute before we saw the start.
    tracker.update(running, [Payment(LAUNDRY, 4, at(17, 4))], at(17, 6))
    assert tracker.is_mine(key)
    # It stays mine past 90 minutes (long programs).
    tracker.update(machines(raw(4, 2, "Time left", "5 min")), [], at(18, 50))
    assert tracker.is_mine(key)
    finished = tracker.update(machines(raw(4, 1, "Idle")), [], at(18, 56))
    assert finished == [key]
    assert not tracker.is_mine(key)


def test_old_payment_does_not_claim_neighbours_run():
    tracker = OwnershipTracker()
    key = f"{LAUNDRY}_4"
    tracker.update(machines(raw(4, 1, "Idle")), [], at(17, 0))
    tracker.update(
        machines(raw(4, 2, "Time left", "60 min")),
        [Payment(LAUNDRY, 4, at(15, 0))],  # my earlier wash on the same machine
        at(17, 5),
    )
    assert not tracker.is_mine(key)


def test_payment_for_other_machine_or_laundry_is_ignored():
    tracker = OwnershipTracker()
    tracker.update(machines(raw(4, 1, "Idle")), [], at(17, 0))
    tracker.update(
        machines(raw(4, 2, "Time left", "60 min")),
        [Payment(LAUNDRY, 3, at(17, 4)), Payment(9999, 4, at(17, 4))],
        at(17, 5),
    )
    assert not tracker.is_mine(f"{LAUNDRY}_4")


def test_already_running_at_startup_uses_recent_payment():
    tracker = OwnershipTracker()
    tracker.update(
        machines(raw(4, 2, "Time left", "30 min")),
        [Payment(LAUNDRY, 4, at(16, 40))],
        at(17, 10),
    )
    assert tracker.is_mine(f"{LAUNDRY}_4")


def test_finish_time_is_smoothed():
    tracker = OwnershipTracker()
    key = f"{LAUNDRY}_4"
    tracker.update(machines(raw(4, 1, "Idle")), [], at(17, 0))
    tracker.update(machines(raw(4, 2, "Time left", "40 min")), [], at(17, 2))
    assert tracker.finish_time(key) == at(17, 42)
    # One minute later the machine says 40 again: jitter, keep 17:42.
    tracker.update(machines(raw(4, 2, "Time left", "40 min")), [], at(17, 3))
    assert tracker.finish_time(key) == at(17, 42)
    # Program got longer by 10 minutes: move it.
    tracker.update(machines(raw(4, 2, "Time left", "49 min")), [], at(17, 4))
    assert tracker.finish_time(key) == at(17, 53)


# ------------------------------------------------------------ windows


def slot(h1, m1, h2, m2, status="Available", day=20):
    return {
        "Start": f"2026-12-{day}T{h1:02d}:{m1:02d}:00",
        "End": f"2026-12-{day}T{h2:02d}:{m2:02d}:00",
        "Status": status,
    }


def timetable(**tables):
    return {
        "MachineTimeTables": {
            str(i): {"MachineNumber": int(num), "MachineName": f"M{num}", "TimeTable": slots}
            for i, (num, slots) in enumerate(tables.items())
        }
    }


def test_free_windows_join_slots_until_next_reservation():
    tt = {"MachineTimeTables": {"0": {"MachineNumber": 1, "TimeTable": [
        slot(17, 0, 19, 0),
        slot(19, 0, 21, 0),
        slot(21, 0, 23, 0, "Reserved"),
        slot(23, 0, 23, 59),
    ]}}}
    ms = machines(raw(1, 1, "Idle"))
    windows = free_windows(tt, ms, LAUNDRY, at(18, 0), TZ, 70)
    assert len(windows) == 1
    assert windows[0].start == at(18, 0)
    assert windows[0].end == at(21, 0)
    assert windows[0].minutes == 180
    assert windows[0].machine_type == "Klatvask"


def test_current_slot_skipped_when_machine_busy():
    tt = {"MachineTimeTables": {"0": {"MachineNumber": 1, "TimeTable": [
        slot(17, 0, 19, 0), slot(19, 0, 21, 0),
    ]}}}
    ms = machines(raw(1, 2, "Time left", "30 min"))
    windows = free_windows(tt, ms, LAUNDRY, at(18, 0), TZ, 70)
    assert [(w.start, w.end) for w in windows] == [(at(19, 0), at(21, 0))]


def test_short_remainder_is_not_available():
    tt = {"MachineTimeTables": {"0": {"MachineNumber": 1, "TimeTable": [
        slot(17, 0, 19, 0), slot(19, 0, 21, 0, "Reserved"),
    ]}}}
    ms = machines(raw(1, 1, "Idle"))
    assert free_windows(tt, ms, LAUNDRY, at(18, 0), TZ, 70) == []
    assert len(free_windows(tt, ms, LAUNDRY, at(17, 30), TZ, 70)) == 1


def test_next_available_per_type_takes_first_two():
    tt = {"MachineTimeTables": {
        "0": {"MachineNumber": 1, "TimeTable": [slot(19, 0, 21, 0), slot(21, 0, 23, 0, "Reserved"), slot(23, 0, 23, 59)]},
        "1": {"MachineNumber": 2, "TimeTable": [slot(19, 0, 21, 0)]},
        "2": {"MachineNumber": 5, "TimeTable": [slot(20, 0, 23, 0)]},
    }}
    ms = machines(
        raw(1, 1, "Idle"), raw(2, 1, "Idle"),
        raw(5, 1, "Idle", name="Stor vask"),
    )
    by_type = next_available_by_type(free_windows(tt, ms, LAUNDRY, at(18, 0), TZ, 50))
    assert [w.machine for w in by_type["Klatvask"]] == [1, 1]  # 19-21 once, then 23:00
    assert by_type["Klatvask"][1].start == at(23, 0)
    assert by_type["Stor vask"][0].start == at(20, 0)


def test_new_windows_only_reports_really_new_gaps():
    def win(tt_slots, now=None):
        now = now or at(12, 0)
        tt = {"MachineTimeTables": {"0": {"MachineNumber": 1, "TimeTable": tt_slots}}}
        return free_windows(tt, machines(raw(1, 1, "Idle")), LAUNDRY, now, TZ, 72)

    before = win([slot(17, 0, 19, 0, "Reserved"), slot(19, 0, 21, 0, "Reserved"), slot(21, 0, 23, 0)])
    assert new_windows(None, before) == []  # first run: no flood
    # Someone cancels 17-19: new window.
    after = win([slot(17, 0, 19, 0), slot(19, 0, 21, 0, "Reserved"), slot(21, 0, 23, 0)])
    fresh = new_windows(before, after)
    assert [(w.start, w.end) for w in fresh] == [(at(17, 0), at(19, 0))]
    # 19-21 cancelled too: the windows merge into one that overlaps known ones.
    merged = win([slot(17, 0, 19, 0), slot(19, 0, 21, 0), slot(21, 0, 23, 0)])
    assert new_windows(after, merged) == []
