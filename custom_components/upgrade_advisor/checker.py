"""Automated verification checks for upgrade breaking changes."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import aiohttp
import regex
from awesomeversion import AwesomeVersion
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .sanitize import strip_markup

_LOGGER = logging.getLogger(__name__)


@dataclass
class CheckResult:
    """Result of a single verification check."""

    check_id: str
    title: str
    passed: bool
    detail: str
    severity: str = "info"  # breaking, warning, info, post_upgrade


@dataclass
class CheckTask:
    """A structured check to perform."""

    check: str
    title: str
    severity: str = "info"
    context: str = ""
    if_found: str = ""
    if_not_found: str = ""
    # Check-specific params
    pattern: str = ""
    # Optional second regex applied to each line that already matched `pattern`.
    # Lines that match `unaffected_shape` are dropped from the result — they
    # represent the feature being used correctly, not the bug shape the fix
    # is about. Use this to separate "uses the feature" from "hit by the bug."
    unaffected_shape: str = ""
    files: str = "*.yaml"
    # Confines a grep_remote_config search to one top-level YAML block, so a
    # pattern aimed at the wrong part of the file returns nothing instead of
    # quoting unrelated lines as evidence.
    section: str = ""
    integration: str = ""
    domain: str = ""
    entity_id: str = ""
    component: str = ""


def check_task_to_dict(task: CheckTask) -> dict:
    """Serialize a CheckTask for persistent storage."""
    return asdict(task)


def check_task_from_dict(data: dict) -> CheckTask:
    """Rebuild a CheckTask from persisted state, ignoring unknown fields."""
    valid = {f.name for f in fields(CheckTask)}
    return CheckTask(**{k: v for k, v in data.items() if k in valid})


def check_result_to_dict(result: CheckResult) -> dict:
    """Serialize a CheckResult for persistent storage."""
    return asdict(result)


def check_result_from_dict(data: dict) -> CheckResult:
    """Rebuild a CheckResult from persisted state, ignoring unknown fields."""
    valid = {f.name for f in fields(CheckResult)}
    return CheckResult(**{k: v for k, v in data.items() if k in valid})


def _as_str(value: object) -> str:
    """Coerce a model-authored JSON field to a string; null becomes empty."""
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def parse_check_tasks(raw_json: str) -> list[CheckTask]:
    """Parse LLM output into structured check tasks."""
    # Extract JSON array from the response (LLM may wrap it in markdown)
    match = re.search(r"\[.*\]", raw_json, re.DOTALL)
    if not match:
        _LOGGER.warning("No JSON array found in LLM check output")
        return []

    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError:
        _LOGGER.warning("Failed to parse check tasks JSON")
        return []

    tasks: list[CheckTask] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        check = _as_str(item.get("check")) or "unknown"
        severity = _as_str(item.get("severity")) or "info"
        # A service_exists check runs before the upgrade, so a failure means
        # the service is missing now — never a breaking change in the release.
        # The prompt says so; this holds it when the planner disagrees.
        if check == "service_exists" and severity == "breaking":
            severity = "warning"
        pattern = item.get("pattern")
        # A server_version minimum written as a JSON number has already lost
        # information (3.10 parses as 3.1), so drop it: the check then reports
        # UNVERIFIED instead of comparing against the wrong version.
        if check == "server_version" and not isinstance(pattern, str):
            pattern = ""
        # These strings are model-authored and get echoed back into the
        # phase-3 prompt, so an injected instruction would ride along with
        # the check results. Flatten any markup before storing them.
        tasks.append(
            CheckTask(
                check=check,
                title=strip_markup(_as_str(item.get("title")) or f"Check {i + 1}"),
                severity=severity,
                context=strip_markup(_as_str(item.get("context"))),
                if_found=strip_markup(_as_str(item.get("if_found"))),
                if_not_found=strip_markup(_as_str(item.get("if_not_found"))),
                pattern=_as_str(pattern),
                unaffected_shape=_as_str(item.get("unaffected_shape")),
                files=_as_str(item.get("files")) or "*.yaml",
                section=_as_str(item.get("section")),
                integration=_as_str(item.get("integration")),
                domain=_as_str(item.get("domain")),
                entity_id=_as_str(item.get("entity_id")),
                component=_as_str(item.get("component")),
            )
        )
    return tasks


async def async_run_checks(hass: HomeAssistant, tasks: list[CheckTask]) -> list[CheckResult]:
    """Execute all check tasks and return results."""
    results: list[CheckResult] = []
    for task in tasks:
        try:
            result = await _run_single_check(hass, task)
            results.append(result)
        except Exception:
            _LOGGER.exception("Check failed: %s", task.title)
            results.append(
                CheckResult(
                    check_id=task.check,
                    title=task.title,
                    passed=False,
                    detail="Check failed with an error",
                    severity=task.severity,
                )
            )
    return results


async def _run_single_check(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Run a single check task."""
    dispatch = {
        "grep_config": _check_grep_config,
        "grep_remote_config": _check_grep_remote_config,
        "entity_available": _check_entity_available,
        "automation_references": _check_automation_references,
        "unavailable_entities": _check_unavailable_entities,
        "backup_recent": _check_backup_recent,
        "service_exists": _check_service_exists,
        "entity_count": _check_entity_count,
        "server_version": _check_server_version,
    }

    handler = dispatch.get(task.check)
    if handler is None:
        return CheckResult(
            check_id=task.check,
            title=task.title,
            passed=True,
            detail=f"Unknown check type '{task.check}' — skipped",
            severity="info",
        )

    return await handler(hass, task)


_MAX_FILE_SIZE_BYTES = 2_000_000
_MAX_PATTERN_LENGTH = 200
_MAX_LINE_LENGTH = 1000
_MAX_MATCHES = 50
_MAX_MATCH_DISPLAY_LENGTH = 200
# Hard per-search execution bound (regex module timeout). The heuristic below
# rejects the obvious catastrophic shapes; this catches everything it misses.
_REGEX_TIMEOUT_SECONDS = 0.25

# A quantifier applied to a group that itself contains a quantifier — the
# classic catastrophic-backtracking shape (e.g. `(a+)+` or `(a{2,})+`).
_NESTED_QUANTIFIER = re.compile(r"\([^)]*[*+{][^)]*\)\s*[*+{]")

# Narrow list, used to REJECT search patterns. Kept tight on purpose:
# over-rejecting here would block legitimate deprecation checks, since a
# lone `api_key:` search is a reasonable thing for a release note to want.
_SECRET_KEYWORDS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "api_key",
    "apikey",
    "secret",
    "credential",
    "bearer",
    "private_key",
)

# Broad lists, used only to REDACT values. Aggressive is correct here:
# masking one extra value costs nothing, missing one leaks a credential.
# Long names are matched anywhere in the key; short ones only as whole
# tokens, so `auth` does not fire on `author`.
_CREDENTIAL_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "credential",
    "token",
    "apikey",
    "api_key",
    "private_key",
    "bearer",
    "signature",
    "session",
    "cookie",
    "webhook",
)
_CREDENTIAL_KEY_TOKENS = frozenset({"key", "keys", "psk", "pwd", "auth", "salt", "pin", "otp", "hash", "iv"})

_ASSIGNMENT = re.compile(r"^((?:-\s+)?[\"']?[\w.-]+[\"']?\s*[:=]\s*)(\S.*)$")
# A key with no value (`device_class:`) — often the bug shape itself.
_BARE_KEY = re.compile(r"^(?:-\s+)?[\"']?[\w.-]+[\"']?\s*[:=]\s*$")
# `key: value` pairs inside a line that is not a plain assignment, e.g. the
# flow-style `{token: abc, url: xyz}`.
_INLINE_ASSIGNMENT = re.compile(r"([\w.-]+[\"']?\s*[:=]\s*)([^,}\]\s]+)")

# A value is emitted verbatim only when it is recognizably harmless. These are
# deliberately narrow: the report needs the config *shape* to classify a bug,
# never the value, so anything unrecognized is masked regardless of the key.
_YAML_KEYWORDS = frozenset({"true", "false", "null", "none", "yes", "no", "on", "off"})
_NUMBER_OR_VERSION = re.compile(r"^-?\d+(?:\.\d+)*$")
_TEMPLATE = re.compile(r"^\{\{.*\}\}$")
_DOTTED_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+$")
# Letters only — a value mixing letters and digits (`hunter2`, `cGFzc3dvcmQ`)
# is not distinguishable from a credential by shape, so it is masked.
_PLAIN_WORD = re.compile(r"^[a-z][a-z_-]{0,19}$")
_HEXISH = re.compile(r"^[0-9a-f]{8,}$")


def _is_benign_value(value: str) -> bool:
    """True only for values that cannot plausibly be a credential."""
    value = value.strip().strip("\"'").strip()
    if not value:
        return True
    if value.lower() in _YAML_KEYWORDS:
        return True
    if _NUMBER_OR_VERSION.match(value) or _TEMPLATE.match(value):
        return True
    if _DOTTED_IDENTIFIER.match(value):
        return True
    return bool(_PLAIN_WORD.match(value)) and not _HEXISH.match(value)


# A pattern with no literal run of 3+ characters (`.`, `.*`, `^.*$`, `\S+`)
# matches everything, which turns a check into a wholesale config dump.
_LITERAL_RUN = re.compile(r"[A-Za-z0-9_]{3,}")

_SENSITIVE_FILENAME_PARTS = (
    "secret",
    "credential",
    "token",
    "password",
    "passwd",
    "known_devices",
    "key",
)


def validate_check_pattern(pattern: str) -> str | None:
    """Validate a model-supplied regex. Returns a rejection reason, or None if OK.

    The pattern originates from LLM output steered by third-party release
    notes, so it is untrusted: bound its size, refuse catastrophic-
    backtracking shapes, refuse patterns that hunt for credentials, and
    refuse patterns so broad they would harvest the config wholesale.
    """
    if len(pattern) > _MAX_PATTERN_LENGTH:
        return f"pattern exceeds {_MAX_PATTERN_LENGTH} characters"
    try:
        regex.compile(pattern)
    except regex.error as err:
        return f"invalid regex: {err}"
    if _NESTED_QUANTIFIER.search(pattern):
        return "nested quantifiers (catastrophic backtracking risk)"
    lowered = pattern.lower()
    if sum(1 for kw in _SECRET_KEYWORDS if kw in lowered) >= 2:
        return "matches multiple credential keywords — refusing to search for secrets"
    if not _LITERAL_RUN.search(pattern):
        return "pattern has no literal text — too broad to be a bug shape"
    return None


def _is_credential_key(key: str) -> bool:
    """True if the assignment key names something credential-like."""
    lowered = key.lower()
    if any(part in lowered for part in _CREDENTIAL_KEY_SUBSTRINGS):
        return True
    return any(token in _CREDENTIAL_KEY_TOKENS for token in re.split(r"[^a-z0-9]+", lowered))


def _redact_matched_line(line: str) -> str:
    """Mask the value of a matched config line before it is reported.

    Redaction is default-deny by value shape, not just by key name — a
    denylist of key names can never cover every integration's wording
    (`encryption_key`, `noise_psk`, `passphrase`, ...).
    """
    line = line.strip()[:_MAX_MATCH_DISPLAY_LENGTH]
    match = _ASSIGNMENT.match(line)
    if match is None:
        # A bare key carries no value, and is often the bug shape itself.
        if _BARE_KEY.match(line):
            return line
        # An unrecognized shape must not fall through unmasked — scrub every
        # `key: value` pair we can find inside it (flow-style YAML, quoted
        # keys with spaces) rather than trusting the line wholesale.
        if ":" in line or "=" in line:
            return _INLINE_ASSIGNMENT.sub(_redact_inline_pair, line)
        return line

    prefix, value = match.group(1), match.group(2).strip()
    # A `!secret` reference names a secret but does not contain one.
    if value.lower().startswith("!secret"):
        return line
    if _is_credential_key(prefix) or not _is_benign_value(value):
        return f"{prefix}<redacted>"
    return line


def _redact_inline_pair(match: re.Match[str]) -> str:
    """Mask one `key: value` pair found inside an unparsed line."""
    prefix, value = match.group(1), match.group(2)
    if value.lower().startswith("!secret"):
        return match.group(0)
    if _is_credential_key(prefix) or not _is_benign_value(value):
        return f"{prefix}<redacted>"
    return match.group(0)


def _is_sensitive_file(path: Path) -> bool:
    """Files that must never be grepped: secrets files and the .storage tree."""
    if any(part == ".storage" for part in path.parts):
        return True
    name = path.name.lower()
    return any(part in name for part in _SENSITIVE_FILENAME_PARTS)


def _grep_files_sync(
    config_dir: Path,
    glob_patterns: list[str],
    compiled: regex.Pattern,
    disqualifier: regex.Pattern | None,
    qualifier: regex.Pattern | None = None,
) -> tuple[list[str], int, int, int]:
    """Walk the config tree and grep matching lines. Runs in an executor.

    Skips secrets files and the .storage tree, bounds line length before
    matching, redacts credential values from matched lines, and stops after
    _MAX_MATCHES matches. Each search carries a hard timeout; TimeoutError
    propagates to the caller. When `qualifier` is set, a line that matches
    `pattern` is kept only if it also matches `qualifier` — used to scope
    entity-rename checks to entity IDs that actually belong to the
    integration being upgraded. Returns (matches, disqualified_count,
    out_of_scope_count, files_searched).
    """
    search_files: list[Path] = []
    for pattern in glob_patterns:
        search_files.extend(config_dir.glob(pattern))

    seen: set[Path] = set()
    unique_files: list[Path] = []
    for f in search_files:
        if f not in seen and not _is_sensitive_file(f):
            seen.add(f)
            unique_files.append(f)

    matches: list[str] = []
    disqualified = 0
    out_of_scope = 0
    files_searched = 0
    for search_file in unique_files:
        if len(matches) >= _MAX_MATCHES:
            break
        try:
            if search_file.stat().st_size > _MAX_FILE_SIZE_BYTES:
                continue
            content = search_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        files_searched += 1
        try:
            relative = search_file.relative_to(config_dir)
        except ValueError:
            relative = search_file
        file_matches, file_disqualified, file_out_of_scope = _grep_text(
            content, str(relative), compiled, disqualifier, qualifier, _MAX_MATCHES - len(matches)
        )
        matches.extend(file_matches)
        disqualified += file_disqualified
        out_of_scope += file_out_of_scope
    return matches, disqualified, out_of_scope, files_searched


def _grep_text(
    content: str,
    label: str,
    compiled: regex.Pattern,
    disqualifier: regex.Pattern | None,
    qualifier: regex.Pattern | None,
    limit: int,
) -> tuple[list[str], int, int]:
    """Grep one blob of text. Returns (matches, disqualified, out_of_scope).

    Shared by the local and remote config searches, so both get the same line
    bound, per-search timeout (TimeoutError propagates) and redaction. Matches
    are `label:line_num: content`, which the summary's grounding rule and
    verify_report_citations rely on.
    """
    matches: list[str] = []
    disqualified = 0
    out_of_scope = 0
    for line_num, line in enumerate(content.split("\n"), 1):
        if len(matches) >= limit:
            break
        line = line[:_MAX_LINE_LENGTH]
        if not compiled.search(line, timeout=_REGEX_TIMEOUT_SECONDS):
            continue
        if disqualifier is not None and disqualifier.search(line, timeout=_REGEX_TIMEOUT_SECONDS):
            disqualified += 1
            continue
        if qualifier is not None and not qualifier.search(line, timeout=_REGEX_TIMEOUT_SECONDS):
            out_of_scope += 1
            continue
        matches.append(f"{label}:{line_num}: {_redact_matched_line(line)}")
    return matches, disqualified, out_of_scope


def _build_entity_scope(hass: HomeAssistant, integration: str, domain: str = "") -> regex.Pattern | None:
    """Compile a regex matching any entity ID registered to `integration`.

    Used to scope entity-targeting pattern checks (e.g. rename suffixes like
    `_status`) to the integration actually being upgraded, so entities from
    unrelated integrations that happen to share the naming shape are not
    flagged. Returns None when the integration has no registered entities.
    """
    entity_ids = _get_entity_ids_for_integration(hass, integration, domain=domain)
    if not entity_ids:
        return None
    # Word-boundary anchors so a registered ID that is a prefix of a longer
    # unrelated identifier (sensor.fordpass_charge vs an unrelated template
    # sensor.fordpass_charge_status) does not satisfy the scope.
    alternation = "|".join(regex.escape(eid) for eid in entity_ids)
    return regex.compile(rf"\b(?:{alternation})\b", regex.IGNORECASE)


def _entity_scope_or_early_pass(
    hass: HomeAssistant, task: CheckTask, check_id: str
) -> tuple[regex.Pattern | None, CheckResult | None]:
    """Resolve the task's entity scope into (qualifier, early_result).

    No scope requested → (None, None). Scope resolves → (qualifier, None).
    Scoped integration has no registered entities → (None, passing result):
    nothing it could match exists, so there is nothing to search for.
    """
    if not task.integration:
        return None, None
    qualifier = _build_entity_scope(hass, task.integration, task.domain)
    if qualifier is not None:
        return qualifier, None
    domain_note = f" in domain {task.domain}" if task.domain else ""
    return None, CheckResult(
        check_id=check_id,
        title=task.title,
        passed=True,
        detail=f"No entities registered to '{task.integration}'{domain_note} — nothing to check.",
        severity=task.severity,
    )


def _format_scope_note(task: CheckTask, out_of_scope: int) -> str:
    """Describe how many pattern matches the entity scope discarded."""
    if not out_of_scope:
        return ""
    return f" ({out_of_scope} match(es) not referencing any '{task.integration}' entity discarded as unrelated)"


async def _check_grep_config(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Search HA config YAML files for a pattern."""
    config_dir = Path(hass.config.path())
    pattern = task.pattern
    if not pattern:
        return CheckResult(
            check_id="grep_config",
            title=task.title,
            passed=True,
            detail="No pattern specified",
            severity=task.severity,
        )

    rejection = validate_check_pattern(pattern)
    if rejection:
        _LOGGER.warning("Rejected grep pattern for '%s': %s (%s)", task.title, pattern, rejection)
        return CheckResult(
            check_id="grep_config",
            title=task.title,
            passed=True,
            detail=f"Check skipped — unsafe search pattern rejected ({rejection})",
            severity="info",
        )

    compiled = regex.compile(pattern, regex.IGNORECASE)
    disqualifier: regex.Pattern | None = None
    if task.unaffected_shape:
        shape_rejection = validate_check_pattern(task.unaffected_shape)
        if shape_rejection is None:
            disqualifier = regex.compile(task.unaffected_shape, regex.IGNORECASE)
        else:
            _LOGGER.warning(
                "Rejected unaffected_shape regex for '%s': %s (%s)",
                task.title,
                task.unaffected_shape,
                shape_rejection,
            )

    qualifier, early_result = _entity_scope_or_early_pass(hass, task, "grep_config")
    if early_result is not None:
        return early_result

    try:
        matches, disqualified, out_of_scope, files_searched = await hass.async_add_executor_job(
            _grep_files_sync,
            config_dir,
            ["*.yaml", "packages/**/*.yaml", "integrations/**/*.yaml", "mqtt/**/*.yaml"],
            compiled,
            disqualifier,
            qualifier,
        )
    except TimeoutError:
        _LOGGER.warning("Grep pattern for '%s' timed out: %s", task.title, pattern)
        return CheckResult(
            check_id="grep_config",
            title=task.title,
            passed=True,
            detail="Check skipped — search pattern timed out (catastrophic backtracking)",
            severity="info",
        )

    disqualified_note = (
        f" ({disqualified} well-formed occurrence(s) filtered out by unaffected_shape)" if disqualified else ""
    )
    scope_note = _format_scope_note(task, out_of_scope)

    if matches:
        match_text = "\n".join(f"  - {m}" for m in matches[:10])
        extra = f"\n  ... and {len(matches) - 10} more" if len(matches) > 10 else ""
        return CheckResult(
            check_id="grep_config",
            title=task.title,
            passed=False,
            detail=(
                f"Found '{pattern}' in {len(matches)} bug-shaped location(s) "
                f"across {files_searched} files{disqualified_note}{scope_note}:\n{match_text}{extra}"
                f"\n\n{task.if_found}"
            ),
            severity=task.severity,
        )

    return CheckResult(
        check_id="grep_config",
        title=task.title,
        passed=True,
        detail=(
            f"Searched {files_searched} YAML files — no bug-shaped matches for "
            f"'{pattern}'{disqualified_note}{scope_note}.\n\n{task.if_not_found}"
        ),
        severity=task.severity,
    )


def _mask_to_section(content: str, section: str) -> tuple[str, bool]:
    """Blank every line outside one top-level YAML block, keeping line numbers.

    Returns (masked_content, section_found). Lines outside the block become
    empty strings rather than being removed, so reported line numbers still
    refer to the real file.
    """
    lines = content.split("\n")
    # Plain, double-quoted and single-quoted keys are all valid YAML.
    key = re.escape(section)
    header = re.compile(rf"^(?:{key}|\"{key}\"|'{key}')\s*:")
    start = next((i for i, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        return "", False

    masked = [""] * len(lines)
    masked[start] = lines[start]
    for j in range(start + 1, len(lines)):
        line = lines[j]
        # A non-blank, non-comment line at column 0 starts the next top-level block.
        if line.strip() and not line[0].isspace() and not line.startswith("#"):
            break
        masked[j] = line
    return "\n".join(masked), True


class RemoteConfigError(Exception):
    """A remote server's configuration could not be read."""


_REMOTE_CONFIG_TIMEOUT = aiohttp.ClientTimeout(total=20)
_MAX_REMOTE_CONFIG_BYTES = _MAX_FILE_SIZE_BYTES


async def _fetch_frigate_config(hass: HomeAssistant, entry: ConfigEntry) -> tuple[str, str]:
    """Fetch Frigate's own config.yml over its HTTP API.

    Frigate runs outside Home Assistant and keeps its configuration on its own
    host, so the only way to check it is to ask Frigate for it. Returns
    (label, text); raises RemoteConfigError if it cannot be read.
    """
    url = (entry.data.get("url") or "").rstrip("/")
    if not url:
        raise RemoteConfigError("the Frigate config entry has no URL")

    session = async_create_clientsession(
        hass,
        verify_ssl=entry.data.get("validate_ssl", True),
        # Frigate is routinely addressed by bare IP, which the default
        # cookie jar refuses to store cookies for.
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    )
    try:
        username = entry.data.get("username") or ""
        if username:
            # The authenticated port (8971) needs a JWT; it comes back as a
            # cookie this session reuses for the config request. The
            # unauthenticated port (5000) has auth disabled and answers
            # /api/login with 404, which is not an error here.
            async with session.post(
                f"{url}/api/login",
                json={"user": username, "password": entry.data.get("password") or ""},
                timeout=_REMOTE_CONFIG_TIMEOUT,
            ) as login_resp:
                if login_resp.status not in (200, 404):
                    raise RemoteConfigError(f"login returned HTTP {login_resp.status}")

        async with session.get(f"{url}/api/config/raw", timeout=_REMOTE_CONFIG_TIMEOUT) as resp:
            if resp.status in (401, 403):
                raise RemoteConfigError(
                    f"/api/config/raw returned HTTP {resp.status} — reading the config requires the admin role"
                )
            if resp.status != 200:
                raise RemoteConfigError(f"/api/config/raw returned HTTP {resp.status}")
            # read(n) returns whatever has arrived, up to n bytes, so keep
            # reading until EOF or one byte past the cap.
            raw = b""
            stream = resp.content
            while len(raw) <= _MAX_REMOTE_CONFIG_BYTES:
                chunk = await stream.read(_MAX_REMOTE_CONFIG_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw += chunk
    finally:
        await session.close()
    if len(raw) > _MAX_REMOTE_CONFIG_BYTES:
        raise RemoteConfigError(f"config is larger than {_MAX_REMOTE_CONFIG_BYTES} bytes")
    body = raw.decode("utf-8", errors="replace")

    # /api/config/raw is labelled text/plain but the body is a JSON-encoded
    # string (a JSONResponse wrapping a str), so it arrives quoted with escaped
    # newlines. Unwrap it, tolerating a future version that sends real text.
    try:
        decoded = json.loads(body)
    except json.JSONDecodeError:
        return "frigate/config.yml", body
    return "frigate/config.yml", decoded if isinstance(decoded, str) else body


# Components whose server-side config this integration knows how to fetch.
_REMOTE_CONFIG_FETCHERS = {
    "frigate": _fetch_frigate_config,
}


def async_remote_config_components(hass: HomeAssistant) -> list[str]:
    """Domains grep_remote_config can actually read on this installation.

    Fed to the planning prompt so the LLM only plans a remote check for a
    component that is both supported here and actually configured.
    """
    return [domain for domain in sorted(_REMOTE_CONFIG_FETCHERS) if hass.config_entries.async_entries(domain)]


def _unverified(task: CheckTask, check_id: str, reason: str) -> CheckResult:
    """A check that could not run. Never reported as clean — see the UNVERIFIED RULE."""
    return CheckResult(
        check_id=check_id, title=task.title, passed=False, detail=f"UNVERIFIED: {reason}", severity=task.severity
    )


async def _check_grep_remote_config(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Search an external server's own config file, fetched live from that server."""
    check_id = "grep_remote_config"
    component = task.component or task.integration
    pattern = task.pattern

    if not component:
        return _unverified(task, check_id, "no component specified for the remote config check")
    if not pattern:
        return _unverified(task, check_id, f"no pattern specified for the {component} config check")

    fetcher = _REMOTE_CONFIG_FETCHERS.get(component)
    if fetcher is None:
        return _unverified(
            task,
            check_id,
            f"{component} keeps its configuration outside Home Assistant and this integration has no "
            "reader for it — its config was NOT searched",
        )

    entries = [e for e in hass.config_entries.async_entries(component) if not e.disabled_by]
    if not entries:
        return CheckResult(
            check_id=check_id,
            title=task.title,
            passed=True,
            detail=f"{component} is not configured in Home Assistant — nothing to check.",
            severity=task.severity,
        )

    rejection = validate_check_pattern(pattern)
    if rejection:
        _LOGGER.warning("Rejected remote grep pattern for '%s': %s (%s)", task.title, pattern, rejection)
        return _unverified(
            task, check_id, f"unsafe search pattern rejected ({rejection}); {component} config not searched"
        )
    compiled = regex.compile(pattern, regex.IGNORECASE)
    disqualifier: regex.Pattern | None = None
    if task.unaffected_shape:
        shape_rejection = validate_check_pattern(task.unaffected_shape)
        if shape_rejection is None:
            disqualifier = regex.compile(task.unaffected_shape, regex.IGNORECASE)
        else:
            _LOGGER.warning(
                "Rejected unaffected_shape regex for '%s': %s (%s)", task.title, task.unaffected_shape, shape_rejection
            )

    # Search every server: a clean first server must not hide an affected
    # second one, and a server that could not be read is never "clean".
    searched: list[str] = []
    no_section: list[str] = []
    unreadable: list[str] = []
    # Matches per server, each with its own budget, so one server's hits can
    # neither use up another's search nor crowd it out of the evidence.
    per_server: list[tuple[str, list[str]]] = []
    disqualified = 0
    for entry in entries:
        name = str(entry.title)
        try:
            label, content = await fetcher(hass, entry)
        except RemoteConfigError as err:
            unreadable.append(f"{name}: could not read the config — {err}")
            continue
        except (aiohttp.ClientError, TimeoutError) as err:
            unreadable.append(f"{name}: could not reach the server — {err}")
            continue
        if len(entries) > 1:
            # Keep the label a path (citations need one) but name the server.
            # The entry id keeps it unique when titles collide or slug alike
            # ("House NVR" and "House_NVR").
            head, _, tail = label.rpartition("/")
            slug = re.sub(r"[^A-Za-z0-9_-]+", "_", name)
            label = f"{head}/{slug}-{entry.entry_id[:8]}/{tail}"
        if task.section:
            content, found = _mask_to_section(content, task.section)
            if not found:
                no_section.append(label)
                continue
        try:
            found_matches, found_disqualified, _ = await hass.async_add_executor_job(
                _grep_text, content, label, compiled, disqualifier, None, _MAX_MATCHES
            )
        except TimeoutError:
            unreadable.append(f"{name}: search pattern timed out")
            continue
        if found_matches:
            per_server.append((label, found_matches))
        disqualified += found_disqualified
        searched.append(f"{label} ({content.count(chr(10)) + 1} lines)")

    scope = f" within the `{task.section}:` section" if task.section else ""
    where = "; ".join(searched)
    notes = ""
    if no_section:
        notes += f" No `{task.section}:` section in: {', '.join(no_section)}."
    if disqualified:
        notes += f" {disqualified} well-formed occurrence(s) filtered out by unaffected_shape."
    # Servers that could not be read alongside servers with matches: the
    # summary's UNVERIFIED RULE reads this marker, so they are listed under
    # "Could not verify" while the matches are still evaluated.
    not_searched = f"\nNOT SEARCHED — {'; '.join(unreadable)}." if unreadable else ""

    if per_server:
        total = sum(len(found) for _, found in per_server)
        shown = 10 if len(per_server) == 1 else 5
        blocks = []
        for label, found in per_server:
            lines = "\n".join(f"  - {m}" for m in found[:shown])
            more = f"\n  ... and {len(found) - shown} more in {label}" if len(found) > shown else ""
            blocks.append(f"{lines}{more}")
        return CheckResult(
            check_id=check_id,
            title=task.title,
            passed=False,
            detail=(
                f"Found '{pattern}' in {total} bug-shaped location(s){scope}, fetched live from "
                f"{component} ({where}).{notes}\n" + "\n".join(blocks) + f"{not_searched}\n\n{task.if_found}"
            ),
            severity=task.severity,
        )
    if unreadable:
        clean = f" Searched clean: {where}." if searched else ""
        return _unverified(task, check_id, f"{'; '.join(unreadable)}.{clean}{notes}")
    if not searched:
        return CheckResult(
            check_id=check_id,
            title=task.title,
            passed=True,
            detail=(
                f"No `{task.section}:` section in {', '.join(no_section)} — nothing to check.\n\n{task.if_not_found}"
            ),
            severity=task.severity,
        )
    return CheckResult(
        check_id=check_id,
        title=task.title,
        passed=True,
        detail=(
            f"Searched {where}{scope}, fetched live from {component} — no bug-shaped matches for "
            f"'{pattern}'.{notes}\n\n{task.if_not_found}"
        ),
        severity=task.severity,
    )


def _get_entity_ids_for_integration(
    hass: HomeAssistant,
    integration: str,
    *,
    exclude_diagnostic: bool = False,
    domain: str = "",
) -> list[str]:
    """Get all entity IDs belonging to an integration using the entity registry."""
    ent_reg = er.async_get(hass)
    entity_ids: list[str] = []
    for entity in ent_reg.entities.values():
        if entity.platform == integration and not entity.disabled:
            if exclude_diagnostic and entity.entity_category is not None:
                continue
            if domain and entity.domain != domain:
                continue
            entity_ids.append(entity.entity_id)
    return entity_ids


def _count_diagnostic_unavailable(hass: HomeAssistant, integration: str) -> int:
    """Count unavailable diagnostic/config entities for an integration."""
    ent_reg = er.async_get(hass)
    count = 0
    for entity in ent_reg.entities.values():
        if entity.platform == integration and not entity.disabled and entity.entity_category is not None:
            state = hass.states.get(entity.entity_id)
            if state is None or state.state == "unavailable":
                count += 1
    return count


async def _check_entity_available(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Check if entities for an integration are available."""
    integration = task.integration
    if not integration:
        return CheckResult(
            check_id="entity_available",
            title=task.title,
            passed=True,
            detail="No integration specified",
            severity=task.severity,
        )

    entity_ids = _get_entity_ids_for_integration(hass, integration, exclude_diagnostic=True)
    total = len(entity_ids)
    unavailable_list: list[str] = []

    for eid in entity_ids:
        state = hass.states.get(eid)
        if state is None or state.state == "unavailable":
            unavailable_list.append(eid)

    if total == 0:
        return CheckResult(
            check_id="entity_available",
            title=task.title,
            passed=True,
            detail=f"No entities found for '{integration}' in entity registry",
            severity=task.severity,
        )

    available = total - len(unavailable_list)

    if unavailable_list:
        sample = ", ".join(unavailable_list[:5])
        extra = f" and {len(unavailable_list) - 5} more" if len(unavailable_list) > 5 else ""
        return CheckResult(
            check_id="entity_available",
            title=task.title,
            passed=True,
            detail=(
                f"Baseline: {available}/{total} entities available for '{integration}'. "
                f"{len(unavailable_list)} currently unavailable (pre-existing, not upgrade-related): "
                f"{sample}{extra}"
            ),
            severity="info",
        )

    return CheckResult(
        check_id="entity_available",
        title=task.title,
        passed=True,
        detail=f"All {total} entities for '{integration}' are available",
        severity=task.severity,
    )


async def _check_automation_references(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Check if any automations reference a pattern (entity, service, etc.)."""
    pattern = task.pattern
    if not pattern:
        return CheckResult(
            check_id="automation_references",
            title=task.title,
            passed=True,
            detail="No pattern specified",
            severity=task.severity,
        )

    rejection = validate_check_pattern(pattern)
    if rejection:
        _LOGGER.warning("Rejected automation pattern for '%s': %s (%s)", task.title, pattern, rejection)
        return CheckResult(
            check_id="automation_references",
            title=task.title,
            passed=True,
            detail=f"Check skipped — unsafe search pattern rejected ({rejection})",
            severity="info",
        )

    # Search automation YAML files — offloaded to executor for filesystem I/O
    config_dir = Path(hass.config.path())
    compiled = regex.compile(pattern, regex.IGNORECASE)

    qualifier, early_result = _entity_scope_or_early_pass(hass, task, "automation_references")
    if early_result is not None:
        return early_result

    try:
        matches, _disqualified, out_of_scope, _files_searched = await hass.async_add_executor_job(
            _grep_files_sync,
            config_dir,
            ["automations.yaml", "automations/*.yaml", "packages/**/*.yaml"],
            compiled,
            None,
            qualifier,
        )

        # Also check automation entity names (State.name) matching the
        # pattern. Skipped when an entity scope is set: an automation's own
        # name or `automation.*` entity ID can never demonstrate a reference
        # to another integration's entity, so under a scope every hit here
        # would just be discarded as out of scope.
        entity_matches: list[str] = []
        if qualifier is None:
            for state in hass.states.async_all("automation"):
                name = state.name
                if compiled.search(name, timeout=_REGEX_TIMEOUT_SECONDS) or compiled.search(
                    state.entity_id, timeout=_REGEX_TIMEOUT_SECONDS
                ):
                    entity_matches.append(name)
    except TimeoutError:
        _LOGGER.warning("Automation pattern for '%s' timed out: %s", task.title, pattern)
        return CheckResult(
            check_id="automation_references",
            title=task.title,
            passed=True,
            detail="Check skipped — search pattern timed out (catastrophic backtracking)",
            severity="info",
        )

    all_matches = matches + [f"automation: {m}" for m in entity_matches]
    scope_note = _format_scope_note(task, out_of_scope)

    if all_matches:
        match_text = "\n".join(f"  - {m}" for m in all_matches[:10])
        return CheckResult(
            check_id="automation_references",
            title=task.title,
            passed=False,
            detail=(
                f"Found {len(all_matches)} reference(s) to '{pattern}'{scope_note}:\n{match_text}\n\n{task.if_found}"
            ),
            severity=task.severity,
        )

    return CheckResult(
        check_id="automation_references",
        title=task.title,
        passed=True,
        detail=f"No references to '{pattern}' found in automations{scope_note}.\n\n{task.if_not_found}",
        severity=task.severity,
    )


async def _check_unavailable_entities(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Count unavailable entities, optionally filtered by integration.

    Excludes diagnostic/config entities (e.g. battery sensors on sleeping
    devices) from the main count to reduce noise.
    """
    integration = task.integration
    ent_reg = er.async_get(hass)

    # Build a set of diagnostic entity IDs for quick lookup
    diagnostic_ids: set[str] = set()
    for entity in ent_reg.entities.values():
        if (
            entity.entity_category is not None
            and not entity.disabled
            and (not integration or entity.platform == integration)
        ):
            diagnostic_ids.add(entity.entity_id)

    if integration:
        entity_ids = _get_entity_ids_for_integration(hass, integration, exclude_diagnostic=True)
        unavailable: list[str] = []
        for eid in entity_ids:
            state = hass.states.get(eid)
            if state is None or state.state == "unavailable":
                unavailable.append(f"{eid} ({state.name})" if state else eid)
    else:
        unavailable = []
        for state in hass.states.async_all():
            if state.state == "unavailable" and state.entity_id not in diagnostic_ids:
                unavailable.append(f"{state.entity_id} ({state.name})")

    diag_unavailable = _count_diagnostic_unavailable(hass, integration) if integration else 0
    scope = f" for '{integration}'" if integration else ""
    diag_note = (
        f"\n  Note: {diag_unavailable} diagnostic entities also unavailable "
        f"(e.g. battery sensors on sleeping devices — expected)"
        if diag_unavailable
        else ""
    )

    if unavailable:
        sample = "\n".join(f"  - {e}" for e in unavailable[:10])
        extra = f"\n  ... and {len(unavailable) - 10} more" if len(unavailable) > 10 else ""
        return CheckResult(
            check_id="unavailable_entities",
            title=task.title,
            passed=True,
            detail=(
                f"Baseline: {len(unavailable)} entities currently unavailable{scope} "
                f"(pre-existing, not upgrade-related):\n{sample}{extra}{diag_note}"
            ),
            severity="info",
        )

    return CheckResult(
        check_id="unavailable_entities",
        title=task.title,
        passed=True,
        detail=f"No unavailable entities{scope}{diag_note}",
        severity="info",
    )


async def _check_backup_recent(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Check if a recent backup exists."""
    backup_states = hass.states.async_all("sensor")
    for state in backup_states:
        if (
            "backup" in state.entity_id
            and "last" in state.entity_id
            and state.state not in ("unavailable", "unknown", "")
        ):
            return CheckResult(
                check_id="backup_recent",
                title=task.title,
                passed=True,
                detail=f"Last backup: {state.state}",
                severity=task.severity,
            )

    return CheckResult(
        check_id="backup_recent",
        title=task.title,
        passed=False,
        detail="Could not verify a recent backup. Create a backup before upgrading.",
        severity="warning",
    )


# A literal service name: domain.service.
_SERVICE_NAME = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
# Characters that mark a pattern as a regex rather than a list of names.
_REGEX_META = re.compile(r"[\\^$*+?()\[\]{}|]")
# One alternation group between literal text, e.g. homeassistant\.(turn_on|turn_off)
# or light\.(?:turn_on|toggle). Expanded to the names it lists, so each one is
# required rather than any one of them being enough.
_ALTERNATION = re.compile(r"([\w\\.]*)\((?:\?:)?([\w]+(?:\|[\w]+)+)\)([\w\\.]*)")
_MAX_SERVICES_SHOWN = 20


def _expand_alternation(pattern: str) -> list[str] | None:
    """Expand `prefix(a|b|c)suffix` into literal service names, or None if it is not that shape."""
    match = _ALTERNATION.fullmatch(pattern.strip().strip("^$"))
    if not match:
        return None
    prefix, options, suffix = (part.replace("\\.", ".") for part in match.groups())
    if "\\" in prefix + suffix:
        return None
    names = [f"{prefix}{option}{suffix}" for option in options.split("|")]
    return names if all(_SERVICE_NAME.fullmatch(name) for name in names) else None


def _service_names(hass: HomeAssistant) -> list[str]:
    """Every registered service as domain.service."""
    return sorted(
        f"{domain}.{service}" for domain, services in hass.services.async_services().items() for service in services
    )


def _shorten(names: list[str]) -> str:
    shown = ", ".join(names[:_MAX_SERVICES_SHOWN])
    more = f" and {len(names) - _MAX_SERVICES_SHOWN} more" if len(names) > _MAX_SERVICES_SHOWN else ""
    return f"{shown}{more}"


async def _check_service_exists(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    r"""Check that services exist on this installation.

    `pattern` is one or more literal `domain.service` names separated by commas
    or whitespace. The planner has also been seen writing a regex
    (`homeassistant\.(turn_on|turn_off|toggle)`), so a pattern with regex
    syntax is accepted too: a single alternation group is expanded and every
    name in it must exist; any other regex passes if it fullmatches at least
    one registered service. A pattern that cannot be used is UNVERIFIED, never
    "does not exist".
    """

    def result(passed: bool, detail: str) -> CheckResult:
        return CheckResult(
            check_id="service_exists", title=task.title, passed=passed, detail=detail, severity=task.severity
        )

    pattern = task.pattern.strip()
    if not pattern:
        return result(False, "UNVERIFIED: no service specified.")

    names: list[str] | None
    if _REGEX_META.search(pattern):
        names = _expand_alternation(pattern)
        if names is None:
            rejection = validate_check_pattern(pattern)
            if rejection:
                return result(False, f"UNVERIFIED: service pattern {pattern!r} cannot be used ({rejection}).")
            compiled = regex.compile(pattern)
            try:
                matched = [n for n in _service_names(hass) if compiled.fullmatch(n, timeout=_REGEX_TIMEOUT_SECONDS)]
            except TimeoutError:
                return result(False, f"UNVERIFIED: service pattern {pattern!r} timed out.")
            if matched:
                return result(True, f"Services matching {pattern!r} exist: {_shorten(matched)}.")
            return result(False, f"No registered service matches {pattern!r}.")
    else:
        names = [n for n in re.split(r"[,\s]+", pattern) if n]
        bad = [n for n in names if not _SERVICE_NAME.fullmatch(n)]
        if bad:
            return result(False, f"UNVERIFIED: not a domain.service name: {', '.join(bad)}.")

    existing = [n for n in names if hass.services.has_service(*n.split(".", 1))]
    missing = [n for n in names if n not in existing]
    if not missing:
        noun = "Service" if len(names) == 1 else "All services"
        verb = "exists" if len(names) == 1 else "exist"
        return result(True, f"{noun} {verb}: {_shorten(existing)}.")
    present = f" Present: {_shorten(existing)}." if existing else ""
    return result(False, f"Missing on this installation now: {_shorten(missing)}.{present}")


async def _check_entity_count(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Count entities for an integration using the entity registry."""
    integration = task.integration
    if not integration:
        return CheckResult(
            check_id="entity_count",
            title=task.title,
            passed=True,
            detail="No integration specified",
            severity=task.severity,
        )

    entity_ids = _get_entity_ids_for_integration(hass, integration, domain=task.domain)
    count = len(entity_ids)
    scope = f"'{integration}' {task.domain} entities" if task.domain else f"'{integration}'"

    if count > 0:
        sample_size = 10 if task.domain else 5
        sample = ", ".join(entity_ids[:sample_size])
        extra = f" and {count - sample_size} more" if count > sample_size else ""
        detail = f"Found {count} {scope}: {sample}{extra}"
    else:
        detail = f"No {scope} found"

    return CheckResult(
        check_id="entity_count",
        title=task.title,
        passed=True,
        detail=f"{detail}\n\n{task.if_found if count > 0 else task.if_not_found}",
        severity=task.severity,
    )


# One device or server a reader saw: (label or "", version or None, extra detail).
# A None version means the entry is set up but has not reported a version, or
# is not loaded at all (offline tablet, unreachable server) — extra says which.
type _FoundVersion = tuple[str, str | None, str]


def _active_entries(hass: HomeAssistant, domain: str) -> list[ConfigEntry]:
    """Every enabled config entry of `domain`, loaded or not.

    Deliberately not async_loaded_entries: an entry stuck in setup retry (a
    tablet that was offline at boot) must still be counted, as unverified,
    rather than silently left out of the comparison.
    """
    return [e for e in hass.config_entries.async_entries(domain) if not e.disabled_by]


def _entry_labels(entries: list[ConfigEntry]) -> dict[str, str]:
    """Label each entry by title when there are several; disambiguate equal titles.

    Every Z-Wave network keeps the default title "Z-Wave JS" unless renamed, so
    a colliding title gets the entry's unique id (the Z-Wave home id) appended.
    """
    if len(entries) < 2:
        return {e.entry_id: "" for e in entries}
    titles = [str(e.title) for e in entries]
    labels = {}
    for entry, title in zip(entries, titles, strict=True):
        if titles.count(title) > 1:
            title = f"{title} [{entry.unique_id or entry.entry_id[:8]}]"
        labels[entry.entry_id] = title
    return labels


def _not_loaded(entry: ConfigEntry) -> str | None:
    """Why `entry` cannot report a version, or None when it is loaded."""
    if entry.state is ConfigEntryState.LOADED:
        return None
    return f"not loaded ({entry.state.value})"


def _zwave_js_server_version(hass: HomeAssistant) -> list[_FoundVersion]:
    """Read the version of every zwave-js-server the zwave_js integration uses.

    The integration exchanges version info with the server on connect, so this
    is the server actually in use — whether it runs as the add-on, Z-Wave JS UI,
    or a standalone container — not an add-on version, which uses a different
    numbering. Only the server version is compared; the driver version is shown
    for context. On HA releases that kept the client in hass.data rather than
    runtime_data the version reads as missing, so the check is UNVERIFIED.
    """
    entries = _active_entries(hass, "zwave_js")
    labels = _entry_labels(entries)
    found: list[_FoundVersion] = []
    for entry in entries:
        label = labels[entry.entry_id]
        if (reason := _not_loaded(entry)) is not None:
            found.append((label, None, reason))
            continue
        client = getattr(getattr(entry, "runtime_data", None), "client", None)
        info = getattr(client, "version", None)
        if info is None or not getattr(info, "server_version", None):
            found.append((label, None, ""))
            continue
        found.append(
            (
                label,
                str(info.server_version),
                f"zwave-js {info.driver_version}, schema {info.min_schema_version}-{info.max_schema_version}",
            )
        )
    return found


def _fully_kiosk_app_version(hass: HomeAssistant) -> list[_FoundVersion]:
    """Read the Fully Kiosk Browser app version from each tablet.

    The coordinator polls the app's getDeviceInfo; `appVersionName` is what the
    tablet reports (e.g. "1.61.4-play"). One entry per tablet.
    """
    entries = _active_entries(hass, "fully_kiosk")
    found: list[_FoundVersion] = []
    for entry in entries:
        if (reason := _not_loaded(entry)) is not None:
            found.append((str(entry.title), None, reason))
            continue
        coordinator = getattr(entry, "runtime_data", None)
        data = getattr(coordinator, "data", None)
        data = data if isinstance(data, dict) else {}
        label = str(data.get("deviceName") or entry.title)
        version = data.get("appVersionName")
        notes = [str(data["deviceModel"])] if data.get("deviceModel") else []
        # A tablet that went offline after setup stays loaded and keeps its last
        # data. The version is still compared (apps rarely change while
        # offline), but the report says it is the last one seen.
        if version and getattr(coordinator, "last_update_success", True) is False:
            notes.append("last seen; tablet not responding")
        found.append((label, str(version) if version else None, ", ".join(notes)))
    return found


# Integrations whose external server/app version can be read from the running
# integration: domain -> (what the version belongs to, reader).
_SERVER_VERSION_READERS = {
    "zwave_js": ("zwave-js-server", _zwave_js_server_version),
    "fully_kiosk": ("Fully Kiosk Browser", _fully_kiosk_app_version),
}

# A minimum must be a plain dotted version, optionally written "v3.12.0" or
# ">= 3.12.0". Anything else — notably a regex such as 3\.12\.0, which the
# planner writes for every other check type — is rejected rather than read
# as its first number.
_MINIMUM = re.compile(r"\s*(?:>=?\s*)?[vV]?(\d+(?:\.\d+)*)\s*")

# A running version: numeric core plus an optional suffix. Vendor suffixes such
# as Fully's "-play" are ignored; a pre-release suffix (3.12.0-beta.1) ranks
# the version below its own release.
_RUNNING = re.compile(r"\s*[vV]?(\d+(?:\.\d+)*)(.*)", re.DOTALL)
_PRE_RELEASE = re.compile(r"[-.+_~]?(?:alpha|beta|rc|dev|pre|preview|snapshot|a\d|b\d)", re.IGNORECASE)


def _parse_minimum(text: str) -> AwesomeVersion | None:
    match = _MINIMUM.fullmatch(text)
    return AwesomeVersion(match.group(1)) if match else None


def _meets(running: str, required: AwesomeVersion) -> bool | None:
    """Whether `running` meets `required`; None when it cannot be parsed."""
    match = _RUNNING.fullmatch(running)
    if not match:
        return None
    core = AwesomeVersion(match.group(1))
    if core != required:
        return core > required
    return not _PRE_RELEASE.match(match.group(2))


def _describe_found(name: str, item: _FoundVersion) -> str:
    label, version, extra = item
    where = f"{label}: " if label else ""
    if version is None:
        return f"{where}{name} {extra or 'version not reported'}"
    suffix = f" ({extra})" if extra else ""
    return f"{where}{name} {version}{suffix}"


async def _check_server_version(hass: HomeAssistant, task: CheckTask) -> CheckResult:
    """Compare the version of an integration's external server or app against a minimum.

    `integration` names the integration; `pattern` holds the minimum version the
    release requires (e.g. "3.12.0"). Three outcomes, told apart by how the
    detail starts: "OK:" (passed), "BELOW:" (an update is needed) and
    "UNVERIFIED:" (could not decide — never a pass, never an assertion that an
    update is needed). Every enabled entry must report a version that meets
    the minimum; the detail lists each one.
    """

    def result(passed: bool, detail: str) -> CheckResult:
        return CheckResult(
            check_id="server_version", title=task.title, passed=passed, detail=detail, severity=task.severity
        )

    reader = _SERVER_VERSION_READERS.get(task.integration)
    if reader is None:
        return result(
            False,
            f"UNVERIFIED: cannot read a server version for '{task.integration}' "
            f"(supported: {', '.join(sorted(_SERVER_VERSION_READERS))}).",
        )
    name, read = reader
    found = read(hass)
    if not found:
        return result(False, f"UNVERIFIED: '{task.integration}' is not set up; could not read the {name} version.")
    running = "; ".join(_describe_found(name, item) for item in found)
    required_text = task.pattern.strip()
    required = _parse_minimum(required_text)
    if required is None:
        return result(
            False,
            f"UNVERIFIED: no usable minimum version given (got {required_text!r}; expected e.g. '3.12.0'). "
            f"Running {running}.",
        )
    required_text = str(required)
    below: list[_FoundVersion] = []
    unknown: list[_FoundVersion] = []
    for item in found:
        ok = _meets(item[1], required) if item[1] else None
        if ok is None:
            unknown.append(item)
        elif not ok:
            below.append(item)
    if below:
        too_old = "; ".join(_describe_found(name, item) for item in below)
        return result(False, f"BELOW: {too_old} — below the required {required_text}. Running {running}.")
    if unknown:
        missing = "; ".join(_describe_found(name, item) for item in unknown)
        return result(False, f"UNVERIFIED: {missing}. Running {running}; required {required_text}.")
    return result(True, f"OK: running {running}, which meets the required {required_text}.")


def counts_as_breaking(result: CheckResult) -> bool:
    """Whether a pre-upgrade result is a breaking change for the raw fallback count.

    Unverified checks reached no verdict, and a failed service_exists check
    describes the installation as it is now (see the SERVICE CHECK RULE).
    """
    return not result.passed and not is_unverified(result) and result.check_id != "service_exists"


def is_unverified(result: CheckResult) -> bool:
    """A check that could not decide: neither a pass nor a breaking change.

    Covers every "UNVERIFIED:" detail, and a server_version or
    grep_remote_config check that raised (generic error text, no prefix).
    """
    if result.passed:
        return False
    if result.detail.startswith("UNVERIFIED:"):
        return True
    return result.check_id in {"server_version", "grep_remote_config"} and not result.detail.startswith(
        ("BELOW:", "Found ")
    )


def format_check_results(results: list[CheckResult]) -> str:
    """Format check results as markdown for the AI summary prompt."""
    lines: list[str] = []
    for r in results:
        icon = "✅" if r.passed else "❌"
        lines.append(f"{icon} **{r.title}** [{r.check_id}] [{r.severity}]")
        lines.append(f"   {r.detail}")
        lines.append("")
    return "\n".join(lines)
