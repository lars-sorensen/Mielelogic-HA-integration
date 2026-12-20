"""Watchdog switch: tell me as soon as a free time shows up."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .coordinator import MieleLogicConfigEntry, MieleLogicCoordinator
from .entity import MieleLogicEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleLogicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([WatchdogSwitch(entry.runtime_data)])


class WatchdogSwitch(MieleLogicEntity, SwitchEntity, RestoreEntity):
    """On while we look for a free window; turns itself off when one is found."""

    def __init__(self, coordinator: MieleLogicCoordinator) -> None:
        super().__init__(coordinator, "watchdog")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state == "on" and not self.coordinator.watchdog_active:
            until = dt_util.parse_datetime(str(last.attributes.get("until") or ""))
            if until is None or until > dt_util.now():
                self.coordinator.start_watchdog(until, last.attributes.get("started_by"))
                await self.coordinator.async_request_refresh()

    @property
    def is_on(self) -> bool:
        return self.coordinator.watchdog_active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        return {
            "until": data.watchdog_until.isoformat() if data.watchdog_until else None,
            "found": data.watchdog_found.as_dict() if data.watchdog_found else None,
            "started_by": data.watchdog_user,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        # The service call's context says which user pressed the switch.
        user_id = self._context.user_id if self._context else None
        self.coordinator.start_watchdog(user_id=user_id)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.stop_watchdog()
        self.coordinator.async_update_listeners()
