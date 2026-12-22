"""Shared fixtures for Gut Check tests."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.components.update import DATA_COMPONENT, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_API_KEY, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    flush_store,
    mock_config_flow,
    mock_integration,
    mock_platform,
)
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.gutcheck.const import (
    API_URL,
    CONF_AREAS_ENABLED,
    CONF_CONFIG_ENTRIES_ENABLED,
    CONF_CRITICAL_LABEL,
    CONF_CRITICAL_LABEL_ENABLED,
    CONF_DAILY_BUDGET,
    CONF_DEVICE_CLASS_ENABLED,
    CONF_HEALTH_ENABLED,
    CONF_HIDE_DIAGNOSTIC_ENABLED,
    CONF_RECORDER_CHURN_ENABLED,
    CONF_UPDATES_ENABLED,
    DEFAULT_DAILY_BUDGET,
    DEVICE_CLASS_ISSUE_PREFIX,
    DOMAIN,
    HEALTH_OPTIONS,
    HIDE_DIAGNOSTIC_ISSUE_PREFIX,
    MODEL,
    OPTION_NONE,
    RECIPE_CONFIG_ENTRIES,
    REQUEST_TOKEN_LIMIT,
    STATE_TOKEN_LIMIT,
    SUBJECTS_PER_REQUEST,
    UPDATE_OPTIONS,
)
from custom_components.gutcheck.recipes.critical_label_const import CRITICAL_LABEL_CHOICES
from custom_components.gutcheck.recipes.device_class_cards import sync_device_class_cards
from custom_components.gutcheck.recipes.hide_diagnostic_const import HIDE_DIAGNOSTIC_CHOICES
from custom_components.gutcheck.recipes.recorder_churn_const import RECORDER_CHURN_CHOICES
from custom_components.gutcheck.recipes.safety import SafetyRules
from custom_components.gutcheck.recipes.shapes import Item, RecipeResult
from custom_components.gutcheck.recipes.update_const import UPDATE_CRITERIA
from custom_components.gutcheck.sizing import estimate, estimate_tokens, reservation
from custom_components.gutcheck.split import merge

# The budget gate's own estimator undercounts a real payload by about 12%,
# so size tests apply this factor before checking a limit.
SAFETY_FACTOR = 1.15

ALL_HEALTH_OPTIONS = (*HEALTH_OPTIONS, OPTION_NONE)

BATTERY_CANDIDATES = ["battery", "humidity", "moisture", "power_factor"]

# Everything but device class off, so every POST in a test using device_class_entry is this recipe's own.
KEPT_DEVICE_CLASS_OPTIONS = {
    CONF_HEALTH_ENABLED: False,
    CONF_UPDATES_ENABLED: False,
    CONF_AREAS_ENABLED: False,
    CONF_DEVICE_CLASS_ENABLED: True,
    CONF_CONFIG_ENTRIES_ENABLED: False,
    CONF_CRITICAL_LABEL_ENABLED: False,
    CONF_HIDE_DIAGNOSTIC_ENABLED: False,
    CONF_RECORDER_CHURN_ENABLED: False,
    CONF_DAILY_BUDGET: DEFAULT_DAILY_BUDGET,
}

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(subdirectory: str, name: str) -> Any:
    """The parsed JSON fixture at fixtures/<subdirectory>/<name>."""
    return json.loads((FIXTURES / subdirectory / name).read_text(encoding="utf-8"))


def load_captured(name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The captured requests and their real answers for `name`, in the order they were sent."""
    return load_fixture("captured", f"{name}_payload.json"), load_fixture("captured", f"{name}_response.json")


def captured_whole(name: str, list_key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """One unsplit payload and one merged response over every captured request of `name`."""
    payloads, responses = load_captured(name)
    # The merged questions keep their per-request instructions, which split_batch re-renders.
    whole = {
        "state": {list_key: [item for payload in payloads for item in payload["state"][list_key]]},
        "model": MODEL,
        "questions": {qid: q for payload in payloads for qid, q in payload["questions"].items()},
    }
    return whole, merge(payloads, responses)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request: pytest.FixtureRequest) -> None:
    """Allow this custom integration to load during every test.

    Skipped when the test also uses recorder_mock: enable_custom_integrations
    pulls in hass directly, and being autouse it would otherwise win the race
    to create hass before recorder_mock's own chain sets up the recorder's
    database, which pytest-homeassistant-custom-component requires to happen
    first. No recorder test here sets up the integration through a config
    entry, so skipping this for them is safe.
    """
    if "recorder_mock" in request.fixturenames:
        return
    request.getfixturevalue("enable_custom_integrations")


def choice_answer(choice: str, confidence: float) -> dict[str, Any]:
    """Build a documented-shape choice answer with probabilities over every option."""
    others = [option for option in ALL_HEALTH_OPTIONS if option != choice]
    remaining = max(0.0, 1.0 - confidence)
    share = remaining / len(others) if others else 0.0
    probabilities = {option: (confidence if option == choice else share) for option in ALL_HEALTH_OPTIONS}
    return {"type": "choice", "choice": choice, "probabilities": probabilities, "confidence": confidence}


def score_answer(level: int, confidence: float) -> dict[str, Any]:
    """Build a documented-shape score answer with a legend and probabilities over every level."""
    levels = range(len(UPDATE_OPTIONS))
    others = [other for other in levels if other != level]
    remaining = max(0.0, 1.0 - confidence)
    share = remaining / len(others) if others else 0.0
    probabilities = {str(lvl): (confidence if lvl == level else share) for lvl in levels}
    legend = {str(lvl): UPDATE_CRITERIA[lvl] for lvl in levels}
    return {"type": "score", "score": float(level), "legend": legend, "probabilities": probabilities, "confidence": confidence}


def area_answer(choice: str, confidence: float, options: Sequence[str]) -> dict[str, Any]:
    """Build a documented-shape choice answer over the given area options, plus none of these."""
    all_options = (*options, OPTION_NONE)
    others = [option for option in all_options if option != choice]
    remaining = max(0.0, 1.0 - confidence)
    share = remaining / len(others) if others else 0.0
    probabilities = {option: (confidence if option == choice else share) for option in all_options}
    return {"type": "choice", "choice": choice, "probabilities": probabilities, "confidence": confidence}


def critical_label_answer(choice: str, confidence: float) -> dict[str, Any]:
    """Build a documented-shape choice answer over the critical label recipe's own choices."""
    return area_answer(choice, confidence, CRITICAL_LABEL_CHOICES)


def hide_diagnostic_answer(choice: str, confidence: float) -> dict[str, Any]:
    """Build a documented-shape choice answer over the diagnostic sensor recipe's own choices."""
    return area_answer(choice, confidence, HIDE_DIAGNOSTIC_CHOICES)


def recorder_churn_answer(choice: str, confidence: float) -> dict[str, Any]:
    """Build a documented-shape choice answer over the recorder suggestions recipe's own choices."""
    return area_answer(choice, confidence, RECORDER_CHURN_CHOICES)


def register_jev_responses(aioclient_mock: AiohttpClientMocker, responses: list[Any]) -> None:
    """Queue a sequence of responses for POSTs to API_URL, in order, one per call.

    Each item is either a JSON body (200) or an (status, body) pair.
    """
    queue = [item if isinstance(item, tuple) else (200, item) for item in responses]
    registered = len(queue)

    async def _side_effect(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        """Pop the next queued response, or fail loudly once the queue runs out."""
        if not queue:
            # Retries and reschedules can outrun the queue; say so here rather
            # than letting an IndexError surface from inside the mocker.
            raise AssertionError(f"the test registered {registered} API responses but a further call was made")
        status, body = queue.pop(0)
        return AiohttpClientMockResponse(method=method, url=url, status=status, json=body)

    aioclient_mock.post(API_URL, side_effect=_side_effect)


def register_jev_responses_by_question(aioclient_mock: AiohttpClientMocker, responses: dict[str, Any]) -> None:
    """Queue one response per request, routed by the first question id in its own payload.

    Two recipes' coordinators can each fire their first refresh concurrently,
    so the order their POSTs land in is not guaranteed; keying by question id
    removes that race instead of trusting call order. Each key is used at
    most once: an unknown or already-used question id fails loudly.
    Each value is either a JSON body (200) or an (status, body) pair.
    """
    remaining = {key: (value if isinstance(value, tuple) else (200, value)) for key, value in responses.items()}

    async def _side_effect(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        """Pop the response queued for this request's first question id, or fail loudly."""
        question_id = next(iter(data["questions"]))
        if question_id not in remaining:
            raise AssertionError(f"no queued response for question {question_id!r} (unknown or already used)")
        status, body = remaining.pop(question_id)
        return AiohttpClientMockResponse(method=method, url=url, status=status, json=body)

    aioclient_mock.post(API_URL, side_effect=_side_effect)


def register_jev_answers(aioclient_mock: AiohttpClientMocker, answers: dict[str, Any], input_tokens: int = 10) -> None:
    """Answer every POST with the entries of answers for its own questions, so a capped run's slices each get theirs.

    A question id missing from answers fails loudly.
    """

    async def _side_effect(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        """Build this request's response from its own question ids."""
        unknown = [question_id for question_id in data["questions"] if question_id not in answers]
        if unknown:
            raise AssertionError(f"no answer registered for questions {unknown!r}")
        own = {question_id: answers[question_id] for question_id in data["questions"]}
        return AiohttpClientMockResponse(method=method, url=url, status=200, json=api_response(own, input_tokens))

    aioclient_mock.post(API_URL, side_effect=_side_effect)


def assert_capped_run_fits(bodies: list[dict[str, Any]], list_key: str, subjects: int) -> float:
    """Assert subjects went out as ceil(subjects / cap) requests that each fit both token limits with headroom.

    Also asserts the requests' summed budget reservation fits the default daily
    budget, and returns the summed factored request estimate.
    """
    assert len(bodies) == math.ceil(subjects / SUBJECTS_PER_REQUEST)
    assert sum(len(body["questions"]) for body in bodies) == subjects
    assert sum(len(body["state"][list_key]) for body in bodies) == subjects
    total = 0.0
    for body in bodies:
        assert len(body["questions"]) <= SUBJECTS_PER_REQUEST
        factored_request = estimate_tokens(body) * SAFETY_FACTOR
        assert factored_request < REQUEST_TOKEN_LIMIT
        longest_question = max(estimate(question) for question in body["questions"].values())
        assert (estimate(body["state"]) + longest_question) * SAFETY_FACTOR < STATE_TOKEN_LIMIT
        total += factored_request
    assert sum(reservation(body) for body in bodies) < DEFAULT_DAILY_BUDGET
    return total


def posted_bodies(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    """Return every request body posted to API_URL, in call order."""
    return [data for _method, url, data, _headers in aioclient_mock.mock_calls if str(url) == API_URL]


def api_response(answers: dict[str, Any], input_tokens: int = 10) -> dict[str, Any]:
    """One API response body wrapping the given answers and reported usage."""
    return {
        "model": "jev-latest",
        "answers": answers,
        "usage": {"input_tokens": input_tokens, "output_tokens": 0},
    }


def health_item(entity_id: str, registry_id: str, unavailable_for: str = "1 to 6 days") -> Item:
    """One classified subject, as a recipe result carries it."""
    return {
        "entity_id": entity_id,
        "registry_id": registry_id,
        "restored": False,
        "confidence": 0.9,
        "unavailable_for": unavailable_for,
    }


def health_result(items: dict[str, list[Item]]) -> RecipeResult:
    """A recipe result holding just the given per-option items."""
    return {"last_run": "", "counts": {}, "items": items, "unsure": [], "last_payload": None}


def update_item(
    entity_id: str,
    registry_id: str,
    *,
    latest_version: str = "2.0.0",
    release_url: str | None = "https://example.com/release",
) -> Item:
    """One classified update subject, as a recipe result carries it."""
    return {
        "entity_id": entity_id,
        "registry_id": registry_id,
        "latest_version": latest_version,
        "release_url": release_url,
        "confidence": 0.9,
    }


def update_result(items: dict[str, list[Item]]) -> RecipeResult:
    """A recipe result holding just the given per-option items."""
    return {"last_run": "", "counts": {}, "items": items, "unsure": [], "last_payload": None}


def register_unavailable_entity(hass: HomeAssistant, unique_id: str = "unique_selectable") -> str:
    """Register one unavailable entity the health recipe can select, and return its id."""
    entry = er.async_get(hass).async_get_or_create("sensor", "test", unique_id)
    hass.states.async_set(entry.entity_id, STATE_UNAVAILABLE)
    return entry.entity_id


def register_pending_update(
    hass: HomeAssistant,
    unique_id: str = "unique_update",
    *,
    platform: str = "test",
    device_id: str | None = None,
    disabled_by: er.RegistryEntryDisabler | None = None,
    installed_version: str = "1.0.0",
    latest_version: str = "2.0.0",
    release_summary: str | None = "Bug fixes and performance improvements.",
    title: str | None = None,
    release_url: str | None = None,
    skipped_version: str | None = None,
) -> er.RegistryEntry:
    """Register one pending update entity the update recipe can select, with the given attributes."""
    entry = er.async_get(hass).async_get_or_create("update", platform, unique_id, device_id=device_id, disabled_by=disabled_by)
    hass.states.async_set(
        entry.entity_id,
        STATE_ON,
        {
            "installed_version": installed_version,
            "latest_version": latest_version,
            "release_summary": release_summary,
            "title": title,
            "release_url": release_url,
            "skipped_version": skipped_version,
        },
    )
    return entry


@dataclass
class FakeUpdateEntity:
    """A minimal stand-in for the real update platform entity the notes fetch looks up."""

    available: bool = True
    supported_features: UpdateEntityFeature = field(default_factory=lambda: UpdateEntityFeature.RELEASE_NOTES)
    notes: str | None = None
    raises: Exception | None = None
    hangs: bool = False
    fetches: int = 0

    async def async_release_notes(self) -> str | None:
        """Return the configured notes, raise the configured exception, or hang forever."""
        self.fetches += 1
        if self.hangs:
            await asyncio.Event().wait()
        if self.raises is not None:
            raise self.raises
        return self.notes


def install_update_entities(hass: HomeAssistant, entities: dict[str, FakeUpdateEntity]) -> None:
    """Install fake update platform entities for the release-notes fetch path to find.

    The update recipe looks entities up through hass.data[DATA_COMPONENT], the
    same in-process path HA's own websocket handler uses; standing up a full
    update platform just to exercise that lookup would be a much larger fixture
    for the same behavior.
    """
    hass.data[DATA_COMPONENT] = SimpleNamespace(get_entity=entities.get)


def find_recipe_sensor(hass: HomeAssistant, entry: MockConfigEntry, recipe_id: str) -> str | None:
    """This recipe's sensor entity id, or None when the recipe is switched off."""
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{recipe_id}")


def recipe_sensor_entity_id(hass: HomeAssistant, entry: MockConfigEntry, recipe_id: str) -> str:
    """This recipe's sensor entity id, for the tests where it must exist."""
    entity_id = find_recipe_sensor(hass, entry, recipe_id)
    assert entity_id is not None
    return entity_id


def find_triage_sensor(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    """The stuck integration check sensor's entity id, or None when the recipe is switched off."""
    return find_recipe_sensor(hass, entry, RECIPE_CONFIG_ENTRIES)


def triage_sensor_entity_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """The stuck integration check sensor's entity id, for the tests where it must exist."""
    entity_id = find_triage_sensor(hass, entry)
    assert entity_id is not None
    return entity_id


def find_triage_button(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    """The stuck integration check's Run button entity id, or None when the recipe is switched off."""
    return er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{RECIPE_CONFIG_ENTRIES}_run")


async def press_recipe_run(hass: HomeAssistant, entry: MockConfigEntry, recipe_id: str) -> None:
    """Press this recipe's Run button and let its background run finish."""
    entity_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{recipe_id}_run")
    assert entity_id is not None
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def press_triage_run(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Press the stuck integration check's Run button and let its background run finish."""
    await press_recipe_run(hass, entry, RECIPE_CONFIG_ENTRIES)


async def restart_config_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Unload, reload the issue registry from storage the way HA startup does, then set up again."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    registry = ir.async_get(hass)
    await flush_store(registry._store)
    await ir.async_load(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def confirm_suggestion_card(hass: HomeAssistant, issue_id: str) -> None:
    """Confirm any confirm/ignore suggestion card through Home Assistant's own repairs flow manager."""
    assert await async_setup_component(hass, "repairs", {})
    manager = repairs_flow_manager(hass)
    assert manager is not None
    result = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    assert result["type"] is FlowResultType.MENU
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "confirm"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def seed_device_class_card(
    hass: HomeAssistant, entry: MockConfigEntry, *, unit: str = "%", choice: str = "battery"
) -> tuple[er.RegistryEntry, str]:
    """Set up entry, register a sensor with unit, and raise its device class card suggesting choice.

    entry must not already be set up.
    """
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    sensor = register_unit_sensor(hass, "battery_pct", unit=unit, name="Battery")
    issue_id = f"{DEVICE_CLASS_ISSUE_PREFIX}{sensor.id}"
    sync_device_class_cards(hass, SafetyRules(None), [{"registry_id": sensor.id, "choice": choice}], {choice: choice.title()})
    return sensor, issue_id


async def setup_and_confirm_device_class(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entry: MockConfigEntry, sensor: er.RegistryEntry
) -> str:
    """Set up entry with a confident battery answer for sensor, confirm its card, and return the issue id."""
    register_jev_responses(aioclient_mock, [api_response({"s0": area_answer("battery", 0.9, BATTERY_CANDIDATES)})])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    issue_id = f"{DEVICE_CLASS_ISSUE_PREFIX}{sensor.id}"
    await confirm_suggestion_card(hass, issue_id)
    return issue_id


async def setup_and_confirm_hide(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entry: MockConfigEntry, *sensors: er.RegistryEntry
) -> list[str]:
    """Set up entry with a confident diagnostic answer for every sensor, confirm each card, and return the issue ids."""
    answers = {f"h{index}": hide_diagnostic_answer("diagnostic", 0.9) for index in range(len(sensors))}
    register_jev_answers(aioclient_mock, answers)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    issue_ids = [f"{HIDE_DIAGNOSTIC_ISSUE_PREFIX}{sensor.id}" for sensor in sensors]
    for issue_id in issue_ids:
        await confirm_suggestion_card(hass, issue_id)
    return issue_ids


def create_areas(hass: HomeAssistant, *names: str) -> dict[str, str]:
    """Create each named area and return its name mapped to its area id."""
    registry = ar.async_get(hass)
    return {name: registry.async_create(name).id for name in names}


@dataclass
class AreaEntitySpec:
    """One entity to attach to a test device, with just the fields the area recipe cares about."""

    domain: str
    device_class: str | None = None
    disabled_by: er.RegistryEntryDisabler | None = None
    area: str | None = None
    labels: frozenset[str] = frozenset()


def register_area_device(
    hass: HomeAssistant,
    unique: str,
    *,
    domain: str = "test",
    name: str | None = "Device",
    manufacturer: str | None = None,
    model: str | None = None,
    name_by_user: str | None = None,
    labels: frozenset[str] = frozenset(),
    area: str | None = None,
    disabled_by: dr.DeviceEntryDisabler | None = None,
    entry_type: dr.DeviceEntryType | None = None,
    entities: Sequence[AreaEntitySpec | str] = (),
) -> dr.DeviceEntry:
    """Register (or reuse) a device with the given fields and entities, for the area recipe to select.

    Each item in entities is either a bare domain string (a plain entity in
    that domain) or an AreaEntitySpec for one with its own device class,
    disabled state, area or labels.
    """
    config_entry = MockConfigEntry(domain=domain, unique_id=f"area_device_{domain}_{unique}")
    config_entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    # A falsy name at creation falls back to the config entry's own title
    # (device_registry.py's own documented behavior), so a genuinely nameless
    # device is created with a placeholder name, then nulled out explicitly.
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(domain, unique)},
        name=name or "unnamed",
        manufacturer=manufacturer,
        model=model,
        disabled_by=disabled_by,
        entry_type=entry_type,
    )
    if name is None:
        device_registry.async_update_device(device.id, name=None)
    if name_by_user is not None:
        device_registry.async_update_device(device.id, name_by_user=name_by_user)
    if labels:
        device_registry.async_update_device(device.id, labels=set(labels))
    if area is not None:
        device_registry.async_update_device(device.id, area_id=area)

    entity_registry = er.async_get(hass)
    for index, spec in enumerate(entities):
        item = spec if isinstance(spec, AreaEntitySpec) else AreaEntitySpec(domain=spec)
        entry = entity_registry.async_get_or_create(
            item.domain,
            domain,
            f"{unique}_{index}",
            device_id=device.id,
            disabled_by=item.disabled_by,
            original_device_class=item.device_class,
        )
        if item.labels:
            entity_registry.async_update_entity(entry.entity_id, labels=set(item.labels))
        if item.area is not None:
            # Home Assistant refuses an area of its own on an entity without a name of its own.
            entity_registry.async_update_entity(entry.entity_id, name="Placed", area_id=item.area)

    resolved = device_registry.async_get(device.id)
    assert resolved is not None
    return resolved


def register_unit_sensor(
    hass: HomeAssistant,
    unique: str,
    *,
    unit: str | None,
    name: str | None = "Sensor",
    platform: str = "test",
    domain: str = "sensor",
    device_class: str | None = None,
    original_device_class: str | None = None,
    entity_category: er.EntityCategory | None = None,
    disabled_by: er.RegistryEntryDisabler | None = None,
    labels: frozenset[str] = frozenset(),
    device_name: str | None = None,
    manufacturer: str | None = None,
    model: str | None = None,
    device_labels: frozenset[str] = frozenset(),
    hidden_by: er.RegistryEntryHider | None = None,
    state_class: str | None = None,
) -> er.RegistryEntry:
    """Register (or reuse) any entity (a sensor by default) with the given unit and fields.

    A device is created under its own config entry only when device_name,
    manufacturer or model is given; device_class and labels are set through a
    registry update after creation, since async_get_or_create has no
    device_class parameter of its own (only original_device_class).
    """
    device_id: str | None = None
    if device_name is not None or manufacturer is not None or model is not None:
        config_entry = MockConfigEntry(domain=platform, unique_id=f"device_class_device_{platform}_{unique}")
        config_entry.add_to_hass(hass)
        device_registry = dr.async_get(hass)
        # A falsy name at creation falls back to the config entry's own title
        # (device_registry.py's own documented behavior), so a genuinely
        # nameless device is created with a placeholder name, then nulled
        # out explicitly.
        device = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(platform, unique)},
            name=device_name or "unnamed",
            manufacturer=manufacturer,
            model=model,
        )
        if device_name is None:
            device_registry.async_update_device(device.id, name=None)
        if device_labels:
            device_registry.async_update_device(device.id, labels=set(device_labels))
        device_id = device.id

    entity_registry = er.async_get(hass)
    entry = entity_registry.async_get_or_create(
        domain,
        platform,
        unique,
        device_id=device_id,
        unit_of_measurement=unit,
        original_name=name,
        original_device_class=original_device_class,
        entity_category=entity_category,
        disabled_by=disabled_by,
        hidden_by=hidden_by,
        # Omitted when None, so a reused entity keeps its own capabilities.
        **({"capabilities": {"state_class": state_class}} if state_class is not None else {}),
    )
    if device_class is not None:
        entity_registry.async_update_entity(entry.entity_id, device_class=device_class)
    if labels:
        entity_registry.async_update_entity(entry.entity_id, labels=set(labels))

    resolved = entity_registry.async_get(entry.entity_id)
    assert resolved is not None
    return resolved


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """A Gut Check config entry with a test API key."""
    return MockConfigEntry(domain=DOMAIN, data={CONF_API_KEY: "test-key"})


@pytest.fixture
def device_class_entry() -> MockConfigEntry:
    """A Gut Check config entry with only device class suggestions switched on.

    Health, updates and areas are switched off, so every POST in a test using
    this fixture is this recipe's own.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key"},
        options={
            CONF_HEALTH_ENABLED: False,
            CONF_UPDATES_ENABLED: False,
            CONF_AREAS_ENABLED: False,
            CONF_DEVICE_CLASS_ENABLED: True,
        },
    )


@pytest.fixture
def triage_entry() -> MockConfigEntry:
    """A Gut Check config entry with only the stuck integration check switched on.

    Health, updates, areas and device class are switched off, so every POST
    in a test using this fixture is this recipe's own.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key"},
        options={
            CONF_HEALTH_ENABLED: False,
            CONF_UPDATES_ENABLED: False,
            CONF_AREAS_ENABLED: False,
            CONF_DEVICE_CLASS_ENABLED: False,
            CONF_CONFIG_ENTRIES_ENABLED: True,
        },
    )


@pytest.fixture
def critical_label_entry() -> MockConfigEntry:
    """A Gut Check config entry with only critical label suggestions switched on, and a critical label configured.

    Every other recipe is switched off, so every POST in a test using this
    fixture is this recipe's own. Tests create the matching label
    (lr.async_get(hass).async_create("Critical")) themselves, whose label id
    is "critical".
    """
    return MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key"},
        options={
            CONF_HEALTH_ENABLED: False,
            CONF_UPDATES_ENABLED: False,
            CONF_AREAS_ENABLED: False,
            CONF_DEVICE_CLASS_ENABLED: False,
            CONF_CONFIG_ENTRIES_ENABLED: False,
            CONF_CRITICAL_LABEL_ENABLED: True,
            CONF_CRITICAL_LABEL: "critical",
        },
    )


@pytest.fixture
def critical_label(hass: HomeAssistant) -> None:
    """Create the "critical" label, since Home Assistant 2026.12 rejects assigning one that does not exist."""
    lr.async_get(hass).async_create("critical")


@pytest.fixture
def failing_entry(hass: HomeAssistant):
    """Factory building a MockConfigEntry that Home Assistant's own setup code puts into setup_retry or setup_error.

    Each call mocks a fresh integration and config flow for the given domain,
    so domains in tests stay distinct (for example cloud_login, retry_hub,
    gone_service) and never gutcheck.
    """
    stack = ExitStack()

    async def _factory(
        domain: str,
        *outcomes: Exception | None,
        title: str,
        entry_id: str,
        reauth: bool = False,
        data: dict[str, Any] | None = None,
        setup: bool = True,
    ) -> MockConfigEntry:
        """Build and, unless setup is False, set up one config entry Home Assistant's own code drives."""
        remaining = list(outcomes)

        async def _async_setup_entry(_hass: HomeAssistant, _entry: ConfigEntry) -> bool:
            """Raise the next queued outcome, or succeed; the last outcome repeats once the queue is spent."""
            outcome = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            if outcome is None:
                return True
            raise outcome

        async def _async_unload_entry(_hass: HomeAssistant, _entry: ConfigEntry) -> bool:
            """Always succeed."""
            return True

        mock_integration(
            hass,
            MockModule(domain=domain, async_setup_entry=_async_setup_entry, async_unload_entry=_async_unload_entry),
            # Home Assistant 2026.12 rejects a boolean result from a built-in integration.
            built_in=False,
        )
        mock_platform(hass, f"{domain}.config_flow", None)

        handler: type[ConfigFlow]
        if reauth:

            class _ReauthConfigFlow(ConfigFlow):
                """A config flow whose reauth step really shows a form, so HA starts a genuine reauth."""

                VERSION = 1

                async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
                    """Never reached in these tests."""
                    return self.async_abort(reason="not_implemented")

                async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
                    """Go straight to reauth_confirm."""
                    return await self.async_step_reauth_confirm()

                async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
                    """Show a form, so the flow stays active until answered."""
                    return self.async_show_form(step_id="reauth_confirm")

            handler = _ReauthConfigFlow
        else:

            class _PlainConfigFlow(ConfigFlow):
                """A config flow with no reauth step."""

                VERSION = 1

                async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
                    """Never reached in these tests."""
                    return self.async_abort(reason="not_implemented")

            handler = _PlainConfigFlow

        stack.enter_context(mock_config_flow(domain, handler))

        entry = MockConfigEntry(domain=domain, title=title, entry_id=entry_id, data=data or {})
        entry.add_to_hass(hass)
        if setup:
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
        return entry

    yield _factory
    stack.close()


@pytest.fixture
def hide_diagnostic_entry() -> MockConfigEntry:
    """A Gut Check config entry with only diagnostic sensor suggestions switched on.

    Every other recipe is switched off, so every POST in a test using this
    fixture is this recipe's own.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key"},
        options={
            CONF_HEALTH_ENABLED: False,
            CONF_UPDATES_ENABLED: False,
            CONF_AREAS_ENABLED: False,
            CONF_DEVICE_CLASS_ENABLED: False,
            CONF_CONFIG_ENTRIES_ENABLED: False,
            CONF_CRITICAL_LABEL_ENABLED: False,
            CONF_HIDE_DIAGNOSTIC_ENABLED: True,
            CONF_RECORDER_CHURN_ENABLED: False,
        },
    )


@pytest.fixture
def recorder_churn_entry() -> MockConfigEntry:
    """A Gut Check config entry with only recorder suggestions switched on.

    Every other recipe is switched off, so every POST in a test using this
    fixture is this recipe's own.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "test-key"},
        options={
            CONF_HEALTH_ENABLED: False,
            CONF_UPDATES_ENABLED: False,
            CONF_AREAS_ENABLED: False,
            CONF_DEVICE_CLASS_ENABLED: False,
            CONF_CONFIG_ENTRIES_ENABLED: False,
            CONF_CRITICAL_LABEL_ENABLED: False,
            CONF_HIDE_DIAGNOSTIC_ENABLED: False,
            CONF_RECORDER_CHURN_ENABLED: True,
        },
    )
