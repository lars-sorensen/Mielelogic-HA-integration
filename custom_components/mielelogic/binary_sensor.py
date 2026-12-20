"""Binary sensors."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MieleLogicConfigEntry, MieleLogicCoordinator
from .entity import MieleLogicEntity, MieleLogicMachineEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLogicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    known: set[str] = set()
    async_add_entities([MyLaundryActive(coordinator)])

    @callback
    def _add_new() -> None:
        new = []
        for key in coordinator.data.machines:
            if key not in known:
                known.add(key)
                new += [MachineRunning(coordinator, key), MachineMine(coordinator, key)]
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class MachineRunning(MieleLogicMachineEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator: MieleLogicCoordinator, key: str) -> None:
        super().__init__(coordinator, key, "running")

    @property
    def is_on(self) -> bool | None:
        return self.machine.active if self.machine else None


class MachineMine(MieleLogicMachineEntity, BinarySensorEntity):
    """On while this machine runs your laundry."""

    def __init__(self, coordinator: MieleLogicCoordinator, key: str) -> None:
        super().__init__(coordinator, key, "mine")

    @property
    def is_on(self) -> bool:
        return self.machine_key in self.coordinator.data.mine


class MyLaundryActive(MieleLogicEntity, BinarySensorEntity):
    """On while any of your laundry runs."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "my_laundry_active")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data.my_active)
