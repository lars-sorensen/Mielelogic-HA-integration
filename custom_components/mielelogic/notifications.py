"""Messages to the household's phones, chosen on the settings page."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import (
    CONF_DONE_MINUTES,
    CONF_DONE_TO,
    CONF_FREE_WINDOW_TO,
    CONF_NOTIFY_MIN_MINUTES,
    CONF_OPEN_PATH,
    CONF_REMINDER_MINUTES,
    CONF_REMINDER_TO,
    CONF_WATCHDOG_TO,
    DEFAULT_DONE_MINUTES,
    DEFAULT_NOTIFY_MIN_MINUTES,
    DEFAULT_REMINDER_MINUTES,
    DOMAIN,
    EVENT_FREE_WINDOW,
    EVENT_LAUNDRY_FINISHED,
    EVENT_LAUNDRY_SOON,
    EVENT_WATCHDOG_EXPIRED,
    EVENT_WATCHDOG_FOUND,
    SERVICE_BOOK,
    SERVICE_CANCEL,
)

if TYPE_CHECKING:
    from .coordinator import MieleLogicCoordinator

_LOGGER = logging.getLogger(__name__)

NOTIFY = "notify"
MOBILE_APP = "mobile_app"
EVENT_ACTION = "mobile_app_notification_action"
# Buttons of these messages; the blueprints' own start with other words.
ACTION_PREFIX = "MIELELOGIC_APP"

# A recipient is stored as one of these.
STARTER = "starter"  # whoever turned the watchdog on
USER = "user:"  # all phones of a Home Assistant user
PHONE = "phone:"  # one phone or tablet with the Home Assistant app
SERVICE = "service:"  # another notify service
ENTITY = "entity:"  # a notify entity

_TEXTS: dict[str, dict[str, Any]] = {
    "da": {
        "days": ["man", "tir", "ons", "tor", "fre", "lør", "søn"],
        "today": "i dag",
        "tomorrow": "i morgen",
        "at": "kl.",
        "and": "og",
        "hours": "t",
        "machine": "Maskine",
        "dryer": "Tørretumbler",
        "dismiss": "Annuller",
        "book": "Book",
        "cancel": "Annuller",
        "soon": ("🧺 Snart færdig", "{name} er færdig ca. kl. {time}."),
        "done": ("✅ Færdig", "{name} er færdig."),
        "dryer_soon": ("🧺 Tørretumbler snart færdig", "{name} er færdig ca. kl. {time}."),
        "dryer_done": ("✅ Tørretumbler færdig", "{name} er færdig."),
        "unreadable": (
            "⚠️ Resttiden kan ikke læses",
            (
                "Vaskeriets egen side svarer ikke. Vasker I i jeres egen vasketid, "
                "kommer der måske ingen besked, når vasken er færdig."
            ),
        ),
        "reminder": ("⏰ Vasketid om lidt", "{names} er jeres kl. {time} (om {minutes} min)."),
        "free": ("🫧 Ledig tid: {type}", "{window}."),
        "found": ("🐕 Ledig vasketid fundet", "{window}.{also}"),
        "also": " Også: {windows}.",
        "expired": (
            "🐕 Vagthunden gav op",
            "Der kom ingen ledig tid på mindst {length} inden for de næste {hours} timer.",
        ),
        "booked": ("✅ Vasketid booket", "{window}."),
        "book_failed": (
            "⚠️ Booking fejlede",
            "Tiden kunne ikke bookes. Måske har en anden taget den.",
        ),
        "cancelled": ("🗑️ Vasketid annulleret", "{window} er givet fri igen."),
        "cancel_failed": ("⚠️ Annullering fejlede", "{window} er stadig jeres."),
    },
    "en": {
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "today": "today",
        "tomorrow": "tomorrow",
        "at": "at",
        "and": "and",
        "hours": "h",
        "machine": "Machine",
        "dryer": "Tumble dryer",
        "dismiss": "Close",
        "book": "Book",
        "cancel": "Cancel",
        "soon": ("🧺 Almost done", "{name} is done at about {time}."),
        "done": ("✅ Done", "{name} is done."),
        "dryer_soon": ("🧺 Dryer almost done", "{name} is done at about {time}."),
        "dryer_done": ("✅ Dryer done", "{name} is done."),
        "unreadable": (
            "⚠️ Can't read the time left",
            (
                "The laundry's own page doesn't answer. If you wash during your own "
                "reservation, you may get no message when it is done."
            ),
        ),
        "reminder": ("⏰ Laundry time soon", "{names} is yours at {time} (in {minutes} min)."),
        "free": ("🫧 Free time: {type}", "{window}."),
        "found": ("🐕 Found a free time", "{window}.{also}"),
        "also": " Also: {windows}.",
        "expired": (
            "🐕 The watchdog gave up",
            "No free time of at least {length} came up within the next {hours} hours.",
        ),
        "booked": ("✅ Time booked", "{window}."),
        "book_failed": (
            "⚠️ Booking failed",
            "The time could not be booked. Somebody else may have taken it.",
        ),
        "cancelled": ("🗑️ Booking cancelled", "{window} is free again."),
        "cancel_failed": ("⚠️ Cancelling failed", "{window} is still yours."),
    },
}


# --------------------------------------------------------------- recipients


def _phone_service(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """The notify service of one phone, if it can get messages."""
    name = entry.data.get("device_name")
    service = f"{MOBILE_APP}_{slugify(name)}" if name else None
    return service if service and hass.services.has_service(NOTIFY, service) else None


def user_phone_services(hass: HomeAssistant, user_id: str | None) -> list[str]:
    """The notify services of all phones of a Home Assistant user."""
    if not user_id:
        return []
    return [
        service
        for entry in hass.config_entries.async_entries(MOBILE_APP)
        if entry.data.get("user_id") == user_id and (service := _phone_service(hass, entry))
    ]


async def async_recipient_choices(hass: HomeAssistant) -> dict[str, str]:
    """Everyone and everything that can get a message: stored value -> label."""
    phones = hass.config_entries.async_entries(MOBILE_APP)
    owners = {entry.data.get("user_id") for entry in phones}
    choices = {
        f"{USER}{user.id}": f"👤 {user.name}"
        for user in await hass.auth.async_get_users()
        if user.id in owners and user.is_active and not user.system_generated
    }
    own = {f"{MOBILE_APP}_{slugify(entry.data.get('device_name') or '')}" for entry in phones}
    for entry in phones:
        choices[f"{PHONE}{entry.entry_id}"] = f"📱 {entry.data.get('device_name') or entry.title}"
    skip = own | {NOTIFY, MOBILE_APP, "send_message", "persistent_notification"}
    for service in sorted(hass.services.async_services().get(NOTIFY, {})):
        if service not in skip:
            choices[f"{SERVICE}{service}"] = f"🔔 {service.replace('_', ' ')}"
    registry = er.async_get(hass)
    for state in hass.states.async_all(NOTIFY):
        known = registry.async_get(state.entity_id)
        if known is None or known.platform != MOBILE_APP:
            choices[f"{ENTITY}{state.entity_id}"] = f"🔔 {state.name}"
    return choices


# ----------------------------------------------------------------- messages


class Notifier:
    """Sends the messages that have a recipient on the settings page."""

    def __init__(self, hass: HomeAssistant, coordinator: MieleLogicCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.entry = coordinator.config_entry
        self._reminded: set[dt.datetime] = set()
        # One message at a time, so "Færdig" never overtakes "Snart færdig".
        self._lock = asyncio.Lock()

    @callback
    def async_start(self) -> None:
        for event_type, handler in (
            (EVENT_LAUNDRY_SOON, self._soon),
            (EVENT_LAUNDRY_FINISHED, self._done),
            (EVENT_FREE_WINDOW, self._free_window),
            (EVENT_WATCHDOG_FOUND, self._watchdog_found),
            (EVENT_WATCHDOG_EXPIRED, self._watchdog_expired),
        ):
            self.entry.async_on_unload(
                self.hass.bus.async_listen(event_type, self._only_own(handler))
            )
        self.entry.async_on_unload(self.hass.bus.async_listen(EVENT_ACTION, self._button))

    def _only_own(self, handler: Any) -> Any:
        @callback
        def _handle(event: Event) -> None:
            if event.data.get("config_entry_id") == self.entry.entry_id:
                handler(event.data)

        return _handle

    # ------------------------------------------------------------ helpers

    @property
    def _t(self) -> dict[str, Any]:
        return _TEXTS["da" if self.hass.config.language.startswith("da") else "en"]

    def _targets(self, option: str, starter: Iterable[str] = ()) -> list[str]:
        """notify services, and entity ids of notify entities, for one message."""
        found: list[str] = []
        for recipient in self.entry.options.get(option) or []:
            if recipient == STARTER:
                found += starter
            elif recipient.startswith(USER):
                found += user_phone_services(self.hass, recipient.removeprefix(USER))
            elif recipient.startswith(PHONE):
                phone = self.hass.config_entries.async_get_entry(recipient.removeprefix(PHONE))
                if phone and (service := _phone_service(self.hass, phone)):
                    found.append(service)
            elif recipient.startswith(SERVICE):
                found.append(recipient.removeprefix(SERVICE))
            elif recipient.startswith(ENTITY):
                found.append(recipient.removeprefix(ENTITY))
        return list(dict.fromkeys(found))

    @callback
    def _send(
        self,
        targets: list[str],
        text: str,
        tag: str,
        *,
        actions: list[dict[str, Any]] | None = None,
        urgent: bool = False,
        **values: Any,
    ) -> None:
        if not targets:
            return
        title, message = (part.format(**values) for part in self._t[text])
        data: dict[str, Any] = {"tag": f"mielelogic-{self.entry.entry_id}-{tag}"}
        if path := self.entry.options.get(CONF_OPEN_PATH):
            data |= {"url": path, "clickAction": path}
        if actions:
            data["actions"] = actions
        if urgent:
            data["push"] = {"interruption-level": "time-sensitive"}
        self.entry.async_create_task(
            self.hass, self._async_send(targets, title, message, data), "mielelogic message"
        )

    async def _async_send(
        self, targets: list[str], title: str, message: str, data: dict[str, Any]
    ) -> None:
        async with self._lock:
            for target in targets:
                call: dict[str, Any] = {"title": title, "message": message}
                service = target
                if target.startswith(f"{NOTIFY}."):
                    service = "send_message"
                    call["entity_id"] = target
                elif target.startswith(f"{MOBILE_APP}_"):
                    call["data"] = data
                try:
                    await self.hass.services.async_call(NOTIFY, service, call, blocking=True)
                except Exception as err:  # noqa: BLE001 - the others must still get theirs
                    _LOGGER.warning("Could not send a message to %s: %s", target, err)

    def _name(self, data: dict[str, Any]) -> str:
        if data.get("type") == "dryer":
            return f"{self._t['dryer']} {data['machine']}"
        return f"{data.get('machine_name') or self._t['machine']} {data['machine']}"

    def _machine_name(self, number: int) -> str:
        machine = self.coordinator.machine(f"{self.coordinator.laundry}_{number}")
        return self._name({"machine": number, "machine_name": machine and machine.name})

    def _length(self, minutes: float) -> str:
        text = f"{minutes / 60:.1f}"
        if self._t is _TEXTS["da"]:
            text = text.replace(".", ",")
        return f"{text} {self._t['hours']}"

    def _when(self, start: dt.datetime, end: dt.datetime | None = None) -> str:
        t = self._t
        days = (start.date() - dt_util.now().date()).days
        day = {0: t["today"], 1: t["tomorrow"]}.get(
            days, f"{t['days'][start.weekday()]} {start.day}/{start.month}"
        )
        until = f"–{end:%H:%M}" if end else ""
        return f"{day} {t['at']} {start:%H:%M}{until}"

    def _window(self, w: dict[str, Any]) -> str:
        start, end = _local(w["start"]), _local(w["end"])
        return f"{self._name(w)} {self._when(start, end)} ({self._length(w['minutes'])})"

    def _action(self, verb: str, machine: int, start: str, targets: list[str]) -> str:
        return "|".join(
            (ACTION_PREFIX, self.entry.entry_id, verb, str(machine), start, ",".join(targets))
        )

    def _book_buttons(self, w: dict[str, Any], targets: list[str]) -> list[dict[str, Any]]:
        return [
            {"action": "MIELELOGIC_DISMISS", "title": self._t["dismiss"], "destructive": True},
            {
                "action": self._action("book", w["machine"], w["start"], targets),
                "title": self._t["book"],
            },
        ]

    # ------------------------------------------------------- the messages

    def _soon(self, data: dict[str, Any]) -> None:
        if data["minutes_left"] != self.entry.options.get(CONF_DONE_MINUTES, DEFAULT_DONE_MINUTES):
            return
        self._send(
            self._targets(CONF_DONE_TO), _run_text("soon", data), f"run-{data['machine']}",
            name=self._name(data), time=f"{_local(data['finish']):%H:%M}",
        )

    def _done(self, data: dict[str, Any]) -> None:
        # The same tag: this replaces the machine's "almost done".
        self._send(
            self._targets(CONF_DONE_TO), _run_text("done", data), f"run-{data['machine']}",
            name=self._name(data),
        )

    @callback
    def async_page_unreadable(self) -> None:
        """For those who count on hearing when a wash is done."""
        self._send(self._targets(CONF_DONE_TO), "unreadable", "status-page")

    @callback
    def async_remind(self, now: dt.datetime) -> None:
        """One message a while before your reservations at a given time start."""
        if not self.entry.options.get(CONF_REMINDER_TO):
            return
        ahead = dt.timedelta(
            minutes=self.entry.options.get(CONF_REMINDER_MINUTES, DEFAULT_REMINDER_MINUTES)
        )
        self._reminded = {start for start in self._reminded if start > now}
        machines: dict[dt.datetime, list[int]] = {}
        for res in self.coordinator.data.reservations:
            if now < res.start <= now + ahead and res.start not in self._reminded:
                machines.setdefault(res.start, []).append(res.machine)
        for start, numbers in machines.items():
            self._reminded.add(start)
            self._send(
                self._targets(CONF_REMINDER_TO), "reminder", "reminder",
                names=f" {self._t['and']} ".join(self._machine_name(n) for n in numbers),
                time=f"{dt_util.as_local(start):%H:%M}",
                minutes=round((start - now).total_seconds() / 60),
            )

    def _free_window(self, data: dict[str, Any]) -> None:
        targets = self._targets(CONF_FREE_WINDOW_TO)
        self._send(
            targets, "free", f"window-{data['machine']}-{data['start']}",
            actions=self._book_buttons(data, targets),
            type=data["type"], window=self._window(data),
        )

    def _watchdog_found(self, data: dict[str, Any]) -> None:
        targets = self._targets(CONF_WATCHDOG_TO, data.get("notify") or [])
        others = [
            f"{self._name(w)} {self._when(_local(w['start']))}" for w in data["alternatives"]
        ]
        self._send(
            targets, "found", "watchdog", urgent=True,
            actions=self._book_buttons(data, targets), window=self._window(data),
            also=self._t["also"].format(windows=", ".join(others)) if others else "",
        )

    def _watchdog_expired(self, data: dict[str, Any]) -> None:
        minutes = self.entry.options.get(CONF_NOTIFY_MIN_MINUTES, DEFAULT_NOTIFY_MIN_MINUTES)
        self._send(
            self._targets(CONF_WATCHDOG_TO, data.get("notify") or []), "expired", "watchdog",
            length=self._length(minutes), hours=data["horizon_hours"],
        )

    # ------------------------------------------------------------ buttons

    @callback
    def _button(self, event: Event) -> None:
        parts = str(event.data.get("action") or "").split("|")
        if len(parts) != 6 or parts[:2] != [ACTION_PREFIX, self.entry.entry_id]:
            return
        _, _, verb, machine, start, targets = parts
        if verb in ("book", "cancel") and machine.isdigit():
            self.entry.async_create_task(
                self.hass,
                self._async_pressed(verb, int(machine), start, [t for t in targets.split(",") if t]),
                "mielelogic button",
            )

    async def _async_pressed(self, verb: str, machine: int, start: str, targets: list[str]) -> None:
        """Book or cancel, and answer the phones that got the message."""
        call = {"config_entry_id": self.entry.entry_id, "machine": machine, "start": start}
        book = verb == "book"
        try:
            result = await self.hass.services.async_call(
                DOMAIN, SERVICE_BOOK if book else SERVICE_CANCEL, call,
                blocking=True, return_response=book,
            )
        except Exception as err:  # noqa: BLE001 - the person must hear that it failed
            _LOGGER.warning("Could not %s from a message: %s", verb, err)
            result, failed = None, True
        else:
            failed = False
        name = self._machine_name(machine)
        if book and not failed:
            begin, end = _local(result["start"]), _local(result["end"])
            self._send(
                targets, "booked", "booking", window=f"{name} {self._when(begin, end)}",
                actions=[
                    {
                        "action": self._action("cancel", machine, result["start"], targets),
                        "title": self._t["cancel"],
                        "destructive": True,
                    }
                ],
            )
        elif book:
            self._send(targets, "book_failed", "booking")
        else:
            self._send(
                targets, "cancel_failed" if failed else "cancelled", "booking",
                window=f"{name} {self._when(_local(start))}",
            )


def _run_text(text: str, data: dict[str, Any]) -> str:
    """A dryer is said in the title: it can wait longer than a washer."""
    return f"dryer_{text}" if data.get("type") == "dryer" else text


def _local(value: str) -> dt.datetime:
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        raise ValueError(f"Not a time: {value}")
    return dt_util.as_local(parsed)
