"""Pure logic: turn MieleLogic's raw answers into something dependable.

No Home Assistant imports, no I/O. Every function takes ``now`` and a time
zone explicitly so it can be tested with fixed data.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

# ----------------------------------------------------------------- constants

STATUS_IDLE = "idle"
STATUS_RUNNING = "running"
STATUS_RESERVED = "reserved"
STATUS_BUSY = "busy"  # in use, but no remaining time given
STATUS_CLOSED = "closed"
STATUS_DISABLED = "disabled"
STATUS_UNKNOWN = "unknown"
STATUSES = [
    STATUS_IDLE,
    STATUS_RUNNING,
    STATUS_RESERVED,
    STATUS_BUSY,
    STATUS_CLOSED,
    STATUS_DISABLED,
    STATUS_UNKNOWN,
]
ACTIVE_STATUSES = {STATUS_RUNNING, STATUS_BUSY}

# MachineColor (verified by other projects): 0 closed, 1 idle, 2 busy, 3 disabled.
_COLOR_STATUS = {0: STATUS_CLOSED, 1: STATUS_IDLE, 3: STATUS_DISABLED}
# MachineSymbol: 0 washer, 1 dryer.
_SYMBOL_KIND = {0: "washer", 1: "dryer"}

_MINUTES_RE = re.compile(r"(\d+)\s*min", re.IGNORECASE)
_BARE_NUMBER_RE = re.compile(r"^\s*(\d+)\s*$")
_CLOCK_RE = re.compile(r"(\d{1,2})[:.](\d{2})")
_RESERVED_RE = re.compile(r"reserv", re.IGNORECASE)
# "Closed until 7:00", but not "Closing 21:00", which is still open.
CLOSED_RE = re.compile(r"\s*(?:closed|lukket|stengt)\b", re.IGNORECASE)
_IDLE_RE = re.compile(r"\b(ledig|idle|available|fri)\b", re.IGNORECASE)
_RUNNING_HINT_RE = re.compile(r"time left|resttid|tid tilbage|remaining", re.IGNORECASE)

# A run counts as yours when your payment is this close to when it started.
OWNERSHIP_MARGIN = dt.timedelta(minutes=10)
# If HA starts while a machine is already running, accept a payment this old.
OWNERSHIP_LOOKBACK = dt.timedelta(minutes=180)
# Only move the finish time when the machine's estimate changes this much.
FINISH_JITTER = dt.timedelta(minutes=3)


# -------------------------------------------------------------- machine state


@dataclass
class Machine:
    """One machine as last reported by MieleLogic."""

    laundry: int
    number: int
    name: str
    kind: str
    status: str
    remaining: int | None
    reserved_until: str | None
    text1: str
    text2: str
    color: int | None
    symbol: int | None

    @property
    def key(self) -> str:
        return f"{self.laundry}_{self.number}"

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_remaining(text1: str, text2: str) -> int | None:
    """Minutes left from either text field ("Time left"/"28 min" or "Resttid: 30 min.")."""
    for text in (text1, text2):
        if match := _MINUTES_RE.search(text):
            return int(match.group(1))
    # Sometimes text2 is just "28" after a "Time left" text1.
    if _RUNNING_HINT_RE.search(text1) and (match := _BARE_NUMBER_RE.match(text2)):
        return int(match.group(1))
    return None


def machine_status(color: int | None, text1: str, text2: str) -> str:
    """Decide status: color code first, text as detail and fallback."""
    text = f"{text1} {text2}"
    if color == 2 and CLOSED_RE.match(text):
        return STATUS_CLOSED  # a closed laundry has the color of a machine in use
    if color in _COLOR_STATUS:
        return _COLOR_STATUS[color]
    if _RESERVED_RE.search(text):
        return STATUS_RESERVED
    if parse_remaining(text1, text2) is not None:
        return STATUS_RUNNING
    if color == 2:
        return STATUS_BUSY
    if CLOSED_RE.match(text):
        return STATUS_CLOSED
    if _IDLE_RE.search(text):
        return STATUS_IDLE
    return STATUS_UNKNOWN


def kind_from_name(name: str) -> str:
    if re.search(r"t(ø|oe)r|dry", name, re.IGNORECASE):
        return "dryer"
    return "washer" if re.search(r"vask|wash", name, re.IGNORECASE) else "other"


def parse_machine(raw: dict[str, Any], laundry: int) -> Machine | None:
    """Parse one MachineStates entry. Returns None for junk."""
    if not isinstance(raw, dict):
        return None
    number = _to_int(raw.get("MachineNumber"))
    if number is None:
        return None
    text1 = str(raw.get("Text1") or "").strip()
    text2 = str(raw.get("Text2") or "").strip()
    color = _to_int(raw.get("MachineColor"))
    symbol = _to_int(raw.get("MachineSymbol"))
    status = machine_status(color, text1, text2)
    remaining = parse_remaining(text1, text2) if status == STATUS_RUNNING else None
    reserved_until = None
    if status == STATUS_RESERVED and (m := _CLOCK_RE.search(f"{text1} {text2}")):
        reserved_until = f"{int(m.group(1)):02d}:{m.group(2)}"
    name = str(raw.get("UnitName") or f"Maskine {number}").strip()
    kind = _SYMBOL_KIND.get(symbol, "other") if symbol is not None else "other"
    if kind == "other":
        kind = kind_from_name(name)
    return Machine(
        laundry=_to_int(raw.get("LaundryNumber")) or laundry,
        number=number,
        name=name,
        kind=kind,
        status=status,
        remaining=remaining,
        reserved_until=reserved_until,
        text1=text1,
        text2=text2,
        color=color,
        symbol=symbol,
    )


def merge_machine_states(
    known: dict[str, Machine], response: dict[str, Any] | None, laundry: int
) -> tuple[dict[str, Machine], bool]:
    """Merge a laundrystates answer into the machines we already know.

    MieleLogic sometimes sends only the machines that changed, and sometimes an
    empty list. Machines we have seen before are kept, never dropped.
    Returns (machines, got_fresh_data).
    """
    merged = dict(known)
    entries = (response or {}).get("MachineStates") or []
    fresh = False
    for raw in entries:
        machine = parse_machine(raw, laundry)
        if machine is not None and machine.laundry == laundry:
            merged[machine.key] = machine
            fresh = True
    return merged, fresh


# ------------------------------------------------------------- transactions


@dataclass(frozen=True)
class Payment:
    laundry: int | None
    machine: int
    time: dt.datetime


def parse_local(value: Any, tz: dt.tzinfo) -> dt.datetime | None:
    """Parse MieleLogic's naive local timestamps into aware datetimes."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def parse_payments(response: dict[str, Any] | None, tz: dt.tzinfo) -> list[Payment]:
    payments = []
    for raw in (response or {}).get("Transactions") or []:
        if not isinstance(raw, dict):
            continue
        machine = _to_int(raw.get("MachineNumber"))
        when = parse_local(raw.get("TransactionTime"), tz)
        if machine is None or when is None:
            continue
        payments.append(Payment(_to_int(raw.get("SerialNumber")), machine, when))
    return payments


# ------------------------------------------------------------- reservations


@dataclass(frozen=True)
class Reservation:
    machine: int
    start: dt.datetime
    end: dt.datetime


def parse_reservations(
    response: dict[str, Any] | None, tz: dt.tzinfo
) -> list[Reservation]:
    result = []
    for raw in (response or {}).get("Reservations") or []:
        if not isinstance(raw, dict):
            continue
        machine = _to_int(raw.get("MachineNumber"))
        start = parse_local(raw.get("Start"), tz)
        end = parse_local(raw.get("End"), tz)
        if machine is None or start is None or end is None:
            continue
        result.append(Reservation(machine, start, end))
    return sorted(result, key=lambda r: r.start)


# ---------------------------------------------------------------- ownership


@dataclass
class OwnershipTracker:
    """Remembers runs between polls and decides which ones are yours.

    A run is yours when your payment for that machine lines up with when the
    machine went from not-running to running. It stays yours until the machine
    stops. Payments show up with some delay, so a run that started without a
    matching payment is checked again on every poll while it runs.
    """

    run_start: dict[str, dt.datetime] = field(default_factory=dict)
    seen_start: dict[str, bool] = field(default_factory=dict)
    owned: set[str] = field(default_factory=set)
    finish: dict[str, dt.datetime] = field(default_factory=dict)
    last_status: dict[str, str] = field(default_factory=dict)
    # Runs the status page has said are yours, and runs it said are not.
    confirmed: set[str] = field(default_factory=set)
    denied: set[str] = field(default_factory=set)

    def _forget(self, key: str) -> None:
        self.run_start.pop(key, None)
        self.seen_start.pop(key, None)
        self.finish.pop(key, None)
        for keys in (self.owned, self.confirmed, self.denied):
            keys.discard(key)

    def update(
        self,
        machines: dict[str, Machine],
        payments: Iterable[Payment],
        now: dt.datetime,
        known_mine: Collection[str] = (),
        ended: Collection[str] = (),
        not_mine: Collection[str] = (),
    ) -> list[str]:
        """Update state. Returns keys of runs of yours that just finished.

        known_mine are running machines known to be yours without a payment.
        ended are machines known for sure to have stopped.
        not_mine are running machines known to be somebody else's, even if you
        paid for that machine a while ago.
        """
        payments = list(payments)
        finished: list[str] = []
        for key, machine in machines.items():
            previous = self.last_status.get(key)
            if key in not_mine and key in self.confirmed:
                # Yours is over, and somebody else started it since the last look.
                finished.append(key)
                self._forget(key)
                previous = STATUS_IDLE
            if machine.active:
                if key in known_mine:
                    self.confirmed.add(key)
                    self.denied.discard(key)
                elif key in not_mine:
                    self.denied.add(key)
                    self.owned.discard(key)
                if key not in self.run_start:
                    self.run_start[key] = now
                    # Only a real transition tells us when it started.
                    self.seen_start[key] = previous is not None and previous not in ACTIVE_STATUSES
                if key not in self.owned and (
                    key in known_mine
                    or (key not in self.denied and self._matches(machine, payments, now))
                ):
                    self.owned.add(key)
                self._update_finish(key, machine, now)
            elif key in self.run_start:
                finish = self.finish.get(key)
                if (
                    machine.status in (STATUS_RESERVED, STATUS_CLOSED)
                    and key in self.owned
                    and key not in ended
                    and finish is not None
                    and now < finish
                ):
                    # A reservation or closing time hides the time left; the wash goes on.
                    continue
                if key in self.owned and machine.status in (
                    STATUS_IDLE, STATUS_RESERVED, STATUS_CLOSED
                ):
                    finished.append(key)
                self._forget(key)
            self.last_status[key] = machine.status
        return finished

    def _matches(
        self, machine: Machine, payments: list[Payment], now: dt.datetime
    ) -> bool:
        start = self.run_start[machine.key]
        for payment in payments:
            if payment.machine != machine.number:
                continue
            if payment.laundry is not None and payment.laundry != machine.laundry:
                continue
            if self.seen_start.get(machine.key):
                if abs(payment.time - start) <= OWNERSHIP_MARGIN:
                    return True
            elif now - OWNERSHIP_LOOKBACK <= payment.time <= now + OWNERSHIP_MARGIN:
                # Started before we were watching: a recent payment is the best we have.
                return True
        return False

    def _update_finish(self, key: str, machine: Machine, now: dt.datetime) -> None:
        if machine.remaining is None:
            return
        candidate = (now + dt.timedelta(minutes=machine.remaining)).replace(
            second=0, microsecond=0
        )
        current = self.finish.get(key)
        if current is None or abs(candidate - current) >= FINISH_JITTER or current < now:
            self.finish[key] = candidate

    def is_mine(self, key: str) -> bool:
        return key in self.owned

    def finish_time(self, key: str) -> dt.datetime | None:
        return self.finish.get(key)


# -------------------------------------------------------------- free windows


@dataclass(frozen=True)
class Window:
    """A stretch of free time on one machine, up to its next reservation."""

    machine: int
    machine_name: str
    machine_type: str
    start: dt.datetime
    end: dt.datetime

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)

    @property
    def key(self) -> tuple[int, str, str]:
        return (self.machine, self.start.isoformat(), self.end.isoformat())

    def as_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "machine_name": self.machine_name,
            "type": self.machine_type,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "minutes": self.minutes,
        }


def free_windows(
    timetable: dict[str, Any] | None,
    machines: dict[str, Machine],
    laundry: int,
    now: dt.datetime,
    tz: dt.tzinfo,
    min_minutes: int,
) -> list[Window]:
    """All free windows of at least ``min_minutes``, sorted by start.

    Back-to-back free slots on the same machine are joined, so a window runs
    until the machine's next reservation. A slot happening right now only counts
    if the machine is actually free right now.
    """
    # Whole minutes, so a window that is open now doesn't change on every poll.
    now = now.replace(second=0, microsecond=0)
    by_number = {m.number: m for m in machines.values() if m.laundry == laundry}
    tables = (timetable or {}).get("MachineTimeTables") or {}
    if isinstance(tables, list):
        tables = dict(enumerate(tables))
    windows: list[Window] = []
    for table in tables.values():
        if not isinstance(table, dict):
            continue
        number = _to_int(table.get("MachineNumber"))
        if number is None:
            continue
        machine = by_number.get(number)
        name = machine.name if machine else str(table.get("MachineName") or number)
        mtype = machine_type_name(machine) if machine else name
        slots = []
        for slot in table.get("TimeTable") or []:
            if not isinstance(slot, dict):
                continue
            start = parse_local(slot.get("Start"), tz)
            end = parse_local(slot.get("End"), tz)
            if start is None or end is None or end <= now:
                continue
            free = slot.get("Status") == "Available"
            if free and start <= now < end and machine and machine.status != STATUS_IDLE:
                free = False
            slots.append((start, end, free))
        slots.sort()
        current: list[dt.datetime] | None = None
        for start, end, free in slots:
            if free and current and start <= current[1]:
                current[1] = max(current[1], end)
                continue
            if current:
                windows.append(Window(number, name, mtype, current[0], current[1]))
                current = None
            if free:
                current = [max(start, now), end]
        if current:
            windows.append(Window(number, name, mtype, current[0], current[1]))
    windows = [w for w in windows if w.minutes >= min_minutes]
    windows.sort(key=lambda w: (w.start, w.machine))
    return windows


def machine_type_name(machine: Machine) -> str:
    """Group name used for "next available" (e.g. "Klatvask", "Stor vask")."""
    return machine.name


def next_available_by_type(
    windows: Iterable[Window], count: int = 2
) -> dict[str, list[Window]]:
    """The first ``count`` distinct free windows per machine type."""
    result: dict[str, list[Window]] = {}
    seen: dict[str, set[tuple[str, str]]] = {}
    for window in windows:
        bucket = result.setdefault(window.machine_type, [])
        keys = seen.setdefault(window.machine_type, set())
        span = (window.start.isoformat(), window.end.isoformat())
        if len(bucket) >= count or span in keys:
            continue
        keys.add(span)
        bucket.append(window)
    return result


def new_windows(
    previous: Iterable[Window] | None, current: Iterable[Window]
) -> list[Window]:
    """Windows that were not there last time.

    A window that only grew (it overlaps one we already had on the same
    machine) is not new. Returns nothing on the first run (previous is None),
    so a restart does not flood you with notifications.
    """
    if previous is None:
        return []
    previous = list(previous)
    fresh = []
    for window in current:
        overlaps = any(
            p.machine == window.machine and p.start < window.end and window.start < p.end
            for p in previous
        )
        if not overlaps:
            fresh.append(window)
    return fresh
