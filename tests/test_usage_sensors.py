"""Tests for the usage sensors and their persistence."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.sensor.const import DEVICE_CLASS_STATE_CLASSES
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.gutcheck.const import BUDGET_STORE_KEY, DEFAULT_DAILY_BUDGET, DOMAIN, OPTION_WORTH_FIXING

from .conftest import api_response, choice_answer, posted_bodies, register_jev_responses, register_unavailable_entity

TOKENS_UNIQUE_ID_SUFFIX = "_tokens_today"
COST_UNIQUE_ID_SUFFIX = "_cost_today"
LIFETIME_UNIQUE_ID_SUFFIX = "_cost_lifetime"
USAGE_SUFFIXES = (TOKENS_UNIQUE_ID_SUFFIX, COST_UNIQUE_ID_SUFFIX, LIFETIME_UNIQUE_ID_SUFFIX)


def _sensor_state(hass: HomeAssistant, entry: MockConfigEntry, suffix: str) -> str:
    """The state string of the usage sensor with the given unique-id suffix."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}{suffix}")
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _cost_value(hass: HomeAssistant, entry: MockConfigEntry) -> float:
    """The cost-today sensor's state, parsed to a float."""
    return float(_sensor_state(hass, entry, COST_UNIQUE_ID_SUFFIX))


def _sensor_attribute(hass: HomeAssistant, entry: MockConfigEntry, suffix: str, attribute: str) -> Any:
    """One attribute of the usage sensor with the given unique-id suffix."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}{suffix}")
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state.attributes.get(attribute)


async def test_fresh_setup_shows_zero_tokens_and_cost(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> None:
    """No unavailable entities: nothing to send, so both daily sensors read 0."""
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "0"
    assert _cost_value(hass, mock_config_entry) == pytest.approx(0.0)


async def test_daily_usage_sensors_are_resettable_totals(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> None:
    """Spend drops mid-day when a run releases its reservation, which only TOTAL allows.

    TOTAL is also the one state class Home Assistant permits with the MONETARY
    device class the cost sensor carries.
    """
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_attribute(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX, "state_class") == "total"

    # Read back what the cost sensor actually publishes and hold it to Home
    # Assistant's own table, so the pairing cannot drift to one HA rejects.
    state_class = _sensor_attribute(hass, mock_config_entry, COST_UNIQUE_ID_SUFFIX, "state_class")
    device_class = _sensor_attribute(hass, mock_config_entry, COST_UNIQUE_ID_SUFFIX, "device_class")
    assert device_class == SensorDeviceClass.MONETARY
    assert state_class in DEVICE_CLASS_STATE_CLASSES[SensorDeviceClass(device_class)]


async def test_run_updates_sensors_and_persists_and_survives_restart(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A run's reported usage lands on both sensors, in the Store, and survives a restart."""
    entity_id = register_unavailable_entity(hass)
    register_jev_responses(
        aioclient_mock,
        [api_response({"e0": choice_answer(OPTION_WORTH_FIXING, 0.9)}, input_tokens=1234)],
    )
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "1234"
    assert _cost_value(hass, mock_config_entry) == pytest.approx(1234 * 0.042 / 1_000_000)

    registry = er.async_get(hass)
    tokens_entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{mock_config_entry.entry_id}{TOKENS_UNIQUE_ID_SUFFIX}")
    assert tokens_entity_id is not None
    tokens_state = hass.states.get(tokens_entity_id)
    assert tokens_state is not None
    assert tokens_state.attributes["daily_budget"] == DEFAULT_DAILY_BUDGET
    assert tokens_state.attributes["remaining"] == DEFAULT_DAILY_BUDGET - 1234

    stored = hass_storage[BUDGET_STORE_KEY]["data"]
    assert stored["spent"] == 1234

    # Restart simulation: the entity has recovered, so the next automatic run
    # sends nothing and spent must not change; hass_storage carries over
    # unmodified across the unload/setup pair, the same as a real restart.
    hass.states.async_set(entity_id, "on")
    assert len(posted_bodies(aioclient_mock)) == 1

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "1234"
    assert len(posted_bodies(aioclient_mock)) == 1


async def test_stored_yesterday_loads_as_zero(
    hass: HomeAssistant, hass_storage: dict[str, Any], mock_config_entry: MockConfigEntry
) -> None:
    """A counter stored under yesterday's date reads 0 today, with nothing to send."""
    hass_storage[BUDGET_STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": BUDGET_STORE_KEY,
        "data": {"date": "2020-01-01", "spent": 500},
    }
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "0"


async def test_corrupt_stored_value_loads_as_zero(
    hass: HomeAssistant, hass_storage: dict[str, Any], mock_config_entry: MockConfigEntry
) -> None:
    """A malformed spent value is discarded; the counter starts at 0 rather than crashing setup."""
    hass_storage[BUDGET_STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": BUDGET_STORE_KEY,
        "data": {"date": "2026-01-01", "spent": "abc"},
    }
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "0"


async def test_daily_usage_sensors_reset_at_local_midnight_with_no_request(
    hass: HomeAssistant,
    freezer: Any,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Crossing local midnight zeroes both daily sensors on its own, without sending anything."""
    freezer.move_to("2026-01-01T23:59:59-08:00")
    entity_id = register_unavailable_entity(hass)
    register_jev_responses(
        aioclient_mock,
        [api_response({"e0": choice_answer(OPTION_WORTH_FIXING, 0.9)}, input_tokens=1234)],
    )
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "1234"

    hass.states.async_set(entity_id, "on")
    posted_before = len(posted_bodies(aioclient_mock))

    freezer.move_to("2026-01-02T00:00:00-08:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _sensor_state(hass, mock_config_entry, TOKENS_UNIQUE_ID_SUFFIX) == "0"
    assert _cost_value(hass, mock_config_entry) == pytest.approx(0.0)
    assert len(posted_bodies(aioclient_mock)) == posted_before


async def test_only_the_usage_sensors_are_diagnostic(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> None:
    """Tokens and cost sit under Diagnostic; recipe sensors and run buttons stay primary."""
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    entries = er.async_entries_for_config_entry(er.async_get(hass), mock_config_entry.entry_id)
    usage = {f"{mock_config_entry.entry_id}{suffix}" for suffix in USAGE_SUFFIXES}
    categories = {e.unique_id: e.entity_category for e in entries}
    assert usage < categories.keys()
    assert categories == {uid: EntityCategory.DIAGNOSTIC if uid in usage else None for uid in categories}


async def test_lifetime_cost_survives_midnight_and_restart(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: Any,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A run adds its billed cost; midnight and a restart both leave the total alone."""
    freezer.move_to("2026-01-01T23:59:59-08:00")
    entity_id = register_unavailable_entity(hass)
    register_jev_responses(
        aioclient_mock,
        [api_response({"e0": choice_answer(OPTION_WORTH_FIXING, 0.9)}, input_tokens=1234)],
    )
    hass_storage[BUDGET_STORE_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": BUDGET_STORE_KEY,
        "data": {"date": "2026-01-01", "spent": 100, "lifetime_cost": 2.5},
    }
    expected = pytest.approx(2.5 + 1234 * 0.042 / 1_000_000, abs=1e-12)
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(_sensor_state(hass, mock_config_entry, LIFETIME_UNIQUE_ID_SUFFIX)) == expected
    assert _sensor_attribute(hass, mock_config_entry, LIFETIME_UNIQUE_ID_SUFFIX, "state_class") == "total"

    hass.states.async_set(entity_id, "on")
    freezer.move_to("2026-01-02T00:00:00-08:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _cost_value(hass, mock_config_entry) == pytest.approx(0.0)
    assert float(_sensor_state(hass, mock_config_entry, LIFETIME_UNIQUE_ID_SUFFIX)) == expected

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(_sensor_state(hass, mock_config_entry, LIFETIME_UNIQUE_ID_SUFFIX)) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"date": "2020-01-01", "spent": 1_000_000}, 0.042),
        ({"date": "2020-01-01", "spent": 1_000_000, "lifetime_cost": "abc"}, 0.042),
        ({"date": "2020-01-01", "spent": 1_000_000, "lifetime_cost": -1.0}, 0.042),
        ({"date": "2020-01-01", "spent": 1_000_000, "lifetime_cost": True}, 0.042),
        ({"date": "2020-01-01", "spent": "abc", "lifetime_cost": 2.5}, 2.5),
        ({"date": "2020-01-01", "spent": 1_000_000, "lifetime_cost": 0.0}, 0.0),
        ({"date": "2020-01-01", "spent": 1_000_000, "lifetime_cost": float("inf")}, 0.042),
        ({"date": "2020-01-01", "spent": 1_000_000, "lifetime_cost": 10**400}, 0.042),
    ],
)
async def test_lifetime_cost_loads_or_starts_from_stored_spend(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_config_entry: MockConfigEntry,
    data: dict[str, Any],
    expected: float,
) -> None:
    """A valid total loads as is; a missing or malformed one starts from the stored tokens."""
    hass_storage[BUDGET_STORE_KEY] = {"version": 1, "minor_version": 1, "key": BUDGET_STORE_KEY, "data": data}
    mock_config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert float(_sensor_state(hass, mock_config_entry, LIFETIME_UNIQUE_ID_SUFFIX)) == pytest.approx(expected)
