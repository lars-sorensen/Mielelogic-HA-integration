"""Base entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_LAUNDRY_NAME, DOMAIN
from .coordinator import MieleLogicCoordinator
from .logic import Machine


class MieleLogicEntity(CoordinatorEntity[MieleLogicCoordinator]):
    """Entity on the laundry device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MieleLogicCoordinator, key: str) -> None:
        super().__init__(coordinator)
        laundry = coordinator.laundry
        self._attr_unique_id = f"{coordinator.id_prefix}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.id_prefix)},
            name=coordinator.config_entry.data.get(CONF_LAUNDRY_NAME) or f"Vaskeri {laundry}",
            manufacturer="Miele",
            model="MieleLogic vaskeri",
        )


class MieleLogicPlanningEntity(MieleLogicEntity):
    """Laundry entity built on the timetable and reservations.

    Unavailable while that data is old, so a MieleLogic outage never shows up
    as free machines.
    """

    # Free windows that start now also depend on the live machine states.
    _needs_states = False

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.planning_fresh
            and (self.coordinator.states_fresh or not self._needs_states)
        )


class MieleLogicMachineEntity(CoordinatorEntity[MieleLogicCoordinator]):
    """Entity on one machine's device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MieleLogicCoordinator, machine_key: str, key: str) -> None:
        super().__init__(coordinator)
        self.machine_key = machine_key
        machine = coordinator.machine(machine_key)
        unique_key = coordinator.unique_key(machine_key)
        self._attr_unique_id = f"{unique_key}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, unique_key)},
            name=f"{machine.name} {machine.number}",
            manufacturer="Miele",
            model={"washer": "Vaskemaskine", "dryer": "Tørretumbler"}.get(machine.kind, "Maskine"),
            via_device=(DOMAIN, coordinator.id_prefix),
        )

    @property
    def machine(self) -> Machine | None:
        return self.coordinator.machine(self.machine_key)

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.machine is not None
            and self.coordinator.machine_fresh(self.machine_key)
        )
