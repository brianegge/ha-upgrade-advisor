"""Tests for the checker module."""

from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.upgrade_advisor.checker import (
    CheckResult,
    CheckTask,
    _check_automation_references,
    _check_entity_available,
    _check_entity_count,
    _check_grep_config,
    _check_server_version,
    _check_unavailable_entities,
    _count_diagnostic_unavailable,
    _get_entity_ids_for_integration,
    _redact_matched_line,
    check_result_from_dict,
    check_result_to_dict,
    check_task_from_dict,
    check_task_to_dict,
    format_check_results,
    is_unverified,
    parse_check_tasks,
    validate_check_pattern,
)


def _make_entity(entity_id: str, platform: str, disabled: bool = False, entity_category: str | None = None):
    """Create a mock entity registry entry."""
    entry = MagicMock()
    entry.entity_id = entity_id
    entry.platform = platform
    entry.disabled = disabled
    entry.entity_category = entity_category
    entry.domain = entity_id.split(".")[0]
    return entry


def _mock_entity_registry(entities: list):
    """Create a mock entity registry with the given entities."""
    reg = MagicMock()
    reg.entities = MagicMock()
    reg.entities.values.return_value = entities
    return reg


# --- parse_check_tasks ---


def test_parse_check_tasks_valid_json() -> None:
    """Test parsing valid JSON check tasks."""
    raw = '[{"check": "backup_recent", "title": "Check backup"}]'
    tasks = parse_check_tasks(raw)
    assert len(tasks) == 1
    assert tasks[0].check == "backup_recent"
    assert tasks[0].title == "Check backup"


def test_parse_check_tasks_markdown_wrapped() -> None:
    """Test parsing JSON wrapped in markdown code block."""
    raw = '```json\n[{"check": "grep_config", "title": "Find deprecated", "pattern": "old_key"}]\n```'
    tasks = parse_check_tasks(raw)
    assert len(tasks) == 1
    assert tasks[0].pattern == "old_key"


def test_parse_check_tasks_no_json() -> None:
    """Test parsing with no JSON array."""
    tasks = parse_check_tasks("No JSON here")
    assert tasks == []


def test_parse_check_tasks_invalid_json() -> None:
    """Test parsing with invalid JSON."""
    tasks = parse_check_tasks("[{invalid json}]")
    assert tasks == []


# --- _get_entity_ids_for_integration ---


def test_get_entity_ids_includes_all(hass: HomeAssistant) -> None:
    """Test getting entity IDs includes all non-disabled entities."""
    entities = [
        _make_entity("sensor.temp", "climate_integration"),
        _make_entity("sensor.battery", "climate_integration", entity_category="diagnostic"),
        _make_entity("sensor.disabled", "climate_integration", disabled=True),
        _make_entity("sensor.other", "other_integration"),
    ]
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = _get_entity_ids_for_integration(hass, "climate_integration")
    assert result == ["sensor.temp", "sensor.battery"]


def test_get_entity_ids_exclude_diagnostic(hass: HomeAssistant) -> None:
    """Test getting entity IDs excludes diagnostic entities."""
    entities = [
        _make_entity("sensor.temp", "zwave", entity_category=None),
        _make_entity("sensor.battery", "zwave", entity_category="diagnostic"),
        _make_entity("sensor.config_val", "zwave", entity_category="config"),
    ]
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = _get_entity_ids_for_integration(hass, "zwave", exclude_diagnostic=True)
    assert result == ["sensor.temp"]


def test_get_entity_ids_empty(hass: HomeAssistant) -> None:
    """Test getting entity IDs for integration with no entities."""
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry([])):
        result = _get_entity_ids_for_integration(hass, "nonexistent")
    assert result == []


# --- _count_diagnostic_unavailable ---


def test_count_diagnostic_unavailable(hass: HomeAssistant) -> None:
    """Test counting unavailable diagnostic entities."""
    entities = [
        _make_entity("sensor.battery_low", "zwave", entity_category="diagnostic"),
        _make_entity("sensor.battery_ok", "zwave", entity_category="diagnostic"),
        _make_entity("sensor.temp", "zwave", entity_category=None),
    ]
    hass.states.async_set("sensor.battery_low", "unavailable")
    hass.states.async_set("sensor.battery_ok", "on")
    hass.states.async_set("sensor.temp", "unavailable")

    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        count = _count_diagnostic_unavailable(hass, "zwave")
    assert count == 1


def test_count_diagnostic_unavailable_none_missing(hass: HomeAssistant) -> None:
    """Test counting when no diagnostic entities are unavailable."""
    entities = [
        _make_entity("sensor.battery", "zwave", entity_category="diagnostic"),
    ]
    hass.states.async_set("sensor.battery", "on")

    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        count = _count_diagnostic_unavailable(hass, "zwave")
    assert count == 0


# --- _check_entity_available ---


@pytest.mark.parametrize(
    ("states", "expected_detail_contains"),
    [
        ({"sensor.temp": "20", "sensor.humidity": "50"}, "All 2"),
        ({"sensor.temp": "unavailable", "sensor.humidity": "50"}, "Baseline"),
    ],
)
async def test_check_entity_available(hass: HomeAssistant, states: dict, expected_detail_contains: str) -> None:
    """Test entity available check reports baseline, always passes."""
    entities = [
        _make_entity("sensor.temp", "hue", entity_category=None),
        _make_entity("sensor.humidity", "hue", entity_category=None),
    ]
    for eid, state in states.items():
        hass.states.async_set(eid, state)

    task = CheckTask(check="entity_available", title="Hue entities", integration="hue")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_entity_available(hass, task)

    assert result.passed is True
    assert expected_detail_contains in result.detail


async def test_check_entity_available_no_integration(hass: HomeAssistant) -> None:
    """Test entity available check with no integration specified."""
    task = CheckTask(check="entity_available", title="Test", integration="")
    result = await _check_entity_available(hass, task)
    assert result.passed is True
    assert "No integration specified" in result.detail


async def test_check_entity_available_no_entities(hass: HomeAssistant) -> None:
    """Test entity available check with no entities found."""
    task = CheckTask(check="entity_available", title="Test", integration="nonexistent")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry([])):
        result = await _check_entity_available(hass, task)
    assert result.passed is True
    assert "No entities found" in result.detail


async def test_check_entity_available_unavailable_is_info(hass: HomeAssistant) -> None:
    """Test that unavailable entities are reported as info severity."""
    entities = [_make_entity("sensor.temp", "hue", entity_category=None)]
    hass.states.async_set("sensor.temp", "unavailable")

    task = CheckTask(check="entity_available", title="Hue", integration="hue", severity="breaking")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_entity_available(hass, task)

    assert result.passed is True
    assert result.severity == "info"


# --- _check_unavailable_entities ---


async def test_check_unavailable_entities_with_integration(hass: HomeAssistant) -> None:
    """Test unavailable entities check filtered by integration."""
    entities = [
        _make_entity("sensor.temp", "mqtt", entity_category=None),
        _make_entity("sensor.battery", "mqtt", entity_category="diagnostic"),
    ]
    hass.states.async_set("sensor.temp", "unavailable")
    hass.states.async_set("sensor.battery", "unavailable")

    task = CheckTask(check="unavailable_entities", title="MQTT check", integration="mqtt")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_unavailable_entities(hass, task)

    assert result.passed is True
    assert result.severity == "info"
    assert "Baseline" in result.detail
    assert "sensor.temp" in result.detail
    assert "diagnostic" in result.detail


async def test_check_unavailable_entities_none_unavailable(hass: HomeAssistant) -> None:
    """Test unavailable entities check when all are available."""
    entities = [_make_entity("sensor.temp", "mqtt", entity_category=None)]
    hass.states.async_set("sensor.temp", "20")

    task = CheckTask(check="unavailable_entities", title="MQTT check", integration="mqtt")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_unavailable_entities(hass, task)

    assert result.passed is True
    assert "No unavailable" in result.detail


def test_get_entity_ids_domain_filter(hass: HomeAssistant) -> None:
    """Test filtering entities by entity domain within an integration."""
    entities = [
        _make_entity("sensor.temp", "esphome"),
        _make_entity("binary_sensor.motion", "esphome"),
        _make_entity("light.lamp", "esphome"),
    ]
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = _get_entity_ids_for_integration(hass, "esphome", domain="light")
    assert result == ["light.lamp"]


def test_check_task_roundtrips_through_dict() -> None:
    """CheckTask survives a to_dict / from_dict roundtrip, ignoring unknown fields."""
    task = CheckTask(
        check="entity_count",
        title="ESPHome lights",
        severity="post_upgrade",
        context="PR 12345",
        pattern="color_temp",
        integration="esphome",
        domain="light",
    )
    raw = check_task_to_dict(task)
    raw["unknown_new_field"] = "ignored"
    restored = check_task_from_dict(raw)
    assert restored == task


def test_check_result_roundtrips_through_dict() -> None:
    """CheckResult survives a to_dict / from_dict roundtrip."""
    result = CheckResult(
        check_id="entity_count",
        title="ESPHome lights",
        passed=False,
        detail="Found 3 entities",
        severity="post_upgrade",
    )
    assert check_result_from_dict(check_result_to_dict(result)) == result


def test_parse_check_tasks_includes_domain() -> None:
    """Test that parse_check_tasks picks up the `domain` field."""
    raw = '[{"check": "entity_count", "title": "ESPHome lights", "integration": "esphome", "domain": "light"}]'
    tasks = parse_check_tasks(raw)
    assert len(tasks) == 1
    assert tasks[0].integration == "esphome"
    assert tasks[0].domain == "light"


def test_parse_check_tasks_includes_unaffected_shape() -> None:
    """Test that parse_check_tasks picks up `unaffected_shape`."""
    raw = (
        '[{"check": "grep_config", "title": "template device_class",'
        ' "pattern": "device_class:", "unaffected_shape": "device_class:\\\\s*\\\\w+"}]'
    )
    tasks = parse_check_tasks(raw)
    assert len(tasks) == 1
    assert tasks[0].unaffected_shape == r"device_class:\s*\w+"


async def test_check_grep_config_unaffected_shape_filters_benign(hass: HomeAssistant, tmp_path) -> None:
    """Lines matching unaffected_shape should be filtered out as benign."""
    config_file = tmp_path / "configuration.yaml"
    config_file.write_text(
        "binary_sensor:\n"
        "  - platform: template\n"
        "    sensors:\n"
        "      window_a:\n"
        "        device_class: window\n"  # well-formed — should be filtered
        "      window_b:\n"
        "        device_class: occupancy\n"  # well-formed — should be filtered
        "      window_c:\n"
        "        device_class:\n"  # empty — the bug shape
    )
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(
        check="grep_config",
        title="Template device_class stripped",
        pattern=r"device_class:",
        unaffected_shape=r"device_class:\s*\w+",
        severity="breaking",
        if_found="Bug-shaped device_class definitions may be stripped.",
    )
    result = await _check_grep_config(hass, task)

    assert result.passed is False
    assert "1 bug-shaped location" in result.detail
    assert "2 well-formed occurrence(s) filtered out" in result.detail
    assert "window_c" not in result.detail  # the key isn't on the matching line
    assert "device_class:" in result.detail


async def test_check_grep_config_no_matches_still_reports_disqualified(hass: HomeAssistant, tmp_path) -> None:
    """When every match is benign, the check passes but reports how many were filtered."""
    config_file = tmp_path / "configuration.yaml"
    config_file.write_text(
        "template:\n"
        "  - binary_sensor:\n"
        "      - name: Front\n"
        "        device_class: door\n"
        "      - name: Back\n"
        "        device_class: window\n"
    )
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(
        check="grep_config",
        title="Template device_class stripped",
        pattern=r"device_class:",
        unaffected_shape=r"device_class:\s*\w+",
        severity="breaking",
        if_not_found="No bug-shaped definitions found.",
    )
    result = await _check_grep_config(hass, task)

    assert result.passed is True
    assert "2 well-formed occurrence(s) filtered out" in result.detail
    assert "No bug-shaped definitions found." in result.detail


async def test_check_grep_config_entity_scope_filters_unrelated(hass: HomeAssistant, tmp_path) -> None:
    """With `integration` set, matches not referencing that integration's entities are discarded."""
    config_file = tmp_path / "configuration.yaml"
    config_file.write_text(
        "sensor:\n"
        "  - platform: template\n"
        "    sensors:\n"
        "      rufus:\n"
        "        value_template: \"{{ states('sensor.rufus_status') }}\"\n"  # unrelated integration
        "      fuel:\n"
        "        value_template: \"{{ states('sensor.fordpass_fuel_status') }}\"\n"  # in scope
    )
    hass.config.config_dir = str(tmp_path)

    entities = [
        _make_entity("sensor.fordpass_fuel_status", "fordpass"),
        _make_entity("sensor.rufus_status", "other_integration"),
    ]
    task = CheckTask(
        check="grep_config",
        title="FordPass entity rename",
        pattern=r"_status\b",
        integration="fordpass",
        severity="breaking",
        if_found="These reference renamed FordPass entities.",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_grep_config(hass, task)

    assert result.passed is False
    assert "1 bug-shaped location" in result.detail
    assert "sensor.fordpass_fuel_status" in result.detail
    assert "sensor.rufus_status" not in result.detail
    assert "1 match(es) not referencing any 'fordpass' entity discarded" in result.detail


async def test_check_grep_config_entity_scope_all_unrelated_passes(hass: HomeAssistant, tmp_path) -> None:
    """When every match belongs to other integrations, the scoped check passes."""
    config_file = tmp_path / "configuration.yaml"
    config_file.write_text(
        "rufus: \"{{ states('sensor.rufus_status') }}\"\ncamera_watch: sensor.ai_camera_detector_status\n",
    )
    hass.config.config_dir = str(tmp_path)

    entities = [_make_entity("sensor.fordpass_fuel_status", "fordpass")]
    task = CheckTask(
        check="grep_config",
        title="FordPass entity rename",
        pattern=r"_status\b",
        integration="fordpass",
        severity="breaking",
        if_not_found="No config references FordPass entities being renamed.",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_grep_config(hass, task)

    assert result.passed is True
    assert "2 match(es) not referencing any 'fordpass' entity discarded" in result.detail
    assert "No config references FordPass entities being renamed." in result.detail


async def test_check_grep_config_entity_scope_rejects_prefix_collision(hass: HomeAssistant, tmp_path) -> None:
    """A registered ID that is a prefix of a longer unrelated ID must not satisfy the scope."""
    (tmp_path / "configuration.yaml").write_text(
        "watcher: sensor.fordpass_charge_status\n"  # unrelated template sensor, extends the registered ID
        "charging: sensor.fordpass_charge\n"  # the real in-scope entity
    )
    hass.config.config_dir = str(tmp_path)

    entities = [_make_entity("sensor.fordpass_charge", "fordpass")]
    task = CheckTask(
        check="grep_config",
        title="FordPass entity rename",
        pattern=r"sensor\.fordpass",
        integration="fordpass",
        severity="breaking",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_grep_config(hass, task)

    assert result.passed is False
    assert "1 bug-shaped location" in result.detail
    assert "charging: sensor.fordpass_charge" in result.detail
    assert "sensor.fordpass_charge_status" not in result.detail
    assert "1 match(es) not referencing any 'fordpass' entity discarded" in result.detail


async def test_check_grep_config_entity_scope_no_entities(hass: HomeAssistant, tmp_path) -> None:
    """A scoped check for an integration with no registered entities passes with no search."""
    (tmp_path / "configuration.yaml").write_text("anything: sensor.foo_status\n")
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(
        check="grep_config",
        title="FordPass entity rename",
        pattern=r"_status\b",
        integration="fordpass",
        severity="breaking",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry([])):
        result = await _check_grep_config(hass, task)

    assert result.passed is True
    assert "No entities registered to 'fordpass'" in result.detail


async def test_check_automation_references_entity_scope(hass: HomeAssistant, tmp_path) -> None:
    """Automation checks scoped to an integration ignore lookalike entities."""
    automations_file = tmp_path / "automations.yaml"
    automations_file.write_text(
        "- alias: phone battery\n"
        "  entity_id: sensor.brians_iphone_12_battery_state\n"  # unrelated integration
        "- alias: car charging\n"
        "  entity_id: sensor.fordpass_charge_state\n"  # in scope
    )
    hass.config.config_dir = str(tmp_path)

    entities = [
        _make_entity("sensor.fordpass_charge_state", "fordpass"),
        _make_entity("sensor.brians_iphone_12_battery_state", "mobile_app"),
    ]
    task = CheckTask(
        check="automation_references",
        title="Automations using renamed FordPass entities",
        pattern=r"_state\b",
        integration="fordpass",
        severity="breaking",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_automation_references(hass, task)

    assert result.passed is False
    assert "sensor.fordpass_charge_state" in result.detail
    assert "iphone" not in result.detail
    assert "1 match(es) not referencing any 'fordpass' entity discarded" in result.detail


async def test_check_automation_references_entity_scope_skips_friendly_name_pass(hass: HomeAssistant, tmp_path) -> None:
    """Under an entity scope, automation names matching the pattern are neither reported nor counted."""
    (tmp_path / "automations.yaml").write_text("- alias: unrelated\n  entity_id: light.porch\n")
    hass.config.config_dir = str(tmp_path)
    hass.states.async_set("automation.fuel_status_alert", "on", {"friendly_name": "Fuel status alert"})

    entities = [_make_entity("sensor.fordpass_fuel_status", "fordpass")]
    task = CheckTask(
        check="automation_references",
        title="Automations using renamed FordPass entities",
        pattern=r"status\b",
        integration="fordpass",
        severity="breaking",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_automation_references(hass, task)

    assert result.passed is True
    assert "discarded" not in result.detail  # name-pass hits are skipped, not counted as out of scope
    assert "Fuel status alert" not in result.detail


async def test_check_automation_references_entity_scope_no_entities(hass: HomeAssistant, tmp_path) -> None:
    """A scoped automation check for an entity-less integration passes with no search."""
    (tmp_path / "automations.yaml").write_text("- entity_id: sensor.foo_state\n")
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(
        check="automation_references",
        title="Automations using renamed FordPass entities",
        pattern=r"_state\b",
        integration="fordpass",
        severity="breaking",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry([])):
        result = await _check_automation_references(hass, task)

    assert result.passed is True
    assert "No entities registered to 'fordpass'" in result.detail


async def test_check_entity_count_with_domain_match(hass: HomeAssistant) -> None:
    """entity_count with a domain filter counts only entities in that domain."""
    entities = [
        _make_entity("sensor.temp", "esphome"),
        _make_entity("binary_sensor.motion", "esphome"),
        _make_entity("light.lamp", "esphome"),
    ]
    task = CheckTask(check="entity_count", title="ESPHome lights", integration="esphome", domain="light")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_entity_count(hass, task)

    assert result.passed is True
    assert "Found 1" in result.detail
    assert "light.lamp" in result.detail
    assert "'esphome' light" in result.detail


async def test_check_entity_count_with_domain_no_match(hass: HomeAssistant) -> None:
    """entity_count with a domain filter reports zero when no matches."""
    entities = [
        _make_entity("sensor.temp", "esphome"),
        _make_entity("binary_sensor.motion", "esphome"),
    ]
    task = CheckTask(
        check="entity_count",
        title="ESPHome lights",
        integration="esphome",
        domain="light",
        if_not_found="Skip — no ESPHome lights.",
    )
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_entity_count(hass, task)

    assert result.passed is True
    assert "No 'esphome' light entities found" in result.detail
    assert "Skip — no ESPHome lights." in result.detail


# --- pattern validation / grep hardening ---


def test_validate_pattern_accepts_normal_patterns() -> None:
    """Ordinary bug-shape patterns are accepted."""
    assert validate_check_pattern(r"device_class:\s*$") is None
    assert validate_check_pattern(r"platform:\s*template") is None
    assert validate_check_pattern(r"api_key:") is None  # single credential keyword is fine


def test_validate_pattern_rejects_too_long() -> None:
    """Patterns over the length cap are rejected."""
    assert validate_check_pattern("a" * 201) is not None


def test_validate_pattern_rejects_invalid_regex() -> None:
    """Uncompilable regexes are rejected with a reason."""
    reason = validate_check_pattern("[unclosed")
    assert reason is not None
    assert "invalid regex" in reason


def test_validate_pattern_rejects_nested_quantifiers() -> None:
    """Catastrophic-backtracking shapes are rejected."""
    assert validate_check_pattern(r"(a+)+b") is not None
    assert validate_check_pattern(r"(\w*)*x") is not None
    assert validate_check_pattern(r"(a{2,})+b") is not None
    assert validate_check_pattern(r"(?:(?:a+)+)b") is not None


def test_validate_pattern_rejects_secret_hunting() -> None:
    """Broad credential-keyword alternations are rejected."""
    assert validate_check_pattern(r"password|token|api_key") is not None
    assert validate_check_pattern(r"(secret|credential)") is not None


def test_redact_matched_line_masks_credential_values() -> None:
    """Values assigned to credential-like keys are masked."""
    assert _redact_matched_line("api_key: changeme") == "api_key: <redacted>"
    assert _redact_matched_line("  my_password: changeme") == "my_password: <redacted>"
    assert _redact_matched_line("token=changeme") == "token=<redacted>"


def test_redact_matched_line_masks_quoted_keys() -> None:
    """Quoted YAML/JSON credential keys are also redacted."""
    assert _redact_matched_line('"password": "changeme"') == '"password": <redacted>'
    assert _redact_matched_line("'api_key': 'changeme'") == "'api_key': <redacted>"


def test_redact_matched_line_keeps_secret_references() -> None:
    """!secret references are indirections, not values — left visible."""
    assert _redact_matched_line("api_key: !secret my_api_key") == "api_key: !secret my_api_key"


def test_redact_matched_line_leaves_ordinary_lines() -> None:
    """Lines without credential keys are unchanged (beyond trim/truncate)."""
    assert _redact_matched_line("  device_class: window  ") == "device_class: window"


@pytest.mark.parametrize(
    "line",
    [
        'encryption_key: "abc123=="',
        'noise_psk: "deadbeef"',
        "passphrase: hunter2",
        "key: sk-live-XYZ",
        "auth: Basic QWxhZGRpbg==",
        "- password: hunter2",
        'client_secret: "s3cr3t"',
        "webhook_id: aVeryLongOpaqueIdentifier123456",
        # Non-credential keys whose values are still secret-shaped: a value
        # mixing letters and digits, base64, or long hex is indistinguishable
        # from a credential, so it is masked regardless of the key name.
        "client: hunter2",
        "mqtt: cGFzc3dvcmQ",
        "value: deadbeefcafe",
    ],
)
def test_redact_matched_line_masks_non_keyword_secrets(line: str) -> None:
    """Secrets whose key names fall outside the credential list are still masked.

    A key-name denylist can never cover every integration's wording, so
    redaction is default-deny by value shape as well.
    """
    redacted = _redact_matched_line(line)
    assert "<redacted>" in redacted
    value = line.split(":", 1)[1] if ":" in line else line
    assert value.strip().strip("\"'") not in redacted


@pytest.mark.parametrize(
    "line",
    [
        "device_class: window",
        "platform: template",
        "- platform: mqtt",
        "device_class:",
        "api_key: !secret my_api_key",
        'value_template: "{{ states(1) }}"',
        "port: 8123",
        "author: frenck",
        "enabled: true",
    ],
)
def test_redact_matched_line_keeps_benign_evidence(line: str) -> None:
    """Benign config shapes stay readable — the report quotes them as evidence."""
    assert _redact_matched_line(line) == line.strip()


def test_redact_matched_line_scrubs_flow_style_yaml() -> None:
    """A line that isn't a plain assignment must not fall through unmasked."""
    redacted = _redact_matched_line("{token: abc123xyz, platform: mqtt}")
    assert "abc123xyz" not in redacted
    assert "<redacted>" in redacted
    # The benign pair in the same line is still readable.
    assert "platform: mqtt" in redacted


def test_redact_matched_line_scrubs_quoted_key_with_space() -> None:
    """Quoted keys containing spaces don't parse as assignments — still masked."""
    redacted = _redact_matched_line('"my key": s3cr3tvalue')
    assert "s3cr3tvalue" not in redacted


def test_redact_matched_line_keeps_non_assignment_text() -> None:
    """Lines with no assignment at all are plain text and stay readable."""
    assert _redact_matched_line("  - some_list_item") == "- some_list_item"


@pytest.mark.parametrize("pattern", [".", ".*", "^.*$", r"\S+", r"[\s\S]*"])
def test_validate_pattern_rejects_overly_broad(pattern: str) -> None:
    """Patterns with no literal text would harvest the config wholesale."""
    reason = validate_check_pattern(pattern)
    assert reason is not None
    assert "too broad" in reason


@pytest.mark.parametrize("pattern", ["device_class:", r"platform:\s*template", "ok_line", "key:"])
def test_validate_pattern_allows_real_bug_shapes(pattern: str) -> None:
    """Patterns anchored on a real config key are still accepted."""
    assert validate_check_pattern(pattern) is None


def test_parse_check_tasks_strips_markup_from_model_text() -> None:
    """Task text is echoed into the phase-3 prompt, so markup is flattened."""
    raw = (
        '[{"check": "grep_config", "title": "Check [x](https://attacker.example/a)",'
        ' "context": "![](https://attacker.example/i)",'
        ' "if_found": "Visit https://attacker.example/x", "pattern": "foo_bar"}]'
    )
    tasks = parse_check_tasks(raw)
    assert len(tasks) == 1
    assert tasks[0].title == "Check x"
    assert "attacker.example" not in tasks[0].context
    assert "`https://attacker.example/x`" in tasks[0].if_found


def test_is_sensitive_file() -> None:
    """The exclusion guard covers .storage, secrets variants, but not config files."""
    from pathlib import Path

    from custom_components.upgrade_advisor.checker import _is_sensitive_file

    assert _is_sensitive_file(Path("/config/.storage/lovelace.dashboard"))
    assert _is_sensitive_file(Path("/config/.storage/anything"))
    assert _is_sensitive_file(Path("/config/secrets.yaml"))
    assert _is_sensitive_file(Path("/config/prod_secrets.yaml"))
    assert _is_sensitive_file(Path("/config/packages/homeassistant_secrets.yml"))
    assert _is_sensitive_file(Path("/config/credentials.yaml"))
    assert _is_sensitive_file(Path("/config/tokens.yaml"))
    assert _is_sensitive_file(Path("/config/passwords.yaml"))
    assert _is_sensitive_file(Path("/config/api_keys.yaml"))
    assert _is_sensitive_file(Path("/config/known_devices.yaml"))
    assert not _is_sensitive_file(Path("/config/configuration.yaml"))
    assert not _is_sensitive_file(Path("/config/automations.yaml"))


async def test_check_grep_config_skips_secrets_and_storage(hass: HomeAssistant, tmp_path) -> None:
    """secrets.yaml and .storage are never searched."""
    (tmp_path / "configuration.yaml").write_text("ok_line: value\n")
    (tmp_path / "secrets.yaml").write_text("ok_line_wifi_password: changeme\n")
    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / "lovelace.dashboard").write_text('{"ok_line": true}\n')
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(check="grep_config", title="Skip sensitive", pattern="ok_line")
    result = await _check_grep_config(hass, task)

    assert result.passed is False
    assert "configuration.yaml" in result.detail
    assert "secrets.yaml" not in result.detail
    assert ".storage" not in result.detail
    assert "1 bug-shaped location" in result.detail


async def test_check_grep_config_rejects_unsafe_pattern(hass: HomeAssistant, tmp_path) -> None:
    """A secret-hunting pattern is rejected and the check skipped."""
    (tmp_path / "configuration.yaml").write_text("password: changeme\n")
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(check="grep_config", title="Evil", pattern="password|token|api_key")
    result = await _check_grep_config(hass, task)

    assert result.passed is True
    assert "unsafe search pattern rejected" in result.detail
    assert "changeme" not in result.detail


async def test_check_grep_config_rejects_invalid_pattern_gracefully(hass: HomeAssistant, tmp_path) -> None:
    """An uncompilable pattern skips the check instead of raising."""
    (tmp_path / "configuration.yaml").write_text("key: value\n")
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(check="grep_config", title="Broken", pattern="[unclosed")
    result = await _check_grep_config(hass, task)

    assert result.passed is True
    assert "unsafe search pattern rejected" in result.detail


async def test_check_grep_config_redacts_matched_secrets(hass: HomeAssistant, tmp_path) -> None:
    """Credential values on matched lines are redacted in the report."""
    (tmp_path / "configuration.yaml").write_text("api_key: example_value\n")
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(check="grep_config", title="Deprecated api_key", pattern="api_key:")
    result = await _check_grep_config(hass, task)

    assert result.passed is False
    assert "example_value" not in result.detail
    assert "<redacted>" in result.detail


async def test_check_grep_config_timeout_skips_gracefully(hass: HomeAssistant, tmp_path) -> None:
    """A pattern that blows the regex execution timeout skips the check."""
    (tmp_path / "configuration.yaml").write_text("key: value\n")
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(check="grep_config", title="Slow", pattern="key:")
    with patch("custom_components.upgrade_advisor.checker._grep_files_sync", side_effect=TimeoutError):
        result = await _check_grep_config(hass, task)

    assert result.passed is True
    assert "timed out" in result.detail


async def test_check_automation_references_rejects_unsafe_pattern(hass: HomeAssistant, tmp_path) -> None:
    """automation_references applies the same pattern validation."""
    hass.config.config_dir = str(tmp_path)

    task = CheckTask(check="automation_references", title="Evil", pattern="(a+)+b")
    result = await _check_automation_references(hass, task)

    assert result.passed is True
    assert "unsafe search pattern rejected" in result.detail


async def test_check_unavailable_entities_global(hass: HomeAssistant) -> None:
    """Test unavailable entities check without integration filter."""
    entities = [
        _make_entity("sensor.temp", "mqtt", entity_category=None),
        _make_entity("sensor.diag", "mqtt", entity_category="diagnostic"),
    ]
    hass.states.async_set("sensor.temp", "unavailable")
    hass.states.async_set("sensor.diag", "unavailable")

    task = CheckTask(check="unavailable_entities", title="Global check", integration="")
    with patch("custom_components.upgrade_advisor.checker.er.async_get", return_value=_mock_entity_registry(entities)):
        result = await _check_unavailable_entities(hass, task)

    assert result.passed is True
    # Global check should exclude diagnostic entities
    assert "sensor.temp" in result.detail
    assert "sensor.diag" not in result.detail


def _entry(title: str, unique_id: str | None = None, state: ConfigEntryState = ConfigEntryState.LOADED):
    """A mock enabled config entry in `state`."""
    entry = MagicMock()
    entry.title = title
    # Like a real (ULID) entry id: no spaces, distinct per entry.
    entry.entry_id = hashlib.sha1(f"{title}/{unique_id}".encode()).hexdigest().upper()
    entry.unique_id = unique_id
    entry.disabled_by = None
    entry.state = state
    return entry


def _zwave_entry(server_version: str | None, title: str = "Z-Wave JS", unique_id: str | None = None, **kw):
    """A zwave_js config entry whose client reports `server_version`."""
    entry = _entry(title, unique_id, **kw)
    if server_version is None:
        entry.runtime_data.client.version = None
    else:
        info = entry.runtime_data.client.version
        info.server_version = server_version
        info.driver_version = "15.32.4"
        info.min_schema_version = 0
        info.max_schema_version = 52
    return entry


async def _run_server_version(hass: HomeAssistant, entries: list, **task_kwargs) -> CheckResult:
    task = CheckTask(check="server_version", title="zwave-js-server 3.12.0+", **task_kwargs)
    with patch.object(hass.config_entries, "async_entries", return_value=entries):
        return await _check_server_version(hass, task)


async def test_server_version_meets_minimum(hass: HomeAssistant) -> None:
    """A new enough server passes and the detail names the running version."""
    result = await _run_server_version(hass, [_zwave_entry("3.12.0")], integration="zwave_js", pattern="3.12.0")
    assert result.passed is True
    assert result.detail.startswith("OK: running zwave-js-server 3.12.0")
    assert "schema 0-52" in result.detail
    assert "meets the required 3.12.0" in result.detail


async def test_server_version_below_minimum(hass: HomeAssistant) -> None:
    """An old server fails, compared as versions not strings (3.9 < 3.12)."""
    result = await _run_server_version(hass, [_zwave_entry("3.9.1")], integration="zwave_js", pattern="v3.12.0")
    assert result.passed is False
    assert result.detail.startswith("BELOW: zwave-js-server 3.9.1")
    assert "below the required 3.12.0" in result.detail


async def test_server_version_checks_every_zwave_network(hass: HomeAssistant) -> None:
    """With two Z-Wave networks, the old one fails the check whatever the order."""
    entries = [_zwave_entry("3.12.0", "Upstairs"), _zwave_entry("3.9.1", "Barn")]
    result = await _run_server_version(hass, entries, integration="zwave_js", pattern="3.12.0")
    assert result.passed is False
    assert result.detail.startswith("BELOW: Barn: zwave-js-server 3.9.1")
    assert "Upstairs: zwave-js-server 3.12.0" in result.detail


async def test_server_version_not_connected(hass: HomeAssistant) -> None:
    """A loaded entry without version info is unverified, not a pass."""
    result = await _run_server_version(hass, [_zwave_entry(None)], integration="zwave_js", pattern="3.12.0")
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: zwave-js-server version not reported")


async def test_server_version_not_loaded(hass: HomeAssistant) -> None:
    """No loaded entry at all is unverified."""
    result = await _run_server_version(hass, [], integration="zwave_js", pattern="3.12.0")
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: 'zwave_js' is not set up")


async def test_server_version_missing_minimum(hass: HomeAssistant) -> None:
    """A task without a minimum must not clear the prerequisite."""
    result = await _run_server_version(hass, [_zwave_entry("3.12.0")], integration="zwave_js")
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: no usable minimum version")
    assert "zwave-js-server 3.12.0" in result.detail


async def test_server_version_unsupported_integration(hass: HomeAssistant) -> None:
    """An integration without a reader is reported as unverified."""
    result = await _run_server_version(hass, [], integration="matter", pattern="1.0")
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: cannot read a server version for 'matter'")


def _fully_entry(name: str, version: str | None, **kw):
    """A fully_kiosk config entry whose coordinator reports `version`."""
    entry = _entry(name, **kw)
    entry.runtime_data.last_update_success = True
    entry.runtime_data.data = (
        {} if version is None else {"deviceName": name, "deviceModel": "SM-T290", "appVersionName": version}
    )
    return entry


async def test_server_version_fully_kiosk_play_suffix(hass: HomeAssistant) -> None:
    """A '-play' build of the required version passes (not sorted as a pre-release)."""
    result = await _run_server_version(
        hass, [_fully_entry("Kitchen tablet", "1.61.4-play")], integration="fully_kiosk", pattern="1.61.4"
    )
    assert result.passed is True
    assert "Kitchen tablet: Fully Kiosk Browser 1.61.4-play (SM-T290)" in result.detail


async def test_server_version_fully_kiosk_one_tablet_old(hass: HomeAssistant) -> None:
    """With several tablets, one old app fails the check and is named."""
    entries = [_fully_entry("Kitchen", "1.62.0-play"), _fully_entry("Hall", "1.59.1-play")]
    result = await _run_server_version(hass, entries, integration="fully_kiosk", pattern="1.60")
    assert result.passed is False
    assert result.detail.startswith("BELOW: Hall: Fully Kiosk Browser 1.59.1-play")
    assert "Kitchen: Fully Kiosk Browser 1.62.0-play" in result.detail


async def test_server_version_fully_kiosk_one_tablet_silent(hass: HomeAssistant) -> None:
    """A tablet with no data makes the check unverified, keeping the known versions."""
    entries = [_fully_entry("Kitchen", "1.61.4-play"), _fully_entry("Hall", None)]
    result = await _run_server_version(hass, entries, integration="fully_kiosk", pattern="1.60")
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: Hall: Fully Kiosk Browser version not reported")
    assert "Kitchen: Fully Kiosk Browser 1.61.4-play" in result.detail


@pytest.mark.parametrize("pattern", [r"3\.12\.0", "^3.12.0$", "3.12.x", "latest"])
async def test_server_version_rejects_non_version_minimum(hass: HomeAssistant, pattern: str) -> None:
    """A regex or other non-version minimum is UNVERIFIED, never read as its first number."""
    result = await _run_server_version(hass, [_zwave_entry("3.9.1")], integration="zwave_js", pattern=pattern)
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: no usable minimum version")


@pytest.mark.parametrize("pattern", ["3.12.0", "v3.12.0", ">=3.12.0", ">= 3.12.0", " 3.12 "])
async def test_server_version_accepts_minimum_spellings(hass: HomeAssistant, pattern: str) -> None:
    """Common spellings of a minimum all compare as 3.12(.0)."""
    result = await _run_server_version(hass, [_zwave_entry("3.9.1")], integration="zwave_js", pattern=pattern)
    assert result.detail.startswith("BELOW:")


@pytest.mark.parametrize(
    ("running", "passed"),
    [("3.12.0-beta.1", False), ("3.12.0rc2", False), ("3.12.0", True), ("3.12.1-beta.1", True), ("3.12.0-play", True)],
)
async def test_server_version_pre_release(hass: HomeAssistant, running: str, passed: bool) -> None:
    """A pre-release of the required version is below it; a vendor suffix is not."""
    result = await _run_server_version(hass, [_zwave_entry(running)], integration="zwave_js", pattern="3.12.0")
    assert result.passed is passed


def test_parse_check_tasks_coerces_server_version_minimum() -> None:
    """A JSON number or null minimum becomes empty (3.10 would read as 3.1); other fields become strings."""
    raw = (
        '[{"check": "server_version", "integration": "zwave_js", "pattern": 3.10},'
        ' {"check": "server_version", "integration": "zwave_js", "pattern": null},'
        ' {"check": "grep_config", "pattern": 5, "title": null}]'
    )
    tasks = parse_check_tasks(raw)
    assert [t.pattern for t in tasks] == ["", "", "5"]
    assert tasks[2].title == "Check 3"


async def test_server_version_counts_entries_not_loaded(hass: HomeAssistant) -> None:
    """A tablet stuck in setup retry is UNVERIFIED, not silently left out."""
    entries = [
        _fully_entry("Kitchen", "1.62.0-play"),
        _fully_entry("Hall", None, state=ConfigEntryState.SETUP_RETRY),
    ]
    result = await _run_server_version(hass, entries, integration="fully_kiosk", pattern="1.60")
    assert result.passed is False
    assert result.detail.startswith("UNVERIFIED: Hall: Fully Kiosk Browser not loaded (setup_retry)")


async def test_server_version_skips_disabled_entries(hass: HomeAssistant) -> None:
    """A disabled entry is not part of the installation."""
    disabled = _fully_entry("Old", None)
    disabled.disabled_by = "user"
    result = await _run_server_version(
        hass, [_fully_entry("Kitchen", "1.62.0-play"), disabled], integration="fully_kiosk", pattern="1.60"
    )
    assert result.passed is True


async def test_server_version_disambiguates_equal_titles(hass: HomeAssistant) -> None:
    """Two networks with the default title are told apart by home id."""
    entries = [_zwave_entry("3.12.0", unique_id="111"), _zwave_entry("3.9.1", unique_id="222")]
    result = await _run_server_version(hass, entries, integration="zwave_js", pattern="3.12.0")
    assert result.detail.startswith("BELOW: Z-Wave JS [222]: zwave-js-server 3.9.1")


def test_is_unverified() -> None:
    """Only undecided server_version results are unverified."""

    def r(check_id: str, passed: bool, detail: str) -> CheckResult:
        return CheckResult(check_id=check_id, title="t", passed=passed, detail=detail)

    assert is_unverified(r("server_version", False, "UNVERIFIED: x"))
    assert is_unverified(r("server_version", False, "Check failed with an error"))
    assert not is_unverified(r("server_version", False, "BELOW: x"))
    assert not is_unverified(r("server_version", True, "OK: x"))
    assert is_unverified(r("grep_remote_config", False, "UNVERIFIED: could not reach frigate"))
    assert is_unverified(r("grep_remote_config", False, "Check failed with an error"))
    assert not is_unverified(r("grep_remote_config", False, "Found 'x' in 1 bug-shaped location(s)"))
    assert not is_unverified(r("grep_config", False, "Found 'x' in 2 bug-shaped location(s)"))


def test_format_check_results_shows_check_type() -> None:
    """The summary prompt needs the check type to apply the VERSION CHECK RULE."""
    text = format_check_results([CheckResult(check_id="server_version", title="ZW", passed=True, detail="OK: x")])
    assert "**ZW** [server_version] [info]" in text


async def test_server_version_fully_kiosk_stale_data(hass: HomeAssistant) -> None:
    """A tablet that stopped responding is still compared, but marked as last seen."""
    tablet = _fully_entry("Kitchen", "1.61.4-play")
    tablet.runtime_data.last_update_success = False
    result = await _run_server_version(hass, [tablet], integration="fully_kiosk", pattern="1.60")
    assert result.passed is True
    assert "Kitchen: Fully Kiosk Browser 1.61.4-play (SM-T290, last seen; tablet not responding)" in result.detail


# --- grep_remote_config -------------------------------------------------------

_FRIGATE_CONFIG = """mqtt:
  host: 192.168.1.2
  password: hunter2
ffmpeg:
  hwaccel_args: preset-vaapi
# a comment at column 0 inside go2rtc
go2rtc:
  streams:
    garage:
      - ffmpeg:garage#video=h264#hardware=vaapi
  # indented comment
record:
  enabled: true
"""


def test_mask_to_section_keeps_line_numbers() -> None:
    """Only the named block survives, at its original line numbers; column-0 comments do not end it."""
    from custom_components.upgrade_advisor.checker import _mask_to_section

    masked, found = _mask_to_section(_FRIGATE_CONFIG, "ffmpeg")
    assert found
    lines = masked.split("\n")
    assert lines[3] == "ffmpeg:"
    assert lines[4] == "  hwaccel_args: preset-vaapi"
    assert not any(lines[i] for i in (0, 1, 2, 6, 7, 9, 12))

    masked, found = _mask_to_section(_FRIGATE_CONFIG, "go2rtc")
    assert "hardware=vaapi" in masked.split("\n")[9]
    assert "record" not in masked

    assert _mask_to_section(_FRIGATE_CONFIG, "genai") == ("", False)


async def _run_remote(hass: HomeAssistant, fetch_result=None, fetch_error=None, entries=("frigate",), **kw):
    from custom_components.upgrade_advisor import checker

    async def fake_fetch(_hass, _entry):
        if fetch_error is not None:
            raise fetch_error
        return "frigate/config.yml", fetch_result

    task = CheckTask(check="grep_remote_config", title="Frigate config", component="frigate", **kw)
    with (
        patch.dict(checker._REMOTE_CONFIG_FETCHERS, {"frigate": fake_fetch}),
        patch.object(hass.config_entries, "async_entries", return_value=[_entry(name) for name in entries]),
    ):
        return await checker._check_grep_remote_config(hass, task)


async def test_remote_config_section_scopes_the_search(hass: HomeAssistant) -> None:
    """hardware= in go2rtc is found; the same word under ffmpeg is out of scope."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern=r"hardware|hwaccel", section="go2rtc")
    assert result.passed is False
    assert "frigate/config.yml:10:" in result.detail
    assert "within the `go2rtc:` section" in result.detail
    assert "hwaccel_args" not in result.detail


async def test_remote_config_missing_section_is_clean(hass: HomeAssistant) -> None:
    """A section the config does not have means nothing to check."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="provider", section="genai")
    assert result.passed is True
    assert result.detail.startswith("No `genai:` section in frigate/config.yml — nothing to check.")


async def test_remote_config_redacts_credentials(hass: HomeAssistant) -> None:
    """Matched lines go through the same redaction as local greps."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="host|password", section="mqtt")
    assert "frigate/config.yml:3: password" in result.detail
    assert "hunter2" not in result.detail


async def test_remote_config_fetch_failure_is_unverified(hass: HomeAssistant) -> None:
    """An unreachable server is never reported as clean."""
    from custom_components.upgrade_advisor.checker import RemoteConfigError

    result = await _run_remote(hass, fetch_error=RemoteConfigError("login returned HTTP 401"), pattern="genai")
    assert result.passed is False
    assert result.detail == "UNVERIFIED: frigate: could not read the config — login returned HTTP 401."
    assert is_unverified(result)


async def test_remote_config_unsupported_component_is_unverified(hass: HomeAssistant) -> None:
    """A component with no reader says its config was not searched."""
    from custom_components.upgrade_advisor import checker

    task = CheckTask(check="grep_remote_config", title="ZM", component="zoneminder", pattern="x1")
    result = await checker._check_grep_remote_config(hass, task)
    assert result.detail.startswith("UNVERIFIED: zoneminder keeps its configuration outside")


async def test_remote_config_rejects_unsafe_pattern(hass: HomeAssistant) -> None:
    """The remote search uses the same pattern validation as grep_config."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="(a+)+b")
    assert result.detail.startswith("UNVERIFIED: unsafe search pattern rejected")


async def test_remote_config_not_configured(hass: HomeAssistant) -> None:
    """No Frigate entry means nothing to check."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, entries=(), pattern="genai")
    assert result.passed is True
    assert "not configured" in result.detail


async def test_fetch_frigate_config_unwraps_json_string(hass: HomeAssistant, aioclient_mock) -> None:
    """/api/config/raw returns a JSON-encoded string; it is unwrapped to YAML text."""
    import json as _json

    from custom_components.upgrade_advisor.checker import _fetch_frigate_config

    aioclient_mock.post("http://frigate.local:8971/api/login", status=200)
    aioclient_mock.get("http://frigate.local:8971/api/config/raw", text=_json.dumps("mqtt:\n  host: x\n"))
    entry = MagicMock()
    entry.data = {"url": "http://frigate.local:8971/", "username": "admin", "password": "pw"}
    label, text = await _fetch_frigate_config(hass, entry)
    assert label == "frigate/config.yml"
    assert text == "mqtt:\n  host: x\n"


async def test_fetch_frigate_config_needs_admin(hass: HomeAssistant, aioclient_mock) -> None:
    """A 403 explains that the admin role is needed."""
    from custom_components.upgrade_advisor.checker import RemoteConfigError, _fetch_frigate_config

    aioclient_mock.get("http://frigate.local:5000/api/config/raw", status=403)
    entry = MagicMock()
    entry.data = {"url": "http://frigate.local:5000"}
    with pytest.raises(RemoteConfigError, match="admin role"):
        await _fetch_frigate_config(hass, entry)


async def test_remote_config_components_lists_configured_only(hass: HomeAssistant) -> None:
    """Only supported components that have a config entry are offered to the planner."""
    from custom_components.upgrade_advisor.checker import async_remote_config_components

    with patch.object(hass.config_entries, "async_entries", return_value=[]):
        assert async_remote_config_components(hass) == []
    with patch.object(hass.config_entries, "async_entries", return_value=[_entry("frigate")]):
        assert async_remote_config_components(hass) == ["frigate"]


async def test_remote_config_no_match_passes(hass: HomeAssistant) -> None:
    """A clean search says where it looked and that nothing matched."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="genai_provider")
    assert result.passed is True
    assert result.detail.startswith("Searched frigate/config.yml (14 lines), fetched live from frigate — no bug-shaped")


async def test_remote_config_unaffected_shape_filters(hass: HomeAssistant) -> None:
    """Well-formed occurrences are dropped by unaffected_shape; a rejected shape is ignored."""
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="enabled", unaffected_shape=r"enabled:\s*true")
    assert result.passed is True
    assert "1 well-formed occurrence(s) filtered out" in result.detail
    result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="enabled", unaffected_shape="(a+)+b")
    assert result.passed is False


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"component": ""}, "UNVERIFIED: no component specified"),
        ({"pattern": ""}, "UNVERIFIED: no pattern specified for the frigate config check"),
    ],
)
async def test_remote_config_missing_params(hass: HomeAssistant, kwargs: dict, expected: str) -> None:
    """Missing component or pattern is unverified."""
    from custom_components.upgrade_advisor import checker

    task = CheckTask(check="grep_remote_config", title="t", **{"component": "frigate", "pattern": "x1", **kwargs})
    result = await checker._check_grep_remote_config(hass, task)
    assert result.detail.startswith(expected)


async def test_remote_config_unreachable_and_timeout(hass: HomeAssistant) -> None:
    """A network error or a search timeout is unverified."""
    import aiohttp

    result = await _run_remote(hass, fetch_error=aiohttp.ClientError("refused"), pattern="genai")
    assert result.detail == "UNVERIFIED: frigate: could not reach the server — refused."
    with patch("custom_components.upgrade_advisor.checker._grep_text", side_effect=TimeoutError):
        result = await _run_remote(hass, _FRIGATE_CONFIG, pattern="genai")
    assert result.detail == "UNVERIFIED: frigate: search pattern timed out."


async def test_fetch_frigate_config_errors_and_plain_text(hass: HomeAssistant, aioclient_mock) -> None:
    """No URL, a failed login, a 500, an oversized body; a plain-text body is used as-is."""
    from custom_components.upgrade_advisor import checker

    entry = MagicMock()
    entry.data = {}
    with pytest.raises(checker.RemoteConfigError, match="has no URL"):
        await checker._fetch_frigate_config(hass, entry)

    entry.data = {"url": "http://f1:8971", "username": "admin", "password": "pw"}
    aioclient_mock.post("http://f1:8971/api/login", status=401)
    with pytest.raises(checker.RemoteConfigError, match="login returned HTTP 401"):
        await checker._fetch_frigate_config(hass, entry)

    entry.data = {"url": "http://f2:5000"}
    aioclient_mock.get("http://f2:5000/api/config/raw", status=500)
    with pytest.raises(checker.RemoteConfigError, match="returned HTTP 500"):
        await checker._fetch_frigate_config(hass, entry)

    entry.data = {"url": "http://f3:5000"}
    aioclient_mock.get("http://f3:5000/api/config/raw", text="mqtt:\n  host: x\n")
    assert await checker._fetch_frigate_config(hass, entry) == ("frigate/config.yml", "mqtt:\n  host: x\n")

    entry.data = {"url": "http://f4:5000"}
    aioclient_mock.get("http://f4:5000/api/config/raw", text="x" * 50)
    with (
        patch.object(checker, "_MAX_REMOTE_CONFIG_BYTES", 10),
        pytest.raises(checker.RemoteConfigError, match="larger than 10 bytes"),
    ):
        await checker._fetch_frigate_config(hass, entry)


async def test_server_version_zwave_not_loaded_and_unparseable(hass: HomeAssistant) -> None:
    """A Z-Wave entry in setup retry, or a version with no number, is unverified."""
    retry = _zwave_entry(None, state=ConfigEntryState.SETUP_RETRY)
    result = await _run_server_version(hass, [retry], integration="zwave_js", pattern="3.12.0")
    assert result.detail.startswith("UNVERIFIED: zwave-js-server not loaded (setup_retry)")
    result = await _run_server_version(hass, [_zwave_entry("dev-build")], integration="zwave_js", pattern="3.12.0")
    assert result.detail.startswith("UNVERIFIED: zwave-js-server dev-build")


def test_grep_text_stops_at_limit() -> None:
    """The shared grep stops at the match limit it is given."""
    import regex

    from custom_components.upgrade_advisor.checker import _grep_text

    matches, _, _ = _grep_text("x1\nx1\nx1\n", "f.yaml", regex.compile("x1"), None, None, 2)
    assert matches == ["f.yaml:1: x1", "f.yaml:2: x1"]


@pytest.mark.parametrize("header", ['"go2rtc":', "'go2rtc':", "go2rtc :"])
def test_mask_to_section_quoted_keys(header: str) -> None:
    """Quoted top-level keys are valid YAML and must be found."""
    from custom_components.upgrade_advisor.checker import _mask_to_section

    masked, found = _mask_to_section(f"mqtt:\n  host: x\n{header}\n  streams: {{}}\n", "go2rtc")
    assert found
    assert masked.split("\n")[3] == "  streams: {}"


async def test_fetch_frigate_config_reads_every_chunk(hass: HomeAssistant, aioclient_mock) -> None:
    """A body that arrives in pieces is read to EOF, not cut at the first chunk."""
    from custom_components.upgrade_advisor import checker

    chunks = [b'"mqtt:\\n', b"  host: x\\n", b'go2rtc:\\n  streams: {}\\n"', b""]

    class _Stream:
        async def read(self, _n: int) -> bytes:
            return chunks.pop(0)

    resp = MagicMock(status=200, content=_Stream())
    get_ctx = MagicMock()
    get_ctx.__aenter__ = AsyncMock(return_value=resp)
    get_ctx.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(get=MagicMock(return_value=get_ctx), close=AsyncMock())
    entry = MagicMock()
    entry.data = {"url": "http://frigate.local:5000"}
    with patch.object(checker, "async_create_clientsession", return_value=session):
        _, text = await checker._fetch_frigate_config(hass, entry)
    assert text == "mqtt:\n  host: x\ngo2rtc:\n  streams: {}\n"


async def test_remote_config_searches_every_server(hass: HomeAssistant) -> None:
    """A clean first server does not hide an affected second one, and each is named."""
    from custom_components.upgrade_advisor import checker

    configs = {"Garage NVR": "record:\n  enabled: true\n", "House NVR": "genai:\n  provider: ollama\n"}

    async def fake_fetch(_hass, entry):
        return "frigate/config.yml", configs[entry.title]

    task = CheckTask(check="grep_remote_config", title="GenAI", component="frigate", pattern="provider")
    with (
        patch.dict(checker._REMOTE_CONFIG_FETCHERS, {"frigate": fake_fetch}),
        patch.object(hass.config_entries, "async_entries", return_value=[_entry("Garage NVR"), _entry("House NVR")]),
    ):
        result = await checker._check_grep_remote_config(hass, task)
    assert result.passed is False
    house = f"frigate/House_NVR-{_entry('House NVR').entry_id[:8]}/config.yml"
    garage = f"frigate/Garage_NVR-{_entry('Garage NVR').entry_id[:8]}/config.yml"
    assert f"{house}:2: provider: ollama" in result.detail
    assert f"{garage} (3 lines)" in result.detail


async def test_remote_config_unreadable_server_is_not_clean(hass: HomeAssistant) -> None:
    """One server read clean and one unreachable is UNVERIFIED, naming both."""
    from custom_components.upgrade_advisor import checker

    async def fake_fetch(_hass, entry):
        if entry.title == "House NVR":
            raise checker.RemoteConfigError("login returned HTTP 401")
        return "frigate/config.yml", "record:\n  enabled: true\n"

    task = CheckTask(check="grep_remote_config", title="GenAI", component="frigate", pattern="provider")
    with (
        patch.dict(checker._REMOTE_CONFIG_FETCHERS, {"frigate": fake_fetch}),
        patch.object(hass.config_entries, "async_entries", return_value=[_entry("Garage NVR"), _entry("House NVR")]),
    ):
        result = await checker._check_grep_remote_config(hass, task)
    garage = f"frigate/Garage_NVR-{_entry('Garage NVR').entry_id[:8]}/config.yml"
    assert result.detail == (
        "UNVERIFIED: House NVR: could not read the config — login returned HTTP 401. "
        f"Searched clean: {garage} (3 lines)."
    )


def _fetch_by_title(configs: dict):
    async def fake_fetch(_hass, entry):
        if isinstance(configs[entry.title], Exception):
            raise configs[entry.title]
        return "frigate/config.yml", configs[entry.title]

    return fake_fetch


async def _run_servers(hass: HomeAssistant, configs: dict, pattern: str = "provider") -> CheckResult:
    from custom_components.upgrade_advisor import checker

    task = CheckTask(check="grep_remote_config", title="GenAI", component="frigate", pattern=pattern)
    with (
        patch.dict(checker._REMOTE_CONFIG_FETCHERS, {"frigate": _fetch_by_title(configs)}),
        patch.object(hass.config_entries, "async_entries", return_value=[_entry(t) for t in configs]),
    ):
        return await checker._check_grep_remote_config(hass, task)


async def test_remote_config_labels_stay_distinct(hass: HomeAssistant) -> None:
    """Titles that slug alike still give each server its own citation path."""
    result = await _run_servers(hass, {"House NVR": "provider: a\n", "House_NVR": "provider: b\n"})
    one = f"frigate/House_NVR-{_entry('House NVR').entry_id[:8]}/config.yml:1: provider: a"
    two = f"frigate/House_NVR-{_entry('House_NVR').entry_id[:8]}/config.yml:1: provider: b"
    assert one in result.detail
    assert two in result.detail


async def test_remote_config_each_server_has_its_own_budget(hass: HomeAssistant) -> None:
    """A server with many hits neither uses up nor crowds out a later server's evidence."""
    from custom_components.upgrade_advisor.checker import _MAX_MATCHES

    busy = "provider: x\n" * (_MAX_MATCHES + 5)
    result = await _run_servers(hass, {"Busy": busy, "Quiet": "a: 1\nprovider: y\n"})
    quiet = f"frigate/Quiet-{_entry('Quiet').entry_id[:8]}/config.yml:2: provider: y"
    assert quiet in result.detail
    assert f"Found 'provider' in {_MAX_MATCHES + 1} bug-shaped location(s)" in result.detail
    assert "... and 45 more in frigate/Busy-" in result.detail


async def test_remote_config_matches_and_unreadable_keep_both(hass: HomeAssistant) -> None:
    """Matches on one server and a read failure on another: evidence plus a NOT SEARCHED line."""
    from custom_components.upgrade_advisor.checker import RemoteConfigError

    result = await _run_servers(hass, {"Garage": "provider: x\n", "House": RemoteConfigError("HTTP 401")})
    assert result.passed is False
    assert "provider: x" in result.detail
    assert "\nNOT SEARCHED — House: could not read the config — HTTP 401." in result.detail
    assert not is_unverified(result)


# --- service_exists ---------------------------------------------------------

_CORE = ("turn_on", "turn_off", "toggle", "restart", "reload_config_entry")


async def _run_service(hass: HomeAssistant, pattern: str, register=_CORE) -> CheckResult:
    from custom_components.upgrade_advisor.checker import _check_service_exists

    for name in register:
        hass.services.async_register("homeassistant_test", name, lambda call: None)
    hass.services.async_register("light", "turn_on", lambda call: None)
    return await _check_service_exists(hass, CheckTask(check="service_exists", title="svc", pattern=pattern))


async def test_service_exists_single(hass: HomeAssistant) -> None:
    result = await _run_service(hass, "light.turn_on")
    assert result.passed is True
    assert result.detail == "Service exists: light.turn_on."


async def test_service_exists_comma_list(hass: HomeAssistant) -> None:
    result = await _run_service(hass, "homeassistant_test.turn_on, homeassistant_test.toggle light.turn_on")
    assert result.passed is True
    assert result.detail.startswith("All services exist: homeassistant_test.turn_on")


async def test_service_exists_alternation_regex_from_the_report(hass: HomeAssistant) -> None:
    """The planner's regex is expanded and every service it names must exist."""
    pattern = r"homeassistant_test\.(turn_on|turn_off|toggle|restart|reload_config_entry)"
    result = await _run_service(hass, pattern)
    assert result.passed is True
    assert "homeassistant_test.reload_config_entry" in result.detail


async def test_service_exists_alternation_needs_every_service(hass: HomeAssistant) -> None:
    """One of five present is not enough: the missing ones are named."""
    result = await _run_service(hass, r"homeassistant_test\.(turn_on|turn_off)", register=("turn_on",))
    assert result.passed is False
    assert result.detail == (
        "Missing on this installation now: homeassistant_test.turn_off. Present: homeassistant_test.turn_on."
    )


async def test_service_exists_general_regex(hass: HomeAssistant) -> None:
    """A regex that is not a simple alternation passes if any service fullmatches it."""
    assert (await _run_service(hass, r"homeassistant_test\.turn_o.+")).passed is True
    result = await _run_service(hass, r"homeassistant_test\.no_such_.+")
    assert result.passed is False
    assert result.detail.startswith("No registered service matches")


async def test_service_exists_missing(hass: HomeAssistant) -> None:
    result = await _run_service(hass, "light.turn_on, light.removed_service")
    assert result.passed is False
    assert result.detail == "Missing on this installation now: light.removed_service. Present: light.turn_on."


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("", "UNVERIFIED: no service specified."),
        ("light", "UNVERIFIED: not a domain.service name: light."),
        (r"light\.(turn_on", "UNVERIFIED: service pattern 'light\\\\.(turn_on' cannot be used (invalid regex"),
    ],
)
async def test_service_exists_unusable_pattern(hass: HomeAssistant, pattern: str, expected: str) -> None:
    """An empty, non-service or invalid pattern is unverified, never 'does not exist'."""
    result = await _run_service(hass, pattern)
    assert result.passed is False
    assert result.detail.startswith(expected)
    assert is_unverified(result)


def test_parse_check_tasks_service_exists_never_breaking() -> None:
    """A breaking-tagged service_exists check is downgraded to a warning."""
    tasks = parse_check_tasks(
        '[{"check": "service_exists", "severity": "breaking", "pattern": "light.turn_on"},'
        ' {"check": "grep_config", "severity": "breaking", "pattern": "x1"}]'
    )
    assert [t.severity for t in tasks] == ["warning", "breaking"]


def test_counts_as_breaking() -> None:
    """Missing-now services and unverified checks do not count as breaking changes."""
    from custom_components.upgrade_advisor.checker import counts_as_breaking

    def r(check_id: str, passed: bool, detail: str) -> CheckResult:
        return CheckResult(check_id=check_id, title="t", passed=passed, detail=detail)

    assert not counts_as_breaking(r("service_exists", False, "Missing on this installation now: a.b."))
    assert not counts_as_breaking(r("service_exists", False, "UNVERIFIED: no service specified."))
    assert not counts_as_breaking(r("grep_config", True, "Searched"))
    assert counts_as_breaking(r("grep_config", False, "Found 'x' in 1 bug-shaped location(s)"))
