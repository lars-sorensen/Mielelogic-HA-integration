import logging
from typing import Any
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN, CONF_API_URL

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = vol.Schema({
    vol.Required(CONF_API_URL): str,
})

class MielelogicConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Mielelogic config flow."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            valid = await self._test_connection(user_input[CONF_API_URL])
            if valid:
                return self.async_create_entry(
                    title="Mielelogic Laundry",
                    data=user_input
                )
            errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="user",
            data_schema=USER_SCHEMA,
            errors=errors,
        )

    async def _test_connection(self, url: str) -> bool:
        """Test connectivity to the API."""
        session = async_get_clientsession(self.hass)
        try:
            full_url = f"{url.rstrip('/')}/api/summary"
            async with session.get(full_url, timeout=10) as response:
                return response.status == 200
        except Exception:  # pylint: disable=broad-except
            return False
