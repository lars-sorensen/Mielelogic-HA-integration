"""Install the bundled blueprints into config/blueprints, so HACS updates them too."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_SOURCE = Path(__file__).parent / "blueprints"


def _copy(target: Path) -> list[str]:
    """Copy new or changed blueprints. Never touches other files."""
    changed = []
    target.mkdir(parents=True, exist_ok=True)
    for src in sorted(_SOURCE.glob("*.yaml")):
        dst = target / src.name
        content = src.read_bytes()
        if dst.exists() and dst.read_bytes() == content:
            continue
        dst.write_bytes(content)
        changed.append(src.name)
    return changed


async def async_install_blueprints(hass: HomeAssistant) -> None:
    target = Path(hass.config.path("blueprints", "automation", DOMAIN))
    try:
        changed = await hass.async_add_executor_job(_copy, target)
    except OSError as err:
        _LOGGER.warning("Could not install MieleLogic blueprints: %s", err)
        return
    if not changed:
        return
    _LOGGER.info("Installed/updated MieleLogic blueprints: %s", ", ".join(changed))
    # Automations read blueprints when they load; reload so updates take effect.
    if hass.services.has_service("automation", "reload"):
        await hass.services.async_call("automation", "reload", blocking=False)
