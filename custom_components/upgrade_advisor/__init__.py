"""Upgrade Advisor integration — AI-powered upgrade analysis for Home Assistant."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from aiohttp import ClientSession
from homeassistant.components.persistent_notification import async_create as async_create_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)

from .analyzer import (
    AnalysisResult,
    add_release_link,
    async_analyze,
    async_converse_with_agent,
    build_planning_prompt,
    build_post_upgrade_prompt,
    build_single_pass_prompt,
    build_summary_prompt,
    format_check_pairs,
    parse_post_upgrade_response,
    parse_response,
    verify_report_citations,
)
from .checker import (
    CheckResult,
    async_run_checks,
    check_result_from_dict,
    check_result_to_dict,
    check_task_from_dict,
    check_task_to_dict,
    counts_as_breaking,
    format_check_results,
    is_unverified,
    parse_check_tasks,
)
from .community import (
    CommunitySignal,
    async_find_custom_integration_domain,
    async_get_core_adoption,
    async_get_core_issues,
    async_get_core_release_dates,
    async_get_custom_adoption,
    async_get_release_date,
    deferral_reason,
    earliest_release_in_range,
    format_community_signal,
    format_issues_for_prompt,
    insert_before_footer,
)
from .const import (
    CONF_AGENT_ID,
    CONF_CREATE_REPAIRS,
    CONF_DASHBOARD_PATH,
    CONF_INCLUDE_ADDONS,
    CONF_INCLUDE_AUTOMATIONS,
    CONF_INCLUDE_ISSUES,
    CONF_MIN_ADOPTION_PCT,
    CONF_MIN_RELEASE_AGE_DAYS,
    CONF_POST_UPGRADE_CHECK,
    CONF_SCAN_HACS,
    CONF_SCAN_ON_UPDATE,
    DEFAULT_CREATE_REPAIRS,
    DEFAULT_DASHBOARD_PATH,
    DEFAULT_INCLUDE_ADDONS,
    DEFAULT_INCLUDE_AUTOMATIONS,
    DEFAULT_INCLUDE_ISSUES,
    DEFAULT_MIN_ADOPTION_PCT,
    DEFAULT_MIN_RELEASE_AGE_DAYS,
    DEFAULT_POST_UPGRADE_CHECK,
    DEFAULT_SCAN_HACS,
    DEFAULT_SCAN_ON_UPDATE,
    DEFERRED_RECHECK_INTERVAL,
    DOMAIN,
    HA_CORE_UPDATE_ENTITY,
    MARKETPLACE_DOMAINS,
    MARKETPLACE_UPGRADE_TYPE,
    PLATFORMS,
    STARTUP_DELAY_SECONDS,
)
from .github import async_get_ha_release_notes_range, async_get_hacs_release_notes
from .pending_store import PendingAnalysis, PendingStore
from .sanitize import describe_agent_error, sanitize_report
from .services import async_register_services, async_unregister_services
from .summarize import build_installation_context

_LOGGER = logging.getLogger(__name__)

GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})


class UpgradeAdvisorCoordinator:
    """Coordinates upgrade analysis and stores results."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.entry = entry
        self._listeners: list[Any] = []

        # State — latest analysis
        self.status: str = "idle"
        self.risk_level: str = "unknown"
        self.report: str | None = None
        self.current_version: str | None = None
        self.available_version: str | None = None
        self.last_analysis: str | None = None
        self.breaking_change_count: int = 0
        self.release_age_days: int | None = None
        self.adoption_pct: float | None = None
        # Updates held back by the release-age / adoption gate, keyed by
        # update entity_id (friendly names are not unique).
        self.deferred: dict[str, dict[str, Any]] = {}

        # All reports from the current scan (keyed by component name)
        self.reports: dict[str, AnalysisResult] = {}

        # Post-upgrade verification state
        self.post_upgrade_report: str | None = None
        self.post_upgrade_status: str = "unknown"
        self.post_upgrade_regressions: int = 0
        self.last_post_upgrade_check: str | None = None
        self.pending_store: PendingStore = PendingStore(hass)

        # One analysis at a time: the Marketplace often surfaces several updates at once,
        # and parallel runs burst the agent past free-tier rate limits.
        self._analysis_lock = asyncio.Lock()

    @callback
    def async_add_listener(self, listener: Any) -> Any:
        """Add a listener for state updates."""
        self._listeners.append(listener)

        @callback
        def remove_listener() -> None:
            self._listeners.remove(listener)

        return remove_listener

    @callback
    def _async_notify_listeners(self) -> None:
        """Notify all listeners of a state change."""
        for listener in self._listeners:
            listener()

    def _get_option(self, key: str, default: Any) -> Any:
        """Get an option value with fallback to default."""
        return self.entry.options.get(key, default)

    @property
    def agent_id(self) -> str:
        """The conversation agent to use (options override the initial setup choice)."""
        return self.entry.options.get(CONF_AGENT_ID, self.entry.data[CONF_AGENT_ID])

    async def async_analyze_core_update(self, automatic: bool = False) -> None:
        """Analyze only the HA core update."""
        state = self.hass.states.get(HA_CORE_UPDATE_ENTITY)
        if state is None or state.state != "on":
            _LOGGER.warning("No HA core update available to analyze")
            return

        current = state.attributes.get("installed_version", "")
        target = state.attributes.get("latest_version", "")
        if not target:
            return

        await self._run_analysis(
            upgrade_type="Home Assistant Core",
            component_name="Home Assistant",
            current_version=current,
            target_version=target,
            repo=None,
            entity_id=HA_CORE_UPDATE_ENTITY,
            automatic=automatic,
        )

    async def async_analyze_available_update(self, automatic: bool = False) -> None:
        """Analyze all pending updates — HA core and Marketplace (HACS) components."""
        # Pending component -> target version. Reports for anything else are
        # pruned after the scan (not before it, so an update the gate holds
        # back doesn't leave the combined report half-rebuilt).
        pending: dict[str, str] = {}
        analyzed = False

        # HA core update
        state = self.hass.states.get(HA_CORE_UPDATE_ENTITY)
        if state is not None and state.state == "on":
            current = state.attributes.get("installed_version", "")
            target = state.attributes.get("latest_version", "")
            if target:
                pending["Home Assistant"] = target
                await self._run_analysis(
                    upgrade_type="Home Assistant Core",
                    component_name="Home Assistant",
                    current_version=current,
                    target_version=target,
                    repo=None,
                    entity_id=HA_CORE_UPDATE_ENTITY,
                    automatic=automatic,
                )
                analyzed = True

        # Marketplace (HACS) / other GitHub-released component updates
        scan_hacs = self._get_option(CONF_SCAN_HACS, DEFAULT_SCAN_HACS)
        if scan_hacs:
            for update_state in self.hass.states.async_all("update"):
                if update_state.entity_id == HA_CORE_UPDATE_ENTITY:
                    continue
                if update_state.state != "on":
                    continue
                if not _is_component_update(self.hass, update_state):
                    continue
                pending[update_state.name] = update_state.attributes.get("latest_version", "")
                await self.async_analyze_hacs_update(update_state.entity_id, automatic=automatic)
                analyzed = True

        if not analyzed:
            _LOGGER.debug("No updates available to analyze")

        # Drop reports for updates no longer pending (installed or skipped)
        # and for older targets of an update that is now held back.
        stale = [name for name, r in self.reports.items() if pending.get(name) != r.target_version]
        for name in stale:
            del self.reports[name]
        if stale:
            self._rebuild_summary()
            self._async_notify_listeners()

    async def async_analyze_version(self, version: str) -> None:
        """Analyze a specific HA version."""
        current = HA_VERSION
        await self._run_analysis(
            upgrade_type="Home Assistant Core",
            component_name="Home Assistant",
            current_version=current,
            target_version=version,
            repo=None,
            entity_id=None,
        )

    async def async_analyze_hacs_update(self, entity_id: str, automatic: bool = False) -> None:
        """Analyze a Marketplace (HACS) component update."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state != "on":
            return

        current = state.attributes.get("installed_version", "")
        target = state.attributes.get("latest_version", "")
        # State.name, not the friendly_name attribute Home Assistant is
        # deprecating; it returns the same display name.
        title = state.name
        # Marketplace (HACS) update entities store the release URL, which contains the repo path
        release_url = state.attributes.get("release_url") or ""
        repo = _extract_repo_from_url(release_url)

        if not target or not repo:
            # A Marketplace entity without a GitHub release link would
            # otherwise be skipped silently.
            _LOGGER.info(
                "Cannot analyze update %s (%s): no latest version or GitHub release link (release_url=%r)",
                entity_id,
                title,
                release_url,
            )
            return

        await self._run_analysis(
            upgrade_type=MARKETPLACE_UPGRADE_TYPE,
            component_name=title,
            current_version=current,
            target_version=target,
            repo=repo,
            entity_id=entity_id,
            automatic=automatic,
        )

    async def _run_two_phase_analysis(
        self,
        agent_id: str,
        upgrade_type: str,
        component_name: str,
        current_version: str,
        target_version: str,
        release_notes: str,
        context: dict[str, Any],
        hacs_components: str,
        community_issues: str = "",
    ) -> AnalysisResult:
        """Run the two-phase analysis: LLM plans checks, we execute them, LLM summarizes."""
        # Phase 1: Ask LLM to plan checks
        _LOGGER.info("Phase 1: Planning checks for %s %s → %s", component_name, current_version, target_version)
        planning_prompt = build_planning_prompt(
            upgrade_type=upgrade_type,
            component_name=component_name,
            current_version=current_version,
            target_version=target_version,
            release_notes=release_notes,
            context=context,
            hacs_components=hacs_components,
        )

        try:
            planning_response = await async_converse_with_agent(self.hass, agent_id, planning_prompt)
        except Exception:
            _LOGGER.exception("Phase 1 failed, falling back to single-pass")
            return await self._fallback_single_pass(
                agent_id,
                upgrade_type,
                component_name,
                current_version,
                target_version,
                release_notes,
                context,
                hacs_components,
                community_issues,
            )

        # Parse check tasks from LLM response
        tasks = parse_check_tasks(planning_response)
        if not tasks:
            _LOGGER.warning("No check tasks parsed, falling back to single-pass")
            return await self._fallback_single_pass(
                agent_id,
                upgrade_type,
                component_name,
                current_version,
                target_version,
                release_notes,
                context,
                hacs_components,
                community_issues,
            )

        _LOGGER.info("Phase 2: Running %d checks", len(tasks))

        # Phase 2: Execute checks
        check_results = await async_run_checks(self.hass, tasks)
        results_text = format_check_results(check_results)

        _LOGGER.info("Phase 3: Summarizing %d check results", len(check_results))

        # Phase 3: Ask LLM to summarize the check results
        summary_prompt = build_summary_prompt(
            upgrade_type=upgrade_type,
            component_name=component_name,
            current_version=current_version,
            target_version=target_version,
            check_results=results_text,
            community_issues=community_issues,
        )

        try:
            summary_response = await async_converse_with_agent(self.hass, agent_id, summary_prompt)
        except Exception:
            # If summary fails, use the raw check results as the report
            _LOGGER.exception("Phase 3 failed, using raw check results")
            # Unverified checks and missing-now services are not breaking
            # changes (the summary prompt's UNVERIFIED and SERVICE CHECK rules).
            failed_count = sum(1 for r in check_results if counts_as_breaking(r))
            return AnalysisResult(
                report=(
                    f"# {component_name} {current_version} → {target_version}"
                    f"\n\n## Automated Check Results\n\n{results_text}"
                ),
                risk_level="medium" if failed_count > 0 else "low",
                breaking_change_count=failed_count,
                upgrade_type=upgrade_type,
                component_name=component_name,
                current_version=current_version,
                target_version=target_version,
                check_tasks=list(tasks),
                check_results=list(check_results),
            )

        # The summariser is told never to invent match content, but the same
        # checks summarised twice produced one report quoting the real matched
        # lines and one quoting config lines no check had returned. Verify
        # every citation against the results it was actually given.
        summary_response, unsupported = verify_report_citations(summary_response, results_text)
        if unsupported:
            _LOGGER.warning(
                "%s %s → %s: report cited %d line(s) no check produced: %s",
                component_name,
                current_version,
                target_version,
                len(unsupported),
                ", ".join(unsupported),
            )

        risk_level, breaking_count = parse_response(summary_response)

        return AnalysisResult(
            report=summary_response,
            risk_level=risk_level,
            breaking_change_count=breaking_count,
            upgrade_type=upgrade_type,
            component_name=component_name,
            current_version=current_version,
            target_version=target_version,
            check_tasks=list(tasks),
            check_results=list(check_results),
        )

    async def _fallback_single_pass(
        self,
        agent_id: str,
        upgrade_type: str,
        component_name: str,
        current_version: str,
        target_version: str,
        release_notes: str,
        context: dict[str, Any],
        hacs_components: str,
        community_issues: str = "",
    ) -> AnalysisResult:
        """Fall back to single-pass analysis if two-phase fails."""
        prompt = build_single_pass_prompt(
            upgrade_type=upgrade_type,
            component_name=component_name,
            current_version=current_version,
            target_version=target_version,
            release_notes=release_notes,
            context=context,
            hacs_components=hacs_components,
            community_issues=community_issues,
        )
        return await async_analyze(
            self.hass,
            agent_id,
            prompt,
            upgrade_type,
            component_name,
            current_version,
            target_version,
        )

    async def _run_analysis(
        self,
        upgrade_type: str,
        component_name: str,
        current_version: str,
        target_version: str,
        repo: str | None,
        entity_id: str | None = None,
        automatic: bool = False,
    ) -> None:
        """Run the full analysis pipeline, one analysis at a time.

        Automatic runs (update entity changes, startup scan, deferred
        re-checks) honour the release-age / adoption gate; manual service
        calls always analyze immediately.
        """
        async with self._analysis_lock:
            if automatic and await self._async_defer_if_too_new(
                component_name, current_version, target_version, repo, entity_id
            ):
                return
            self._clear_deferral(component_name, target_version, entity_id, automatic)
            await self._run_analysis_pipeline(
                upgrade_type, component_name, current_version, target_version, repo, entity_id
            )

    def _clear_deferral(self, component_name: str, target_version: str, entity_id: str | None, automatic: bool) -> None:
        """Drop the deferral this analysis satisfies.

        An automatic run that passed the gate replaces its update's deferral.
        A manual run clears one only for the same release: analyze_version of
        some other version must not drop a held-back update from the retry
        queue, since its update entity stays "on" and nothing would requeue it.
        """
        if automatic and entity_id is not None:
            self.deferred.pop(entity_id, None)
        for key, info in list(self.deferred.items()):
            if entity_id:
                same_update = info.get("entity_id") == entity_id
            else:
                same_update = info.get("component_name") == component_name
            if same_update and info.get("target_version") == target_version:
                del self.deferred[key]

    async def _run_analysis_pipeline(
        self,
        upgrade_type: str,
        component_name: str,
        current_version: str,
        target_version: str,
        repo: str | None,
        entity_id: str | None,
    ) -> None:
        """Fetch release notes, analyze, and publish the result."""
        self.status = "analyzing"
        self.current_version = current_version
        self.available_version = target_version
        self._async_notify_listeners()

        session: ClientSession = async_get_clientsession(self.hass)

        # Fetch release notes
        if repo is None:
            # HA core: fetch all releases between current and target
            release_notes = await async_get_ha_release_notes_range(session, current_version, target_version)
        else:
            release_notes = await async_get_hacs_release_notes(session, repo, target_version)

        if release_notes is None:
            release_notes = "Release notes not available."

        # Gather installation context
        include_automations = self._get_option(CONF_INCLUDE_AUTOMATIONS, DEFAULT_INCLUDE_AUTOMATIONS)
        include_addons = self._get_option(CONF_INCLUDE_ADDONS, DEFAULT_INCLUDE_ADDONS)
        context = build_installation_context(self.hass, include_automations, include_addons)

        # Build the Marketplace (HACS) component list
        hacs_components = self._get_hacs_component_list()

        agent_id = self.agent_id

        # Community signal: release age, adoption and matching bug reports.
        community = await self._async_get_community_signal(session, repo, current_version, target_version)

        # Two-phase analysis for all updates
        result = await self._run_two_phase_analysis(
            agent_id=agent_id,
            upgrade_type=upgrade_type,
            component_name=component_name,
            current_version=current_version,
            target_version=target_version,
            release_notes=release_notes,
            context=context,
            hacs_components=hacs_components,
            community_issues=format_issues_for_prompt(community),
        )

        # The report is LLM-authored from untrusted release notes, and it is
        # published as a state attribute and rendered as markdown. Strip any
        # markup it was steered to emit before it goes anywhere. The release
        # link is added afterwards so our own trusted link survives.
        result.report = sanitize_report(result.report)

        # Link the heading to the full release notes
        if not result.error:
            update_state = self.hass.states.get(entity_id) if entity_id else None
            result.report = add_release_link(result.report, _resolve_release_url(update_state, repo, target_version))

        # The community block is added after sanitizing: it is built from
        # structured data (its issue titles are escaped), not model output.
        result.community = community
        if not result.error:
            result.report = insert_before_footer(
                result.report, format_community_signal(result.community, target_version)
            )

        # Store results
        self._store_result(result)

        # Output results
        if result.error:
            self.status = "error"
            await self._async_output_error(result)
        else:
            self.status = "report_ready"
            await self._async_output_results(result)
            await self._async_persist_pending(result, entity_id)

        self._async_notify_listeners()

    async def _async_defer_if_too_new(
        self,
        component_name: str,
        current_version: str,
        target_version: str,
        repo: str | None,
        entity_id: str | None,
    ) -> bool:
        """Hold back an automatic analysis until the release is old / adopted enough."""
        min_age = int(self._get_option(CONF_MIN_RELEASE_AGE_DAYS, DEFAULT_MIN_RELEASE_AGE_DAYS) or 0)
        min_adoption = float(self._get_option(CONF_MIN_ADOPTION_PCT, DEFAULT_MIN_ADOPTION_PCT) or 0)
        if min_age <= 0 and min_adoption <= 0:
            return False

        session: ClientSession = async_get_clientsession(self.hass)
        signal = await self._async_get_community_signal(
            session, repo, current_version, target_version, include_issues=False
        )
        reason = deferral_reason(signal, min_age, min_adoption)
        if reason is None:
            return False

        _LOGGER.info("Deferring analysis of %s %s: %s", component_name, target_version, reason)
        # A report for an older target of this update is stale now; keep it
        # only if it is for the release being held back.
        previous = self.reports.get(component_name)
        if previous is not None and previous.target_version != target_version:
            del self.reports[component_name]
            self._rebuild_summary()
        self.deferred[entity_id or component_name] = {
            "component_name": component_name,
            "entity_id": entity_id,
            "target_version": target_version,
            "reason": reason,
        }
        self._async_notify_listeners()
        return True

    async def async_recheck_deferred(self) -> None:
        """Re-run the gate for deferred updates; analyze the ones now ready."""
        scan_on_update = self._get_option(CONF_SCAN_ON_UPDATE, DEFAULT_SCAN_ON_UPDATE)
        scan_hacs = self._get_option(CONF_SCAN_HACS, DEFAULT_SCAN_HACS)
        for key, info in list(self.deferred.items()):
            entity_id = info.get("entity_id")
            state = self.hass.states.get(entity_id) if entity_id else None
            is_core = entity_id == HA_CORE_UPDATE_ENTITY
            if (
                state is None
                or state.state != "on"  # installed, skipped or withdrawn meanwhile
                or not scan_on_update  # automatic analysis turned off since deferral
                or (not is_core and not scan_hacs)
            ):
                self.deferred.pop(key, None)
                continue
            if is_core:
                await self.async_analyze_core_update(automatic=True)
            else:
                await self.async_analyze_hacs_update(entity_id, automatic=True)
        self._async_notify_listeners()

    async def _async_get_community_signal(
        self,
        session: ClientSession,
        repo: str | None,
        current_version: str,
        target_version: str,
        include_issues: bool = True,
    ) -> CommunitySignal:
        """Best-effort release age and adoption for the target version."""
        signal = CommunitySignal()
        try:
            if repo is None:
                dates = await async_get_core_release_dates(session)
                signal.release_date = dates.get(target_version)
                signal.adoption = await async_get_core_adoption(session, target_version)
                if include_issues and self._get_option(CONF_INCLUDE_ISSUES, DEFAULT_INCLUDE_ISSUES):
                    first = earliest_release_in_range(dates, current_version, target_version)
                    if first is not None:
                        signal.issues_since, since = first
                        signal.issues = await async_get_core_issues(session, since, _loaded_domains(self.hass))
            else:
                signal.release_date = await async_get_release_date(session, repo, target_version)
                domain = await async_find_custom_integration_domain(self.hass, repo)
                if domain:
                    signal.adoption = await async_get_custom_adoption(session, domain, target_version)
        except Exception:
            _LOGGER.warning("Failed to gather community signal for %s", target_version, exc_info=True)
        return signal

    async def _async_persist_pending(self, result: AnalysisResult, entity_id: str | None) -> None:
        """Save the pre-upgrade plan so we can re-run it after the upgrade lands."""
        if not self._get_option(CONF_POST_UPGRADE_CHECK, DEFAULT_POST_UPGRADE_CHECK):
            return
        if entity_id is None:
            # user-specified version (async_analyze_version) — no entity to watch
            return
        if not result.check_tasks or not result.check_results:
            # single-pass fallback or no checks ran
            return
        if not result.target_version or result.target_version == result.current_version:
            return

        entry = self.pending_store.make_entry(
            upgrade_type=result.upgrade_type,
            component_name=result.component_name,
            entity_id=entity_id,
            from_version=result.current_version,
            target_version=result.target_version,
            check_tasks=[check_task_to_dict(t) for t in result.check_tasks],
            pre_results=[check_result_to_dict(r) for r in result.check_results],
        )
        try:
            await self.pending_store.async_upsert(entry)
        except Exception:
            _LOGGER.exception("Failed to persist pending pre-upgrade plan")

    def _store_result(self, result: AnalysisResult) -> None:
        """Store analysis results on the coordinator."""
        # Store per-component
        self.reports[result.component_name] = result
        self.last_analysis = datetime.now(tz=UTC).isoformat()
        self._rebuild_summary()

        # Track latest component for version display
        self.current_version = result.current_version
        self.available_version = result.target_version
        community = result.community
        self.release_age_days = community.release_age_days() if community else None
        self.adoption_pct = community.adoption.pct if community and community.adoption else None

    def _rebuild_summary(self) -> None:
        """Recompute combined risk, breaking count and report from self.reports."""
        total_breaking = sum(r.breaking_change_count for r in self.reports.values() if not r.error)
        self.breaking_change_count = total_breaking

        # Set risk to highest across all reports
        risk_order = {"unknown": 0, "low": 1, "medium": 2, "high": 3}
        max_risk = max(
            (risk_order.get(r.risk_level, 0) for r in self.reports.values() if not r.error),
            default=0,
        )
        self.risk_level = {v: k for k, v in risk_order.items()}[max_risk]

        # Build combined report with anchors for deep-linking from notifications
        sections = []
        for name, r in self.reports.items():
            anchor = _component_anchor(name)
            if r.error:
                sections.append(f'<a id="{anchor}"></a>\n\n# {name}\n\nError: {describe_agent_error(r.error)}')
            else:
                sections.append(f'<a id="{anchor}"></a>\n\n{r.report}')
        self.report = "\n\n---\n\n".join(sections) or None

    async def _async_output_results(self, result: AnalysisResult) -> None:
        """Create notifications, repair issues, and fire events."""
        # Persistent notification
        title = f"Upgrade Advisor: {result.component_name} {result.current_version} → {result.target_version}"
        dashboard_path = self._get_option(CONF_DASHBOARD_PATH, DEFAULT_DASHBOARD_PATH)
        anchor = _component_anchor(result.component_name)
        if dashboard_path:
            dashboard_link = f"[View full report](/{dashboard_path}#{anchor})"
        else:
            dashboard_link = (
                'View the full report with a Markdown card: `{{ state_attr("sensor.upgrade_advisor", "report") }}`'
            )
        if result.breaking_change_count > 0:
            message = (
                f"**Risk: {result.risk_level.upper()}** | "
                f"**Breaking changes: {result.breaking_change_count}**\n\n"
                f"{dashboard_link}"
            )
        else:
            message = f"**Risk: {result.risk_level.upper()}** | No breaking changes found.\n\n{dashboard_link}"
        # Use component name in notification_id so each update gets its own notification
        safe_name = result.component_name.lower().replace(" ", "_")[:30]
        async_create_notification(self.hass, message, title=title, notification_id=f"{DOMAIN}_{safe_name}")

        # Repair issues — one per component+version
        create_repairs = self._get_option(CONF_CREATE_REPAIRS, DEFAULT_CREATE_REPAIRS)
        if create_repairs and result.breaking_change_count > 0:
            # Delete first to force re-creation with current translations
            issue_id = f"breaking_changes_{safe_name}_{result.target_version}"
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            ir.async_create_issue(
                self.hass,
                domain=DOMAIN,
                issue_id=f"breaking_changes_{safe_name}_{result.target_version}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="breaking_changes_found",
                translation_placeholders={
                    "component": result.component_name,
                    "version": result.target_version,
                    "count": str(result.breaking_change_count),
                    "risk": result.risk_level,
                },
            )

        # Fire event
        event_entity = self.hass.data[DOMAIN].get(self.entry.entry_id, {}).get("event_entity")
        if event_entity is not None:
            event_entity.fire_report_event(
                {
                    "upgrade_type": result.upgrade_type,
                    "component_name": result.component_name,
                    "current_version": result.current_version,
                    "target_version": result.target_version,
                    "risk_level": result.risk_level,
                    "breaking_change_count": result.breaking_change_count,
                    "report": result.report,
                }
            )

    async def _async_output_error(self, result: AnalysisResult) -> None:
        """Create a notification when analysis fails."""
        safe_name = result.component_name.lower().replace(" ", "_")[:30]
        title = f"Upgrade Advisor: {result.component_name} analysis failed"
        message = f"**Error:** {describe_agent_error(result.error)}"
        async_create_notification(self.hass, message, title=title, notification_id=f"{DOMAIN}_{safe_name}_error")

    async def async_run_post_upgrade_checks(self) -> None:
        """Re-run pending check plans whose target matches the installed version."""
        if not self._get_option(CONF_POST_UPGRADE_CHECK, DEFAULT_POST_UPGRADE_CHECK):
            return

        try:
            await self.pending_store.async_prune_stale()
            entries = await self.pending_store.async_load()
        except Exception:
            _LOGGER.exception("Failed to load pending post-upgrade store")
            return

        for entry in entries:
            state = self.hass.states.get(entry.entity_id)
            if state is None:
                continue
            installed = state.attributes.get("installed_version", "")
            if not installed:
                continue
            if installed != entry.target_version:
                # either the upgrade hasn't happened yet or it was superseded
                continue
            try:
                await self._run_single_post_upgrade(entry)
            except Exception:
                _LOGGER.exception("Post-upgrade check failed for %s", entry.component_name)
            finally:
                try:
                    await self.pending_store.async_remove(entry.entity_id, entry.target_version)
                except Exception:
                    _LOGGER.exception("Failed to clear pending entry for %s", entry.component_name)

    async def _run_single_post_upgrade(self, entry: PendingAnalysis) -> None:
        """Replay a single pending plan and emit the post-upgrade report."""
        _LOGGER.info(
            "Running post-upgrade checks for %s %s → %s",
            entry.component_name,
            entry.from_version,
            entry.target_version,
        )
        tasks = [check_task_from_dict(t) for t in entry.check_tasks]
        if not tasks:
            return

        post_results: list[CheckResult] = await async_run_checks(self.hass, tasks)

        pre_results = [check_result_from_dict(r) for r in entry.pre_results]
        pre_by_title = {r.title: r for r in pre_results}

        pairs: list[tuple[str, str, str, str, bool, bool]] = []
        for post in post_results:
            pre = pre_by_title.get(post.title)
            if pre is None:
                pairs.append(
                    (
                        post.title,
                        post.severity,
                        "(not recorded pre-upgrade)",
                        post.detail,
                        True,
                        post.passed,
                        post.check_id,
                    )
                )
            else:
                pairs.append(
                    (
                        post.title,
                        post.severity,
                        pre.detail,
                        post.detail,
                        pre.passed,
                        post.passed,
                        post.check_id,
                    )
                )

        pairs_text = format_check_pairs(pairs)
        prompt = build_post_upgrade_prompt(
            upgrade_type=entry.upgrade_type,
            component_name=entry.component_name,
            from_version=entry.from_version,
            target_version=entry.target_version,
            check_pairs=pairs_text,
        )

        agent_id = self.agent_id
        try:
            response_text = await async_converse_with_agent(self.hass, agent_id, prompt)
        except Exception:
            _LOGGER.exception("Post-upgrade LLM summary failed; falling back to raw pairs")
            response_text = (
                f"# Post-upgrade results for {entry.component_name} "
                f"{entry.from_version} → {entry.target_version}\n\n"
                f"{pairs_text}"
            )
            status, regressions = (
                "unknown",
                sum(
                    1
                    for p in post_results
                    if not p.passed and not is_unverified(p) and pre_by_title.get(p.title, p).passed
                ),
            )
        else:
            status, regressions = parse_post_upgrade_response(response_text)

        # Sanitize once, then use the sanitized text at every output boundary
        # below — the event payload is published just like the attribute.
        response_text = sanitize_report(response_text)

        self.post_upgrade_report = response_text
        self.post_upgrade_status = status
        self.post_upgrade_regressions = regressions
        self.last_post_upgrade_check = datetime.now(tz=UTC).isoformat()

        event_entity = self.hass.data[DOMAIN].get(self.entry.entry_id, {}).get("event_entity")
        if event_entity is not None:
            event_entity.fire_post_upgrade_event(
                {
                    "upgrade_type": entry.upgrade_type,
                    "component_name": entry.component_name,
                    "from_version": entry.from_version,
                    "target_version": entry.target_version,
                    "status": status,
                    "regressions": regressions,
                    "report": response_text,
                }
            )

        # Surface as a persistent notification too so the user sees it
        safe_name = entry.component_name.lower().replace(" ", "_")[:30]
        title = f"Upgrade Advisor: {entry.component_name} post-upgrade ({entry.target_version})"
        if regressions > 0:
            message = f"**Status: {status.upper()}** | **Regressions: {regressions}**"
        else:
            message = f"**Status: {status.upper()}** | No regressions detected."
        async_create_notification(self.hass, message, title=title, notification_id=f"{DOMAIN}_{safe_name}_post")

        self._async_notify_listeners()

    def _get_hacs_component_list(self) -> str:
        """List installed Marketplace (HACS) components from their update entities."""
        lines: list[str] = []
        for state in self.hass.states.async_all("update"):
            if state.entity_id == HA_CORE_UPDATE_ENTITY or not _is_component_update(self.hass, state):
                continue
            installed = state.attributes.get("installed_version", "?")
            update_available = " (update available)" if state.state == "on" else ""
            lines.append(f"- {state.name}: {installed}{update_available}")

        return "\n".join(lines) if lines else "No Marketplace (HACS) components detected."


def _is_component_update(hass: HomeAssistant, state: State) -> bool:
    """Whether an update entity tracks a Marketplace (HACS) or other GitHub-released component.

    Marketplace (2026.11+) and HACS update entities are recognized by the
    integration that owns them, so they are listed even when their release
    link is not a GitHub URL. Any other update entity counts when its
    release_url is a GitHub repository URL, since that is where release notes are read.
    """
    entry = er.async_get(hass).async_get(state.entity_id)
    if entry is not None and entry.platform in MARKETPLACE_DOMAINS:
        return True
    return _extract_repo_from_url(state.attributes.get("release_url")) is not None


def _resolve_release_url(update_state: State | None, repo: str | None, target_version: str) -> str:
    """Pick the best release-notes URL: entity attribute, else the GitHub tag page."""
    if update_state is not None:
        url = update_state.attributes.get("release_url") or ""
        if url:
            return url
    if repo:
        return f"https://github.com/{repo}/releases/tag/{target_version}"
    return f"https://github.com/home-assistant/core/releases/tag/{target_version}"


def _loaded_domains(hass: HomeAssistant) -> set[str]:
    """Top-level integration domains loaded in this installation."""
    return {component for component in hass.config.components if "." not in component}


def _component_anchor(name: str) -> str:
    """Build a URL-safe anchor ID from a component name."""
    return name.lower().replace(" ", "-")


def _extract_repo_from_url(url: str | None) -> str | None:
    """Extract owner/repo from a GitHub URL, or None if it is not one."""
    # e.g., https://github.com/owner/repo/releases/tag/v1.0.0
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    # Match the host exactly: a "github.com" substring would also accept
    # e.g. https://github.com.example/ or https://example.com/?github.com/a/b
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in GITHUB_HOSTS:
        return None
    path_parts = [part for part in parsed.path.split("/") if part]
    if len(path_parts) >= 2:
        return f"{path_parts[0]}/{path_parts[1]}"
    return None


def _cleanup_stale_repairs(hass: HomeAssistant) -> None:
    """Remove repair issues from older versions that used different issue_id formats."""
    issue_reg = ir.async_get(hass)
    stale = [
        issue_id
        for (domain, issue_id) in issue_reg.issues
        if domain == DOMAIN and not issue_id.startswith("breaking_changes_")
    ]
    # Also clean up old format: "breaking_changes_{version}" (no component name)
    for domain, issue_id in issue_reg.issues:
        if domain == DOMAIN and issue_id.startswith("breaking_changes_"):
            # Old format had just version like "breaking_changes_2026.4.0"
            # New format has component: "breaking_changes_home_assistant_2026.4.0"
            parts = issue_id.replace("breaking_changes_", "").split("_")
            # If it looks like just a version number (starts with digit), it's old format
            if parts and parts[0][:1].isdigit():
                stale.append(issue_id)
    for issue_id in stale:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        _LOGGER.info("Cleaned up stale repair issue: %s", issue_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Upgrade Advisor from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Clean up stale repair issues from older versions that used different issue_id formats
    _cleanup_stale_repairs(hass)

    coordinator = UpgradeAdvisorCoordinator(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = {"coordinator": coordinator}

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register services (only once)
    if len(hass.data[DOMAIN]) == 1:
        async_register_services(hass)

    # Set up update entity listeners
    _setup_update_listeners(hass, entry, coordinator)

    return True


@callback
def _setup_update_listeners(hass: HomeAssistant, entry: ConfigEntry, coordinator: UpgradeAdvisorCoordinator) -> None:
    """Set up listeners for update entity state changes.

    On startup, entities transition from None → current state, which looks like a
    new update. Instead of reacting to each one individually (causing races), we
    track whether startup has completed and handle the two cases differently:
    - Startup: ignore individual transitions, run one sequential scan of all updates
    - Runtime: react to individual transitions as they happen
    """
    startup_complete = False

    @callback
    def _on_update_available(event: Event) -> None:
        """Handle update entity state change (HA core only)."""
        if not startup_complete:
            return
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state != "on":
            return
        if old_state is not None and old_state.state == "on":
            return
        scan_on_update = entry.options.get(CONF_SCAN_ON_UPDATE, DEFAULT_SCAN_ON_UPDATE)
        if scan_on_update:
            hass.async_create_task(coordinator.async_analyze_core_update(automatic=True))

    @callback
    def _on_any_state_change(event: Event) -> None:
        """Watch for Marketplace (HACS) update entities becoming available at runtime."""
        if not startup_complete:
            return
        entity_id = event.data.get("entity_id", "")
        if not entity_id.startswith("update.") or entity_id == HA_CORE_UPDATE_ENTITY:
            return
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state != "on":
            return
        if old_state is not None and old_state.state == "on":
            return
        if not _is_component_update(hass, new_state):
            return
        if entry.options.get(CONF_SCAN_HACS, DEFAULT_SCAN_HACS):
            hass.async_create_task(coordinator.async_analyze_hacs_update(entity_id, automatic=True))

    entry.async_on_unload(async_track_state_change_event(hass, [HA_CORE_UPDATE_ENTITY], _on_update_available))
    entry.async_on_unload(hass.bus.async_listen("state_changed", _on_any_state_change))

    async def _recheck_deferred(_now: Any = None) -> None:
        if coordinator.deferred:
            await coordinator.async_recheck_deferred()

    entry.async_on_unload(async_track_time_interval(hass, _recheck_deferred, DEFERRED_RECHECK_INTERVAL))

    async def _run_startup_scan(_now: Any = None) -> None:
        """Run a single sequential scan of all pending updates."""
        nonlocal startup_complete
        # Post-upgrade first: an upgrade may have just landed, so we want to
        # verify it before we treat any new "on" update entities as fresh work.
        if entry.options.get(CONF_POST_UPGRADE_CHECK, DEFAULT_POST_UPGRADE_CHECK):
            try:
                await coordinator.async_run_post_upgrade_checks()
            except Exception:
                _LOGGER.exception("Post-upgrade scan raised")
        if entry.options.get(CONF_SCAN_ON_UPDATE, DEFAULT_SCAN_ON_UPDATE):
            await coordinator.async_analyze_available_update(automatic=True)
        startup_complete = True

    @callback
    def _schedule_startup_scan(_event: Event | None = None) -> None:
        """Schedule the startup scan after a delay for entities to become available."""
        nonlocal startup_complete
        scan_on_update = entry.options.get(CONF_SCAN_ON_UPDATE, DEFAULT_SCAN_ON_UPDATE)
        post_upgrade = entry.options.get(CONF_POST_UPGRADE_CHECK, DEFAULT_POST_UPGRADE_CHECK)
        if not scan_on_update and not post_upgrade:
            startup_complete = True
            return
        _LOGGER.debug(
            "Scheduling startup scan in %d seconds to allow entities to initialize",
            STARTUP_DELAY_SECONDS,
        )
        entry.async_on_unload(async_call_later(hass, STARTUP_DELAY_SECONDS, _run_startup_scan))

    # Run the startup scan after HA is fully started
    if hass.is_running:
        _schedule_startup_scan()
    else:
        hass.bus.async_listen_once("homeassistant_started", _schedule_startup_scan)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            async_unregister_services(hass)
            hass.data.pop(DOMAIN)
    return unload_ok
