"""Polling coordinator for MieleLogic."""

from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass, field, replace
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    MieleLogicAuthError,
    MieleLogicClient,
    MieleLogicConnectionError,
    MieleLogicError,
    MieleLogicNotFoundError,
    MieleLogicRateLimitError,
)
from .const import (
    CONF_CLOSES,
    CONF_ID_PREFIX,
    CONF_LAUNDRY,
    CONF_LOCAL_PAGE,
    CONF_NEXT_MIN_MINUTES,
    CONF_NOTIFY_HORIZON_HOURS,
    CONF_NOTIFY_MIN_MINUTES,
    CONF_OPENS,
    CONF_SCAN_MINUTES,
    CONF_WATCHDOG_HORIZON_HOURS,
    CONF_WATCHDOG_MAX_HOURS,
    DEFAULT_CLOSES,
    DEFAULT_NEXT_MIN_MINUTES,
    DEFAULT_NOTIFY_HORIZON_HOURS,
    DEFAULT_NOTIFY_MIN_MINUTES,
    DEFAULT_OPENS,
    DEFAULT_SCAN_MINUTES,
    DEFAULT_WATCHDOG_HORIZON_HOURS,
    DEFAULT_WATCHDOG_MAX_HOURS,
    DOMAIN,
    EVENT_FREE_WINDOW,
    EVENT_LAUNDRY_FINISHED,
    EVENT_LAUNDRY_SOON,
    EVENT_WATCHDOG_EXPIRED,
    EVENT_WATCHDOG_FOUND,
    FAST_INTERVAL,
    LOCAL_PAGE_ALERT_AFTER,
    LOCAL_PAGE_BACKOFF,
    LOCAL_PAGE_INTERVAL,
    LOCAL_PAGE_MISSING_BACKOFF,
    LOCAL_PAGE_PAYMENT_AGE,
    LOCAL_PAGE_START_SLACK,
    MAX_ERROR_BACKOFF,
    NEW_RUN_JUMP,
    NIGHT_HOURS,
    NIGHT_INTERVAL,
    PAYMENT_LOOKBACK,
    PAYMENT_REFRESH,
    PLANNING_REFRESH,
    RATE_LIMIT_BACKOFF,
    SOON_MINUTES,
    STALE_AFTER,
    WATCHDOG_INTERVAL,
    WATCHDOG_NIGHT_INTERVAL,
)
from .local_page import (
    LocalPageClient,
    LocalPageError,
    LocalPageMissing,
    LocalRuns,
    LocalStatus,
    local_cookie_jar,
)
from .logic import (
    FINISH_JITTER,
    STATUS_CLOSED,
    STATUS_IDLE,
    STATUS_RESERVED,
    STATUS_RUNNING,
    Machine,
    OwnershipTracker,
    Payment,
    Reservation,
    Window,
    free_windows,
    merge_machine_states,
    new_windows,
    next_available_by_type,
    parse_local,
    parse_payments,
    parse_reservations,
)
from .notifications import Notifier, user_phone_services

_LOGGER = logging.getLogger(__name__)


@dataclass
class MieleLogicData:
    """Everything the entities read."""

    machines: dict[str, Machine] = field(default_factory=dict)
    # Your running machines that MieleLogic's API leaves out.
    extra_machines: dict[str, Machine] = field(default_factory=dict)
    mine: set[str] = field(default_factory=set)
    # Machines only the status page knows, whoever uses them.
    page_machines: dict[str, Machine] = field(default_factory=dict)
    page_finish: dict[str, dt.datetime] = field(default_factory=dict)
    finish: dict[str, dt.datetime] = field(default_factory=dict)
    reservations: list[Reservation] = field(default_factory=list)
    max_reservations: int | None = None
    timetable: dict[str, Any] = field(default_factory=dict)
    next_by_type: dict[str, list[Window]] = field(default_factory=dict)
    notify_windows: list[Window] = field(default_factory=list)
    watchdog_until: dt.datetime | None = None
    watchdog_found: Window | None = None
    watchdog_user: str | None = None
    states_updated: dt.datetime | None = None
    planning_updated: dt.datetime | None = None

    @property
    def my_active(self) -> list[Machine]:
        every = {**self.machines, **self.extra_machines}
        return [m for k, m in every.items() if k in self.mine]


type MieleLogicConfigEntry = ConfigEntry[MieleLogicCoordinator]


def dryer_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[list[int]]:
    return Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.dryers")


class MieleLogicCoordinator(DataUpdateCoordinator[MieleLogicData]):
    """Fetches MieleLogic data, adapting how often it asks."""

    config_entry: MieleLogicConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: MieleLogicConfigEntry, client: MieleLogicClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=self._normal_interval(entry),
        )
        self.client = client
        self.laundry = int(entry.data[CONF_LAUNDRY])
        # What entities and devices are identified by.
        self.id_prefix: str = entry.data.get(CONF_ID_PREFIX, str(self.laundry))
        self.tracker = OwnershipTracker()
        self.notifier = Notifier(hass, self)
        self._data = MieleLogicData()
        # Machines as the API reports them, before the status page is added.
        self._api_machines: dict[str, Machine] = {}
        self._local: LocalPageClient | None = None
        if entry.options.get(CONF_LOCAL_PAGE):
            self._local = LocalPageClient(
                async_create_clientsession(hass, cookie_jar=local_cookie_jar()),
                client,
                self.laundry,
            )
        # The newest payment of yours at the last look at the page.
        self._local_paid: dt.datetime | None = None
        self.local_runs = LocalRuns()
        self._local_idle: set[str] = set()
        self._local_others: set[str] = set()
        self._local_next: dt.datetime | None = None
        # All machines as last followed, with the names the messages use.
        self._tracked: dict[str, Machine] = {}
        self._run_names: dict[str, tuple[str, str]] = {}
        # The machine numbers the status page has shown to be dryers. Kept, as
        # the API can have a dryer down as a washer and the page can be down.
        self._dryers: set[int] = set()
        self._dryer_store: Store[list[int]] = dryer_store(hass, entry)
        # Fewest minutes left announced so far for each of your running machines.
        self._announced: dict[str, int] = {}
        self.payments: list[Payment] = []
        self._payments_at: dt.datetime | None = None
        # Washes paid up to this moment are known to be over.
        self._payments_done: dt.datetime | None = None
        self.local_ok_at: dt.datetime | None = None
        self.local_error: str | None = None
        # Since when the page can't be read, counted while the laundry is open.
        self._local_failing_since: dt.datetime | None = None
        self._local_alerted = False
        self._last_planning: dt.datetime | None = None
        self._planning_dirty = True
        self._previous_notify: list[Window] | None = None
        self._errors = 0
        # Last time MieleLogic gave a real answer (not an error, not "Push").
        self._states_ok_at: dt.datetime | None = None
        self._planning_ok_at: dt.datetime | None = None
        self.last_error: str | None = None

    async def async_load_dryers(self) -> None:
        self._dryers = set(await self._dryer_store.async_load() or [])

    async def _async_remember_dryers(self, status: LocalStatus) -> None:
        dryers = (self._dryers - set(status.machines)) | {
            n for n, m in status.machines.items() if m.kind == "dryer"
        }
        if dryers != self._dryers:
            self._dryers = dryers
            await self._dryer_store.async_save(sorted(dryers))

    # ----------------------------------------------------------- settings

    @staticmethod
    def _normal_interval(entry: ConfigEntry) -> dt.timedelta:
        minutes = entry.options.get(CONF_SCAN_MINUTES, DEFAULT_SCAN_MINUTES)
        return dt.timedelta(minutes=max(2, int(minutes)))

    def _option(self, key: str, default: int) -> int:
        return int(self.config_entry.options.get(key, default))

    def _laundry_open(self, now: dt.datetime) -> bool:
        """Whether now is within the opening hours, which may pass midnight."""
        options = self.config_entry.options
        opens = dt.time.fromisoformat(options.get(CONF_OPENS, DEFAULT_OPENS))
        closes = dt.time.fromisoformat(options.get(CONF_CLOSES, DEFAULT_CLOSES))
        if opens < closes:
            return opens <= now.time() < closes
        return now.time() >= opens or now.time() < closes

    # ----------------------------------------------------------- machines

    def unique_key(self, machine_key: str) -> str:
        """A machine's key as entities and devices are identified by it."""
        return f"{self.id_prefix}_{machine_key.removeprefix(f'{self.laundry}_')}"

    @property
    def local_page(self) -> LocalPageClient | None:
        return self._local

    def machine(self, key: str) -> Machine | None:
        """A machine from the API, or else from the status page."""
        data = self._data
        return (
            data.machines.get(key) or data.extra_machines.get(key) or data.page_machines.get(key)
        )

    def machine_fresh(self, key: str) -> bool:
        if key in self._data.machines:
            return self.states_fresh
        return key in self._data.extra_machines or self._fresh(self.local_ok_at)

    # ----------------------------------------------------------- watchdog

    @property
    def watchdog_active(self) -> bool:
        return self._data.watchdog_until is not None

    def start_watchdog(
        self, until: dt.datetime | None = None, user_id: str | None = None
    ) -> None:
        """Look for a free window every couple of minutes until one shows up.

        user_id is the Home Assistant user who turned it on: the events then
        name that user's phones, so only they get the notification.
        """
        self._data.watchdog_until = until or dt_util.now() + dt.timedelta(
            hours=self._option(CONF_WATCHDOG_MAX_HOURS, DEFAULT_WATCHDOG_MAX_HOURS)
        )
        self._data.watchdog_found = None
        self._data.watchdog_user = user_id
        self._planning_dirty = True

    def stop_watchdog(self) -> None:
        self._data.watchdog_until = None

    def _check_watchdog(self, now: dt.datetime, windows: list[Window]) -> None:
        data = self._data
        if data.watchdog_until is None:
            return
        horizon = self._option(CONF_WATCHDOG_HORIZON_HOURS, DEFAULT_WATCHDOG_HORIZON_HOURS)
        found = [w for w in windows if w.start <= now + dt.timedelta(hours=horizon)]
        if found:
            first = found[0]
            data.watchdog_found = first
            data.watchdog_until = None
            self.hass.bus.async_fire(
                EVENT_WATCHDOG_FOUND,
                {
                    **first.as_dict(),
                    "laundry": self.laundry,
                    "config_entry_id": self.config_entry.entry_id,
                    "alternatives": [w.as_dict() for w in found[1:4]],
                    "user_id": data.watchdog_user,
                    "notify": user_phone_services(self.hass, data.watchdog_user),
                },
            )
        elif now >= data.watchdog_until:
            data.watchdog_until = None
            self.hass.bus.async_fire(
                EVENT_WATCHDOG_EXPIRED,
                {
                    "laundry": self.laundry,
                    "config_entry_id": self.config_entry.entry_id,
                    "min_minutes": self._option(
                        CONF_NOTIFY_MIN_MINUTES, DEFAULT_NOTIFY_MIN_MINUTES
                    ),
                    "horizon_hours": horizon,
                    "user_id": data.watchdog_user,
                    "notify": user_phone_services(self.hass, data.watchdog_user),
                },
            )

    # ---------------------------------------------------------- freshness

    def _stale_after(self) -> dt.timedelta:
        interval = self.update_interval or STALE_AFTER
        return max(STALE_AFTER, interval * 2.5)

    def _fresh(self, at: dt.datetime | None, now: dt.datetime | None = None) -> bool:
        if at is None:
            return False
        return (now or dt_util.now()) - at <= self._stale_after()

    @property
    def states_fresh(self) -> bool:
        """Machine states are recent enough to show."""
        return self._fresh(self._states_ok_at)

    @property
    def planning_fresh(self) -> bool:
        """Timetable and reservations are recent enough to show."""
        return self._fresh(self._planning_ok_at)

    @property
    def connected(self) -> bool:
        return self.last_update_success and self.states_fresh and self.planning_fresh

    @property
    def states_ok_at(self) -> dt.datetime | None:
        return self._states_ok_at

    @property
    def planning_ok_at(self) -> dt.datetime | None:
        return self._planning_ok_at

    def request_planning_refresh(self) -> None:
        """Make the next update fetch timetable and reservations."""
        self._planning_dirty = True

    # ------------------------------------------------------------- update

    async def _async_update_data(self) -> MieleLogicData:
        now = dt_util.now()
        tz = dt_util.get_default_time_zone()
        data = self._data
        try:
            try:
                states = await self.client.async_get_laundry_states(self.laundry)
            except MieleLogicConnectionError:
                if data.mine or self.local_runs:
                    # MieleLogic is down, but your wash goes on.
                    await self._async_follow_runs(now, tz, set(self._api_machines))
                raise
            if states.get("ResultOK", True) is not False and states.get("ResultText") != "Push":
                self._states_ok_at = now
            else:
                _LOGGER.debug("laundrystates gave no real answer: %s", states.get("ResultText"))
            machines, fresh = merge_machine_states(self._api_machines, states, self.laundry)
            if fresh:
                data.states_updated = now
            # Machines this answer left out still have their old text and time left.
            old = {k for k, m in machines.items() if m is self._api_machines.get(k)}
            self._api_machines = machines
            if self._local is not None and (
                self._payments_at is None or now - self._payments_at >= PAYMENT_REFRESH
            ):
                try:
                    await self._async_refresh_payments(now, tz)
                except MieleLogicRateLimitError:
                    raise
                except MieleLogicConnectionError as err:
                    # Only needed for the status page; keep the rest going.
                    _LOGGER.debug("Could not read payments: %s", err)
            finished = await self._async_follow_runs(now, tz, old, read_payments=True)

            if (
                self._planning_dirty
                or self._last_planning is None
                or now - self._last_planning >= PLANNING_REFRESH
                or finished
                or self.watchdog_active
            ):
                await self._async_refresh_planning(now, tz)
        except MieleLogicAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except MieleLogicRateLimitError as err:
            wait = dt.timedelta(seconds=err.retry_after) if err.retry_after else RATE_LIMIT_BACKOFF
            self.update_interval = max(wait, RATE_LIMIT_BACKOFF)
            _LOGGER.warning("MieleLogic asked us to slow down; waiting %s", self.update_interval)
            self.last_error = f"Rate limited: {err}"
            raise UpdateFailed(f"Rate limited: {err}") from err
        except MieleLogicError as err:
            self.last_error = str(err) or type(err).__name__
            self._errors += 1
            normal = self._normal_interval(self.config_entry)
            # Keep an eye on a wash of yours; otherwise ask less and less.
            self.update_interval = (
                normal if data.mine else min(normal * self._errors, MAX_ERROR_BACKOFF)
            )
            raise UpdateFailed(str(err)) from err

        self._errors = 0
        self.last_error = None
        self.update_interval = self._next_interval(now)
        return data

    # ----------------------------------------------------------- your runs

    async def _async_follow_runs(
        self, now: dt.datetime, tz: dt.tzinfo, old: set[str], *, read_payments: bool = False
    ) -> list[str]:
        """Find your runs and their end, and announce it. Returns those now over.

        old are machines whose API state is not from right now.
        """
        data = self._data
        await self._async_update_local(now)
        tracked, local_mine = self._with_local_runs(self._api_machines, old, now)
        data.machines = {k: tracked[k] for k in self._api_machines}
        # The API may have caught up on a machine the page had alone.
        data.page_machines = {
            k: m for k, m in data.page_machines.items() if k not in self._api_machines
        }
        data.extra_machines = {
            k: m for k, m in tracked.items() if k not in self._api_machines and m.active
        }

        # Payments are only needed while a run is not yet known to be yours. A
        # look at the page right now has already told which ones are.
        unknown_runs = [
            k
            for k, m in tracked.items()
            if m.active and k not in local_mine and not self.tracker.is_mine(k)
        ]
        if read_payments and unknown_runs and now not in (self._payments_at, self.local_ok_at):
            await self._async_refresh_payments(now, tz)

        finished = self.tracker.update(
            {
                # An old "27 min" would push the finish time on at every poll.
                k: replace(m, remaining=None) if k in old and k not in local_mine else m
                for k, m in tracked.items()
            },
            self.payments,
            now,
            known_mine=local_mine,
            # A look at the page right now settles what is still running.
            ended=self._local_idle if self.local_ok_at == now else (),
            not_mine=self._local_others if self.local_ok_at == now else (),
        )
        data.mine = {k for k in tracked if self.tracker.is_mine(k)}
        data.finish = {
            k: t for k in data.mine if (t := self.tracker.finish_time(k)) is not None
        }
        self._tracked = tracked
        self._fire_soon(now)
        for key in finished:
            self.hass.bus.async_fire(EVENT_LAUNDRY_FINISHED, self._run_info(key))
        return finished

    def _run_info(self, key: str) -> dict[str, Any]:
        machine = self._tracked[key]
        name, kind = self._run_names.get(key, (machine.name, machine.kind))
        if kind != "dryer" and machine.number in self._dryers:
            name, kind = "Tørretumbler", "dryer"
        return {
            "machine": machine.number,
            "machine_name": name,
            "type": kind,
            "laundry": self.laundry,
            "config_entry_id": self.config_entry.entry_id,
        }

    @callback
    def async_tick(self, _: dt.datetime) -> None:
        """Every minute: announce from the known finish time, whatever polling does."""
        if self._data.finish:
            self._fire_soon(dt_util.now())
        self.notifier.async_remind(dt_util.now())

    def _fire_soon(self, now: dt.datetime) -> None:
        """Announce every whole minute left once per run, also ones a poll skipped."""
        finish = self._data.finish
        self._announced = {k: v for k, v in self._announced.items() if k in finish}
        for key, when in finish.items():
            left = max(1, math.ceil((when - now).total_seconds() / 60))
            before = self._announced.get(key, SOON_MINUTES + 1)
            if left > before + NEW_RUN_JUMP:
                before = SOON_MINUTES + 1
            for minutes in range(before - 1, left - 1, -1):
                self.hass.bus.async_fire(
                    EVENT_LAUNDRY_SOON,
                    {**self._run_info(key), "minutes_left": minutes, "finish": when.isoformat()},
                )
            self._announced[key] = min(before, left)

    # -------------------------------------------------------- status page

    async def _async_refresh_payments(self, now: dt.datetime, tz: dt.tzinfo) -> None:
        tx = await self.client.async_get_transactions(now - PAYMENT_LOOKBACK, now)
        self.payments = parse_payments(tx, tz)
        self._payments_at = now

    def _paid_wash_pending(self, now: dt.datetime) -> bool:
        """You paid recently and that wash is not known to be over."""
        return any(
            now - p.time <= LOCAL_PAGE_PAYMENT_AGE
            and (self._payments_done is None or p.time > self._payments_done)
            for p in self.payments
            if p.laundry in (None, self.laundry)
        )

    async def _async_update_local(self, now: dt.datetime) -> None:
        """Read the laundry's own page when it is due, or right after you paid.

        A failure here never fails the update: the API data still stands.
        """
        if self._local is None:
            return
        paid = max(
            (p.time for p in self.payments if p.laundry in (None, self.laundry)), default=None
        )
        just_paid = (
            paid is not None
            and self._paid_wash_pending(now)
            and (self._local_paid is None or paid > self._local_paid)
            and self.local_error is None
        )
        due = self._local_next is None or now >= self._local_next
        if not (due or just_paid):
            return
        if not self._laundry_open(now) and not (
            self.local_runs or self._paid_wash_pending(now)
        ):
            self._local_failing_since = None
            return  # the laundry is closed; only a late wash of yours still counts
        self._local_paid = paid
        try:
            status = await self._local.async_get_status()
        except Exception as err:  # noqa: BLE001 - an odd page must not stop the rest
            missing = isinstance(err, LocalPageMissing)
            self._local_next = now + (LOCAL_PAGE_MISSING_BACKOFF if missing else LOCAL_PAGE_BACKOFF)
            # Other errors may quote the address, which holds a session code.
            text = str(err) if isinstance(err, LocalPageError) else type(err).__name__
            if self.local_error is None:
                _LOGGER.warning("Could not read the laundry's status page: %s", text)
            self.local_error = text
            if not missing:
                self._alert_unreadable(now)
            return
        self.local_error = None
        self._local_failing_since = None
        self._local_alerted = False
        self.local_ok_at = now
        self.local_runs.update(status, now)
        self._update_page_machines(status, now)
        await self._async_remember_dryers(status)
        self._local_idle = {f"{self.laundry}_{n}" for n in status.idle}
        self._local_others = {f"{self.laundry}_{n}" for n in status.others}
        washing = self.local_runs or self._paid_wash_pending(now)
        wait = FAST_INTERVAL if washing else LOCAL_PAGE_INTERVAL
        # A little slack, so the poll that lands on the minute counts.
        self._local_next = now + wait - dt.timedelta(seconds=10)
        if not self.local_runs:
            self._payments_done = now - LOCAL_PAGE_START_SLACK

    def _alert_unreadable(self, now: dt.datetime) -> None:
        """Say once that messages about a wash may be missing."""
        if self._local_failing_since is None:
            self._local_failing_since = now
        if (
            not self._local_alerted
            and now - self._local_failing_since >= LOCAL_PAGE_ALERT_AFTER
        ):
            self._local_alerted = True
            self.notifier.async_page_unreadable()

    def _update_page_machines(self, status: LocalStatus, now: dt.datetime) -> None:
        """Keep the machines the API leaves out as the page shows them."""
        data = self._data
        if not self._api_machines:
            return  # the API hasn't said yet which ones it has
        spelling = self._spelling(self._api_machines)
        machines: dict[str, Machine] = {}
        finish: dict[str, dt.datetime] = {}
        for number, seen in status.machines.items():
            key = f"{self.laundry}_{number}"
            if key in self._api_machines:
                continue
            label = {
                STATUS_IDLE: "Idle", STATUS_RESERVED: "Reserved", STATUS_CLOSED: "Closed",
            }.get(seen.status, "")
            machines[key] = Machine(
                laundry=self.laundry, number=number,
                name=spelling.get("".join(seen.name.split()).casefold(), seen.name),
                kind=seen.kind, status=seen.status, remaining=seen.remaining,
                reserved_until=(
                    seen.until.split()[-1]
                    if seen.until and seen.status == STATUS_RESERVED
                    else None
                ),
                text1=f"{label} until" if label and seen.until else label,
                text2=seen.until or "", color=None, symbol=None,
            )
            if seen.remaining is not None:
                end = (now + dt.timedelta(minutes=seen.remaining)).replace(second=0, microsecond=0)
                old = data.page_finish.get(key)
                # Only move it when the estimate really changes.
                finish[key] = old if old and abs(end - old) < FINISH_JITTER else end
        data.page_machines = machines
        data.page_finish = finish

    @staticmethod
    def _spelling(machines: dict[str, Machine]) -> dict[str, str]:
        """The API's way of writing each group name ("Stor vask", not "Storvask")."""
        return {"".join(m.name.split()).casefold(): m.name for m in machines.values()}

    def _with_local_runs(
        self, machines: dict[str, Machine], old: set[str], now: dt.datetime
    ) -> tuple[dict[str, Machine], set[str]]:
        """Machines with your runs from the status page put in, and their keys."""
        tracked = dict(machines)
        # A machine only the page knows is idle again once it is gone from there.
        for key, machine in self._data.extra_machines.items():
            if key not in tracked:
                tracked[key] = replace(machine, status=STATUS_IDLE, remaining=None)
        mine: set[str] = set()
        spelling = self._spelling(machines)
        for run in self.local_runs.current(now):
            key = f"{self.laundry}_{run.number}"
            known = tracked.get(key)
            if known is None:
                name = spelling.get("".join(run.name.split()).casefold(), run.name)
                known = Machine(
                    laundry=self.laundry, number=run.number, name=name, kind=run.kind,
                    status=STATUS_RUNNING, remaining=None, reserved_until=None,
                    text1="", text2="", color=None, symbol=None,
                )
            # The API can have a dryer down as a washer; the message should not.
            is_dryer = run.kind == "dryer"
            self._run_names[key] = (run.name, run.kind) if is_dryer else (known.name, known.kind)
            mine.add(key)
            if key not in old and known.status == STATUS_RUNNING and known.remaining is not None:
                # The API shows the time left itself, from right now.
                self.local_runs.set_remaining(run.number, known.remaining, now)
                continue
            if (
                key not in old
                and known.status == STATUS_IDLE
                and run.remaining == 0
                and self.local_ok_at != now
            ):
                continue  # its time was up, and the API agrees
            tracked[key] = replace(known, status=STATUS_RUNNING, remaining=run.remaining)
        return tracked, mine

    async def _async_refresh_planning(self, now: dt.datetime, tz: dt.tzinfo) -> None:
        data = self._data
        try:
            timetable = await self.client.async_get_timetable(self.laundry)
            reservations = await self.client.async_get_reservations(self.laundry)
        except MieleLogicNotFoundError:
            if data.timetable:
                raise
            timetable, reservations = {}, {}
        self._last_planning = now
        self._planning_dirty = False
        data.planning_updated = now
        if timetable.get("MachineTimeTables"):
            data.timetable = timetable
        if reservations.get("ResultOK", True):
            data.reservations = parse_reservations(reservations, tz)
            data.max_reservations = reservations.get("MaxUserReservations")
        if timetable.get("MachineTimeTables") and reservations.get("ResultOK", True):
            self._planning_ok_at = now
        elif not data.timetable and self._fresh(self._states_ok_at, now):
            # Machine states, but never a timetable: a laundry without booking.
            self._planning_ok_at = now

        next_min = self._option(CONF_NEXT_MIN_MINUTES, DEFAULT_NEXT_MIN_MINUTES)
        all_windows = free_windows(data.timetable, data.machines, self.laundry, now, tz, next_min)
        data.next_by_type = next_available_by_type(all_windows)

        notify_min = self._option(CONF_NOTIFY_MIN_MINUTES, DEFAULT_NOTIFY_MIN_MINUTES)
        horizon = now + dt.timedelta(
            hours=self._option(CONF_NOTIFY_HORIZON_HOURS, DEFAULT_NOTIFY_HORIZON_HOURS)
        )
        notify = [
            w
            for w in free_windows(data.timetable, data.machines, self.laundry, now, tz, notify_min)
            if w.start <= horizon
        ]
        data.notify_windows = notify
        if not timetable.get("MachineTimeTables") or not self._fresh(self._states_ok_at, now):
            # Don't compare against an empty or old answer; it would look like
            # everything just became free.
            return
        self._check_watchdog(
            now,
            free_windows(data.timetable, data.machines, self.laundry, now, tz, notify_min),
        )
        for window in new_windows(self._previous_notify, notify):
            self.hass.bus.async_fire(
                EVENT_FREE_WINDOW,
                {
                    **window.as_dict(),
                    "laundry": self.laundry,
                    "config_entry_id": self.config_entry.entry_id,
                },
            )
        self._previous_notify = notify

    def _next_interval(self, now: dt.datetime) -> dt.timedelta:
        data = self._data
        if data.my_active:
            return FAST_INTERVAL
        if self._local is not None and self.local_error is None and self._paid_wash_pending(now):
            return FAST_INTERVAL  # paid, but not seen running yet
        if self.watchdog_active:
            return WATCHDOG_NIGHT_INTERVAL if now.hour in NIGHT_HOURS else WATCHDOG_INTERVAL
        if now.hour in NIGHT_HOURS:
            return max(NIGHT_INTERVAL, self._normal_interval(self.config_entry))
        return self._normal_interval(self.config_entry)

    # ------------------------------------------------------------ helpers

    def find_slot(
        self, machine: int, when: dt.datetime
    ) -> tuple[dt.datetime, dt.datetime, str] | None:
        """The timetable slot on ``machine`` that contains ``when``."""
        tz = dt_util.get_default_time_zone()
        tables = self._data.timetable.get("MachineTimeTables") or {}
        if isinstance(tables, list):
            tables = dict(enumerate(tables))
        for table in tables.values():
            if not isinstance(table, dict) or table.get("MachineNumber") != machine:
                continue
            for slot in table.get("TimeTable") or []:
                start = parse_local(slot.get("Start"), tz)
                end = parse_local(slot.get("End"), tz)
                if start and end and start <= when < end:
                    return start, end, str(slot.get("Status"))
        return None
