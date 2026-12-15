"""Directory-scoped confirmed pitfall history, dead-path hygiene, and HotScopeReflex (#793).

Provides deterministic (zero-LLM) accounting for ``map-review``:
1. Record directory pitfall counts only from Step A.3 confirmed ledger findings
   (never raw hypotheses, needs_investigation, contract_incomplete, or pre_existing).
2. Filter dead paths and ``paths:`` globs from learned rules and pitfalls against the
   live files and directories of the admitted snapshot.
3. Escalate ``lightweight`` / ``--adversarial --quick`` admissions to the full reviewer
   roster when any touched directory has >= 3 active confirmed pitfalls, inject <= 3
   compact live local pitfalls for eligible non-``diff_only`` roles, and lift the
   escalation after a streak of 5 clean completed rounds on that directory.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

PITFALL_STORE_SCHEMA = "review_pitfalls.v1"
PITFALL_STORE_REL_PATH = Path(".map/review-pitfalls.json")
PITFALL_LOCK_REL_PATH = Path(".map/.review-pitfalls.lock")

HOT_SCOPE_PITFALL_THRESHOLD = 3
HOT_SCOPE_COOLDOWN_ROUNDS = 5
MAX_PROMPT_PITFALLS = 3
MAX_PITFALL_TITLE_CHARS = 140
MAX_PITFALL_DETAIL_CHARS = 220
MAX_PITFALL_LINE_CHARS = 320

LEARNED_RULE_BULLET_RE = re.compile(
    r"^- \*\*(?P<title>.+?)\*\* \((?P<date>\d{4}-\d{2}-\d{2})\): (?P<body>.+?)(?: \[workflow: .+?\])?$"
)
_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?(?:-\d+(?::\d+)?)?$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:/")

ROLE_CONTRACT_REQUIRED_KEYS: tuple[str, ...] = (
    "problem",
    "current_code",
    "why_better",
    "cost",
)

_IGNORED_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".map",
        ".claude",
        ".codex",
        ".agents",
        "__pycache__",
        ".venv",
        "node_modules",
    }
)

_NON_CONFIRMED_TRANSITIONS: frozenset[str] = frozenset(
    {
        "input_integrity",
        "contract_incomplete",
        "pre_existing_backlog",
        "quote_absent",
        "new_evidence",
        "not_applicable",
        "wrong_category",
        "different_version",
        "human_escalation",
    }
)

_SEVERITY_RANK: dict[str, int] = {
    "critical": 3,
    "important": 2,
    "minor": 1,
    "rule": 0,
}


def _utc_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, content: str) -> None:
    """Publish UTF-8 text atomically using sibling map_utils when available."""
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    from map_utils import atomic_write_text

    atomic_write_text(path, content)


def normalize_repo_path(raw: str, *, strip_line: bool = False) -> str:
    """Normalize a repository-relative path; reject absolute or traversing paths."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().strip("`\"'")
    if not cleaned or "\x00" in cleaned:
        return ""
    if strip_line:
        cleaned = _LINE_SUFFIX_RE.sub("", cleaned)
    cleaned = cleaned.replace("\\", "/")
    cleaned = re.sub(r"/+", "/", cleaned)
    if cleaned.startswith("/") or _DRIVE_PREFIX_RE.match(cleaned):
        return ""
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned or cleaned == ".":
        return ""
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return cleaned


def directory_for_path(rel_path: str) -> str:
    """Return the parent directory of *rel_path* ('.' for root-level files)."""
    norm = normalize_repo_path(rel_path, strip_line=True)
    if not norm:
        return ""
    return PurePosixPath(norm).parent.as_posix()


def _clean_glob_pattern(pattern: str) -> tuple[str, bool]:
    """Return ``(normalized_pattern, had_trailing_slash)`` or ``("", False)``."""
    if not isinstance(pattern, str):
        return "", False
    cleaned = pattern.strip().strip("\"'")
    if not cleaned or "\x00" in cleaned:
        return "", False
    cleaned = cleaned.replace("\\", "/")
    cleaned = re.sub(r"/+", "/", cleaned)
    if _DRIVE_PREFIX_RE.match(cleaned):
        return "", False
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    trailing_slash = cleaned.endswith("/")
    cleaned = cleaned.rstrip("/")
    if not cleaned or cleaned == ".":
        return "", False
    if ".." in cleaned.split("/"):
        return "", False
    return cleaned, trailing_slash


def is_anchored_path_pattern(pattern: str) -> bool:
    """Return True when *pattern* starts with a concrete directory or filename."""
    cleaned, _ = _clean_glob_pattern(pattern)
    if not cleaned:
        return False
    first_segment = cleaned.split("/", 1)[0]
    return bool(first_segment) and not any(ch in first_segment for ch in "*?[")


@lru_cache(maxsize=512)
def _compile_glob_regex(pattern: str, is_dir: bool) -> re.Pattern[str]:
    """Compile a POSIX-style path glob where ``*`` does not cross ``/``."""
    out: list[str] = ["^"]
    idx = 0
    size = len(pattern)
    while idx < size:
        if pattern.startswith("**/", idx) and (idx == 0 or pattern[idx - 1] == "/"):
            out.append("(?:.+/)?")
            idx += 3
            continue
        if pattern.startswith("/**", idx) and idx + 3 == size:
            out.append("(?:/.+)?" if is_dir else "/.+")
            idx += 3
            continue
        ch = pattern[idx]
        if ch == "*":
            if idx + 1 < size and pattern[idx + 1] == "*":
                while idx < size and pattern[idx] == "*":
                    idx += 1
                out.append(".*")
            else:
                out.append("[^/]*")
                idx += 1
        elif ch == "?":
            out.append("[^/]")
            idx += 1
        elif ch == "[":
            end = idx + 1
            if end < size and pattern[end] in "!^":
                end += 1
            if end < size and pattern[end] == "]":
                end += 1
            while end < size and pattern[end] != "]":
                end += 1
            if end < size:
                body = pattern[idx + 1 : end]
                negate = body[:1] in {"!", "^"}
                body = body[1:] if negate else body
                escaped = body.replace("\\", "\\\\")
                out.append("(?!/)[" + ("^" if negate else "") + escaped + "]")
                idx = end + 1
            else:
                out.append(re.escape(ch))
                idx += 1
        else:
            out.append(re.escape(ch))
            idx += 1
    out.append("$")
    return re.compile("".join(out))


def glob_matches_path(pattern: str, rel_path: str, *, is_dir: bool = False) -> bool:
    """Return True when a repo-relative glob or path pattern matches *rel_path*."""
    pat, trailing_slash = _clean_glob_pattern(pattern)
    target = normalize_repo_path(rel_path)
    if not pat or not target:
        return False

    if not any(ch in pat for ch in "*?["):
        if trailing_slash:
            return (is_dir and target == pat) or target.startswith(pat + "/")
        return target == pat or target.startswith(pat + "/")

    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        if not prefix:
            return True
        if not any(ch in prefix for ch in "*?["):
            return (is_dir and target == prefix) or target.startswith(prefix + "/")

    return bool(_compile_glob_regex(pat, is_dir).fullmatch(target))


def _add_ancestor_dirs(rel_path: str, live_dirs: set[str], *, include_self_dir: bool) -> None:
    """Record parent (and optionally self) directories for a normalized path."""
    posix = PurePosixPath(rel_path)
    if include_self_dir:
        live_dirs.add(posix.as_posix())
    for parent in posix.parents:
        parent_str = parent.as_posix()
        if parent_str == ".":
            live_dirs.add(".")
        else:
            live_dirs.add(parent_str)


def collect_live_snapshot_paths(
    target: Mapping[str, Any] | None = None,
    *,
    repo_root: Path | None = None,
    explicit_snapshot_paths: Iterable[str] | None = None,
) -> tuple[list[str], set[str]]:
    """Collect existing files and directories in the current snapshot."""
    live_files_set: set[str] = set()
    live_dirs: set[str] = set()

    if explicit_snapshot_paths is not None:
        for raw in explicit_snapshot_paths:
            if not isinstance(raw, str):
                continue
            stripped = raw.strip()
            norm = normalize_repo_path(stripped)
            if not norm:
                continue
            if stripped.replace("\\", "/").endswith("/"):
                _add_ancestor_dirs(norm, live_dirs, include_self_dir=True)
            else:
                live_files_set.add(norm)
                _add_ancestor_dirs(norm, live_dirs, include_self_dir=False)
        return sorted(live_files_set), live_dirs

    root = (repo_root or Path.cwd()).resolve()
    has_target_inventory = isinstance(target, Mapping) and (
        isinstance(target.get("context_files"), list)
        or isinstance(target.get("required_files"), list)
    )
    if has_target_inventory and isinstance(target, Mapping):
        candidates: list[str] = []
        for key in ("context_files", "required_files"):
            raw_list = target.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, str):
                        candidates.append(item)
        seen_candidates: set[str] = set()
        for raw in candidates:
            norm = normalize_repo_path(raw)
            if not norm or norm in seen_candidates:
                continue
            seen_candidates.add(norm)
            candidate = root / norm
            try:
                if not candidate.exists():
                    continue
                resolved = candidate.resolve()
                if not resolved.is_relative_to(root):
                    continue
            except OSError:
                continue
            if candidate.is_dir():
                _add_ancestor_dirs(norm, live_dirs, include_self_dir=True)
            else:
                live_files_set.add(norm)
                _add_ancestor_dirs(norm, live_dirs, include_self_dir=False)
        return sorted(live_files_set), live_dirs

    if not root.is_dir():
        return [], set()

    for current_dir, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_WALK_DIRS)
        cur_path = Path(current_dir)
        try:
            rel_dir = cur_path.resolve().relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        if rel_dir and rel_dir != ".":
            live_dirs.add(rel_dir)
        for fname in sorted(filenames):
            file_path = cur_path / fname
            try:
                if not file_path.exists() or not file_path.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            norm = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            live_files_set.add(norm)
            _add_ancestor_dirs(norm, live_dirs, include_self_dir=False)

    return sorted(live_files_set), live_dirs


def pattern_has_live_match(
    pattern: str, live_files: Iterable[str], live_dirs: set[str]
) -> bool:
    """Return True iff *pattern* matches at least one live file or directory."""
    if any(glob_matches_path(pattern, rel_file, is_dir=False) for rel_file in live_files):
        return True
    return any(
        rel_dir != "." and glob_matches_path(pattern, rel_dir, is_dir=True)
        for rel_dir in live_dirs
    )


def filter_live_learned_rules(
    rules: Iterable[Mapping[str, Any]],
    *,
    snapshot_paths: Iterable[str] | None = None,
    target: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Filter learned rules so entries with only dead ``paths:`` are dropped."""
    rule_list = [dict(rule) for rule in rules if isinstance(rule, Mapping)]
    if not rule_list:
        return [], 0

    live_files, live_dirs = collect_live_snapshot_paths(
        target, repo_root=repo_root, explicit_snapshot_paths=snapshot_paths
    )
    kept: list[dict[str, Any]] = []
    pruned = 0
    for rule in rule_list:
        raw_paths = rule.get("paths")
        if not isinstance(raw_paths, list):
            kept.append(rule)
            continue
        str_paths = [p.strip() for p in raw_paths if isinstance(p, str) and p.strip()]
        if not str_paths:
            kept.append(rule)
            continue
        matched = [p for p in str_paths if pattern_has_live_match(p, live_files, live_dirs)]
        if not matched:
            pruned += 1
            continue
        rule["live_paths"] = matched
        kept.append(rule)
    return kept, pruned


def filter_live_pitfalls(
    pitfalls: Iterable[Mapping[str, Any]],
    *,
    live_files: Iterable[str],
    live_dirs: set[str],
) -> tuple[list[dict[str, Any]], int]:
    """Keep only active pitfalls whose paths match at least one live snapshot path."""
    live_file_list = list(live_files)
    kept: list[dict[str, Any]] = []
    pruned = 0
    for entry in pitfalls:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("active") is not True:
            continue
        raw_paths = entry.get("paths")
        if not isinstance(raw_paths, list):
            pruned += 1
            continue
        str_paths = [p for p in raw_paths if isinstance(p, str) and p.strip()]
        live_paths = [
            p for p in str_paths if pattern_has_live_match(p, live_file_list, live_dirs)
        ]
        if not live_paths:
            pruned += 1
            continue
        updated = dict(entry)
        updated["paths"] = live_paths
        kept.append(updated)
    return kept, pruned


def _empty_pitfall_store() -> dict[str, Any]:
    return {
        "schema_version": PITFALL_STORE_SCHEMA,
        "updated_at": _utc_timestamp(),
        "directories": {},
    }


def _empty_dir_entry() -> dict[str, Any]:
    return {
        "pitfalls": [],
        "clean_round_streak": 0,
        "cooled_down": False,
        "cooled_down_at": None,
        "processed_rounds": [],
        "cooldown_cleared_rule_ids": [],
    }


def _loads_strict_json(raw: str) -> Any:
    """Parse JSON while rejecting duplicate object keys."""

    def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key!r}")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=_reject_duplicates)


def _validate_store(data: Any) -> dict[str, Any]:
    """Validate strict schema and field types for ``review-pitfalls.json``."""
    if not isinstance(data, dict):
        raise ValueError("Pitfall store root must be a JSON object")
    if data.get("schema_version") != PITFALL_STORE_SCHEMA:
        raise ValueError(f"Unsupported pitfall store schema_version: {data.get('schema_version')!r}")
    directories = data.get("directories")
    if not isinstance(directories, dict):
        raise ValueError("Pitfall store 'directories' must be a JSON object")

    validated_dirs: dict[str, dict[str, Any]] = {}
    for dir_name, entry in directories.items():
        if not isinstance(dir_name, str) or not dir_name.strip():
            raise ValueError("Directory key must be a non-empty string")
        if not isinstance(entry, dict):
            raise ValueError(f"Directory entry for {dir_name!r} must be a JSON object")

        pitfalls = entry.get("pitfalls", [])
        if not isinstance(pitfalls, list):
            raise ValueError(f"'pitfalls' for {dir_name!r} must be a list")
        validated_pitfalls: list[dict[str, Any]] = []
        for item in pitfalls:
            if not isinstance(item, dict):
                raise ValueError(f"Pitfall entry in {dir_name!r} must be an object")
            pitfall_id = item.get("pitfall_id")
            if not isinstance(pitfall_id, str) or not pitfall_id.strip():
                raise ValueError(f"Pitfall in {dir_name!r} missing string 'pitfall_id'")
            paths = item.get("paths")
            if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
                raise ValueError(f"Pitfall {pitfall_id!r} 'paths' must be a list of strings")
            active = item.get("active")
            if not isinstance(active, bool):
                raise ValueError(f"Pitfall {pitfall_id!r} 'active' must be a boolean")
            validated_pitfalls.append(dict(item))

        streak = entry.get("clean_round_streak", 0)
        if type(streak) is not int or streak < 0:
            raise ValueError(f"'clean_round_streak' for {dir_name!r} must be a non-negative integer")

        cooled_down = entry.get("cooled_down", False)
        if not isinstance(cooled_down, bool):
            raise ValueError(f"'cooled_down' for {dir_name!r} must be a boolean")

        cooled_down_at = entry.get("cooled_down_at")
        if cooled_down_at is not None and not isinstance(cooled_down_at, str):
            raise ValueError(f"'cooled_down_at' for {dir_name!r} must be string or null")

        processed = entry.get("processed_rounds", [])
        if not isinstance(processed, list) or any(not isinstance(r, str) for r in processed):
            raise ValueError(f"'processed_rounds' for {dir_name!r} must be a list of strings")

        cleared_rules = entry.get("cooldown_cleared_rule_ids", [])
        if not isinstance(cleared_rules, list) or any(not isinstance(r, str) for r in cleared_rules):
            raise ValueError(f"'cooldown_cleared_rule_ids' for {dir_name!r} must be a list of strings")

        validated_dirs[dir_name] = {
            "pitfalls": validated_pitfalls,
            "clean_round_streak": streak,
            "cooled_down": cooled_down,
            "cooled_down_at": cooled_down_at,
            "processed_rounds": list(processed),
            "cooldown_cleared_rule_ids": list(cleared_rules),
        }

    return {
        "schema_version": PITFALL_STORE_SCHEMA,
        "updated_at": str(data.get("updated_at") or _utc_timestamp()),
        "directories": validated_dirs,
    }


def _safe_map_store_path(root: Path, rel_path: Path) -> Path:
    """Resolve a `.map/` file path and reject symlinks or path escapes."""
    resolved_root = root.resolve()
    target = root / rel_path
    for parent in (root / ".map", target.parent, target):
        if parent.is_symlink():
            raise ValueError(f"Refusing symlink in pitfall store path: {parent}")
    if not target.resolve().is_relative_to(resolved_root):
        raise ValueError(f"Pitfall store path escapes repo root: {target}")
    return target


def load_pitfall_store(repo_root: Path | None = None) -> tuple[dict[str, Any], str | None]:
    """Read ``.map/review-pitfalls.json`` read-only; preserve corrupt bytes untouched."""
    root = (repo_root or Path.cwd()).resolve()
    try:
        store_path = _safe_map_store_path(root, PITFALL_STORE_REL_PATH)
    except ValueError as exc:
        return _empty_pitfall_store(), str(exc)

    if not store_path.exists():
        return _empty_pitfall_store(), None
    if not store_path.is_file():
        return _empty_pitfall_store(), f"Pitfall store is not a regular file: {store_path}"

    try:
        raw = store_path.read_text(encoding="utf-8")
        parsed = _loads_strict_json(raw)
        return _validate_store(parsed), None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return _empty_pitfall_store(), str(exc)


@contextlib.contextmanager
def _pitfall_store_lock(repo_root: Path) -> Iterator[None]:
    """Acquire an exclusive lock on ``.map/.review-pitfalls.lock``."""
    lock_path = _safe_map_store_path(repo_root, PITFALL_LOCK_REL_PATH)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _extract_location_paths(item: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("file_path", "file", "path"):
        val = item.get(key)
        if isinstance(val, str):
            norm = normalize_repo_path(val, strip_line=True)
            if norm:
                paths.append(norm)
    loc = item.get("location")
    if isinstance(loc, str):
        norm = normalize_repo_path(loc, strip_line=True)
        if norm:
            paths.append(norm)
    return paths


def extract_finding_paths(finding: Mapping[str, Any]) -> list[str]:
    """Collect deduplicated repo-relative file paths from a ledger finding."""
    seen: set[str] = set()
    ordered: list[str] = []

    def add_path(norm: str) -> None:
        if norm and norm not in seen:
            seen.add(norm)
            ordered.append(norm)

    affected = finding.get("affected_files")
    if isinstance(affected, list):
        for raw in affected:
            if isinstance(raw, str):
                add_path(normalize_repo_path(raw, strip_line=True))

    refs = finding.get("evidence_refs")
    if isinstance(refs, list):
        for ref in refs:
            if isinstance(ref, Mapping) and isinstance(ref.get("file_path"), str):
                add_path(normalize_repo_path(ref["file_path"], strip_line=True))

    evidence = finding.get("evidence")
    if isinstance(evidence, list):
        for ev in evidence:
            if not isinstance(ev, Mapping):
                continue
            for p in _extract_location_paths(ev):
                add_path(p)
            if ev.get("source") == "finding_location" and isinstance(ev.get("quote"), str):
                try:
                    parsed = json.loads(ev["quote"])
                except ValueError:
                    parsed = None
                if isinstance(parsed, Mapping):
                    for p in _extract_location_paths(parsed):
                        add_path(p)

    for p in _extract_location_paths(finding):
        add_path(p)

    return ordered


def _has_reach_evidence(finding: Mapping[str, Any]) -> bool:
    reachability = finding.get("reachability")
    if (
        isinstance(reachability, Mapping)
        and reachability.get("status") == "reachable"
        and isinstance(reachability.get("reason"), str)
        and bool(reachability["reason"].strip())
    ):
        return True

    evidence = finding.get("evidence")
    if isinstance(evidence, list):
        for item in evidence:
            if not isinstance(item, Mapping):
                continue
            if item.get("source") == "reach_evidence":
                quote = item.get("quote")
                if isinstance(quote, str) and bool(quote.strip()):
                    return True
    return False


def _has_complete_role_contract(finding: Mapping[str, Any]) -> bool:
    present_parts: set[str] = set()
    for key in (*ROLE_CONTRACT_REQUIRED_KEYS, "proposed_code", "design_change"):
        val = finding.get(key)
        if (isinstance(val, str) and val.strip()) or (
            key == "design_change" and isinstance(val, Mapping) and val
        ):
            present_parts.add(key)

    evidence = finding.get("evidence")
    if isinstance(evidence, list):
        for item in evidence:
            if not isinstance(item, Mapping):
                continue
            src = item.get("source")
            quote = item.get("quote")
            if isinstance(src, str) and isinstance(quote, str) and quote.strip():
                present_parts.add(src)

    remedies = finding.get("remedies")
    if isinstance(remedies, list):
        for remedy in remedies:
            if not isinstance(remedy, Mapping):
                continue
            proposed = remedy.get("proposed_code")
            if isinstance(proposed, str) and proposed.strip():
                present_parts.add("proposed_code")
            design = remedy.get("design_change")
            if isinstance(design, Mapping) and design:
                present_parts.add("design_change")

    if not all(req in present_parts for req in ROLE_CONTRACT_REQUIRED_KEYS):
        return False
    return "proposed_code" in present_parts or "design_change" in present_parts


def is_confirmed_ledger_finding(finding: Any) -> bool:
    """Return True only when *finding* passed Step A.3 evidence checks for new defects."""
    if not isinstance(finding, Mapping):
        return False
    if finding.get("status") != "active":
        return False
    if finding.get("severity") == "needs_investigation":
        return False
    source_agent = str(finding.get("source_agent") or "")
    if source_agent == "operator":
        return False
    transition_reason = finding.get("transition_reason")
    if isinstance(transition_reason, str) and transition_reason in _NON_CONFIRMED_TRANSITIONS:
        return False
    if finding.get("contract_gaps") or finding.get("resolved_by"):
        return False
    if finding.get("paraphrase_recheck") is True:
        return False
    if finding.get("was_present_before_pr") is True:
        return False

    attribution = finding.get("baseline_attribution")
    if isinstance(attribution, Mapping) and attribution.get("status") == "pre_existing":
        return False

    reachability = finding.get("reachability")
    if isinstance(reachability, Mapping) and reachability.get("status") == "unreachable":
        return False

    validation = finding.get("validation")
    if isinstance(validation, Mapping):
        verdict = validation.get("verdict")
        if verdict == "refuted":
            return False
        if validation.get("snapshot"):
            return verdict == "confirmed"
        if verdict == "confirmed":
            return True

    if source_agent == "monitor":
        return finding.get("was_present_before_pr") is False and _has_reach_evidence(finding)

    if source_agent == "role":
        return _has_complete_role_contract(finding)

    if source_agent == "adversarial":
        introduced = finding.get("was_present_before_pr") is False or (
            isinstance(attribution, Mapping) and attribution.get("status") == "introduced"
        )
        return introduced and (_has_reach_evidence(finding) or _has_complete_role_contract(finding))

    return False


def _pitfall_identity(
    finding: Mapping[str, Any], directory: str, dir_paths: list[str] | None = None
) -> str:
    identity_key = finding.get("identity_key")
    if isinstance(identity_key, str) and identity_key.strip():
        digest = hashlib.sha256(f"{directory}:{identity_key.strip()}".encode()).hexdigest()
        return f"ledger:{digest[:20]}"

    canonical = {
        "directory": directory,
        "paths": sorted(dir_paths or []),
        "source_agent": finding.get("source_agent"),
        "originating_reviewer": finding.get("originating_reviewer"),
        "category": finding.get("category"),
        "bug_class": finding.get("bug_class"),
        "cause": finding.get("cause"),
        "failure_scenario": finding.get("failure_scenario"),
        "claim": " ".join(str(finding.get("claim") or "").split())[:200],
    }
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    return f"ledger:{digest[:20]}"


def _compact_summary_text(finding: Mapping[str, Any]) -> str:
    bug_class = " ".join(str(finding.get("bug_class") or "").split())
    cause = " ".join(str(finding.get("cause") or "").split())
    claim = " ".join(str(finding.get("claim") or "").split())
    if bug_class and cause:
        raw = f"{bug_class}: {cause}"
    elif bug_class:
        raw = f"{bug_class}: {claim}" if claim else bug_class
    else:
        raw = claim or "Confirmed defect"
    if len(raw) > MAX_PITFALL_DETAIL_CHARS:
        return raw[: MAX_PITFALL_DETAIL_CHARS - 3].rstrip() + "..."
    return raw


def extract_confirmed_pitfalls(
    ledger: Mapping[str, Any], *, branch: str = "", round_id: str = ""
) -> list[dict[str, Any]]:
    """Extract confirmed directory-grouped pitfall entries from a ledger."""
    registry = ledger.get("findings_registry")
    if not isinstance(registry, list):
        return []

    timestamp = str(ledger.get("generated_at") or _utc_timestamp())
    branch_name = branch or str(ledger.get("branch") or "")
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for finding in registry:
        if not is_confirmed_ledger_finding(finding):
            continue
        paths = extract_finding_paths(finding)
        if not paths:
            continue
        by_dir: dict[str, list[str]] = {}
        for path in paths:
            dir_name = directory_for_path(path)
            if not dir_name:
                continue
            by_dir.setdefault(dir_name, [])
            if path not in by_dir[dir_name]:
                by_dir[dir_name].append(path)

        for dir_name, dir_paths in sorted(by_dir.items()):
            pitfall_id = _pitfall_identity(finding, dir_name, dir_paths)
            if pitfall_id in seen_ids:
                continue
            seen_ids.add(pitfall_id)
            entries.append(
                {
                    "pitfall_id": pitfall_id,
                    "directory": dir_name,
                    "source": "ledger",
                    "severity": str(finding.get("severity") or "important"),
                    "category": str(finding.get("category") or "unknown"),
                    "summary": _compact_summary_text(finding),
                    "paths": sorted(dir_paths),
                    "branch": branch_name,
                    "round_id": round_id,
                    "recorded_at": timestamp,
                    "active": True,
                }
            )
    return entries


def _learned_rule_id(rule: Mapping[str, Any]) -> str:
    """Return a deterministic unique rule identifier for disk and custom rules."""
    existing = rule.get("rule_id")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    stem = Path(str(rule.get("file") or "learned")).stem or "learned"
    title = str(rule.get("title") or "").strip()
    body = str(rule.get("body") or "").strip()
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "rule"
    digest = hashlib.sha256(f"{stem}\x00{title}\x00{body}".encode()).hexdigest()[:8]
    return f"{stem}:{slug}-{digest}"


def _rebuild_store_from_branch_ledgers(
    repo_root: Path, *, exclude_branch: str = ""
) -> dict[str, Any]:
    """Recover confirmed ledger pitfalls from valid ``.map/*/review-verdict-ledger.json`` files."""
    store = _empty_pitfall_store()
    map_dir = repo_root / ".map"
    if not map_dir.is_dir() or map_dir.is_symlink():
        return store

    for branch_dir in sorted(map_dir.iterdir()):
        if not branch_dir.is_dir() or branch_dir.is_symlink():
            continue
        if exclude_branch and branch_dir.name == exclude_branch:
            continue
        ledger_path = branch_dir / "review-verdict-ledger.json"
        if not ledger_path.is_file() or ledger_path.is_symlink():
            continue
        try:
            ledger = _loads_strict_json(ledger_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(ledger, Mapping):
            continue
        for pitfall in extract_confirmed_pitfalls(ledger, branch=branch_dir.name):
            dir_name = pitfall["directory"]
            dir_entry = store["directories"].setdefault(dir_name, _empty_dir_entry())
            existing_ids = {item["pitfall_id"] for item in dir_entry["pitfalls"]}
            if pitfall["pitfall_id"] not in existing_ids:
                dir_entry["pitfalls"].append(pitfall)
    return store


def _parse_rule_paths(content: str) -> list[str]:
    """Extract optional ``paths:`` frontmatter globs from a learned-rule markdown file."""
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return []

    paths: list[str] = []
    in_paths = False
    for raw_line in lines[1:]:
        stripped = raw_line.strip()
        if stripped == "---":
            break
        if stripped == "paths:":
            in_paths = True
            continue
        if not in_paths:
            continue
        if stripped.startswith("- "):
            candidate = stripped[2:].strip().strip("\"'")
            if candidate:
                paths.append(candidate)
            continue
        if stripped:
            in_paths = False
    return paths


def load_learned_rules_from_disk(repo_root: Path | None = None) -> list[dict[str, Any]]:
    """Load learned rules from ``.claude/rules/learned/*.md`` (excluding ``README.md``)."""
    root = (repo_root or Path.cwd()).resolve()
    rules_dir = root / ".claude" / "rules" / "learned"
    if not rules_dir.is_dir() or rules_dir.is_symlink():
        return []

    rules: list[dict[str, Any]] = []
    for rule_file in sorted(rules_dir.glob("*.md")):
        if rule_file.name == "README.md" or rule_file.is_symlink():
            continue
        try:
            if not rule_file.resolve().is_relative_to(root):
                continue
            content = rule_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        rule_paths = _parse_rule_paths(content)
        for raw_line in content.splitlines():
            match = LEARNED_RULE_BULLET_RE.match(raw_line.strip())
            if not match:
                continue
            title = match.group("title").strip()
            body = match.group("body").strip()
            entry: dict[str, Any] = {
                "title": title,
                "body": body,
                "date": match.group("date"),
                "file": rule_file.name,
                "paths": rule_paths,
            }
            entry["rule_id"] = _learned_rule_id(entry)
            rules.append(entry)
    return rules


def _anchored_rule_matches_directory(
    rule: Mapping[str, Any],
    directory: str,
    live_files: Iterable[str],
    live_dirs: set[str],
) -> tuple[bool, list[str]]:
    """Return ``(matches, matched_paths)`` when an anchored live rule touches *directory*."""
    raw_paths = rule.get("live_paths", rule.get("paths"))
    if not isinstance(raw_paths, list):
        return False, []
    anchored = [
        p
        for p in raw_paths
        if isinstance(p, str) and p.strip() and is_anchored_path_pattern(p)
    ]
    if not anchored:
        return False, []

    dir_files = [f for f in live_files if directory_for_path(f) == directory]
    dir_exists = directory in live_dirs and directory != "."
    matched_paths: list[str] = []
    for pat in anchored:
        hits_file = any(glob_matches_path(pat, f, is_dir=False) for f in dir_files)
        hits_dir = dir_exists and glob_matches_path(pat, directory, is_dir=True)
        if hits_file or hits_dir:
            matched_paths.append(pat)
    return bool(matched_paths), matched_paths


def _learned_rule_to_pitfall(
    rule: Mapping[str, Any], directory: str, matched_paths: list[str]
) -> dict[str, Any]:
    title = " ".join(str(rule.get("title") or "").split())
    body = " ".join(str(rule.get("body") or "").split())
    summary = f"{title}: {body}" if title and body else (title or body)
    if len(summary) > MAX_PITFALL_DETAIL_CHARS:
        summary = summary[: MAX_PITFALL_DETAIL_CHARS - 3].rstrip() + "..."
    return {
        "pitfall_id": f"rule:{_learned_rule_id(rule)}",
        "directory": directory,
        "source": "learned_rule",
        "severity": "rule",
        "category": "learned_rule",
        "summary": summary,
        "paths": matched_paths,
        "recorded_at": str(rule.get("date") or ""),
        "active": True,
    }


def _unclean_directories(
    ledger: Mapping[str, Any], *, admitted_row: Mapping[str, Any] | None = None
) -> tuple[set[str], bool]:
    """Identify directories with unresolved/unconfirmed findings and any unscoped blocker."""
    unclean_dirs: set[str] = set()
    unscoped_non_clean = False

    exec_approval = ledger.get("execution_check_approval")
    if isinstance(exec_approval, Mapping) and exec_approval.get("approved") is False:
        unscoped_non_clean = True

    security_gate = ledger.get("security_gate")
    if isinstance(security_gate, Mapping):
        sec_status = security_gate.get("status")
        target = admitted_row.get("target") if isinstance(admitted_row, Mapping) else None
        sec_policy = target.get("security_gate_policy") if isinstance(target, Mapping) else None
        is_strict = isinstance(sec_policy, Mapping) and sec_policy.get("mode") == "strict"
        # In shadow mode, INCOMPLETE security_gate is diagnostic only and never blocks clean rounds.
        if sec_status == "BLOCKED" or (
            is_strict and sec_status not in {None, "NOT_REQUIRED", "COMPLETE"}
        ):
            unscoped_non_clean = True

    registry = ledger.get("findings_registry")
    if not isinstance(registry, list):
        return unclean_dirs, unscoped_non_clean

    for finding in registry:
        if not isinstance(finding, Mapping):
            continue
        status = finding.get("status")
        transition = finding.get("transition_reason")
        if status in {"active", "downgraded"} or transition == "contract_incomplete":
            paths = extract_finding_paths(finding)
            if not paths:
                unscoped_non_clean = True
                continue
            for p in paths:
                dir_name = directory_for_path(p)
                if dir_name:
                    unclean_dirs.add(dir_name)
    return unclean_dirs, unscoped_non_clean


def record_review_ledger_pitfalls(
    ledger: Mapping[str, Any],
    *,
    admitted_row: Mapping[str, Any] | None = None,
    branch_name: str = "",
    current_run: bool = False,
    has_input_errors: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Persist confirmed findings and advance or reset per-directory cooldown streaks."""
    root = (repo_root or Path.cwd()).resolve()
    round_id = str(admitted_row.get("round_id") or "") if isinstance(admitted_row, Mapping) else ""
    confirmed = extract_confirmed_pitfalls(ledger, branch=branch_name, round_id=round_id)

    completeness = ledger.get("completeness")
    round_completed = bool(
        current_run
        and not has_input_errors
        and isinstance(admitted_row, Mapping)
        and "completed_at" in admitted_row
        and isinstance(completeness, Mapping)
        and completeness.get("status") == "COMPLETE"
    )
    row_hot_scope = (
        admitted_row.get("hot_scope") if isinstance(admitted_row, Mapping) else None
    )
    had_hot_scope = isinstance(row_hot_scope, Mapping) and bool(row_hot_scope.get("triggered"))

    store_path = _safe_map_store_path(root, PITFALL_STORE_REL_PATH)
    if not confirmed and not round_completed:
        return {
            "status": "noop",
            "recorded_count": 0,
            "cooled_down_directories": [],
        }
    if not confirmed and not store_path.exists() and not had_hot_scope:
        return {
            "status": "noop",
            "recorded_count": 0,
            "cooled_down_directories": [],
        }

    with _pitfall_store_lock(root):
        store, load_error = load_pitfall_store(root)
        corrupt_present = load_error is not None and store_path.exists() and store_path.is_file()
        if load_error is not None:
            store = _rebuild_store_from_branch_ledgers(root, exclude_branch=branch_name)

        directories: dict[str, dict[str, Any]] = store["directories"]
        confirmed_dirs: set[str] = set()
        recorded_count = 0
        changed = bool(confirmed) or (
            corrupt_present and (bool(store["directories"]) or round_completed)
        )

        for pitfall in confirmed:
            dir_name = pitfall["directory"]
            confirmed_dirs.add(dir_name)
            dir_entry = directories.setdefault(dir_name, _empty_dir_entry())
            existing_index = next(
                (
                    idx
                    for idx, item in enumerate(dir_entry["pitfalls"])
                    if item.get("pitfall_id") == pitfall["pitfall_id"]
                ),
                None,
            )
            if existing_index is None:
                dir_entry["pitfalls"].append(pitfall)
                dir_entry["clean_round_streak"] = 0
                dir_entry["cooled_down"] = False
                dir_entry["cooled_down_at"] = None
                recorded_count += 1
            else:
                existing_item = dir_entry["pitfalls"][existing_index]
                was_inactive = existing_item.get("active") is not True
                merged_paths = sorted(
                    {
                        *(p for p in existing_item.get("paths", []) if isinstance(p, str)),
                        *pitfall["paths"],
                    }
                )
                updated_item = {
                    **existing_item,
                    "severity": pitfall["severity"],
                    "category": pitfall["category"],
                    "summary": pitfall["summary"],
                    "paths": merged_paths,
                    "recorded_at": pitfall["recorded_at"],
                    "round_id": pitfall["round_id"],
                    "active": True,
                }
                dir_entry["pitfalls"][existing_index] = updated_item
                if was_inactive:
                    dir_entry["clean_round_streak"] = 0
                    dir_entry["cooled_down"] = False
                    dir_entry["cooled_down_at"] = None
                    recorded_count += 1

        cooled_down_dirs: list[str] = []
        if round_completed and isinstance(admitted_row, Mapping):
            sub_digest = str(admitted_row.get("submission_digest") or "")
            round_key = f"{branch_name}:{round_id}:{sub_digest}"
            raw_required = admitted_row.get("required_files")
            required_list = (
                [p for p in raw_required if isinstance(p, str)]
                if isinstance(raw_required, list)
                else []
            )
            touched_dirs = sorted(
                {directory_for_path(p) for p in required_list if normalize_repo_path(p)}
            )
            hot_dirs_from_row = set()
            if isinstance(row_hot_scope, Mapping) and isinstance(
                row_hot_scope.get("hot_directories"), list
            ):
                hot_dirs_from_row = {
                    str(d) for d in row_hot_scope["hot_directories"] if isinstance(d, str) and d
                }

            unclean_dirs, unscoped_non_clean = _unclean_directories(
                ledger, admitted_row=admitted_row
            )
            live_rules: list[dict[str, Any]] = []
            live_files: list[str] = []
            live_dirs: set[str] = set()
            rules_loaded = False

            for dir_name in touched_dirs:
                if dir_name not in directories and dir_name not in hot_dirs_from_row:
                    continue
                dir_entry = directories.setdefault(dir_name, _empty_dir_entry())
                processed = dir_entry["processed_rounds"]
                if round_key in processed:
                    continue
                processed.append(round_key)
                if len(processed) > 200:
                    del processed[:-200]
                changed = True

                if dir_name in confirmed_dirs:
                    dir_entry["clean_round_streak"] = 0
                    dir_entry["cooled_down"] = False
                    dir_entry["cooled_down_at"] = None
                    continue

                if dir_name in unclean_dirs or unscoped_non_clean:
                    continue

                dir_entry["clean_round_streak"] += 1
                if dir_entry["clean_round_streak"] >= HOT_SCOPE_COOLDOWN_ROUNDS:
                    dir_entry["cooled_down"] = True
                    dir_entry["cooled_down_at"] = _utc_timestamp()
                    for item in dir_entry["pitfalls"]:
                        item["active"] = False
                    if not rules_loaded:
                        raw_rules = load_learned_rules_from_disk(root)
                        live_files, live_dirs = collect_live_snapshot_paths(
                            admitted_row.get("target")
                            if isinstance(admitted_row.get("target"), Mapping)
                            else None,
                            repo_root=root,
                        )
                        live_rules, _ = filter_live_learned_rules(
                            raw_rules,
                            snapshot_paths=live_files,
                            repo_root=root,
                        )
                        rules_loaded = True
                    cleared_ids = set(dir_entry.get("cooldown_cleared_rule_ids", []))
                    for rule in live_rules:
                        matches, _ = _anchored_rule_matches_directory(
                            rule, dir_name, live_files, live_dirs
                        )
                        if matches:
                            cleared_ids.add(_learned_rule_id(rule))
                    dir_entry["cooldown_cleared_rule_ids"] = sorted(
                        rid for rid in cleared_ids if rid
                    )
                    cooled_down_dirs.append(dir_name)

        if not changed:
            return {
                "status": "noop",
                "recorded_count": recorded_count,
                "cooled_down_directories": cooled_down_dirs,
            }

        if corrupt_present:
            backup_name = f"{store_path.name}.corrupt.{time.time_ns()}"
            store_path.replace(store_path.with_name(backup_name))

        store["updated_at"] = _utc_timestamp()
        validated = _validate_store(store)
        _atomic_write_text(store_path, json.dumps(validated, indent=2, sort_keys=True) + "\n")

    return {
        "status": "success",
        "recorded_count": recorded_count,
        "cooled_down_directories": cooled_down_dirs,
    }


def _pitfall_sort_key(
    pitfall: Mapping[str, Any], touched_set: set[str], live_files: list[str], live_dirs: set[str]
) -> tuple[int, int, int, str, str]:
    exact_file_hit = 0
    for p in pitfall.get("paths", []):
        if not isinstance(p, str):
            continue
        if p in touched_set:
            exact_file_hit = 1
            break
        if any(glob_matches_path(p, f, is_dir=False) for f in touched_set):
            exact_file_hit = 1
            break
    sev = _SEVERITY_RANK.get(str(pitfall.get("severity") or ""), 0)
    is_ledger = 1 if pitfall.get("source") == "ledger" else 0
    recorded_at = str(pitfall.get("recorded_at") or "")
    pitfall_id = str(pitfall.get("pitfall_id") or "")
    # Negative values where descending order is desired; pitfall_id breaks ties ascending.
    del live_files, live_dirs
    return (-exact_file_hit, -sev, -is_ledger, recorded_at, pitfall_id)


def evaluate_hot_scope(
    required_files: Iterable[str],
    *,
    target: Mapping[str, Any] | None = None,
    learned_rules: Iterable[Mapping[str, Any]] | None = None,
    repo_root: Path | None = None,
    threshold: int = HOT_SCOPE_PITFALL_THRESHOLD,
    cooldown_rounds: int = HOT_SCOPE_COOLDOWN_ROUNDS,
) -> dict[str, Any]:
    """Evaluate HotScopeReflex on *required_files* without mutating any state."""
    root = (repo_root or Path.cwd()).resolve()
    normalized_required = [
        norm for raw in required_files if (norm := normalize_repo_path(raw))
    ]
    touched_set = set(normalized_required)
    touched_dirs = sorted(
        {d for p in normalized_required if (d := directory_for_path(p))}
    )

    live_files, live_dirs = collect_live_snapshot_paths(target, repo_root=root)
    store, store_error = load_pitfall_store(root)
    raw_rules = (
        [dict(r) for r in learned_rules if isinstance(r, Mapping)]
        if learned_rules is not None
        else load_learned_rules_from_disk(root)
    )
    live_rules, pruned_rules = filter_live_learned_rules(
        raw_rules,
        snapshot_paths=None if target is not None else live_files,
        target=target,
        repo_root=root,
    )

    def _sort_pitfall_list(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ordered = list(items)
        ordered.sort(key=lambda item: str(item.get("pitfall_id") or ""))
        ordered.sort(key=lambda item: str(item.get("recorded_at") or ""), reverse=True)
        ordered.sort(
            key=lambda item: _pitfall_sort_key(item, touched_set, live_files, live_dirs)[:3]
        )
        return ordered

    pruned_pitfalls = 0
    hot_directories: list[str] = []
    directory_counts: dict[str, int] = {}
    candidate_map: dict[str, dict[str, Any]] = {}
    pitfalls_by_directory: dict[str, list[dict[str, Any]]] = {}

    for dir_name in touched_dirs:
        dir_entry = store.get("directories", {}).get(dir_name, _empty_dir_entry())
        active_pitfalls, dropped = filter_live_pitfalls(
            dir_entry.get("pitfalls", []),
            live_files=live_files,
            live_dirs=live_dirs,
        )
        pruned_pitfalls += dropped

        cleared_rule_ids = {
            str(rid)
            for rid in dir_entry.get("cooldown_cleared_rule_ids", [])
            if isinstance(rid, str)
        }
        dir_items_by_id: dict[str, dict[str, Any]] = {
            str(item["pitfall_id"]): item for item in active_pitfalls
        }

        for rule in live_rules:
            rule_id = _learned_rule_id(rule)
            if rule_id in cleared_rule_ids:
                continue
            matches, matched_paths = _anchored_rule_matches_directory(
                rule, dir_name, live_files, live_dirs
            )
            if not matches:
                continue
            rule_pitfall = _learned_rule_to_pitfall(rule, dir_name, matched_paths)
            dir_items_by_id.setdefault(rule_pitfall["pitfall_id"], rule_pitfall)

        count = len(dir_items_by_id)
        directory_counts[dir_name] = count
        if count >= threshold:
            hot_directories.append(dir_name)
            dir_sorted = _sort_pitfall_list(list(dir_items_by_id.values()))
            pitfalls_by_directory[dir_name] = dir_sorted[:MAX_PROMPT_PITFALLS]
            for pid, item in dir_items_by_id.items():
                if pid not in candidate_map:
                    candidate_map[pid] = item

    # Sort descending by priority and keep recorded_at descending separately so string inversion isn't needed.
    selected_pitfalls = _sort_pitfall_list(list(candidate_map.values()))[:MAX_PROMPT_PITFALLS]

    result: dict[str, Any] = {
        "triggered": bool(hot_directories),
        "threshold": threshold,
        "cooldown_rounds": cooldown_rounds,
        "hot_directories": hot_directories,
        "directory_counts": directory_counts,
        "local_pitfalls": selected_pitfalls,
        "pitfalls_by_directory": pitfalls_by_directory,
        "pruned_dead_entries": pruned_rules + pruned_pitfalls,
    }
    if store_error:
        result["store_error"] = store_error
    return result


def select_pitfalls_for_shard(
    pitfalls: Iterable[Mapping[str, Any]],
    shard_files: Iterable[str] | None = None,
    *,
    pitfalls_by_directory: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    limit: int = MAX_PROMPT_PITFALLS,
) -> list[dict[str, Any]]:
    """Select up to *limit* pitfalls relevant to *shard_files* (or all when None)."""
    items = [dict(p) for p in pitfalls if isinstance(p, Mapping)]
    if shard_files is None:
        return items[:limit]

    shard_file_set = {
        norm for raw in shard_files if (norm := normalize_repo_path(raw))
    }
    shard_dir_set = {
        d for path in shard_file_set if (d := directory_for_path(path))
    }
    if not shard_file_set:
        return []

    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add_candidate(raw_item: Mapping[str, Any]) -> None:
        item_dict = dict(raw_item)
        pid = str(item_dict.get("pitfall_id") or "")
        if pid:
            if pid in seen_ids:
                return
            seen_ids.add(pid)
        candidates.append(item_dict)

    if isinstance(pitfalls_by_directory, Mapping):
        for dir_name in sorted(shard_dir_set):
            dir_items = pitfalls_by_directory.get(dir_name)
            if isinstance(dir_items, Iterable) and not isinstance(dir_items, (str, bytes, Mapping)):
                for entry in dir_items:
                    if isinstance(entry, Mapping):
                        _add_candidate(entry)
    for entry in items:
        _add_candidate(entry)

    matched: list[dict[str, Any]] = []
    for item in candidates:
        item_dir = str(item.get("directory") or "")
        item_paths = [p for p in item.get("paths", []) if isinstance(p, str)]
        hits_file = any(
            p in shard_file_set
            or any(glob_matches_path(p, f, is_dir=False) for f in shard_file_set)
            for p in item_paths
        )
        if hits_file or (item_dir and item_dir in shard_dir_set):
            matched.append(item)
    return matched[:limit]


def _truncate_line(text: str, limit: int = MAX_PITFALL_LINE_CHARS) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 3].rstrip() + "..."


def format_hot_scope_pitfalls_block(
    pitfalls: Iterable[Mapping[str, Any]],
    *,
    shard_files: Iterable[str] | None = None,
    pitfalls_by_directory: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
) -> str:
    """Format at most 3 compact live local pitfalls for eligible reviewer prompts."""
    selected = select_pitfalls_for_shard(
        pitfalls,
        shard_files=shard_files,
        pitfalls_by_directory=pitfalls_by_directory,
        limit=MAX_PROMPT_PITFALLS,
    )
    if not selected:
        return ""

    lines = [
        "<hot_scope_pitfalls>",
        "[hot-scope: confirmed local pitfalls for touched directories (max 3; verify against current code, never assume present)]",
    ]
    for item in selected:
        severity = str(item.get("severity") or "important")
        source = str(item.get("source") or "ledger")
        raw_paths = [p for p in item.get("paths", []) if isinstance(p, str) and p.strip()]
        location = raw_paths[0] if raw_paths else str(item.get("directory") or ".")
        if len(location) > MAX_PITFALL_TITLE_CHARS:
            location = location[: MAX_PITFALL_TITLE_CHARS - 3] + "..."
        summary = str(item.get("summary") or "Confirmed local pitfall")
        line = _truncate_line(f"- [{severity}|{source}] ({location}): {summary}")
        lines.append(line)
    lines.append("</hot_scope_pitfalls>")
    return "\n".join(lines)
