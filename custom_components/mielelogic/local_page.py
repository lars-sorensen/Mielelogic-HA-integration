"""Read time left from the laundry's own status page (optional).

MieleLogic's API only says "Reserved until ..." for a machine that runs during a
reservation. The computer in the laundry still knows the time left, and
MieleLogic hands out a sign-in link to its page with the account details. The
page also lists machines the API leaves out.

Only GET requests to that one page are made. Of each machine only its number,
group, kind, state and time are kept, plus whether the run is your own. Neither
the link (it holds a session code) nor any card number is logged or stored.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp

from .api import MieleLogicClient, MieleLogicError
from .logic import (
    CLOSED_RE,
    STATUS_BUSY,
    STATUS_CLOSED,
    STATUS_IDLE,
    STATUS_RESERVED,
    STATUS_RUNNING,
    STATUS_UNKNOWN,
    kind_from_name,
)

LOCAL_TIMEOUT = 20
# The only links that are ever followed: the status page of a unit.
_STATUS_LINK_RE = re.compile(r"^/fwd/\d{1,3}(?:\.\d{1,3}){3}/?(?:\?CP=1)?$")
_REMAINING_RE = re.compile(
    r"(?:resttid|time left|remaining(?: time)?|gjenstående(?: tid)?|tid igjen)"
    r"\s*:?\s*(\d+)\s*min",
    re.IGNORECASE,
)
_CARD_RE = re.compile(r"-\s*(\d+)")
_BUSY_RE = re.compile(r"\b(?:optaget|i brug|opptatt|i bruk|busy|in use)\b", re.IGNORECASE)
_RESERVED_RE = re.compile(r"reserv", re.IGNORECASE)
_FREE_RE = re.compile(r"\b(?:standby|ledig|fri|idle|available|free)\b", re.IGNORECASE)
_TOMORROW_RE = re.compile(r"i morgen|tomorrow", re.IGNORECASE)
_CLOCK_RE = re.compile(r"(\d{1,2})[:.](\d{2})")
_LABEL_RE = re.compile(r"[^\W\d_][^\W\d_ .-]*(?:[ .-][^\W\d_]+)*[.]?:")

# The columns we need, by what the page may call them.
_COLUMNS = {
    "nr": "number", "no": "number", "number": "number", "nummer": "number",
    "serienr": "serial", "serienummer": "serial",
    "serialno": "serial", "serialnr": "serial", "serialnumber": "serial",
    "status": "status", "state": "status",
    "gruppe": "group", "group": "group",
    "tekst": "model", "text": "model",
    "type": "type",
}
# Miele's names for laundry machines: PWM 907, PW 6080, WS 5425; PDR 514, PT 7186, T 5190.
_WASHER_RE = re.compile(r"(?:PWM|PWT|PW|WS|W)\s*\d", re.IGNORECASE)
_DRYER_RE = re.compile(r"(?:PDR|PT|T)\s*\d", re.IGNORECASE)
_TYPE_KIND = {"58": "washer", "59": "dryer"}
# The laundry's own control computers are in the same table.
_COMPUTER_RE = re.compile(r"XKM|XCI", re.IGNORECASE)


class LocalPageError(Exception):
    """The status page could not be read. Never contains the link."""


class LocalPageRefused(LocalPageError):
    """The page answered, but not with OK (for one, when the session has ended)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class LocalPageMissing(LocalPageError):
    """This laundry has no page we can sign in to."""


@dataclass(frozen=True)
class LocalRun:
    """One of your own machines running, as the laundry's computer sees it."""

    number: int
    name: str
    kind: str
    remaining: int


@dataclass(frozen=True)
class PageMachine:
    """One washer or dryer as the page shows it, whoever uses it."""

    number: int
    name: str
    kind: str
    status: str
    remaining: int | None = None
    # When this state ends, written like the API does: "17:00", "tomorrow 09:00".
    until: str | None = None


@dataclass(frozen=True)
class LocalStatus:
    """What one look at the page said."""

    mine: dict[int, LocalRun]
    # In use, but without time left: may be yours, so don't call it finished.
    unclear: frozenset[int]
    # Not in use.
    idle: frozenset[int] = frozenset()
    # Every washer and dryer on the page.
    machines: dict[int, PageMachine] = field(default_factory=dict, compare=False)
    # Runs started with a card that is not on your account.
    others: frozenset[int] = frozenset()
    # Model names we could not tell the kind of, for the diagnostics.
    unknown_models: frozenset[str] = field(default=frozenset(), compare=False)


class _TableParser(HTMLParser):
    """Collects table rows as (text, title) cells; the page leaves out </td>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[tuple[str, str]]] = []
        self.links: list[str] = []
        self._row: list[tuple[str, str]] | None = None
        self._cell: list[str] | None = None
        self._title = ""

    def _end_cell(self) -> None:
        if self._cell is not None and self._row is not None:
            self._row.append((" ".join("".join(self._cell).split()), self._title))
        self._cell = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "tr":
            self._end_cell()
            self._row = []
            self.rows.append(self._row)
        elif tag in ("td", "th"):
            self._end_cell()
            if self._row is not None:
                self._cell = []
                self._title = values.get("title") or ""
        elif tag == "a" and values.get("href"):
            self.links.append(values["href"] or "")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th", "tr", "table"):
            self._end_cell()
        if tag in ("tr", "table"):
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _parse(html: str) -> _TableParser:
    parser = _TableParser()
    parser.feed(html)
    parser.close()
    return parser


def _columns(texts: list[str]) -> dict[str, int]:
    """Which column is which, if this row is the machine table's heading."""
    found: dict[str, int] = {}
    for i, text in enumerate(texts):
        name = _COLUMNS.get(re.sub(r"[\s.:]", "", text).casefold())
        if name:
            found.setdefault(name, i)
    return found if {"number", "serial", "status"} <= found.keys() else {}


def page_labels(html: str) -> list[str]:
    """Headings on a page we could not read. Words only: no numbers, no content."""
    texts = (text for row in _parse(html).rows for text, _ in row)
    return list(dict.fromkeys(t for t in texts if len(t) <= 25 and _LABEL_RE.fullmatch(t)))[:40]


def machine_kind(model: str, type_code: str, group: str) -> str:
    """Washer or dryer, from the model, the type code or the group's name."""
    if _WASHER_RE.match(model):
        return "washer"
    if _DRYER_RE.match(model):
        return "dryer"
    return _TYPE_KIND.get(type_code) or kind_from_name(group)


def parse_status(html: str, laundry: int, cards: Iterable[str]) -> LocalStatus | None:
    """Your runs from the page's machine table; None if there is no such table."""
    own = {str(c).strip() for c in cards if c}
    columns: dict[str, int] | None = None
    mine: dict[int, LocalRun] = {}
    unclear: set[int] = set()
    idle: set[int] = set()
    others: set[int] = set()
    machines: dict[int, PageMachine] = {}
    unknown_models: set[str] = set()
    here = elsewhere = False
    for row in _parse(html).rows:
        texts = [text for text, _ in row]
        if heading := _columns(texts):
            columns = heading
            continue
        if columns is None or len(row) <= max(columns.values()):
            continue
        number, serial = texts[columns["number"]], texts[columns["serial"]]
        if not number.isdigit():
            continue
        if serial != str(laundry):
            elsewhere = True
            continue
        here = True
        status, title = row[columns["status"]]
        remaining = _REMAINING_RE.search(title)
        model, group, type_code = (
            texts[columns[c]] if c in columns else "" for c in ("model", "group", "type")
        )
        if _COMPUTER_RE.match(model):
            continue
        kind = machine_kind(model, type_code, group)
        if kind == "other" and model:
            unknown_models.add(model)
        name = group or ("Tørretumbler" if kind == "dryer" else "Maskine")
        # An unknown thing is a machine if it is in a group or has time left.
        if kind != "other" or group or remaining is not None:
            machines[int(number)] = _page_machine(
                int(number), name, kind, status, title, remaining
            )
        if remaining is None:
            (unclear if _BUSY_RE.search(status) else idle).add(int(number))
            continue
        card = _CARD_RE.search(title, remaining.end())
        if card is None or not own:
            continue  # the page doesn't tell whose it is
        if card.group(1) not in own:
            others.add(int(number))
            continue
        mine[int(number)] = LocalRun(
            number=int(number),
            name=name,
            kind=kind,
            remaining=int(remaining.group(1)),
        )
    if not columns:
        return None
    if elsewhere and not here:
        raise LocalPageError("the machine table has no machines from this laundry")
    return LocalStatus(
        mine, frozenset(unclear), frozenset(idle), machines, frozenset(others),
        frozenset(unknown_models),
    )


def _page_machine(
    number: int, name: str, kind: str, status: str, title: str, remaining: re.Match[str] | None
) -> PageMachine:
    """A row's state. The title may hold a card number, so only times are taken."""
    if remaining is not None:
        return PageMachine(number, name, kind, STATUS_RUNNING, int(remaining.group(1)))
    if _BUSY_RE.search(status):
        return PageMachine(number, name, kind, STATUS_BUSY)
    clock = _CLOCK_RE.search(title)
    until = f"{int(clock.group(1)):02d}:{clock.group(2)}" if clock else None
    if until and _TOMORROW_RE.search(title):
        until = f"tomorrow {until}"
    # "Standby" goes with both free and reserved machines, so the title comes first.
    if CLOSED_RE.match(title) or CLOSED_RE.match(status):
        state = STATUS_CLOSED
    elif _FREE_RE.search(title):
        state = STATUS_IDLE
    elif _RESERVED_RE.search(title) or _RESERVED_RE.search(status):
        state = STATUS_RESERVED
    elif _FREE_RE.search(status):
        state, until = STATUS_IDLE, None
    else:
        state, until = STATUS_UNKNOWN, None
    return PageMachine(number, name, kind, state, until=until)


def status_links(html: str, base: str) -> list[str]:
    """Links on the page that lead to a unit's status page on the same host."""
    host = urlsplit(base).netloc
    found: list[str] = []
    for link in _parse(html).links:
        url = urljoin(base, link)
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        if parts.netloc == host and _STATUS_LINK_RE.match(path) and url not in found:
            found.append(url)
    return found


def local_cookie_jar() -> aiohttp.CookieJar:
    """A jar that sends cookies back exactly as they came, like a browser.

    aiohttp otherwise puts quotes around values with "=" in them, and the
    laundry's small web server then may not recognise its own session.
    """
    return aiohttp.CookieJar(quote_cookie=False)


class LocalPageClient:
    """Signs in with the account's own link and re-reads the status page.

    ``session`` must have a cookie jar of its own.
    """

    def __init__(
        self, session: aiohttp.ClientSession, client: MieleLogicClient, laundry: int
    ) -> None:
        self._session = session
        self._client = client
        self._laundry = laundry
        self._page: str | None = None
        self._cards: list[str] = []
        # What an unreadable page has for headings, and models of unknown kind.
        self.labels: list[str] = []
        self.unknown_models: list[str] = []

    async def async_get_status(self) -> LocalStatus:
        """Read the page, signing in again when the old session has ended."""
        status = await self._async_read()
        self.labels = []
        self.unknown_models = sorted(status.unknown_models)
        return status

    async def _async_read(self) -> LocalStatus:
        if self._page is not None:
            page, self._page = self._page, None
            try:
                html, _ = await self._get(page, "status page")
            except LocalPageRefused:
                status = None
            else:
                status = parse_status(html, self._laundry, self._cards)
            if status is not None:
                self._page = page
                return status
        return await self._sign_in()

    async def _sign_in(self) -> LocalStatus:
        try:
            return await self._sign_in_once()
        except LocalPageRefused as err:
            if err.status not in (401, 403):
                raise
            # The link can hold a session that has ended, and a renewed token
            # gets the same link again; a new log in gets a new one.
            self._client.forget_token()
            return await self._sign_in_once()

    async def _sign_in_once(self) -> LocalStatus:
        try:
            details = await self._client.async_get_details()
        except MieleLogicError as err:
            raise LocalPageError("could not fetch the sign-in link") from err
        self._cards = [
            str(card["CardContent"])
            for card in details.get("Cards") or []
            if isinstance(card, dict) and card.get("CardContent")
        ]
        link = self._sign_in_link(details)
        if link is None:
            raise LocalPageMissing("the account has no link to the laundry's page")
        # The laundry's web server refuses a new sign-in that comes with the
        # cookie of a session that has ended, and would do so for ever.
        self._session.cookie_jar.clear()
        html, url = await self._get(link, "sign-in")
        status = parse_status(html, self._laundry, self._cards)
        if status is None:
            for candidate in status_links(html, url)[:2]:
                html, url = await self._get(candidate, "status page")
                status = parse_status(html, self._laundry, self._cards)
                if status is not None:
                    break
        if status is None:
            self.labels = page_labels(html)
            raise LocalPageError("found no machine table after signing in")
        # Without a session code in it, the address can be read again.
        self._page = url if "session=" not in url else None
        return status

    def _sign_in_link(self, details: dict[str, Any]) -> str | None:
        for item in details.get("AccessibleLaundries") or []:
            if isinstance(item, dict) and str(item.get("LaundryNumber")) == str(self._laundry):
                link = item.get("LocalSignInUrl")
                if isinstance(link, str) and urlsplit(link).scheme in ("http", "https"):
                    return link
        return None

    async def _get(self, url: str, step: str) -> tuple[str, str]:
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=LOCAL_TIMEOUT)
            ) as resp:
                if resp.status != 200:
                    moved = " after a redirect" if resp.url.path != urlsplit(url).path else ""
                    raise LocalPageRefused(f"{step} returned {resp.status}{moved}", resp.status)
                return await resp.text(encoding=resp.charset or "iso-8859-1"), str(resp.url)
        except (TimeoutError, aiohttp.ClientError) as err:
            # aiohttp puts the address in its messages; keep only the type.
            raise LocalPageError(f"{step}: {type(err).__name__}") from None


class LocalRuns:
    """Remembers your runs between looks at the page."""

    # How long after its expected end a run is kept when the page can't be read,
    # and when the page still says "in use" but not for how long.
    GRACE = dt.timedelta(minutes=5)
    GRACE_IN_USE = dt.timedelta(minutes=30)

    def __init__(self) -> None:
        # number -> (run, expected end, kept until)
        self._runs: dict[int, tuple[LocalRun, dt.datetime, dt.datetime]] = {}

    def __bool__(self) -> bool:
        return bool(self._runs)

    def update(self, status: LocalStatus, now: dt.datetime) -> None:
        """Take in a successful look at the page; runs it no longer has are over."""
        runs = {
            n: (run, end, end + self.GRACE_IN_USE)
            for n, (run, end, _) in self._runs.items()
            if n in status.unclear
        }
        for number, run in status.mine.items():
            end = now + dt.timedelta(minutes=run.remaining)
            runs[number] = (run, end, end + self.GRACE)
        self._runs = runs

    def set_remaining(self, number: int, minutes: int, now: dt.datetime) -> None:
        """Take over a newer time left from MieleLogic's API."""
        run, _, _ = self._runs[number]
        end = now + dt.timedelta(minutes=minutes)
        self._runs[number] = (run, end, end + self.GRACE)

    def current(self, now: dt.datetime) -> list[LocalRun]:
        """Runs with their time left as of now; long overdue ones are dropped."""
        self._runs = {n: v for n, v in self._runs.items() if now <= v[2]}
        return [
            replace(run, remaining=max(0, math.ceil((end - now).total_seconds() / 60)))
            for run, end, _ in self._runs.values()
        ]
