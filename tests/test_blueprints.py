"""The bundled blueprints render to valid automation configs."""

import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.automation.config import PLATFORM_SCHEMA
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

BLUEPRINTS = Path(__file__).parent.parent / "custom_components" / "mielelogic" / "blueprints"


@pytest.mark.parametrize(
    ("name", "inputs"),
    [
        ("watchdog", {"notify_device": "abc"}),
        ("watchdog", {"notify_device": "abc", "auto_book": True, "open_path": "https://www.mielelogic.com"}),
        ("free_window", {"notify_device": "abc"}),
        ("free_window", {"notify_device": "abc", "clear_after": 60}),
        ("watchdog", {"notify_device": "abc", "clear_after": 60}),
        ("laundry_done", {"notify_device": "abc"}),
        ("laundry_done", {"notify_device": ["abc", "def"]}),
        ("reservation_reminder", {"notify_device": ["abc"], "reservation_sensor": "sensor.x"}),
    ],
)
async def test_blueprint_renders_valid_automation(hass: HomeAssistant, name: str, inputs: dict) -> None:
    blueprint = Blueprint(
        load_yaml(BLUEPRINTS / f"{name}.yaml"), expected_domain="automation", schema=BLUEPRINT_SCHEMA
    )
    config = BlueprintInputs(blueprint, {"use_blueprint": {"path": "x", "input": inputs}}).async_substitute()
    PLATFORM_SCHEMA(config)


@pytest.mark.parametrize(
    ("name", "sensor_input", "minutes_before", "title"),
    [("reservation_reminder", "reservation_sensor", 15, "⏰ Vasketid om lidt")],
)
async def test_time_based_blueprint_notifies(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    name: str,
    sensor_input: str,
    minutes_before: int,
    title: str,
) -> None:
    """The message is sent once, minutes_before the time in the sensor."""
    target = Path(hass.config.path("blueprints", "automation", "mielelogic"))
    await hass.async_add_executor_job(
        lambda: (
            target.mkdir(parents=True, exist_ok=True),
            shutil.copy(BLUEPRINTS / f"{name}.yaml", target),
        )
    )
    entry = MockConfigEntry(domain="mobile_app")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mobile_app", "phone")}, name="My Phone"
    )
    calls = async_mock_service(hass, "notify", "mobile_app_my_phone")

    freezer.move_to("2026-12-25 10:00:00+00:00")
    start = dt_util.utcnow() + timedelta(hours=1)
    hass.states.async_set("sensor.x", start.isoformat(), {"machine": 4, "name": "Stor vask"})
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": f"mielelogic/{name}.yaml",
                    "input": {
                        "notify_device": [device.id],
                        sensor_input: "sensor.x",
                        "minutes_before": minutes_before,
                    },
                }
            }
        },
    )
    await hass.async_block_till_done()

    freezer.move_to(start - timedelta(minutes=minutes_before + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert not calls

    for left in (minutes_before, minutes_before - 1):
        freezer.move_to(start - timedelta(minutes=left))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert [call.data["title"] for call in calls] == [title]


async def test_laundry_done_updates_one_message_per_machine(hass: HomeAssistant) -> None:
    """ "Færdig" has the same tag as that machine's "Snart færdig", and no other."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    target = Path(hass.config.path("blueprints", "automation", "mielelogic"))
    await hass.async_add_executor_job(
        lambda: (
            target.mkdir(parents=True, exist_ok=True),
            shutil.copy(BLUEPRINTS / "laundry_done.yaml", target),
        )
    )
    entry = MockConfigEntry(domain="mobile_app")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mobile_app", "phone")}, name="My Phone"
    )
    calls = async_mock_service(hass, "notify", "mobile_app_my_phone")
    # An automation made with the older blueprint still names finish_sensor.
    inputs = {"notify_device": [device.id], "minutes_before": 5.0, "finish_sensor": "sensor.x"}
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": {"use_blueprint": {"path": "mielelogic/laundry_done.yaml", "input": inputs}}},
    )
    await hass.async_block_till_done()

    base = {"machine_name": "Stor vask", "laundry": 1234}
    for machine in (5, 6):
        for left in (6, 5, 4):
            hass.bus.async_fire(
                "mielelogic_laundry_soon",
                {**base, "machine": machine, "minutes_left": left,
                 "finish": "2026-12-25T11:59:00+00:00"},
            )
            await hass.async_block_till_done()
    hass.bus.async_fire("mielelogic_laundry_finished", {**base, "machine": 5})
    await hass.async_block_till_done()

    assert [(c.data["title"], c.data["data"]["tag"]) for c in calls] == [
        ("🧺 Snart færdig", "mielelogic_vask_1234_5"),
        ("🧺 Snart færdig", "mielelogic_vask_1234_6"),
        ("✅ Færdig", "mielelogic_vask_1234_5"),
    ]
    assert " ".join(calls[0].data["message"].split()) == "Stor vask 5 er færdig ca. kl. 12:59."


async def test_watchdog_giving_up_names_the_settings(hass: HomeAssistant) -> None:
    target = Path(hass.config.path("blueprints", "automation", "mielelogic"))
    await hass.async_add_executor_job(
        lambda: (
            target.mkdir(parents=True, exist_ok=True),
            shutil.copy(BLUEPRINTS / "watchdog.yaml", target),
        )
    )
    calls = async_mock_service(hass, "notify", "mobile_app_my_phone")
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": "mielelogic/watchdog.yaml", "input": {"notify_device": []}
                }
            }
        },
    )
    await hass.async_block_till_done()
    hass.bus.async_fire(
        "mielelogic_watchdog_expired",
        {"notify": ["mobile_app_my_phone"], "min_minutes": 90, "horizon_hours": 24},
    )
    await hass.async_block_till_done()
    assert len(calls) == 1
    text = " ".join(calls[0].data["message"].split())
    assert text == "Der kom ingen ledig tid på mindst 1,5 t inden for de næste 24 timer."
