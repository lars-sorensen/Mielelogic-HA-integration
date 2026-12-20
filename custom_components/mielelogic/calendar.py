"""Your reservations as a calendar."""

from __future__ import annotations

import datetime as dt

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MieleLogicConfigEntry, MieleLogicCoordinator
from .entity import MieleLogicEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLogicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ReservationCalendar(entry.runtime_data)])


class ReservationCalendar(MieleLogicEntity, CalendarEntity):
    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "reservations_calendar")

    def _events(self) -> list[CalendarEvent]:
        names = {m.number: m.name for m in self.coordinator.data.machines.values()}
        return [
            CalendarEvent(
                start=r.start,
                end=r.end,
                summary=f"{names.get(r.machine, 'Vask')} {r.machine}",
                uid=f"{self.coordinator.laundry}_{r.machine}_{r.start.isoformat()}",
            )
            for r in self.coordinator.data.reservations
        ]

    @property
    def event(self) -> CalendarEvent | None:
        now = dt.datetime.now(dt.UTC)
        return next((e for e in self._events() if e.end > now), None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: dt.datetime, end_date: dt.datetime
    ) -> list[CalendarEvent]:
        return [e for e in self._events() if e.end > start_date and e.start < end_date]
