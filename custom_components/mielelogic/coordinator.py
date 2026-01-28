import logging
from datetime import timedelta
import async_timeout
from aiohttp import ClientSession, ClientError

from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.core import HomeAssistant
from .const import DOMAIN, DEFAULT_SCAN_INTERVAL

_LOGGER = logging.getLogger(__name__)

class MielelogicCoordinator(DataUpdateCoordinator):
    """Mielelogic custom coordinator."""

    def __init__(self, hass: HomeAssistant, session: ClientSession, api_url: str):
        """Initialize my coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Mielelogic",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.session = session
        self.api_url = api_url.rstrip("/")

    async def _async_update_data(self):
        """Fetch data from API endpoint."""
        try:
            async with async_timeout.timeout(10):
                url = f"{self.api_url}/api/summary"
                async with self.session.get(url) as response:
                    if response.status != 200:
                        raise UpdateFailed(f"Error communicating with API: {response.status}")
                    return await response.json()
        except ClientError as err:
            raise UpdateFailed(f"Error communicating with API: {err}")
