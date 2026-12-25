"""Sensors."""

from __future__ import annotations

import datetime as dt
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MieleLogicConfigEntry, MieleLogicCoordinator
from .entity import MieleLogicEntity, MieleLogicMachineEntity, MieleLogicPlanningEntity
from .logic import STATUSES


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLogicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    known_machines: set[str] = set()
    known_types: set[str] = set()

    async_add_entities(
        [
            MyFinishSensor(coordinator),
            ReservationsSensor(coordinator),
            NextReservationSensor(coordinator),
            FreeWindowsSensor(coordinator),
        ]
    )

    @callback
    def _add_new() -> None:
        new: list[SensorEntity] = []
        for key in [*coordinator.data.machines, *coordinator.data.page_machines]:
            if key not in known_machines:
                known_machines.add(key)
                new += [
                    MachineStatusSensor(coordinator, key),
                    MachineRemainingSensor(coordinator, key),
                    MachineFinishSensor(coordinator, key),
                ]
        for mtype in coordinator.data.next_by_type:
            if mtype not in known_types:
                known_types.add(mtype)
                new.append(NextAvailableSensor(coordinator, mtype))
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


# ------------------------------------------------------------ per machine


class MachineStatusSensor(MieleLogicMachineEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUSES

    def __init__(self, coordinator: MieleLogicCoordinator, machine_key: str) -> None:
        super().__init__(coordinator, machine_key, "status")

    @property
    def native_value(self) -> str | None:
        return self.machine.status if self.machine else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        m = self.machine
        if m is None:
            return {}
        return {
            "machine_number": m.number,
            "type": m.name,
            "kind": m.kind,
            "is_mine": self.machine_key in self.coordinator.data.mine,
            "reserved_until": m.reserved_until,
            "text": " ".join(t for t in (m.text1, m.text2) if t),
        }


class MachineRemainingSensor(MieleLogicMachineEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    def __init__(self, coordinator: MieleLogicCoordinator, machine_key: str) -> None:
        super().__init__(coordinator, machine_key, "remaining")

    @property
    def native_value(self) -> int | None:
        m = self.machine
        if m is None:
            return None
        return m.remaining if m.remaining is not None else (None if m.active else 0)


class MachineFinishSensor(MieleLogicMachineEntity, SensorEntity):
    """When the machine is done (only while it runs)."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: MieleLogicCoordinator, machine_key: str) -> None:
        super().__init__(coordinator, machine_key, "finish")

    @property
    def native_value(self) -> dt.datetime | None:
        if self.machine_key in self.coordinator.data.finish:
            return self.coordinator.data.finish[self.machine_key]
        if self.machine_key in self.coordinator.data.page_finish:
            return self.coordinator.data.page_finish[self.machine_key]
        return self.coordinator.tracker.finish_time(self.machine_key)


# ------------------------------------------------------------- laundry


class MyFinishSensor(MieleLogicEntity, SensorEntity):
    """When your own laundry is done; empty when nothing of yours runs."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "my_finish")

    @property
    def native_value(self) -> dt.datetime | None:
        times = self.coordinator.data.finish.values()
        return max(times) if times else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        return {
            "machines": [
                {
                    "machine": m.number,
                    "name": m.name,
                    "kind": m.kind,
                    "remaining": m.remaining,
                    "finish": data.finish[m.key].isoformat() if m.key in data.finish else None,
                }
                for m in data.my_active
            ]
        }


class ReservationsSensor(MieleLogicPlanningEntity, SensorEntity):
    _attr_native_unit_of_measurement = "reservationer"

    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "reservations")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.reservations)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        names = {m.number: m.name for m in data.machines.values()}
        return {
            "max_reservations": data.max_reservations,
            "reservations": [
                {
                    "machine": r.machine,
                    "name": names.get(r.machine),
                    "start": r.start.isoformat(),
                    "end": r.end.isoformat(),
                }
                for r in data.reservations
            ],
        }


class NextReservationSensor(MieleLogicPlanningEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "next_reservation")

    def _next(self):
        now = dt.datetime.now(dt.UTC)
        return next((r for r in self.coordinator.data.reservations if r.end > now), None)

    @property
    def native_value(self) -> dt.datetime | None:
        res = self._next()
        return res.start if res else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        res = self._next()
        if res is None:
            return {}
        names = {m.number: m.name for m in self.coordinator.data.machines.values()}
        return {"machine": res.machine, "name": names.get(res.machine), "end": res.end.isoformat()}


class NextAvailableSensor(MieleLogicPlanningEntity, SensorEntity):
    """Next free time of at least N minutes for one machine type."""

    _needs_states = True

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: MieleLogicCoordinator, mtype: str) -> None:
        slug = "".join(c if c.isalnum() else "_" for c in mtype.lower())
        super().__init__(coordinator, f"next_available_{slug}")
        self.mtype = mtype
        self._attr_translation_key = "next_available"
        self._attr_translation_placeholders = {"type": mtype}

    @property
    def native_value(self) -> dt.datetime | None:
        windows = self.coordinator.data.next_by_type.get(self.mtype) or []
        return windows[0].start if windows else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        windows = self.coordinator.data.next_by_type.get(self.mtype) or []
        attrs: dict[str, Any] = {"windows": [w.as_dict() for w in windows]}
        if windows:
            attrs["end"] = windows[0].end.isoformat()
            attrs["machine"] = windows[0].machine
            attrs["minutes"] = windows[0].minutes
        return attrs


class FreeWindowsSensor(MieleLogicPlanningEntity, SensorEntity):
    """How many long free windows there are (the ones you get notified about)."""

    _needs_states = True

    _attr_native_unit_of_measurement = "vinduer"

    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "free_windows")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.data.notify_windows)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"windows": [w.as_dict() for w in self.coordinator.data.notify_windows[:20]]}
