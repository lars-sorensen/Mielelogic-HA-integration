"""The MieleLogic integration: talks directly to MieleLogic, no proxy."""

from __future__ import annotations

import datetime as dt

import voluptuous as vol
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .api import MieleLogicClient, MieleLogicError
from .blueprints import async_install_blueprints
from .const import CONF_SCOPE, DOMAIN, SERVICE_BOOK, SERVICE_CANCEL, SERVICE_REFRESH
from .coordinator import MieleLogicConfigEntry, MieleLogicCoordinator, dryer_store

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CALENDAR, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ATTR_ENTRY = "config_entry_id"
ATTR_MACHINE = "machine"
ATTR_TYPE = "machine_type"
ATTR_START = "start"

BOOK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Optional(ATTR_MACHINE): vol.Coerce(int),
        vol.Optional(ATTR_TYPE): cv.string,
        vol.Required(ATTR_START): cv.datetime,
    }
)
CANCEL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Required(ATTR_MACHINE): vol.Coerce(int),
        vol.Required(ATTR_START): cv.datetime,
    }
)
REFRESH_SCHEMA = vol.Schema({vol.Optional(ATTR_ENTRY): cv.string})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services and install the bundled blueprints once."""
    await async_install_blueprints(hass)

    def _coordinator(call: ServiceCall) -> MieleLogicCoordinator:
        entries = [
            e
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if ATTR_ENTRY not in call.data or e.entry_id == call.data[ATTR_ENTRY]
        ]
        if len(entries) != 1:
            raise ServiceValidationError(
                "Angiv config_entry_id: der er ingen eller flere MieleLogic-konti"
            )
        return entries[0].runtime_data

    def _local(value: dt.datetime) -> dt.datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_util.get_default_time_zone())
        return dt_util.as_local(value)

    async def _book(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(call)
        when = _local(call.data[ATTR_START])
        candidates: list[int] = []
        if ATTR_MACHINE in call.data:
            candidates = [call.data[ATTR_MACHINE]]
        elif ATTR_TYPE in call.data:
            wanted = call.data[ATTR_TYPE].casefold()
            candidates = sorted(
                m.number
                for m in coordinator.data.machines.values()
                if m.name.casefold() == wanted or m.kind == wanted
            )
        if not candidates:
            raise ServiceValidationError("Angiv machine eller en machine_type, der findes")
        for number in candidates:
            slot = coordinator.find_slot(number, when)
            if slot and slot[2] == "Available":
                start, end, _ = slot
                try:
                    result = await coordinator.client.async_create_reservation(
                        coordinator.laundry, number, start, end
                    )
                except MieleLogicError as err:
                    raise HomeAssistantError(f"Booking fejlede: {err}") from err
                coordinator.request_planning_refresh()
                await coordinator.async_request_refresh()
                return {
                    "machine": number,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "result": result,
                }
        raise HomeAssistantError("Ingen ledig tid på det tidspunkt")

    async def _cancel(call: ServiceCall) -> None:
        coordinator = _coordinator(call)
        when = _local(call.data[ATTR_START])
        number = call.data[ATTR_MACHINE]
        match = next(
            (
                r
                for r in coordinator.data.reservations
                if r.machine == number and r.start <= when < r.end
            ),
            None,
        )
        if match is None:
            raise ServiceValidationError("Fandt ingen reservation af dig på det tidspunkt")
        try:
            await coordinator.client.async_delete_reservation(
                coordinator.laundry, number, match.start, match.end
            )
        except MieleLogicError as err:
            raise HomeAssistantError(f"Aflysning fejlede: {err}") from err
        coordinator.request_planning_refresh()
        await coordinator.async_request_refresh()

    async def _refresh(call: ServiceCall) -> None:
        coordinator = _coordinator(call)
        coordinator.request_planning_refresh()
        await coordinator.async_request_refresh()

    hass.services.async_register(
        DOMAIN, SERVICE_BOOK, _book, BOOK_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(DOMAIN, SERVICE_CANCEL, _cancel, CANCEL_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_REFRESH, _refresh, REFRESH_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MieleLogicConfigEntry) -> bool:
    client = MieleLogicClient(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_SCOPE, "DA"),
    )
    coordinator = MieleLogicCoordinator(hass, entry, client)
    await coordinator.async_load_dryers()
    coordinator.notifier.async_start()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    entry.async_on_unload(async_track_time_change(hass, coordinator.async_tick, second=0))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: MieleLogicConfigEntry) -> None:
    await dryer_store(hass, entry).async_remove()


async def _async_options_updated(hass: HomeAssistant, entry: MieleLogicConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MieleLogicConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
