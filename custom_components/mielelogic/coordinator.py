"""Polling coordinator for MieleLogic."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    MieleLogicAuthError,
    MieleLogicClient,
    MieleLogicError,
    MieleLogicRateLimitError,
)
from .const import (
    CONF_LAUNDRY,
    CONF_NEXT_MIN_MINUTES,
    CONF_NOTIFY_HORIZON_HOURS,
    CONF_NOTIFY_MIN_MINUTES,
    CONF_SCAN_MINUTES,
    DEFAULT_NEXT_MIN_MINUTES,
    DEFAULT_NOTIFY_HORIZON_HOURS,
    DEFAULT_NOTIFY_MIN_MINUTES,
    DEFAULT_SCAN_MINUTES,
    DOMAIN,
    EVENT_FREE_WINDOW,
    EVENT_LAUNDRY_FINISHED,
    FAST_INTERVAL,
    MAX_ERROR_BACKOFF,
    NIGHT_HOURS,
    NIGHT_INTERVAL,
    PAYMENT_LOOKBACK,
    PLANNING_REFRESH,
    RATE_LIMIT_BACKOFF,
    SOON_RESERVATION,
)
from .logic import (
    Machine,
    OwnershipTracker,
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

_LOGGER = logging.getLogger(__name__)


@dataclass
class MieleLogicData:
    """Everything the entities read."""

    machines: dict[str, Machine] = field(default_factory=dict)
    mine: set[str] = field(default_factory=set)
    finish: dict[str, dt.datetime] = field(default_factory=dict)
    reservations: list[Reservation] = field(default_factory=list)
    max_reservations: int | None = None
    timetable: dict[str, Any] = field(default_factory=dict)
    next_by_type: dict[str, list[Window]] = field(default_factory=dict)
    notify_windows: list[Window] = field(default_factory=list)
    states_updated: dt.datetime | None = None
    planning_updated: dt.datetime | None = None

    @property
    def my_active(self) -> list[Machine]:
        return [m for k, m in self.machines.items() if k in self.mine and m.active]


type MieleLogicConfigEntry = ConfigEntry[MieleLogicCoordinator]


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
        self.tracker = OwnershipTracker()
        self._data = MieleLogicData()
        self._last_planning: dt.datetime | None = None
        self._planning_dirty = True
        self._previous_notify: list[Window] | None = None
        self._errors = 0

    # ----------------------------------------------------------- settings

    @staticmethod
    def _normal_interval(entry: ConfigEntry) -> dt.timedelta:
        minutes = entry.options.get(CONF_SCAN_MINUTES, DEFAULT_SCAN_MINUTES)
        return dt.timedelta(minutes=max(2, int(minutes)))

    def _option(self, key: str, default: int) -> int:
        return int(self.config_entry.options.get(key, default))

    def request_planning_refresh(self) -> None:
        """Make the next update fetch timetable and reservations."""
        self._planning_dirty = True

    # ------------------------------------------------------------- update

    async def _async_update_data(self) -> MieleLogicData:
        now = dt_util.now()
        tz = dt_util.get_default_time_zone()
        data = self._data
        try:
            states = await self.client.async_get_laundry_states(self.laundry)
            machines, fresh = merge_machine_states(data.machines, states, self.laundry)
            if fresh:
                data.states_updated = now
            data.machines = machines

            # Payments are only needed while a run is not yet known to be yours.
            unknown_runs = [
                m for k, m in machines.items() if m.active and not self.tracker.is_mine(k)
            ]
            payments = []
            if unknown_runs:
                tx = await self.client.async_get_transactions(now - PAYMENT_LOOKBACK, now)
                payments = parse_payments(tx, tz)

            finished = self.tracker.update(machines, payments, now)

            if (
                self._planning_dirty
                or self._last_planning is None
                or now - self._last_planning >= PLANNING_REFRESH
                or finished
            ):
                await self._async_refresh_planning(now, tz)
        except MieleLogicAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except MieleLogicRateLimitError as err:
            wait = dt.timedelta(seconds=err.retry_after) if err.retry_after else RATE_LIMIT_BACKOFF
            self.update_interval = max(wait, RATE_LIMIT_BACKOFF)
            _LOGGER.warning("MieleLogic asked us to slow down; waiting %s", self.update_interval)
            raise UpdateFailed(f"Rate limited: {err}") from err
        except MieleLogicError as err:
            self._errors += 1
            backoff = min(self._normal_interval(self.config_entry) * self._errors, MAX_ERROR_BACKOFF)
            self.update_interval = backoff
            raise UpdateFailed(str(err)) from err

        self._errors = 0
        data.mine = {k for k in machines if self.tracker.is_mine(k)}
        data.finish = {
            k: t for k in data.mine if (t := self.tracker.finish_time(k)) is not None
        }
        for key in finished:
            machine = machines[key]
            self.hass.bus.async_fire(
                EVENT_LAUNDRY_FINISHED,
                {
                    "machine": machine.number,
                    "machine_name": machine.name,
                    "type": machine.kind,
                    "laundry": self.laundry,
                },
            )
        self.update_interval = self._next_interval(now)
        return data

    async def _async_refresh_planning(self, now: dt.datetime, tz: dt.tzinfo) -> None:
        data = self._data
        timetable = await self.client.async_get_timetable(self.laundry)
        reservations = await self.client.async_get_reservations(self.laundry)
        self._last_planning = now
        self._planning_dirty = False
        data.planning_updated = now
        if timetable.get("MachineTimeTables"):
            data.timetable = timetable
        if reservations.get("ResultOK", True):
            data.reservations = parse_reservations(reservations, tz)
            data.max_reservations = reservations.get("MaxUserReservations")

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
        if not timetable.get("MachineTimeTables"):
            # Don't compare against an empty answer; it would look like
            # everything just became free.
            return
        for window in new_windows(self._previous_notify, notify):
            self.hass.bus.async_fire(
                EVENT_FREE_WINDOW, {**window.as_dict(), "laundry": self.laundry}
            )
        self._previous_notify = notify

    def _next_interval(self, now: dt.datetime) -> dt.timedelta:
        data = self._data
        if data.my_active:
            return FAST_INTERVAL
        for res in data.reservations:
            if res.start - SOON_RESERVATION <= now <= res.end:
                return FAST_INTERVAL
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
