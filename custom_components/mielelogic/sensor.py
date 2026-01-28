from __future__ import annotations

from typing import cast
from datetime import datetime

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import MielelogicCoordinator

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Mielelogic sensors."""
    coordinator: MielelogicCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Create entities for each machine found
    machines = coordinator.data.get("machines", [])
    machine_sensors = [
        MieleMachineTimeSensor(coordinator, machine) for machine in machines
    ]

    # Create entities for next available slots
    next_available = coordinator.data.get("nextAvailableByType", {})
    availability_sensors = [
        MieleNextAvailableSensor(coordinator, machine_type)
        for machine_type in next_available.keys()
    ]

    async_add_entities(machine_sensors + availability_sensors)


class MieleMachineTimeSensor(CoordinatorEntity[MielelogicCoordinator], SensorEntity):
    """Sensor for a specific machine's remaining time."""

    def __init__(self, coordinator: MielelogicCoordinator, machine_data: dict):
        super().__init__(coordinator)
        self.machine_number = machine_data["machineNumber"]
        self._attr_name = f"{machine_data['unitName']} Time Remaining"
        self._attr_unique_id = f"miele_machine_{self.machine_number}_time"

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
    def native_value(self) -> int | None:
        """Return the state of the sensor."""
        machine = self._get_machine_data()
        if not machine:
            return None
        return machine.get("remainingMinutes")

    @property
    def extra_state_attributes(self) -> dict:
        """Return the state attributes."""
        machine = self._get_machine_data()
        if not machine:
            return {}
        return {
            "status": machine.get("status"),
            "machine_number": machine.get("machineNumber"),
        }
    
    def _get_machine_data(self) -> dict | None:
        """Find the specific machine data in the coordinator data."""
        # We need to find the machine with our matching number
        machines = self.coordinator.data.get("machines", [])
        for machine in machines:
            if machine["machineNumber"] == self.machine_number:
                return machine
        return None


class MieleNextAvailableSensor(CoordinatorEntity[MielelogicCoordinator], SensorEntity):
    """Sensor for next available slot of a specific type."""

    def __init__(self, coordinator: MielelogicCoordinator, machine_type: str):
        super().__init__(coordinator)
        self.machine_type = machine_type
        self._attr_name = f"Next Available {machine_type}"
        self._attr_unique_id = f"miele_next_available_{machine_type.lower()}"
        self._attr_device_class = "timestamp"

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
    def native_value(self) -> datetime | None:
        """Return the state of the sensor."""
        slots = self.coordinator.data.get("nextAvailableByType", {}).get(self.machine_type, [])
        if not slots:
            return None
        
        # Assume slots are a list of objects with 'start' and 'end'
        start_str = slots[0].get("start")
        if start_str:
            return dt_util.parse_datetime(start_str)
        return None
