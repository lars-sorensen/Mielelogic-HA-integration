"""Config flow for MieleLogic."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)
from homeassistant.util.uuid import random_uuid_hex

from .api import MieleLogicAuthError, MieleLogicClient, MieleLogicError
from .const import (
    CONF_CLOSES,
    CONF_DONE_MINUTES,
    CONF_DONE_TO,
    CONF_FREE_WINDOW_TO,
    CONF_ID_PREFIX,
    CONF_LAUNDRY,
    CONF_LAUNDRY_NAME,
    CONF_LOCAL_PAGE,
    CONF_NEXT_MIN_MINUTES,
    CONF_NOTIFY_HORIZON_HOURS,
    CONF_NOTIFY_MIN_MINUTES,
    CONF_OPEN_PATH,
    CONF_OPENS,
    CONF_REMINDER_MINUTES,
    CONF_REMINDER_TO,
    CONF_SCAN_MINUTES,
    CONF_SCOPE,
    CONF_WATCHDOG_HORIZON_HOURS,
    CONF_WATCHDOG_MAX_HOURS,
    CONF_WATCHDOG_TO,
    DEFAULT_CLOSES,
    DEFAULT_DONE_MINUTES,
    DEFAULT_NEXT_MIN_MINUTES,
    DEFAULT_NOTIFY_HORIZON_HOURS,
    DEFAULT_NOTIFY_MIN_MINUTES,
    DEFAULT_OPENS,
    DEFAULT_REMINDER_MINUTES,
    DEFAULT_SCAN_MINUTES,
    DEFAULT_WATCHDOG_HORIZON_HOURS,
    DEFAULT_WATCHDOG_MAX_HOURS,
    DOMAIN,
    SCOPES,
    SOON_MINUTES,
)
from .notifications import STARTER, async_recipient_choices

_LOGGER = logging.getLogger(__name__)


def _credentials_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): str,
            vol.Required(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_SCOPE, default=defaults.get(CONF_SCOPE, "DA")): SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=k, label=v) for k, v in SCOPES.items()]
                )
            ),
        }
    )


class MieleLogicConfigFlow(ConfigFlow, domain=DOMAIN):
    """Log in and pick a laundry."""

    VERSION = 2

    def __init__(self) -> None:
        self._input: dict[str, Any] = {}
        self._laundries: dict[str, str] = {}

    async def _async_login(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Log in and return {laundry number: name}."""
        client = MieleLogicClient(
            async_get_clientsession(self.hass),
            user_input[CONF_USERNAME],
            user_input[CONF_PASSWORD],
            user_input[CONF_SCOPE],
        )
        details = await client.async_get_details()
        laundries = {}
        for item in details.get("AccessibleLaundries") or []:
            number = item.get("LaundryNumber")
            if number is None:
                continue
            name = item.get("Name") or item.get("Address") or f"Vaskeri {number}"
            laundries[str(number)] = str(name)
        return laundries

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_USERNAME] = "".join(user_input[CONF_USERNAME].split())
            try:
                laundries = await self._async_login(user_input)
            except MieleLogicAuthError:
                errors["base"] = "invalid_auth"
            except MieleLogicError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during login")
                errors["base"] = "unknown"
            else:
                if not laundries:
                    errors["base"] = "no_laundries"
                else:
                    self._input = user_input
                    self._laundries = laundries
                    if len(laundries) == 1:
                        return await self._async_finish(next(iter(laundries)))
                    return await self.async_step_laundry()
        return self.async_show_form(
            step_id="user",
            data_schema=_credentials_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_laundry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._async_finish(user_input[CONF_LAUNDRY])
        return self.async_show_form(
            step_id="laundry",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LAUNDRY): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=f"{v} ({k})")
                                for k, v in self._laundries.items()
                            ]
                        )
                    )
                }
            ),
        )

    async def _async_finish(self, laundry: str) -> ConfigFlowResult:
        await self.async_set_unique_id(f"{self._input[CONF_USERNAME].lower()}_{laundry}")
        self._abort_if_unique_id_configured()
        name = self._laundries.get(laundry, laundry)
        title = f"MieleLogic {name}"
        data = {**self._input, CONF_LAUNDRY: int(laundry), CONF_LAUNDRY_NAME: name}
        if any(e.data.get(CONF_LAUNDRY) == int(laundry) for e in self._async_current_entries()):
            # Somebody else's account at the same laundry: keep the two apart.
            data[CONF_ID_PREFIX] = f"{laundry}-{random_uuid_hex()[:8]}"
            title = f"{title} ({self._input[CONF_USERNAME]})"
        return self.async_create_entry(title=title, data=data)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            try:
                await self._async_login(data)
            except MieleLogicAuthError:
                errors["base"] = "invalid_auth"
            except MieleLogicError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> MieleLogicOptionsFlow:
        return MieleLogicOptionsFlow()


def _number(minimum: int, maximum: int, step: int = 1, unit: str = "min") -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum, max=maximum, step=step, unit_of_measurement=unit,
            mode=NumberSelectorMode.BOX,
        )
    )


def _recipients(choices: dict[str, str]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=k, label=v) for k, v in choices.items()],
            multiple=True,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


# The settings page: section -> setting -> (default, selector).
_SETTINGS: dict[str, dict[str, tuple[Any, Any]]] = {
    "free_times": {
        CONF_NEXT_MIN_MINUTES: (DEFAULT_NEXT_MIN_MINUTES, _number(15, 300, 5)),
        CONF_NOTIFY_MIN_MINUTES: (DEFAULT_NOTIFY_MIN_MINUTES, _number(15, 300)),
        CONF_NOTIFY_HORIZON_HOURS: (DEFAULT_NOTIFY_HORIZON_HOURS, _number(1, 336, unit="h")),
    },
    "watchdog": {
        CONF_WATCHDOG_HORIZON_HOURS: (DEFAULT_WATCHDOG_HORIZON_HOURS, _number(1, 336, unit="h")),
        CONF_WATCHDOG_MAX_HOURS: (DEFAULT_WATCHDOG_MAX_HOURS, _number(1, 336, unit="h")),
    },
    "status_page": {
        CONF_LOCAL_PAGE: (False, BooleanSelector()),
        CONF_OPENS: (DEFAULT_OPENS, TimeSelector()),
        CONF_CLOSES: (DEFAULT_CLOSES, TimeSelector()),
    },
    "updates": {
        CONF_SCAN_MINUTES: (DEFAULT_SCAN_MINUTES, _number(2, 30)),
    },
}


class MieleLogicOptionsFlow(OptionsFlow):
    """The settings page. Settings are stored flat, whatever section they are in."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={
                    # Number fields give floats.
                    key: int(value) if isinstance(value, float) else value
                    for fields in user_input.values()
                    for key, value in fields.items()
                }
            )
        options = self.config_entry.options
        choices = await async_recipient_choices(self.hass)
        # Whatever is no longer there can't be shown, nor saved again.
        to = _recipients(choices)
        starter = "Den, der tænder vagthunden" if self._danish else "Whoever turns the watchdog on"
        watchdog_choices = {STARTER: f"🐕 {starter}", **choices}
        messages: dict[str, tuple[Any, Any]] = {
            CONF_DONE_TO: ([], to),
            CONF_DONE_MINUTES: (DEFAULT_DONE_MINUTES, _number(1, SOON_MINUTES)),
            CONF_REMINDER_TO: ([], to),
            CONF_REMINDER_MINUTES: (DEFAULT_REMINDER_MINUTES, _number(1, 120)),
            CONF_WATCHDOG_TO: ([], _recipients(watchdog_choices)),
            CONF_FREE_WINDOW_TO: ([], to),
            CONF_OPEN_PATH: ("", TextSelector()),
        }
        schema: dict[Any, Any] = {}
        for name, fields in {"messages": messages, **_SETTINGS}.items():
            inner: dict[Any, Any] = {}
            for key, (default, selector) in fields.items():
                value = options.get(key, default)
                if isinstance(default, list):
                    value = [v for v in value if v in watchdog_choices]
                if default in ([], ""):  # may be left empty
                    inner[vol.Optional(key, description={"suggested_value": value})] = selector
                else:
                    inner[vol.Required(key, default=value)] = selector
            schema[vol.Required(name)] = section(vol.Schema(inner))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

    @property
    def _danish(self) -> bool:
        return self.hass.config.language.startswith("da")
