"""Validation, secret rejection, deduplication, and atomic I/O for environment issues."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from map_utils import atomic_write_text, branch_transaction  # type: ignore[import-not-found]

ENVIRONMENT_ISSUES_ARTIFACT_NAME = "environment-issues.json"
ENVIRONMENT_ISSUES_SCHEMA_VERSION = "1.0"
ENVIRONMENT_ISSUE_CATEGORIES: frozenset[str] = frozenset(
    {
        "missing_tool",
        "broken_credential_or_network",
        "missing_or_corrupt_input",
        "harness_tool_defect",
    }
)
FIXED_CONFIRMATION_MESSAGE = (
    "Environment issue report saved to branch diagnostics. "
    "No interactive operator reply will arrive during this unattended run; "
    "continue only with safe work unaffected by this environment failure or stop cleanly."
)
MAX_SUMMARY_CHARS = 400
MAX_COMPONENT_CHARS = 120
MAX_CONTEXT_FIELD_CHARS = 80
REDACTION_TOKEN = "<redacted>"

_PEM_DETECT_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE|RSA|EC|OPENSSH|PGP)-----"
)
_PEM_REDACT_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE|RSA|EC|OPENSSH|PGP)-----"
    r"[\s\S]*?(?:-----END [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE|RSA|EC|OPENSSH|PGP)-----|$)"
)
_BEARER_AUTH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:Bearer|Basic|OAuth)\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)\bAuthorization\s*:\s*\S+(?:\s+\S+)?"),
    re.compile(r"(?i)\bToken\s+[A-Za-z0-9._~+/=-]{12,}"),
)
_JWT_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)
_API_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"sk-ant-[A-Za-z0-9_-]{10,}|sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}"
    ),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
    re.compile(
        r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,}|"
        r"glpat-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{20,}|"
        r"pypi-[A-Za-z0-9_-]{20,}|(?:rk|pk|sk)_(?:live|test)_[A-Za-z0-9]{16,}"
    ),
)
_URL_CREDENTIALS_RE = re.compile(r"(?i)[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"oauth[_-]?token|bearer[_-]?token|id[_-]?token|session[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret[_-]?key|signing[_-]?key|"
    r"token|password|passwd|pwd|secret|credential|creds|cookie|x-api-key)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]+\"|'[^']+'|[^\s,;]+)"
)
_ENV_ASSIGNMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bexport\s+[A-Za-z_][A-Za-z0-9_]*="),
    re.compile(r"(?<![A-Za-z0-9_-])[A-Z][A-Z0-9_]{2,}=[^\s]+"),
)
_HIGH_ENTROPY_CORE_RE = re.compile(r"[A-Za-z0-9+/_-]+={0,2}")
_ALLOWED_STR_FIELDS = (
    "category",
    "component",
    "summary",
    "normalized_summary",
    "first_seen_at",
    "last_seen_at",
)


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _has_control_characters(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code == 0x7F or (code < 32 and ch not in ("\t", "\n", "\r")):
            return True
    return False


def _is_high_entropy_token(token: str) -> bool:
    if len(token) < 36:
        return False
    if token.startswith(("/", "./", "../")) or "://" in token:
        return False
    if token.count("/") >= 3:
        return False
    if _HIGH_ENTROPY_CORE_RE.fullmatch(token) is None:
        return False
    return (
        any(c.isupper() for c in token)
        and any(c.islower() for c in token)
        and any(c.isdigit() for c in token)
    )


def _find_high_entropy_tokens(text: str) -> list[str]:
    hits: list[str] = []
    for raw_word in text.split():
        core = raw_word.strip("\"'(),;[]{}<>")
        if _is_high_entropy_token(core):
            hits.append(core)
    return hits


def detect_unsafe_payload(text: str, *, max_chars: int) -> list[str]:
    """Return sorted rule names if *text* contains secrets, env dumps, or raw dumps."""
    hits: set[str] = set()
    if _has_control_characters(text):
        hits.add("control_characters")
    stripped = text.strip()
    if "\n" in stripped or "\r" in stripped:
        hits.add("multiline_dump")
    if len(stripped) > max_chars:
        hits.add("payload_too_long")
    if _PEM_DETECT_RE.search(text):
        hits.add("pem_block")
    if any(pat.search(text) for pat in _BEARER_AUTH_PATTERNS):
        hits.add("bearer_or_auth_header")
    if _JWT_RE.search(text):
        hits.add("jwt_token")
    if any(pat.search(text) for pat in _API_KEY_PATTERNS):
        hits.add("api_key_token")
    if _URL_CREDENTIALS_RE.search(text):
        hits.add("url_credentials")
    if _SECRET_ASSIGNMENT_RE.search(text):
        hits.add("secret_assignment")
    if any(pat.search(text) for pat in _ENV_ASSIGNMENT_PATTERNS):
        hits.add("env_assignment")
    if _find_high_entropy_tokens(text):
        hits.add("high_entropy_blob")
    return sorted(hits)


def redact_sensitive_text(text: str, *, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    """Redact suspected secrets/env assignments and collapse whitespace for safe summaries."""
    if not isinstance(text, str):
        return ""
    redacted = _PEM_REDACT_RE.sub(REDACTION_TOKEN, text)
    for pat in _BEARER_AUTH_PATTERNS:
        redacted = pat.sub(REDACTION_TOKEN, redacted)
    redacted = _JWT_RE.sub(REDACTION_TOKEN, redacted)
    for pat in _API_KEY_PATTERNS:
        redacted = pat.sub(REDACTION_TOKEN, redacted)
    redacted = _URL_CREDENTIALS_RE.sub(lambda m: m.group(0).split("://", 1)[0] + f"://{REDACTION_TOKEN}@", redacted)
    redacted = _SECRET_ASSIGNMENT_RE.sub(REDACTION_TOKEN, redacted)
    for pat in _ENV_ASSIGNMENT_PATTERNS:
        redacted = pat.sub(REDACTION_TOKEN, redacted)
    for token in _find_high_entropy_tokens(redacted):
        redacted = redacted.replace(token, REDACTION_TOKEN)
    collapsed = " ".join(redacted.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(0, max_chars - 3)].rstrip() + "..."


def normalize_component(component: str) -> str:
    """Normalize a component name for duplicate grouping."""
    return " ".join(component.strip().split()).lower()


def normalize_summary(summary: str) -> str:
    """Normalize an environment-issue summary for duplicate grouping."""
    return " ".join(summary.strip().split()).lower()


def make_issue_id(
    category: str, normalized_component: str, normalized_summary: str
) -> str:
    """Derive a deterministic, non-secret issue ID from normalized fields."""
    digest = hashlib.sha256(
        f"{category}\0{normalized_component}\0{normalized_summary}".encode()
    ).hexdigest()
    return f"env-{digest[:12]}"


def _no_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _load_artifact_strict(path: Path) -> dict[str, Any]:
    """Read and strictly validate an existing environment-issues.json payload."""
    if path.is_symlink():
        raise ValueError(f"Refusing symlink artifact: {path}")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw, object_pairs_hook=_no_duplicate_json_keys)
    if not isinstance(data, dict):
        raise ValueError("environment-issues.json root must be a JSON object")
    for top_str in ("schema_version", "branch", "updated_at"):
        if top_str in data and not isinstance(data.get(top_str), str):
            raise ValueError(f"environment-issues.json field '{top_str}' must be a string")
    issues = data.get("issues")
    if not isinstance(issues, list):
        raise ValueError("environment-issues.json field 'issues' must be a JSON array")
    for idx, item in enumerate(issues):
        if not isinstance(item, dict):
            raise ValueError(f"environment-issues.json issues[{idx}] must be an object")
        for field in _ALLOWED_STR_FIELDS:
            val = item.get(field)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(
                    f"environment-issues.json issues[{idx}].{field} must be a non-empty string"
                )
        if item["category"] not in ENVIRONMENT_ISSUE_CATEGORIES:
            raise ValueError(
                f"environment-issues.json issues[{idx}].category invalid: {item['category']!r}"
            )
        count = item.get("count")
        if type(count) is not int or count < 1:
            raise ValueError(
                f"environment-issues.json issues[{idx}].count must be an integer >= 1"
            )
        for opt_str in ("issue_id", "phase", "subtask_id"):
            if opt_str in item and not isinstance(item.get(opt_str), str):
                raise ValueError(
                    f"environment-issues.json issues[{idx}].{opt_str} must be a string"
                )
        for opt_list in ("phases", "subtask_ids"):
            if opt_list in item:
                val_list = item.get(opt_list)
                if not isinstance(val_list, list) or not all(
                    isinstance(x, str) for x in val_list
                ):
                    raise ValueError(
                        f"environment-issues.json issues[{idx}].{opt_list} must be a list of strings"
                    )
    return data


def _unsafe_error(field_name: str, raw_value: str, hits: list[str]) -> dict[str, Any]:
    return {
        "status": "error",
        "error_code": "unsafe_payload_rejected",
        "field": field_name,
        "detected_patterns": hits,
        "received_type": "str",
        "received_length": len(raw_value),
        "received_lines": len(raw_value.splitlines()) or (1 if raw_value else 0),
        "message": (
            f"Rejected {field_name}: suspected secret or raw dump ({', '.join(hits)}). "
            "Submit a short single-line symptom without credentials, env dumps, or raw file contents."
        ),
    }


def _append_unique(values: list[str], candidate: str) -> None:
    if candidate and candidate not in values:
        values.append(candidate)


def report_environment_issue(
    *,
    branch_dir: Path,
    branch: str,
    category: str,
    component: str,
    summary: str,
    phase: str = "",
    subtask_id: str = "",
    timestamp: str = "",
    clock: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Validate, redact/reject unsafe inputs, deduplicate, and persist atomically."""
    if not isinstance(category, str):
        return {
            "status": "error",
            "error_code": "invalid_category",
            "field": "category",
            "expected": sorted(ENVIRONMENT_ISSUE_CATEGORIES),
            "received_type": type(category).__name__,
            "message": (
                f"Invalid category type {type(category).__name__}; expected one of "
                f"{', '.join(sorted(ENVIRONMENT_ISSUE_CATEGORIES))}."
            ),
        }
    cat_clean = category.strip()
    if cat_clean not in ENVIRONMENT_ISSUE_CATEGORIES:
        unsafe_cat = detect_unsafe_payload(cat_clean, max_chars=MAX_CONTEXT_FIELD_CHARS)
        safe_preview = (
            REDACTION_TOKEN
            if unsafe_cat
            else redact_sensitive_text(cat_clean, max_chars=40)
        )
        return {
            "status": "error",
            "error_code": "invalid_category",
            "field": "category",
            "expected": sorted(ENVIRONMENT_ISSUE_CATEGORIES),
            "received_type": "str",
            "message": (
                f"Invalid category {safe_preview!r}; expected one of "
                f"{', '.join(sorted(ENVIRONMENT_ISSUE_CATEGORIES))}."
            ),
        }

    if not isinstance(component, str) or not component.strip():
        return {
            "status": "error",
            "error_code": "invalid_component",
            "field": "component",
            "expected": "non-empty single-line string",
            "received_type": type(component).__name__,
            "message": "Field 'component' must be a non-empty string.",
        }
    if not isinstance(summary, str) or not summary.strip():
        return {
            "status": "error",
            "error_code": "invalid_summary",
            "field": "summary",
            "expected": "non-empty single-line string",
            "received_type": type(summary).__name__,
            "message": "Field 'summary' must be a non-empty string.",
        }
    if not isinstance(phase, str):
        return {
            "status": "error",
            "error_code": "invalid_context_field",
            "field": "phase",
            "expected": "string",
            "received_type": type(phase).__name__,
            "message": "Optional field 'phase' must be a string.",
        }
    if not isinstance(subtask_id, str):
        return {
            "status": "error",
            "error_code": "invalid_context_field",
            "field": "subtask_id",
            "expected": "string",
            "received_type": type(subtask_id).__name__,
            "message": "Optional field 'subtask_id' must be a string.",
        }

    for field_name, raw_val, max_len in (
        ("component", component, MAX_COMPONENT_CHARS),
        ("summary", summary, MAX_SUMMARY_CHARS),
        ("phase", phase, MAX_CONTEXT_FIELD_CHARS),
        ("subtask_id", subtask_id, MAX_CONTEXT_FIELD_CHARS),
    ):
        hits = detect_unsafe_payload(raw_val, max_chars=max_len)
        if hits:
            return _unsafe_error(field_name, raw_val, hits)

    comp_clean = " ".join(component.strip().split())
    summary_clean = " ".join(summary.strip().split())
    phase_clean = " ".join(phase.strip().split())
    subtask_clean = " ".join(subtask_id.strip().split())

    norm_comp = normalize_component(comp_clean)
    norm_summary = normalize_summary(summary_clean)
    issue_id = make_issue_id(cat_clean, norm_comp, norm_summary)
    ts = timestamp or (clock() if clock is not None else _utc_timestamp())

    if branch_dir.is_symlink():
        return {
            "status": "error",
            "error_code": "corrupt_artifact",
            "path": str(branch_dir),
            "message": f"Refusing symlink branch directory: {branch_dir}",
        }

    branch_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = branch_dir / ENVIRONMENT_ISSUES_ARTIFACT_NAME

    with branch_transaction(branch_dir):
        if artifact_path.exists():
            try:
                payload = _load_artifact_strict(artifact_path)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return {
                    "status": "error",
                    "error_code": "corrupt_artifact",
                    "path": str(artifact_path),
                    "message": f"Cannot update {artifact_path}: {exc}",
                }
        else:
            payload = {
                "schema_version": ENVIRONMENT_ISSUES_SCHEMA_VERSION,
                "branch": branch,
                "updated_at": ts,
                "issues": [],
            }

        issues: list[dict[str, Any]] = payload["issues"]
        matched: dict[str, Any] | None = None
        for existing in issues:
            if (
                existing["category"] == cat_clean
                and normalize_component(existing["component"]) == norm_comp
                and existing["normalized_summary"] == norm_summary
            ):
                matched = existing
                break

        if matched is not None:
            matched["count"] += 1
            matched["last_seen_at"] = ts
            if not matched.get("issue_id"):
                matched["issue_id"] = issue_id
            if phase_clean:
                matched["phase"] = phase_clean
            if subtask_clean:
                matched["subtask_id"] = subtask_clean
            phases = list(matched.get("phases") or [])
            subtask_ids = list(matched.get("subtask_ids") or [])
            _append_unique(phases, phase_clean)
            _append_unique(subtask_ids, subtask_clean)
            matched["phases"] = phases
            matched["subtask_ids"] = subtask_ids
            entry = matched
            is_duplicate = True
        else:
            entry = {
                "issue_id": issue_id,
                "category": cat_clean,
                "component": comp_clean,
                "summary": summary_clean,
                "normalized_summary": norm_summary,
                "count": 1,
                "first_seen_at": ts,
                "last_seen_at": ts,
                "phase": phase_clean,
                "subtask_id": subtask_clean,
                "phases": [phase_clean] if phase_clean else [],
                "subtask_ids": [subtask_clean] if subtask_clean else [],
            }
            issues.append(entry)
            is_duplicate = False

        payload["schema_version"] = ENVIRONMENT_ISSUES_SCHEMA_VERSION
        payload["branch"] = str(payload.get("branch") or branch)
        payload["updated_at"] = ts
        atomic_write_text(
            artifact_path,
            json.dumps(payload, indent=2, ensure_ascii=True) + "\n",
        )

    return {
        "status": "success",
        "confirmation": FIXED_CONFIRMATION_MESSAGE,
        "message": FIXED_CONFIRMATION_MESSAGE,
        "interactive_reply_expected": False,
        "branch": branch,
        "path": str(artifact_path),
        "issue_id": entry["issue_id"],
        "category": entry["category"],
        "component": entry["component"],
        "duplicate": is_duplicate,
        "count": entry["count"],
    }


def summarize_environment_issues(
    branch_dir: Path, *, max_issues: int = 20
) -> dict[str, Any]:
    """Read and summarize branch environment issues with defense-in-depth redaction."""
    path = branch_dir / ENVIRONMENT_ISSUES_ARTIFACT_NAME
    if not path.is_file():
        return {
            "present": False,
            "path": str(path),
            "unique_issue_count": 0,
            "total_report_count": 0,
            "by_category": {},
            "issues": [],
        }

    try:
        payload = _load_artifact_strict(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return {
            "present": True,
            "path": str(path),
            "unique_issue_count": 0,
            "total_report_count": 0,
            "by_category": {},
            "issues": [],
            "parse_error": str(exc),
        }

    raw_issues: list[dict[str, Any]] = payload["issues"]
    by_category_raw: dict[str, int] = {}
    total_report_count = 0
    compact_issues: list[dict[str, Any]] = []

    for item in raw_issues:
        cat = item["category"]
        by_category_raw[cat] = by_category_raw.get(cat, 0) + 1
        total_report_count += int(item["count"])
        if len(compact_issues) < max_issues:
            comp_safe = redact_sensitive_text(item["component"], max_chars=MAX_COMPONENT_CHARS)
            summary_safe = redact_sensitive_text(item["summary"], max_chars=MAX_SUMMARY_CHARS)
            norm_comp = normalize_component(comp_safe)
            norm_sum = normalize_summary(summary_safe)
            compact_issues.append(
                {
                    "issue_id": item.get("issue_id") or make_issue_id(cat, norm_comp, norm_sum),
                    "category": cat,
                    "component": comp_safe,
                    "summary": summary_safe,
                    "count": int(item["count"]),
                    "phase": redact_sensitive_text(str(item.get("phase") or ""), max_chars=MAX_CONTEXT_FIELD_CHARS),
                    "subtask_id": redact_sensitive_text(str(item.get("subtask_id") or ""), max_chars=MAX_CONTEXT_FIELD_CHARS),
                    "first_seen_at": item["first_seen_at"],
                    "last_seen_at": item["last_seen_at"],
                }
            )

    by_category = {k: by_category_raw[k] for k in sorted(by_category_raw)}
    return {
        "present": True,
        "path": str(path),
        "unique_issue_count": len(raw_issues),
        "total_report_count": total_report_count,
        "by_category": by_category,
        "issues": compact_issues,
    }
