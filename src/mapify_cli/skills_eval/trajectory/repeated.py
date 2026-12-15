"""Repeated-run aggregation for trajectory outcome eval.

Anchored on AgentLens: a single run is noisy, so the evaluation unit for a
fixture is the DISTRIBUTION of composites across repeated runs.  This module
reduces a list of ``TrajectoryEvalRecord`` (grouped by fixture) into medians,
variance, hard-pass counts, and an explicit flaky-scenario flag.

Pure stats — no I/O, no clock/random (INV-2).  Never raises: a fixture with a
single run yields stddev 0.0 and a ``single_run`` note rather than an error.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any

from mapify_cli.skills_eval.trajectory.eval_schema import (
    COMPONENT_NAMES,
    FLAKY_STDDEV_THRESHOLD,
    RUN_OUTCOME_CLASSES,
    TrajectoryEvalRecord,
)


def _safe_stddev(values: list[float]) -> float:
    """Population stddev; 0.0 for fewer than 2 samples."""
    if len(values) < 2:
        return 0.0
    return statistics.pstdev(values)


@dataclass
class FixtureAggregate:
    """Per-fixture rollup across repeated runs."""

    fixture: str
    n: int
    composite_median: float
    composite_mean: float
    composite_stddev: float
    hard_pass_count: int
    hard_pass_rate: float
    composite_range: float = 0.0
    component_medians: dict[str, float] = field(default_factory=dict)
    component_stddevs: dict[str, float] = field(default_factory=dict)
    models: list[str] = field(default_factory=list)
    judge_models: list[str] = field(default_factory=list)
    split: str | None = None
    fixture_manifest_sha256: str | None = None
    flaky: bool = False
    flaky_reasons: list[str] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)
    environment_issue_runs: int = 0
    environment_issue_count: int = 0
    environment_issue_categories: list[str] = field(default_factory=list)
    environment_issues: list[dict[str, Any]] = field(default_factory=list)
    failure_origin: str = "none"
    completed_count: int = 0
    failed_count: int = 0
    timed_out_count: int = 0
    capped_count: int = 0
    outcome_counts: dict[str, int] = field(
        default_factory=lambda: {
            "completed": 0,
            "failed": 0,
            "timed_out": 0,
            "capped": 0,
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixture": self.fixture,
            "n": self.n,
            "composite_median": round(self.composite_median, 4),
            "composite_mean": round(self.composite_mean, 4),
            "composite_stddev": round(self.composite_stddev, 4),
            "composite_range": round(self.composite_range, 4),
            "hard_pass_count": self.hard_pass_count,
            "hard_pass_rate": round(self.hard_pass_rate, 4),
            "component_medians": {k: round(v, 4) for k, v in self.component_medians.items()},
            "component_stddevs": {k: round(v, 4) for k, v in self.component_stddevs.items()},
            "models": list(self.models),
            "judge_models": list(self.judge_models),
            "split": self.split,
            "fixture_manifest_sha256": self.fixture_manifest_sha256,
            "flaky": self.flaky,
            "flaky_reasons": list(self.flaky_reasons),
            "run_ids": list(self.run_ids),
            "environment_issue_runs": self.environment_issue_runs,
            "environment_issue_count": self.environment_issue_count,
            "environment_issue_categories": list(self.environment_issue_categories),
            "environment_issues": [dict(item) for item in self.environment_issues],
            "failure_origin": self.failure_origin,
            "completed_count": self.completed_count,
            "failed_count": self.failed_count,
            "timed_out_count": self.timed_out_count,
            "capped_count": self.capped_count,
            "outcome_counts": dict(self.outcome_counts),
        }


@dataclass
class RunAggregate:
    """All-fixture rollup."""

    fixtures: list[FixtureAggregate] = field(default_factory=list)
    total_runs: int = 0
    overall_hard_pass_rate: float = 0.0
    n_flaky: int = 0
    n_environment_issue_fixtures: int = 0
    n_timed_out_runs: int = 0
    n_capped_runs: int = 0
    n_failed_runs: int = 0
    outcome_counts: dict[str, int] = field(
        default_factory=lambda: {
            "completed": 0,
            "failed": 0,
            "timed_out": 0,
            "capped": 0,
        }
    )

    def fixture(self, name: str) -> FixtureAggregate | None:
        for f in self.fixtures:
            if f.fixture == name:
                return f
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixtures": [f.to_dict() for f in self.fixtures],
            "total_runs": self.total_runs,
            "overall_hard_pass_rate": round(self.overall_hard_pass_rate, 4),
            "n_flaky": self.n_flaky,
            "n_environment_issue_fixtures": self.n_environment_issue_fixtures,
            "n_timed_out_runs": self.n_timed_out_runs,
            "n_capped_runs": self.n_capped_runs,
            "n_failed_runs": self.n_failed_runs,
            "outcome_counts": dict(self.outcome_counts),
        }


def _component_scores_by_name(
    records: list[TrajectoryEvalRecord],
) -> dict[str, list[float]]:
    """Collect per-component score lists across records (missing => absent)."""
    by_name: dict[str, list[float]] = {name: [] for name in COMPONENT_NAMES}
    for rec in records:
        present = {c.name: c.score for c in rec.components}
        for name in COMPONENT_NAMES:
            if name in present:
                by_name[name].append(float(present[name]))
    return by_name


def aggregate_fixture(records: list[TrajectoryEvalRecord]) -> FixtureAggregate:
    """Aggregate all records for ONE fixture into a ``FixtureAggregate``."""
    if not records:
        raise ValueError("aggregate_fixture: records must be non-empty")
    fixture_name = records[0].fixture
    composites = [float(r.composite) for r in records]
    hard_passes = [bool(r.hard_pass) for r in records]
    hard_pass_count = sum(1 for hp in hard_passes if hp)
    stddev = _safe_stddev(composites)
    composite_range = (max(composites) - min(composites)) if len(composites) >= 2 else 0.0

    reasons: list[str] = []
    if stddev > FLAKY_STDDEV_THRESHOLD:
        reasons.append(
            f"composite stddev {stddev:.3f} > {FLAKY_STDDEV_THRESHOLD}"
        )
    # Mix of hard_pass True/False across runs is itself a flakiness signal.
    if any(hard_passes) and not all(hard_passes):
        reasons.append(
            f"hard_pass inconsistent across runs ({hard_pass_count}/{len(hard_passes)})"
        )

    component_medians: dict[str, float] = {}
    component_stddevs: dict[str, float] = {}
    for name, scores in _component_scores_by_name(records).items():
        if scores:
            component_medians[name] = statistics.median(scores)
            component_stddevs[name] = _safe_stddev(scores)

    models_seen: set[str] = set()
    judge_models_seen: set[str] = set()
    splits_seen: set[str] = set()
    manifest_shas_seen: set[str] = set()
    env_issue_runs = 0
    failed_with_env = 0
    failed_without_env = 0
    categories_seen: set[str] = set()
    merged_issues: dict[tuple[str, str, str], dict[str, Any]] = {}
    outcome_counts: dict[str, int] = {name: 0 for name in RUN_OUTCOME_CLASSES}

    for rec in records:
        rec_outcome = (
            rec.outcome_class
            if rec.outcome_class in RUN_OUTCOME_CLASSES
            else ("completed" if rec.hard_pass else "failed")
        )
        outcome_counts[rec_outcome] += 1
        summary = rec.bundle_summary if isinstance(rec.bundle_summary, dict) else {}
        if (
            rec.judge_meta
            and isinstance(rec.judge_meta.model, str)
            and rec.judge_meta.model.strip()
        ):
            judge_models_seen.add(rec.judge_meta.model.strip())
        raw_model = summary.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            models_seen.add(raw_model.strip())
        raw_split = summary.get("split")
        if raw_split is not None:
            if not isinstance(raw_split, str) or raw_split not in ("tuning", "holdout"):
                raise ValueError(
                    f"invalid fixture split {raw_split!r} in record {rec.run_id}"
                )
            splits_seen.add(raw_split)
        raw_msha = summary.get("fixture_manifest_sha256")
        if isinstance(raw_msha, str) and raw_msha.strip():
            manifest_shas_seen.add(raw_msha.strip())
        raw_env = summary.get("environment_issues")
        env_items = (
            [item for item in raw_env if isinstance(item, dict)]
            if isinstance(raw_env, list)
            else []
        )
        raw_env_count = summary.get("environment_issue_count")
        raw_cats = summary.get("environment_issue_categories")
        if isinstance(raw_cats, list):
            for c in raw_cats:
                if isinstance(c, str) and c:
                    categories_seen.add(c)
        has_env = bool(env_items) or (
            type(raw_env_count) is int and raw_env_count > 0
        )
        if has_env:
            env_issue_runs += 1
        for item in env_items:
            cat = str(item.get("category") or "unknown")
            comp = str(item.get("component") or "")
            summ = str(item.get("summary") or "")
            raw_cnt = item.get("count", 1)
            cnt = raw_cnt if type(raw_cnt) is int and raw_cnt >= 1 else 1
            categories_seen.add(cat)
            dedup_key = (cat, comp.strip().lower(), summ.strip().lower())
            if dedup_key in merged_issues:
                merged_issues[dedup_key]["count"] += cnt
            else:
                merged_issues[dedup_key] = {
                    "category": cat,
                    "component": comp,
                    "summary": summ,
                    "count": cnt,
                }
        if not rec.hard_pass:
            if has_env:
                failed_with_env += 1
            else:
                failed_without_env += 1

    if failed_with_env > 0 and failed_without_env > 0:
        failure_origin = "mixed"
    elif failed_with_env > 0:
        failure_origin = "environment_or_harness"
    elif failed_without_env > 0:
        failure_origin = "task_logic"
    else:
        failure_origin = "none"

    aggregated_issues = list(merged_issues.values())
    env_issue_count = (
        len(aggregated_issues)
        if aggregated_issues
        else max(
            [
                summary_cnt
                for rec in records
                if isinstance(rec.bundle_summary, dict)
                for summary_cnt in [rec.bundle_summary.get("environment_issue_count")]
                if type(summary_cnt) is int and summary_cnt > 0
            ]
            or [0]
        )
    )

    if len(splits_seen) > 1:
        raise ValueError(
            f"conflicting splits {sorted(splits_seen)} for fixture {fixture_name!r}"
        )
    resolved_split = next(iter(splits_seen)) if splits_seen else None
    if len(manifest_shas_seen) == 1:
        resolved_manifest_sha: str | None = next(iter(manifest_shas_seen))
    elif len(manifest_shas_seen) > 1:
        resolved_manifest_sha = "<mixed>"
    else:
        resolved_manifest_sha = None

    return FixtureAggregate(
        fixture=fixture_name,
        n=len(records),
        composite_median=statistics.median(composites),
        composite_mean=statistics.fmean(composites),
        composite_stddev=stddev,
        composite_range=composite_range,
        hard_pass_count=hard_pass_count,
        hard_pass_rate=hard_pass_count / len(records),
        component_medians=component_medians,
        component_stddevs=component_stddevs,
        models=sorted(models_seen),
        judge_models=sorted(judge_models_seen),
        split=resolved_split,
        fixture_manifest_sha256=resolved_manifest_sha,
        flaky=bool(reasons),
        flaky_reasons=reasons,
        run_ids=[r.run_id for r in records],
        environment_issue_runs=env_issue_runs,
        environment_issue_count=env_issue_count,
        environment_issue_categories=sorted(categories_seen),
        environment_issues=aggregated_issues,
        failure_origin=failure_origin,
        completed_count=outcome_counts["completed"],
        failed_count=outcome_counts["failed"],
        timed_out_count=outcome_counts["timed_out"],
        capped_count=outcome_counts["capped"],
        outcome_counts=outcome_counts,
    )


def aggregate_repeated(records: list[TrajectoryEvalRecord]) -> RunAggregate:
    """Group *records* by fixture and aggregate each group."""
    if not records:
        return RunAggregate()
    groups: dict[str, list[TrajectoryEvalRecord]] = {}
    order: list[str] = []
    for rec in records:
        if rec.fixture not in groups:
            groups[rec.fixture] = []
            order.append(rec.fixture)
        groups[rec.fixture].append(rec)

    fixture_aggs = [aggregate_fixture(groups[name]) for name in order]
    total = len(records)
    total_hp = sum(f.hard_pass_count for f in fixture_aggs)
    n_flaky = sum(1 for f in fixture_aggs if f.flaky)
    n_env_fixtures = sum(
        1
        for f in fixture_aggs
        if f.environment_issue_runs > 0 or f.environment_issue_count > 0
    )
    total_outcomes: dict[str, int] = {
        name: sum(f.outcome_counts.get(name, 0) for f in fixture_aggs)
        for name in RUN_OUTCOME_CLASSES
    }
    return RunAggregate(
        fixtures=fixture_aggs,
        total_runs=total,
        overall_hard_pass_rate=(total_hp / total) if total else 0.0,
        n_flaky=n_flaky,
        n_environment_issue_fixtures=n_env_fixtures,
        n_timed_out_runs=total_outcomes["timed_out"],
        n_capped_runs=total_outcomes["capped"],
        n_failed_runs=total_outcomes["failed"],
        outcome_counts=total_outcomes,
    )
