"""The bundled blueprints render to valid automation configs."""

from pathlib import Path

import pytest
from homeassistant.components.automation.config import PLATFORM_SCHEMA
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import load_yaml

BLUEPRINTS = Path(__file__).parent.parent / "custom_components" / "mielelogic" / "blueprints"


@pytest.mark.parametrize(
    ("name", "inputs"),
    [
        ("watchdog", {"notify_device": "abc"}),
        ("watchdog", {"notify_device": "abc", "auto_book": True, "open_path": "https://www.mielelogic.com"}),
        ("free_window", {"notify_device": "abc"}),
        ("free_window", {"notify_device": "abc", "clear_after": 60}),
        ("watchdog", {"notify_device": "abc", "clear_after": 60}),
        ("laundry_done", {"notify_device": "abc", "finish_sensor": "sensor.x"}),
        ("laundry_done", {"notify_device": ["abc", "def"], "finish_sensor": "sensor.x"}),
        ("reservation_reminder", {"notify_device": ["abc"], "reservation_sensor": "sensor.x"}),
    ],
)
async def test_blueprint_renders_valid_automation(hass: HomeAssistant, name: str, inputs: dict) -> None:
    blueprint = Blueprint(
        load_yaml(BLUEPRINTS / f"{name}.yaml"), expected_domain="automation", schema=BLUEPRINT_SCHEMA
    )
    config = BlueprintInputs(blueprint, {"use_blueprint": {"path": "x", "input": inputs}}).async_substitute()
    PLATFORM_SCHEMA(config)
