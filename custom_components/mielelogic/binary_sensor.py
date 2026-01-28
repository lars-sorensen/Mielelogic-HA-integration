from __future__ import annotations

from typing import cast

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MielelogicCoordinator

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Mielelogic binary sensors."""
    coordinator: MielelogicCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[BinarySensorEntity] = [MieleLaundryActiveSensor(coordinator)]

    machines = coordinator.data.get("machines", [])
    for machine in machines:
        entities.append(MieleIsMineSensor(coordinator, machine))

    async_add_entities(entities)


class MieleLaundryActiveSensor(CoordinatorEntity[MielelogicCoordinator], BinarySensorEntity):
    """Binary sensor for global laundry activity."""

    _attr_name = "Miele Laundry Active"
    _attr_unique_id = "miele_laundry_active"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, "system")},
            name="Mielelogic System",
            manufacturer="Mielelogic",
            model="API Proxy",
        )

    @property
    def is_on(self) -> bool:
        """Return true if any laundry is active."""
        return self.coordinator.data.get("hasActiveLaundry", False)


class MieleIsMineSensor(CoordinatorEntity[MielelogicCoordinator], BinarySensorEntity):
    """Binary sensor indicating if a specific machine belongs to the user."""

    def __init__(self, coordinator: MielelogicCoordinator, machine_data: dict):
        super().__init__(coordinator)
        self.machine_number = machine_data["machineNumber"]
        self._attr_name = f"{machine_data['unitName']} Is Mine"
        self._attr_unique_id = f"miele_machine_{self.machine_number}_is_mine"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, "system")},
            name="Mielelogic System",
            manufacturer="Mielelogic",
            model="API Proxy",
        )

    @property
    def is_on(self) -> bool:
        """Return true if the machine is the user's."""
        machine = self._get_machine_data()
        if not machine:
            return False
        return machine.get("isUserMachine", False)

    def _get_machine_data(self) -> dict | None:
        """Find the specific machine data in the coordinator data."""
        machines = self.coordinator.data.get("machines", [])
        for machine in machines:
            if machine["machineNumber"] == self.machine_number:
                return machine
        return None
