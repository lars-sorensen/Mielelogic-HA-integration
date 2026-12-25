"""Diagnostics (credentials removed)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .coordinator import MieleLogicConfigEntry

TO_REDACT = {CONF_PASSWORD, CONF_USERNAME, "access_token", "refresh_token"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MieleLogicConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    data = coordinator.data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "update_interval": str(coordinator.update_interval),
        "last_update_success": coordinator.last_update_success,
        "states_updated": str(data.states_updated),
        "planning_updated": str(data.planning_updated),
        "machines": {k: asdict(m) for k, m in data.machines.items()},
        "mine": sorted(data.mine),
        "finish": {k: v.isoformat() for k, v in data.finish.items()},
        "tracker_run_start": {k: v.isoformat() for k, v in coordinator.tracker.run_start.items()},
        "status_page": {
            "read_at": str(coordinator.local_ok_at),
            "error": coordinator.local_error,
            "headings": coordinator.local_page.labels if coordinator.local_page else [],
            "unknown_models": (
                coordinator.local_page.unknown_models if coordinator.local_page else []
            ),
            "payments": [
                {"machine": p.machine, "time": p.time.isoformat()} for p in coordinator.payments
            ],
            "extra_machines": {k: asdict(m) for k, m in data.extra_machines.items()},
            "page_machines": {k: asdict(m) for k, m in data.page_machines.items()},
        },
        "reservations": [
            {"machine": r.machine, "start": r.start.isoformat(), "end": r.end.isoformat()}
            for r in data.reservations
        ],
        "next_by_type": {k: [w.as_dict() for w in v] for k, v in data.next_by_type.items()},
        "notify_windows": [w.as_dict() for w in data.notify_windows],
        "timetable_machines": len(data.timetable.get("MachineTimeTables") or {}),
    }
