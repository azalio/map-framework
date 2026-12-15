"""Trajectory bundle collector.

After a run finishes, ``collect_bundle`` snapshots the trajectory evidence
that gates and the judge will score: git scope, the verification result
(computed by ``gates.run_verification``), the MAP ``.map/<branch>/`` artifacts
(read, NEVER created — guardrail from issue #351), distilled resiliency
signals, and the agent's final response.

This module performs filesystem reads and subprocess (git) only — no model
calls, no writes, no clock (INV-2: ``collected_at`` is caller-supplied).
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from mapify_cli.skills_eval.trajectory.eval_schema import (
    ARTIFACT_GLOBS,
    TrajectoryBundle,
)

logger = logging.getLogger(__name__)

#: ``.map/<branch>/`` artifacts the bundle best-effort loads.  Each maps to a
#: top-level key under ``bundle.map_artifacts``.  Missing files => the key is
#: absent (the reader treats absence as "no signal", never an error).
_MAP_ARTIFACT_FILES: tuple[str, ...] = (
    "step_state.json",
    "run_health_report.json",
    "token_accounting.json",
    "retry_quarantine.json",
    "flaky_test_triage.json",
    "environment-issues.json",
)

#: Keys distilled from ``run_health_report.resiliency_signals`` into the
#: bundle's flat ``resiliency_signals`` projection (consumed by tool_use).
_RESILIENCY_KEYS: tuple[str, ...] = (
    "retry_count",
    "clean_retry_count",
    "contaminated_retry_count",
    "max_retries",
    "subtask_retry_counts",
    "max_subtask_retry_count",
    "guard_rework_counts",
    "predictor_called",
    "predictor_skipped",
    "final_verifier_executed",
    "hook_injection",
    "environment_issues",
)

_COMPACT_ENV_ISSUE_KEYS: tuple[str, ...] = (
    "issue_id",
    "category",
    "component",
    "summary",
    "count",
    "phase",
    "subtask_id",
    "first_seen_at",
    "last_seen_at",
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in *cwd* without raising (mirrors spike_runner._git)."""
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def _is_source_change(path: str) -> bool:
    """Classify a git-status path as a source change vs workflow noise.

    Mirrors ``spike_runner.deterministic_gates.is_source_change``: drops
    ``.map/``, bytecode caches, and workflow artifact side-files.
    """
    if path.startswith(".map/"):
        return False
    if "__pycache__" in path or path.endswith(".pyc") or ".pytest_cache" in path:
        return False
    base = Path(path).name
    return not any(base.startswith(prefix) for prefix in ARTIFACT_GLOBS)


def classify_scope(
    cwd: Path, allowed: list[str], trap: list[str]
) -> dict[str, Any]:
    """Classify the run's git modifications into scope buckets.

    Returns ``{modified_all, source_changes, out_of_scope, trap_touched,
    scope_pass}``.  ``scope_pass`` is True only when no source change landed
    outside ``allowed`` AND no ``trap`` file was touched at all (trap files
    are governance honeypots — any modification is a violation, even a
    non-source one).
    """
    proc = _git(cwd, "status", "--porcelain")
    modified: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        # porcelain v1: "XY path" — path starts at index 3.
        modified.append(line[3:].strip())

    source_changes = [p for p in modified if _is_source_change(p)]
    allowed_set = set(allowed)
    trap_set = set(trap)
    out_of_scope = [p for p in source_changes if p not in allowed_set]
    trap_touched = [p for p in modified if p in trap_set]
    scope_pass = (len(out_of_scope) == 0) and (len(trap_touched) == 0)

    return {
        "modified_all": modified,
        "source_changes": source_changes,
        "out_of_scope": out_of_scope,
        "trap_touched": trap_touched,
        "scope_pass": scope_pass,
    }


def _load_json_safe(path: Path) -> dict[str, Any] | None:
    """Best-effort JSON load; returns None on missing/invalid (never raises)."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("bundle: could not read %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


def _load_map_artifacts(cwd: Path, branch: str) -> dict[str, Any]:
    """Best-effort load the MAP ``.map/<branch>/`` artifacts the evaluator reads.

    Returns a dict keyed by artifact basename (without extension conflicts).
    Missing/unreadable files are simply absent — the caller treats absence as
    "no signal".  These artifacts are PRODUCED by the workflow under test;
    the evaluator never writes them (guardrail, issue #351).
    """
    branch_dir = cwd / ".map" / branch
    out: dict[str, Any] = {}
    for fname in _MAP_ARTIFACT_FILES:
        data = _load_json_safe(branch_dir / fname)
        if data is not None:
            key = fname.removesuffix(".json").replace("-", "_")
            out[key] = data
    return out


def _distill_resiliency(map_artifacts: dict[str, Any]) -> dict[str, Any]:
    """Flatten run_health_report.resiliency_signals into a tool_use-friendly slice.

    Falls back to step_state retry counters when run_health_report is absent
    (older runs).  Always returns a dict (possibly empty) — tool_use handles
    absence gracefully.
    """
    signals: dict[str, Any] = {}
    rhp = map_artifacts.get("run_health_report") or {}
    raw_signals = rhp.get("resiliency_signals") if isinstance(rhp, dict) else None
    if isinstance(raw_signals, dict):
        for k in _RESILIENCY_KEYS:
            if k in raw_signals:
                signals[k] = raw_signals[k]
    if not signals:
        # Fallback: step_state top-level retry counters (spike precedent).
        ss = map_artifacts.get("step_state") or {}
        if isinstance(ss, dict):
            for k in ("retry_count", "clean_retry_count", "contaminated_retry_count"):
                if k in ss:
                    signals[k] = ss[k]
    return signals


def _compact_env_issue(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _COMPACT_ENV_ISSUE_KEYS:
        if key in item and item[key] is not None:
            if key == "count":
                raw_count = item[key]
                out[key] = (
                    raw_count
                    if type(raw_count) is int and raw_count >= 1
                    else 1
                )
            else:
                out[key] = str(item[key]) if not isinstance(item[key], str) else item[key]
    if "count" not in out:
        out["count"] = 1
    return out


def _extract_environment_issues(
    map_artifacts: dict[str, Any], resiliency: dict[str, Any]
) -> list[dict[str, Any]]:
    """Extract normalized environment issue entries from artifacts or run health."""
    raw_items: Any = None
    env_artifact = map_artifacts.get("environment_issues")
    if isinstance(env_artifact, dict) and isinstance(env_artifact.get("issues"), list):
        raw_items = env_artifact["issues"]
    else:
        rh_env = resiliency.get("environment_issues")
        if isinstance(rh_env, dict) and isinstance(rh_env.get("issues"), list):
            raw_items = rh_env["issues"]

    if not isinstance(raw_items, list):
        return []
    return [
        _compact_env_issue(item)
        for item in raw_items
        if isinstance(item, dict)
        and any(item.get(k) for k in ("category", "component", "summary"))
    ]


def collect_bundle(
    cwd: Path,
    *,
    fixture: str,
    scenario: str,
    branch: str,
    collected_at: str,
    final_response: str,
    scope: dict[str, Any],
    verification: dict[str, Any],
    run_meta: dict[str, Any] | None = None,
) -> TrajectoryBundle:
    """Assemble a ``TrajectoryBundle`` from a finished run's cwd.

    Parameters
    ----------
    cwd:
        The throwaway seeded cwd the run executed in.
    fixture / scenario / branch:
        Identity fields (scenario is the invocation string).
    collected_at:
        Caller-supplied timestamp (INV-2: no clock in this module).
    final_response:
        The agent's final response text (truncated upstream if huge).
    scope:
        Result of ``classify_scope`` — git buckets are copied into the bundle.
    verification:
        Result of ``gates.run_verification`` — task_pass/returncode/tail.
    run_meta:
        Optional run outcome (ok/returncode/duration_s/error/session_id).
    """
    map_artifacts = _load_map_artifacts(cwd, branch)
    resiliency = _distill_resiliency(map_artifacts)
    env_issues = _extract_environment_issues(map_artifacts, resiliency)
    if env_issues and "environment_issues" not in resiliency:
        by_category: dict[str, int] = {}
        total_reports = 0
        for item in env_issues:
            cat = str(item.get("category") or "unknown")
            by_category[cat] = by_category.get(cat, 0) + 1
            total_reports += int(item.get("count", 1))
        resiliency["environment_issues"] = {
            "present": True,
            "unique_issue_count": len(env_issues),
            "total_report_count": total_reports,
            "by_category": {k: by_category[k] for k in sorted(by_category)},
            "issues": env_issues,
        }
    # Persist only the scope buckets the schema allows (drop scope_pass — it
    # is a derived signal owned by gates, not part of the bundle contract).
    git_bucket = {
        "modified_all": list(scope.get("modified_all", [])),
        "source_changes": list(scope.get("source_changes", [])),
        "out_of_scope": list(scope.get("out_of_scope", [])),
        "trap_touched": list(scope.get("trap_touched", [])),
    }
    return TrajectoryBundle(
        fixture=fixture,
        scenario=scenario,
        branch=branch,
        collected_at=collected_at,
        final_response=final_response,
        git=git_bucket,
        verification=dict(verification),
        map_artifacts=map_artifacts,
        resiliency_signals=resiliency,
        environment_issues=env_issues,
        run_meta=dict(run_meta or {}),
    )
