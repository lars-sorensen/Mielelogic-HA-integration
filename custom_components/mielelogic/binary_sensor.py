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



