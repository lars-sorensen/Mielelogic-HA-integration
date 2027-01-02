"""Async client for the MieleLogic v7 API.

Everything that talks to MieleLogic lives here: login, token refresh,
retries and error mapping. Nothing in this module knows about Home Assistant
entities, so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

AUTH_URL = "https://sec.mielelogic.com/v7/token"
API_BASE = "https://api.mielelogic.com/v7"
CLIENT_ID = "YV1ZAQ7BTE9IT2ZBZXLJ"

REQUEST_TIMEOUT = 20
# Refresh this long before the token actually expires.
TOKEN_REFRESH_MARGIN = 120
PUSH_RETRY_DELAY = 1.5
RECEIPT_POLL_INTERVAL = 1.0
RECEIPT_POLL_TIMEOUT = 15.0

_HEADERS = {
    "Accept": "application/json",
    "Referer": "https://mielelogic.com/",
    "Origin": "https://mielelogic.com",
}


class MieleLogicError(Exception):
    """Base error."""


class MieleLogicAuthError(MieleLogicError):
    """Credentials were rejected."""


class MieleLogicConnectionError(MieleLogicError):
    """Network problem, timeout or unexpected response."""


class MieleLogicNotFoundError(MieleLogicConnectionError):
    """This laundry has no such thing, for one no timetable."""


class MieleLogicRateLimitError(MieleLogicConnectionError):
    """MieleLogic asked us to slow down."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Token:
    """An access token and when it stops working (monotonic clock)."""

    access_token: str
    refresh_token: str | None
    expires_at: float

    def valid(self, now: float) -> bool:
        return now < self.expires_at - TOKEN_REFRESH_MARGIN


def format_api_hour(value: dt.datetime) -> str:
    """Format a local datetime as the YYYY-MM-DD-HH the transaction route expects."""
    return value.strftime("%Y-%m-%d-%H")


def format_api_datetime(value: dt.datetime) -> str:
    """Format a datetime the way the portal sends reservation times (local, naive)."""
    return value.replace(tzinfo=None, microsecond=0).isoformat()


class MieleLogicClient:
    """Small async MieleLogic client that keeps its own token alive."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        scope: str = "DA",
    ) -> None:
        self._session = session
        self._username = "".join(username.split())
        self._password = password
        self.scope = scope
        self._token: Token | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ auth

    async def async_login(self) -> None:
        """Log in with username and password."""
        await self._token_request(
            {
                "grant_type": "password",
                "username": self._username,
                "password": self._password,
                "client_id": CLIENT_ID,
                "scope": self.scope,
            }
        )

    def forget_token(self) -> None:
        """Log in with the password again at the next request."""
        self._token = None

    async def _async_refresh(self) -> None:
        """Use the refresh token, falling back to a full login."""
        if self._token and self._token.refresh_token:
            try:
                await self._token_request(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": self._token.refresh_token,
                        "client_id": CLIENT_ID,
                    }
                )
                return
            except MieleLogicAuthError:
                _LOGGER.debug("Refresh token rejected, logging in again")
        await self.async_login()

    async def _ensure_token(self, force: bool = False) -> str:
        async with self._lock:
            now = time.monotonic()
            if force or self._token is None or not self._token.valid(now):
                if self._token is None:
                    await self.async_login()
                else:
                    await self._async_refresh()
            assert self._token is not None
            return self._token.access_token

    async def _token_request(self, form: dict[str, str]) -> None:
        try:
            async with self._session.post(
                AUTH_URL,
                data=form,
                headers=_HEADERS,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                text = await resp.text()
                if resp.status in (400, 401, 403):
                    raise MieleLogicAuthError(f"Login rejected ({resp.status})")
                if resp.status == 429:
                    raise MieleLogicRateLimitError(
                        "Rate limited during login", _retry_after(resp)
                    )
                if resp.status != 200:
                    raise MieleLogicConnectionError(
                        f"Token endpoint returned {resp.status}"
                    )
                try:
                    data = await resp.json(content_type=None)
                except ValueError as err:
                    raise MieleLogicConnectionError(
                        f"Token endpoint returned invalid JSON: {text[:100]}"
                    ) from err
        except (TimeoutError, aiohttp.ClientError) as err:
            raise MieleLogicConnectionError(f"Login failed: {err}") from err

        access = data.get("access_token")
        expires_in = data.get("expires_in")
        if not access or not isinstance(expires_in, (int, float)) or expires_in <= 0:
            raise MieleLogicConnectionError("Token response is missing fields")
        self._token = Token(
            access_token=access,
            refresh_token=data.get("refresh_token"),
            expires_at=time.monotonic() + float(expires_in),
        )

    # -------------------------------------------------------------- requests

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> dict[str, Any]:
        """Do an authenticated request; on 401 get a new token and retry once."""
        for attempt in (1, 2):
            token = await self._ensure_token(force=attempt == 2)
            headers = {**_HEADERS, "Authorization": f"Bearer {token}"}
            try:
                async with self._session.request(
                    method,
                    f"{API_BASE}{path}",
                    params=params,
                    json=json,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                ) as resp:
                    if resp.status == 401 and attempt == 1:
                        _LOGGER.debug("Got 401 on %s, renewing token", path)
                        continue
                    if resp.status in (401, 403):
                        raise MieleLogicAuthError(f"{path} returned {resp.status}")
                    if resp.status == 429:
                        raise MieleLogicRateLimitError(
                            f"{path} rate limited", _retry_after(resp)
                        )
                    if resp.status == 404:
                        raise MieleLogicNotFoundError(f"{path} returned 404")
                    if resp.status >= 400:
                        raise MieleLogicConnectionError(
                            f"{path} returned {resp.status}"
                        )
                    try:
                        data = await resp.json(content_type=None)
                    except ValueError as err:
                        raise MieleLogicConnectionError(
                            f"{path} returned invalid JSON"
                        ) from err
            except (TimeoutError, aiohttp.ClientError) as err:
                raise MieleLogicConnectionError(f"{path} failed: {err}") from err
            if not isinstance(data, dict):
                raise MieleLogicConnectionError(f"{path} returned unexpected data")
            return data
        raise MieleLogicAuthError(f"{path} kept returning 401")  # pragma: no cover

    # ----------------------------------------------------------------- routes

    async def async_get_details(self) -> dict[str, Any]:
        """Account details incl. AccessibleLaundries."""
        return await self._request("GET", "/accounts/Details")

    async def async_get_laundry_states(
        self, laundry: int | str, language: str = "en"
    ) -> dict[str, Any]:
        """Live machine states. Retries once when MieleLogic answers 'Push'."""
        path = f"/Country/{self.scope}/Laundry/{laundry}/laundrystates"
        data = await self._request("GET", path, params={"language": language})
        if data.get("ResultText") == "Push":
            _LOGGER.debug("laundrystates answered Push, retrying")
            await asyncio.sleep(PUSH_RETRY_DELAY)
            data = await self._request("GET", path, params={"language": language})
        return data

    async def async_get_timetable(self, laundry: int | str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/country/{self.scope}/laundry/{laundry}/timetable"
        )

    async def async_get_reservations(self, laundry: int | str) -> dict[str, Any]:
        return await self._request("GET", "/reservations", params={"laundry": laundry})

    async def async_get_transactions(
        self, date_from: dt.datetime, date_to: dt.datetime
    ) -> dict[str, Any]:
        """Transactions between two local datetimes (hour resolution).

        date_to is rounded up one hour so the current hour is always included.
        """
        return await self._request(
            "GET",
            "/accounts/transactions",
            params={
                "dateFrom": format_api_hour(date_from),
                "dateTo": format_api_hour(date_to + dt.timedelta(hours=1)),
            },
        )

    async def async_create_reservation(
        self, laundry: int | str, machine: int, start: dt.datetime, end: dt.datetime
    ) -> str:
        await self._request(
            "PUT",
            "/reservations",
            json={
                "MachineNumber": machine,
                "LaundryNumber": str(laundry),
                "Start": format_api_datetime(start),
                "End": format_api_datetime(end),
            },
        )
        return await self._async_wait_for_receipt(laundry)

    async def async_delete_reservation(
        self, laundry: int | str, machine: int, start: dt.datetime, end: dt.datetime
    ) -> str:
        await self._request(
            "DELETE",
            "/reservations",
            params={
                "MachineNumber": machine,
                "LaundryNumber": str(laundry),
                "Start": format_api_datetime(start),
                "End": format_api_datetime(end),
            },
        )
        return await self._async_wait_for_receipt(laundry)

    async def _async_wait_for_receipt(self, laundry: int | str) -> str:
        """Poll the receipt route until the change has left the queue."""
        deadline = time.monotonic() + RECEIPT_POLL_TIMEOUT
        while True:
            data = await self._request(
                "GET", "/reservations/receipt", params={"laundry": laundry}
            )
            text = str(data.get("ResultText") or "")
            if text == "Error" or data.get("ResultOK") is False:
                raise MieleLogicError(f"MieleLogic rejected the change: {text}")
            if text != "InQueue":
                return text
            if time.monotonic() > deadline:
                raise MieleLogicConnectionError("Timed out waiting for receipt")
            await asyncio.sleep(RECEIPT_POLL_INTERVAL)


def _retry_after(resp: aiohttp.ClientResponse) -> float | None:
    value = resp.headers.get("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None
