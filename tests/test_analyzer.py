"""Tests for the analyzer module."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.upgrade_advisor.analyzer import (
    async_analyze,
    build_planning_prompt,
    build_post_upgrade_prompt,
    build_single_pass_prompt,
    build_summary_prompt,
    format_check_pairs,
    parse_post_upgrade_response,
    parse_response,
)


def test_build_prompt_includes_all_sections() -> None:
    """Test prompt includes all required sections."""
    prompt = build_single_pass_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2024.11.0",
        target_version="2024.12.0",
        release_notes="## Breaking Changes\n- Removed xyz",
        context={
            "integrations": "- hue: Philips Hue",
            "devices": "### hue (5 devices)\n- Extended Color Light (5x): light",
            "automations": "- Turn on lights (on)",
            "addons": "- Mosquitto broker",
        },
        hacs_components="- HACS: 2.0.0",
    )

    assert "Home Assistant Core" in prompt
    assert "2024.11.0" in prompt
    assert "2024.12.0" in prompt
    assert "Removed xyz" in prompt
    assert "hue: Philips Hue" in prompt
    assert "Extended Color Light" in prompt
    assert "Turn on lights" in prompt
    assert "Mosquitto broker" in prompt
    assert "HACS: 2.0.0" in prompt


def test_parse_response_extracts_risk_and_count() -> None:
    """Test parsing risk level and breaking change count from response."""
    response = "Some analysis text.\n\nRISK_LEVEL: High\nBREAKING_CHANGES: 3"
    risk, count = parse_response(response)
    assert risk == "high"
    assert count == 3


def test_parse_response_low_risk() -> None:
    """Test parsing low risk response."""
    response = "All good.\n\nRISK_LEVEL: Low\nBREAKING_CHANGES: 0"
    risk, count = parse_response(response)
    assert risk == "low"
    assert count == 0


def test_parse_response_missing_markers() -> None:
    """Test parsing response without risk/count markers."""
    response = "Some analysis without structured markers."
    risk, count = parse_response(response)
    assert risk == "unknown"
    assert count == 0


def test_parse_response_case_insensitive() -> None:
    """Test parsing is case insensitive for risk level."""
    response = "RISK_LEVEL: medium\nBREAKING_CHANGES: 1"
    risk, count = parse_response(response)
    assert risk == "medium"
    assert count == 1


def test_planning_prompt_targets_bug_shape() -> None:
    """The planner is told to match the bug shape, not the feature keyword."""
    prompt = build_planning_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2026.4.2",
        target_version="2026.4.3",
        release_notes="Notes",
        context={"integrations": "- foo", "devices": "- bar"},
    )
    assert "unaffected_shape" in prompt
    assert "SPECIFIC MALFORMED SHAPE" in prompt
    # The planner must be told NOT to match every feature keyword
    assert "Matching a common keyword is noise" in prompt


def test_summary_prompt_requires_quoted_lines_and_classification() -> None:
    """The summary prompt forces quoted evidence and downgrade when no malformed line is found."""
    prompt = build_summary_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2026.4.2",
        target_version="2026.4.3",
        check_results="",
    )
    assert "GROUNDING RULE" in prompt
    assert "likely affected" in prompt
    assert "likely safe" in prompt
    # Matches with no likely-affected lines are omitted, not narrated as INFO
    assert "omit it entirely per the SILENCE" in prompt
    assert "Do NOT invent or paraphrase match content" in prompt


def test_summary_prompt_leads_with_verdict_and_silences_non_findings() -> None:
    """The summary prompt requires a verdict headline and forbids narrating non-findings."""
    prompt = build_summary_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2026.4.2",
        target_version="2026.4.3",
        check_results="",
    )
    assert "VERDICT-FIRST RULE" in prompt
    assert "SILENCE RULE" in prompt
    assert "changes affect your installation — safe to upgrade" in prompt
    # Checks that found nothing must be omitted, not explained away
    assert "gets ZERO words" in prompt
    # Mere feature presence is not a warning or risk driver
    assert "is never a warning" in prompt


def test_add_release_link_links_heading() -> None:
    """The component heading becomes a link to the full release notes."""
    from custom_components.upgrade_advisor.analyzer import add_release_link

    report = "## Powercalc 1.22.0 → 1.23.0\n\n**Safe to upgrade.**\n\n## Sub-section"
    url = "https://github.com/bramstroker/homeassistant-powercalc/releases/tag/v1.23.0"
    linked = add_release_link(report, url)
    assert linked.startswith(f"## [Powercalc 1.22.0 → 1.23.0]({url})")
    # Only the first heading is linked
    assert "## Sub-section" in linked


def test_add_release_link_fallback_and_noops() -> None:
    """No heading appends a trailing link; empty url/report pass through unchanged."""
    from custom_components.upgrade_advisor.analyzer import add_release_link

    assert add_release_link("no heading here", "https://x.example/r").endswith(
        "[Full release notes](https://x.example/r)"
    )
    assert add_release_link("## H\nbody", "") == "## H\nbody"
    assert add_release_link("", "https://x.example/r") == ""


def test_planning_prompt_skips_unowned_hardware() -> None:
    """Device-conditional fixes must be verified against the device list or skipped."""
    prompt = build_planning_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2026.7.2",
        target_version="2026.7.4",
        release_notes="Notes",
        context={"integrations": "- unifi", "devices": "- gateway"},
    )
    assert "hardware the user does not own is never worth" in prompt


def test_summary_prompt_relevance_rule_bans_conditional_items() -> None:
    """What's New items must be verified relevant — no 'if you have X' lines."""
    prompt = build_summary_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2026.7.2",
        target_version="2026.7.4",
        check_results="",
    )
    assert "RELEVANCE rule" in prompt
    assert "applies integration-wide" in prompt
    assert "NEVER write a conditional item" in prompt
    # A middle verdict exists for no-action-but-relevant-improvements
    assert "this release improves" in prompt


def test_summary_prompt_mechanical_rule() -> None:
    """Zero likely-affected lines must mechanically zero out the check's report impact."""
    prompt = build_summary_prompt(
        upgrade_type="HACS Component",
        component_name="Alexa Media Player",
        current_version="5.15.6",
        target_version="5.15.7",
        check_results="",
    )
    assert "MECHANICAL RULE" in prompt
    assert "arithmetic, not judgment" in prompt
    # Match volume / dependency must not inflate risk
    assert "must never raise the risk level" in prompt
    # Risk and breaking count are derived, not vibes
    assert "RISK_LEVEL is Low whenever" in prompt
    assert "at least one likely-affected line" in prompt


def test_summary_prompt_requires_component_heading() -> None:
    """The report must open with a heading naming the component and versions."""
    prompt = build_summary_prompt(
        upgrade_type="HACS Component",
        component_name="Powercalc",
        current_version="1.22.0",
        target_version="1.23.0",
        check_results="",
    )
    assert "HEADING RULE" in prompt
    assert "## Powercalc 1.22.0 → 1.23.0" in prompt
    # The heading must be introduced BEFORE the verdict rule, and the
    # no-impact contract must enumerate it as one of exactly four parts
    assert prompt.index("## Powercalc 1.22.0 → 1.23.0") < prompt.index("VERDICT-FIRST RULE")
    assert "exactly four parts" in prompt
    assert "(1) the component/version heading" in prompt


def test_single_pass_prompt_requires_component_heading() -> None:
    """The fallback single-pass report must also open with the component heading."""
    prompt = build_single_pass_prompt(
        upgrade_type="HACS Component",
        component_name="Powercalc",
        current_version="1.22.0",
        target_version="1.23.0",
        release_notes="Notes",
        context={},
    )
    assert "## Powercalc 1.22.0 → 1.23.0" in prompt
    # Heading instruction precedes the verdict instruction
    assert prompt.index("## Powercalc 1.22.0 → 1.23.0") < prompt.index(
        "Immediately after the heading, a one-line verdict"
    )
    assert "exactly four parts" in prompt


def test_single_pass_prompt_leads_with_verdict_and_forbids_padding() -> None:
    """The legacy single-pass prompt pins the same verdict-first and no-padding rules."""
    prompt = build_single_pass_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2026.4.2",
        target_version="2026.4.3",
        release_notes="## Breaking Changes\n- Removed xyz",
        context={
            "integrations": "- hue: Philips Hue",
            "devices": "### hue (5 devices)\n- Extended Color Light (5x): light",
            "automations": "- Turn on lights (on)",
            "addons": "- Mosquitto broker",
        },
        hacs_components="- HACS: 2.0.0",
    )

    assert "Immediately after the heading, a one-line verdict" in prompt
    assert "None of these changes affect your" in prompt
    # No-impact reports share the same shape as the summary prompt: verdict, backup line, footer
    assert "RISK_LEVEL and BREAKING_CHANGES" in prompt
    assert "backup before upgrading" in prompt
    assert "Never pad the report" in prompt


def test_build_post_upgrade_prompt_includes_pairs() -> None:
    """Post-upgrade prompt embeds the pre/post check pairs and version info."""
    pairs = format_check_pairs(
        [
            ("Z-Wave cover state", "breaking", "All covers OK", "2 covers unavailable", True, False),
            ("ESPHome lights", "post_upgrade", "none", "0 lights", True, True),
        ]
    )
    prompt = build_post_upgrade_prompt(
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        from_version="2026.4.2",
        target_version="2026.4.3",
        check_pairs=pairs,
    )

    assert "2026.4.2 → 2026.4.3" in prompt
    assert "Z-Wave cover state" in prompt
    assert "BEFORE ✅" in prompt
    assert "AFTER" in prompt
    assert "❌" in prompt
    assert "POST_STATUS" in prompt
    assert "REGRESSIONS" in prompt


def test_parse_post_upgrade_response_extracts_status_and_regressions() -> None:
    """Post-upgrade parser returns status and count."""
    text = "Everything fine.\n\nPOST_STATUS: degraded\nREGRESSIONS: 2"
    status, regressions = parse_post_upgrade_response(text)
    assert status == "degraded"
    assert regressions == 2


def test_parse_post_upgrade_response_defaults_when_missing() -> None:
    """Missing markers produce unknown/0 without raising."""
    status, regressions = parse_post_upgrade_response("nothing structured here")
    assert status == "unknown"
    assert regressions == 0


async def test_async_analyze_success(hass: HomeAssistant, mock_converse) -> None:
    """Test successful analysis returns populated result."""
    result = await async_analyze(
        hass=hass,
        agent_id="conversation.test",
        prompt="test prompt",
        upgrade_type="Home Assistant Core",
        component_name="Home Assistant",
        current_version="2024.11.0",
        target_version="2024.12.0",
    )

    assert result.error is None
    assert result.risk_level == "low"
    assert result.breaking_change_count == 0
    assert "Analysis Report" in result.report
    mock_converse.assert_called_once()


async def test_async_analyze_error_response(hass: HomeAssistant) -> None:
    """Test analysis with error response from AI agent."""
    response = MagicMock()
    response.response.response_type.value = "error"
    response.response.speech = {"plain": {"speech": "Rate limit exceeded"}}

    with patch(
        "homeassistant.components.conversation.async_converse",
        new_callable=AsyncMock,
        return_value=response,
    ):
        result = await async_analyze(
            hass=hass,
            agent_id="conversation.test",
            prompt="test prompt",
            upgrade_type="Home Assistant Core",
            component_name="Home Assistant",
            current_version="2024.11.0",
            target_version="2024.12.0",
        )

    assert result.error == "Rate limit exceeded"
    assert result.report == ""


async def test_async_analyze_exception(hass: HomeAssistant) -> None:
    """Test analysis handles exceptions gracefully."""
    with patch(
        "homeassistant.components.conversation.async_converse",
        new_callable=AsyncMock,
        side_effect=RuntimeError("Connection failed"),
    ):
        result = await async_analyze(
            hass=hass,
            agent_id="conversation.test",
            prompt="test prompt",
            upgrade_type="Home Assistant Core",
            component_name="Home Assistant",
            current_version="2024.11.0",
            target_version="2024.12.0",
        )

    assert result.error is not None
    assert "Connection failed" in result.error


def test_community_section_only_when_issues_present() -> None:
    from custom_components.upgrade_advisor.analyzer import build_single_pass_prompt, build_summary_prompt

    without = build_summary_prompt("Home Assistant Core", "Home Assistant", "1", "2", "results")
    assert "Open Bug Reports" not in without
    with_issues = build_summary_prompt(
        "Home Assistant Core", "Home Assistant", "1", "2", "results", community_issues="- #1 [zha] Broken"
    )
    assert "<open_issues>\n- #1 [zha] Broken\n</open_issues>" in with_issues
    assert "NEVER count toward BREAKING_CHANGES" in with_issues
    single = build_single_pass_prompt("t", "c", "1", "2", "notes", {}, community_issues="- #1 [zha] Broken")
    assert "<open_issues>" in single


def test_summary_prompt_version_check_rule() -> None:
    """server_version outcomes are told apart and exempt from the line-counting rules."""
    from custom_components.upgrade_advisor.analyzer import SUMMARY_PROMPT

    assert "VERSION CHECK RULE" in SUMMARY_PROMPT
    assert '"BELOW:" — a breaking change' in SUMMARY_PROMPT
    assert "never state a value (a version, a config line) the detail does not contain" in SUMMARY_PROMPT
    assert 'plus "BELOW:" server_version checks>' in SUMMARY_PROMPT


def test_post_upgrade_pairs_show_check_type_and_version_rule() -> None:
    """Post-upgrade pairs carry the check type and the prompt says UNVERIFIED is no regression."""
    from custom_components.upgrade_advisor.analyzer import POST_UPGRADE_SUMMARY_PROMPT

    pairs = format_check_pairs([("ZW", "breaking", "OK: a", "UNVERIFIED: b", True, False, "server_version")])
    assert "**ZW** [server_version] [breaking]" in pairs
    assert "A pass → UNVERIFIED pair is not a regression" in POST_UPGRADE_SUMMARY_PROMPT


def test_verify_report_citations_marks_invented_lines() -> None:
    """A file:line the checks never produced is flagged in place; real ones and timestamps are left alone."""
    from custom_components.upgrade_advisor.analyzer import verify_report_citations

    results = "Found 'x' in 1 location(s):\n  - frigate/config.yml:42: hardware=vaapi"
    report = (
        "Backup at 13:13:05.\n"
        "- `frigate/config.yml:42: hardware=vaapi` — likely affected\n"
        "- `automations.yaml:7: hwaccel_args: preset-vaapi` — likely affected"
    )
    annotated, unsupported = verify_report_citations(report, results)
    assert unsupported == ["automations.yaml:7"]
    assert "automations.yaml:7 [UNVERIFIED — no check produced this line]: hwaccel_args" in annotated
    assert "frigate/config.yml:42: hardware" in annotated
    assert "13:13:05" in annotated
    assert verify_report_citations("", results) == ("", [])


def test_planning_prompt_lists_remote_configs() -> None:
    """The planner is told which external configs can be read here."""
    from custom_components.upgrade_advisor.analyzer import build_planning_prompt

    prompt = build_planning_prompt(
        upgrade_type="Integration",
        component_name="Frigate",
        current_version="5.8.0",
        target_version="5.9.0",
        release_notes="notes",
        context={"remote_configs": "frigate"},
    )
    assert "Available on this installation for: frigate" in prompt
    assert "EXTERNAL SERVER RULE" in prompt
    assert "KEY-NAME TOLERANCE" in prompt


def test_verify_report_citations_without_trailing_colon() -> None:
    """A bare `file:line` reference is checked too; host:port and versions are not citations."""
    from custom_components.upgrade_advisor.analyzer import verify_report_citations

    report = "See `automations.yaml:7` and frigate.local:5000 (v1.0.22), then packages/a.yaml:3."
    annotated, unsupported = verify_report_citations(report, "  - packages/a.yaml:3: x")
    assert unsupported == ["automations.yaml:7"]
    assert "frigate.local:5000 (v1.0.22)" in annotated


def test_summary_prompt_unverified_and_below_are_never_hidden() -> None:
    """An UNVERIFIED check gets its own verdict and section; BELOW stays in Breaking Changes."""
    from custom_components.upgrade_advisor.analyzer import SUMMARY_PROMPT

    assert "an unverified check must never be hidden behind a safe verdict" in SUMMARY_PROMPT
    assert "5. **Could not verify**" in SUMMARY_PROMPT
    assert 'AND list every server named on that line under "Could not verify"' in SUMMARY_PROMPT
    assert 'a "NOT SEARCHED —" line is also exempt' in SUMMARY_PROMPT
    assert "`server_version` checks (per the VERSION CHECK RULE above)" in SUMMARY_PROMPT


def test_prompts_describe_service_exists_as_literal_names() -> None:
    """service_exists takes names, not a regex; a missing service is never called breaking."""
    from custom_components.upgrade_advisor.analyzer import PLANNING_PROMPT, SUMMARY_PROMPT

    assert 'comma-separated (e.g. "light.turn_on, light.toggle"). NOT a regex.' in PLANNING_PROMPT
    assert "regex (for grep_config, automation_references); literal" in PLANNING_PROMPT
    assert "SERVICE CHECK RULE" in SUMMARY_PROMPT
    assert "never list it under Breaking Changes" in " ".join(SUMMARY_PROMPT.split())
