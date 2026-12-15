"""Side-by-side candidate-vs-anchor regression report.

Anchored on AgentLens: absolute scores are not always enough, so regression
detection compares a candidate run distribution against an anchor run
distribution for the same fixture.  This module produces the comparison
objects and renders an HTML report (jinja2 + autoescape — the candidate text
is untrusted ``claude -p`` output, SECURITY-mandatory per viewer.py).

Pure comparison logic is separated from rendering so it can be unit-tested
without touching jinja2.
"""

from __future__ import annotations

import hashlib
import html
import json
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mapify_cli.skills_eval.trajectory.eval_schema import (
    COMPONENT_NAMES,
    REGRESSION_DELTA,
    RUN_OUTCOME_CLASSES,
    TIE_EPSILON,
)
from mapify_cli.skills_eval.trajectory.repeated import (
    FixtureAggregate,
    RunAggregate,
    aggregate_repeated,
)

VALID_SPLITS: frozenset[str] = frozenset({"tuning", "holdout"})
AUTO_HOLDOUT_MIN_FIXTURES = 20
_FLOAT_EPS = 1e-9


def assign_fixture_splits(
    fixture_names: list[str],
    explicit_splits: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Assign each fixture to ``tuning`` or ``holdout`` deterministically."""
    if explicit_splits is not None:
        for name, split_val in explicit_splits.items():
            if not isinstance(split_val, str) or split_val not in VALID_SPLITS:
                raise ValueError(
                    f"invalid split {split_val!r} for fixture {name!r}; expected 'tuning' or 'holdout'"
                )
    unique_names = list(dict.fromkeys(fixture_names))
    if explicit_splits:
        return {name: explicit_splits.get(name, "tuning") for name in unique_names}
    if len(unique_names) < AUTO_HOLDOUT_MIN_FIXTURES:
        return {name: "tuning" for name in unique_names}

    split_map = {
        name: (
            "holdout"
            if int.from_bytes(
                hashlib.sha256(f"fixture:{name}".encode()).digest()[:8], "big"
            )
            % 3
            == 0
            else "tuning"
        )
        for name in unique_names
    }
    if len(unique_names) >= 2 and len(set(split_map.values())) < 2:
        ordered = sorted(
            unique_names,
            key=lambda n: hashlib.sha256(f"fixture:{n}".encode()).hexdigest(),
        )
        holdout_n = max(1, len(ordered) // 3)
        holdout_names = set(ordered[:holdout_n])
        split_map = {
            name: ("holdout" if name in holdout_names else "tuning")
            for name in unique_names
        }
    return split_map


def classify_shift(
    delta: float | None,
    *,
    baseline_runs: int,
    baseline_spread: float | None,
    min_threshold: float = REGRESSION_DELTA,
    comparable: bool = True,
) -> str:
    """Classify delta against comparability and baseline repeat empirical spread."""
    if not comparable:
        return "incomparable"
    if baseline_runs < 2:
        return "uncalibrated_single_run"
    if delta is None or baseline_spread is None:
        return "within_noise"
    if abs(delta) > min_threshold + _FLOAT_EPS and abs(delta) > baseline_spread + _FLOAT_EPS:
        return "more_than_chance"
    return "within_noise"


def _decision_for_delta(
    delta: float,
    *,
    baseline_spread: float | None = None,
    baseline_runs: int | None = None,
    comparable: bool = True,
) -> str:
    """Classify a candidate-vs-anchor delta into a bucket.

    - ``incomparable`` : model or fixture-set hash mismatch.
    - ``improvement``  : candidate beats anchor beyond REGRESSION_DELTA (and baseline spread when k >= 2).
    - ``regression``   : candidate drops below anchor beyond REGRESSION_DELTA (and baseline spread when k >= 2).
    - ``within_noise`` : k >= 2 swing whose |delta| does not exceed baseline empirical spread.
    - ``tie``          : within TIE_EPSILON (noise band).
    - ``small``        : a real but inconclusive change between the two bands.
    """
    if not comparable:
        return "incomparable"
    if delta >= REGRESSION_DELTA:
        bucket = "improvement"
    elif delta <= -REGRESSION_DELTA:
        bucket = "regression"
    elif abs(delta) < TIE_EPSILON:
        bucket = "tie"
    else:
        bucket = "small"
    if (
        baseline_runs is not None
        and baseline_runs >= 2
        and baseline_spread is not None
        and bucket in ("improvement", "regression")
        and not (
            abs(delta) > REGRESSION_DELTA + _FLOAT_EPS
            and abs(delta) > baseline_spread + _FLOAT_EPS
        )
    ):
        return "within_noise"
    return bucket


@dataclass
class ComponentDelta:
    name: str
    candidate: float | None
    anchor: float | None
    delta: float | None
    decision: str  # improvement|regression|tie|small|within_noise|incomparable|missing
    baseline_spread: float | None = None
    significance: str = "uncalibrated_single_run"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "candidate": self.candidate,
            "anchor": self.anchor,
            "delta": self.delta,
            "decision": self.decision,
            "baseline_spread": self.baseline_spread,
            "significance": self.significance,
        }


@dataclass
class FixtureComparison:
    fixture: str
    candidate: FixtureAggregate
    anchor: FixtureAggregate | None
    composite_delta: float | None
    decision: str  # improvement|regression|tie|small|within_noise|incomparable|no_anchor
    component_deltas: list[ComponentDelta] = field(default_factory=list)
    regression_components: list[str] = field(default_factory=list)
    baseline_spread: float | None = None
    significance: str = "uncalibrated_single_run"
    incomparable_reasons: list[str] = field(default_factory=list)
    split: str = "tuning"

    @property
    def is_regression(self) -> bool:
        return self.decision == "regression" or bool(self.regression_components)

    @property
    def has_environment_issues(self) -> bool:
        return bool(
            self.candidate.environment_issue_runs > 0
            or self.candidate.environment_issue_count > 0
        )

    @property
    def failure_origin(self) -> str:
        return self.candidate.failure_origin

    @property
    def timed_out_count(self) -> int:
        return self.candidate.timed_out_count

    @property
    def capped_count(self) -> int:
        return self.candidate.capped_count

    @property
    def failed_count(self) -> int:
        return self.candidate.failed_count

    @property
    def has_limit_stops(self) -> bool:
        return self.timed_out_count > 0 or self.capped_count > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixture": self.fixture,
            "candidate": self.candidate.to_dict(),
            "anchor": self.anchor.to_dict() if self.anchor else None,
            "composite_delta": self.composite_delta,
            "decision": self.decision,
            "baseline_spread": self.baseline_spread,
            "significance": self.significance,
            "incomparable_reasons": list(self.incomparable_reasons),
            "split": self.split,
            "component_deltas": [d.to_dict() for d in self.component_deltas],
            "regression_components": list(self.regression_components),
            "has_environment_issues": self.has_environment_issues,
            "failure_origin": self.failure_origin,
            "timed_out_count": self.timed_out_count,
            "capped_count": self.capped_count,
            "failed_count": self.failed_count,
            "has_limit_stops": self.has_limit_stops,
            "outcome_counts": dict(self.candidate.outcome_counts),
        }


@dataclass
class HoldoutAggregateSummary:
    """Aggregate-only metrics for the holdout slice (never holds fixture names)."""

    n_fixtures: int
    n_candidate_runs: int
    n_anchor_runs: int
    candidate_composite_median: float | None
    anchor_composite_median: float | None
    composite_delta: float | None
    baseline_spread: float | None
    candidate_hard_pass_rate: float | None
    anchor_hard_pass_rate: float | None
    n_regressions: int
    n_improvements: int
    n_within_noise: int
    n_uncalibrated: int
    n_incomparable: int
    n_no_anchor: int
    n_environment_issue_fixtures: int
    n_limit_stop_fixtures: int
    n_timed_out_runs: int
    n_capped_runs: int
    n_failed_runs: int
    outcome_counts: dict[str, int]
    decision: str
    significance: str
    regression_verdict: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_fixtures": self.n_fixtures,
            "n_candidate_runs": self.n_candidate_runs,
            "n_anchor_runs": self.n_anchor_runs,
            "candidate_composite_median": self.candidate_composite_median,
            "anchor_composite_median": self.anchor_composite_median,
            "composite_delta": self.composite_delta,
            "baseline_spread": self.baseline_spread,
            "candidate_hard_pass_rate": self.candidate_hard_pass_rate,
            "anchor_hard_pass_rate": self.anchor_hard_pass_rate,
            "n_regressions": self.n_regressions,
            "n_improvements": self.n_improvements,
            "n_within_noise": self.n_within_noise,
            "n_uncalibrated": self.n_uncalibrated,
            "n_incomparable": self.n_incomparable,
            "n_no_anchor": self.n_no_anchor,
            "n_environment_issue_fixtures": self.n_environment_issue_fixtures,
            "n_limit_stop_fixtures": self.n_limit_stop_fixtures,
            "n_timed_out_runs": self.n_timed_out_runs,
            "n_capped_runs": self.n_capped_runs,
            "n_failed_runs": self.n_failed_runs,
            "outcome_counts": dict(self.outcome_counts),
            "decision": self.decision,
            "significance": self.significance,
            "regression_verdict": self.regression_verdict,
        }


@dataclass
class ComparisonReport:
    candidate_path: str
    anchor_path: str
    comparisons: list[FixtureComparison] = field(default_factory=list)
    comparability: str = "comparable"
    incomparable_reasons: list[str] = field(default_factory=list)
    candidate_model: str | None = None
    anchor_model: str | None = None
    candidate_fixture_set_hash: str = ""
    anchor_fixture_set_hash: str = ""
    blind_holdout: bool = False
    holdout_summary: HoldoutAggregateSummary | None = None

    @property
    def n_regressions(self) -> int:
        base = sum(1 for c in self.comparisons if c.is_regression)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_regressions
        return base

    @property
    def n_environment_issue_fixtures(self) -> int:
        base = sum(1 for c in self.comparisons if c.has_environment_issues)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_environment_issue_fixtures
        return base

    @property
    def n_limit_stop_fixtures(self) -> int:
        base = sum(1 for c in self.comparisons if c.has_limit_stops)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_limit_stop_fixtures
        return base

    @property
    def n_timed_out_runs(self) -> int:
        base = sum(c.timed_out_count for c in self.comparisons)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_timed_out_runs
        return base

    @property
    def n_capped_runs(self) -> int:
        base = sum(c.capped_count for c in self.comparisons)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_capped_runs
        return base

    @property
    def n_failed_runs(self) -> int:
        base = sum(c.failed_count for c in self.comparisons)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_failed_runs
        return base

    @property
    def outcome_counts(self) -> dict[str, int]:
        counts = {
            name: sum(c.candidate.outcome_counts.get(name, 0) for c in self.comparisons)
            for name in RUN_OUTCOME_CLASSES
        }
        if self.blind_holdout and self.holdout_summary is not None:
            for name in RUN_OUTCOME_CLASSES:
                counts[name] += self.holdout_summary.outcome_counts.get(name, 0)
        return counts

    @property
    def n_fixtures(self) -> int:
        base = len(self.comparisons)
        if self.blind_holdout and self.holdout_summary is not None:
            return base + self.holdout_summary.n_fixtures
        return base

    @property
    def has_uncalibrated_single_run(self) -> bool:
        if any(c.significance == "uncalibrated_single_run" for c in self.comparisons):
            return True
        return (
            self.holdout_summary is not None
            and self.holdout_summary.significance == "uncalibrated_single_run"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_path": self.candidate_path,
            "anchor_path": self.anchor_path,
            "comparability": self.comparability,
            "incomparable_reasons": list(self.incomparable_reasons),
            "candidate_model": self.candidate_model,
            "anchor_model": self.anchor_model,
            "candidate_fixture_set_hash": self.candidate_fixture_set_hash,
            "anchor_fixture_set_hash": self.anchor_fixture_set_hash,
            "blind_holdout": self.blind_holdout,
            "holdout_summary": (
                self.holdout_summary.to_dict() if self.holdout_summary is not None else None
            ),
            "comparisons": [c.to_dict() for c in self.comparisons],
            "n_environment_issue_fixtures": self.n_environment_issue_fixtures,
            "n_limit_stop_fixtures": self.n_limit_stop_fixtures,
            "n_timed_out_runs": self.n_timed_out_runs,
            "n_capped_runs": self.n_capped_runs,
            "n_failed_runs": self.n_failed_runs,
            "outcome_counts": self.outcome_counts,
        }


# ---------------------------------------------------------------------------
# Comparison construction
# ---------------------------------------------------------------------------


def _fixture_set_hash(fixture_names: Iterable[str]) -> str:
    """Return canonical SHA-256 digest for a set of fixture names."""
    return hashlib.sha256(
        json.dumps(sorted(set(fixture_names)), separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _bundle_set_hashes(records: list[Any]) -> set[str]:
    hashes: set[str] = set()
    for rec in records:
        summary = getattr(rec, "bundle_summary", None)
        if isinstance(summary, dict):
            raw = summary.get("fixture_set_sha256")
            if isinstance(raw, str) and raw.strip():
                hashes.add(raw.strip())
    return hashes


def _check_comparability(
    candidate: list[Any],
    anchor: list[Any],
    cand_agg: RunAggregate,
    anch_agg: RunAggregate,
    *,
    candidate_model: str | None = None,
    anchor_model: str | None = None,
    candidate_fixture_set_hash: str | None = None,
    anchor_fixture_set_hash: str | None = None,
) -> tuple[bool, list[str], str | None, str | None, str, str]:
    """Validate model and fixture-set hash comparability between candidate and anchor."""
    reasons: list[str] = []

    cand_run_models = (
        {candidate_model.strip()}
        if isinstance(candidate_model, str) and candidate_model.strip()
        else {m for f in cand_agg.fixtures for m in f.models}
    )
    anch_run_models = (
        {anchor_model.strip()}
        if isinstance(anchor_model, str) and anchor_model.strip()
        else {m for f in anch_agg.fixtures for m in f.models}
    )
    if (
        len(cand_run_models) > 1
        or len(anch_run_models) > 1
        or (bool(cand_run_models) != bool(anch_run_models))
        or (cand_run_models and anch_run_models and cand_run_models != anch_run_models)
    ):
        reasons.append("model_mismatch")

    cand_judge_models = {m for f in cand_agg.fixtures for m in f.judge_models}
    anch_judge_models = {m for f in anch_agg.fixtures for m in f.judge_models}
    if (
        (
            len(cand_judge_models) > 1
            or len(anch_judge_models) > 1
            or (bool(cand_judge_models) != bool(anch_judge_models))
            or (
                cand_judge_models
                and anch_judge_models
                and cand_judge_models != anch_judge_models
            )
        )
        and "model_mismatch" not in reasons
    ):
        reasons.append("model_mismatch")

    cand_names = {f.fixture for f in cand_agg.fixtures}
    anch_names = {f.fixture for f in anch_agg.fixtures}
    cand_name_hash = _fixture_set_hash(cand_names)
    anch_name_hash = _fixture_set_hash(anch_names)
    if cand_names and anch_names and cand_names != anch_names:
        reasons.append("fixture_set_hash_mismatch")

    cand_bundle_hashes = _bundle_set_hashes(candidate)
    anch_bundle_hashes = _bundle_set_hashes(anchor)
    if len(cand_bundle_hashes) > 1 or len(anch_bundle_hashes) > 1:
        reasons.append("fixture_set_hash_mismatch")
    cand_bundle_hash = (
        next(iter(cand_bundle_hashes)) if len(cand_bundle_hashes) == 1 else None
    )
    anch_bundle_hash = (
        next(iter(anch_bundle_hashes)) if len(anch_bundle_hashes) == 1 else None
    )
    if (
        cand_bundle_hash is not None
        and anch_bundle_hash is not None
        and cand_bundle_hash != anch_bundle_hash
    ):
        reasons.append("fixture_set_hash_mismatch")

    if (
        isinstance(candidate_fixture_set_hash, str)
        and candidate_fixture_set_hash.strip()
        and isinstance(anchor_fixture_set_hash, str)
        and anchor_fixture_set_hash.strip()
        and candidate_fixture_set_hash.strip() != anchor_fixture_set_hash.strip()
    ):
        reasons.append("fixture_set_hash_mismatch")

    for cand_f in cand_agg.fixtures:
        anch_f = anch_agg.fixture(cand_f.fixture)
        if anch_f is None:
            continue
        c_msha = cand_f.fixture_manifest_sha256
        a_msha = anch_f.fixture_manifest_sha256
        if c_msha == "<mixed>" or a_msha == "<mixed>":
            reasons.append("fixture_set_hash_mismatch")
            break
        if c_msha is not None and a_msha is not None and c_msha != a_msha:
            reasons.append("fixture_set_hash_mismatch")
            break

    dedup_reasons = list(dict.fromkeys(reasons))

    def _pick_model(run_ms: set[str], judge_ms: set[str]) -> str | None:
        if len(run_ms) == 1:
            return next(iter(run_ms))
        if len(run_ms) > 1:
            return "<multiple>"
        if len(judge_ms) == 1:
            return next(iter(judge_ms))
        if len(judge_ms) > 1:
            return "<multiple>"
        return None

    resolved_cand_hash = (
        candidate_fixture_set_hash.strip()
        if isinstance(candidate_fixture_set_hash, str)
        and candidate_fixture_set_hash.strip()
        else (cand_bundle_hash or cand_name_hash)
    )
    resolved_anch_hash = (
        anchor_fixture_set_hash.strip()
        if isinstance(anchor_fixture_set_hash, str)
        and anchor_fixture_set_hash.strip()
        else (anch_bundle_hash or anch_name_hash)
    )
    return (
        not dedup_reasons,
        dedup_reasons,
        _pick_model(cand_run_models, cand_judge_models),
        _pick_model(anch_run_models, anch_judge_models),
        resolved_cand_hash,
        resolved_anch_hash,
    )


def _component_delta(
    candidate: FixtureAggregate,
    anchor: FixtureAggregate,
    name: str,
    *,
    comparable: bool = True,
) -> ComponentDelta:
    c_val = candidate.component_medians.get(name)
    a_val = anchor.component_medians.get(name)
    b_spread = anchor.component_stddevs.get(name) if anchor.n >= 2 else None
    if c_val is None or a_val is None:
        sig = (
            "incomparable"
            if not comparable
            else ("uncalibrated_single_run" if anchor.n < 2 else "missing")
        )
        return ComponentDelta(
            name=name,
            candidate=c_val,
            anchor=a_val,
            delta=None,
            decision="incomparable" if not comparable else "missing",
            baseline_spread=b_spread,
            significance=sig,
        )
    delta = c_val - a_val
    return ComponentDelta(
        name=name,
        candidate=c_val,
        anchor=a_val,
        delta=delta,
        decision=_decision_for_delta(
            delta,
            baseline_spread=b_spread,
            baseline_runs=anchor.n,
            comparable=comparable,
        ),
        baseline_spread=b_spread,
        significance=classify_shift(
            delta,
            baseline_runs=anchor.n,
            baseline_spread=b_spread,
            comparable=comparable,
        ),
    )


def _resolve_splits(
    cand_agg: RunAggregate,
    anch_agg: RunAggregate,
    fixture_splits: Mapping[str, str] | None,
) -> dict[str, str]:
    """Merge explicit record splits with caller splits and apply deterministic auto-split."""
    merged: dict[str, str] = {}
    for f in anch_agg.fixtures:
        if f.split is not None:
            merged[f.fixture] = f.split
    for f in cand_agg.fixtures:
        if f.split is not None:
            if f.fixture in merged and merged[f.fixture] != f.split:
                raise ValueError(
                    f"conflicting splits for fixture {f.fixture!r}: {merged[f.fixture]} vs {f.split}"
                )
            merged[f.fixture] = f.split
    if fixture_splits is not None:
        for name, split_val in fixture_splits.items():
            if not isinstance(split_val, str) or split_val not in VALID_SPLITS:
                raise ValueError(
                    f"invalid split {split_val!r} for fixture {name!r}; expected 'tuning' or 'holdout'"
                )
            merged[name] = split_val
    all_names = [f.fixture for f in cand_agg.fixtures] + [
        f.fixture for f in anch_agg.fixtures if cand_agg.fixture(f.fixture) is None
    ]
    return assign_fixture_splits(all_names, merged if merged else None)


def _compare_with_meta(
    candidate: list[Any],
    anchor: list[Any],
    *,
    fixture_splits: Mapping[str, str] | None = None,
    candidate_model: str | None = None,
    anchor_model: str | None = None,
    candidate_fixture_set_hash: str | None = None,
    anchor_fixture_set_hash: str | None = None,
) -> tuple[
    dict[str, FixtureComparison],
    bool,
    list[str],
    str | None,
    str | None,
    str,
    str,
]:
    cand_agg = aggregate_repeated(candidate)
    anch_agg = aggregate_repeated(anchor)
    (
        comparable,
        reasons,
        cand_model,
        anch_model,
        cand_hash,
        anch_hash,
    ) = _check_comparability(
        candidate,
        anchor,
        cand_agg,
        anch_agg,
        candidate_model=candidate_model,
        anchor_model=anchor_model,
        candidate_fixture_set_hash=candidate_fixture_set_hash,
        anchor_fixture_set_hash=anchor_fixture_set_hash,
    )
    split_map = _resolve_splits(cand_agg, anch_agg, fixture_splits)

    out: dict[str, FixtureComparison] = {}
    for cand_fixture in cand_agg.fixtures:
        split = split_map.get(cand_fixture.fixture, "tuning")
        anchor_fixture = anch_agg.fixture(cand_fixture.fixture)
        if anchor_fixture is None:
            out[cand_fixture.fixture] = FixtureComparison(
                fixture=cand_fixture.fixture,
                candidate=cand_fixture,
                anchor=None,
                composite_delta=None,
                decision="no_anchor",
                component_deltas=[
                    ComponentDelta(
                        name=name,
                        candidate=cand_fixture.component_medians.get(name),
                        anchor=None,
                        delta=None,
                        decision="missing",
                        baseline_spread=None,
                        significance="no_anchor",
                    )
                    for name in COMPONENT_NAMES
                ],
                regression_components=[],
                baseline_spread=None,
                significance="no_anchor",
                incomparable_reasons=list(reasons),
                split=split,
            )
            continue
        composite_delta = cand_fixture.composite_median - anchor_fixture.composite_median
        baseline_spread = (
            anchor_fixture.composite_stddev if anchor_fixture.n >= 2 else None
        )
        significance = classify_shift(
            composite_delta,
            baseline_runs=anchor_fixture.n,
            baseline_spread=baseline_spread,
            comparable=comparable,
        )
        decision = _decision_for_delta(
            composite_delta,
            baseline_spread=baseline_spread,
            baseline_runs=anchor_fixture.n,
            comparable=comparable,
        )
        comp_deltas = [
            _component_delta(
                cand_fixture, anchor_fixture, name, comparable=comparable
            )
            for name in COMPONENT_NAMES
        ]
        regression_components = [
            d.name for d in comp_deltas if d.decision == "regression"
        ]
        out[cand_fixture.fixture] = FixtureComparison(
            fixture=cand_fixture.fixture,
            candidate=cand_fixture,
            anchor=anchor_fixture,
            composite_delta=composite_delta,
            decision=decision,
            component_deltas=comp_deltas,
            regression_components=regression_components,
            baseline_spread=baseline_spread,
            significance=significance,
            incomparable_reasons=list(reasons),
            split=split,
        )
    return (out, comparable, reasons, cand_model, anch_model, cand_hash, anch_hash)


def compare(
    candidate: list,  # type: ignore[type-arg]
    anchor: list,  # type: ignore[type-arg]
    *,
    fixture_splits: Mapping[str, str] | None = None,
    candidate_model: str | None = None,
    anchor_model: str | None = None,
    candidate_fixture_set_hash: str | None = None,
    anchor_fixture_set_hash: str | None = None,
) -> dict[str, FixtureComparison]:
    """Build per-fixture comparisons from candidate + anchor record lists.

    *candidate* and *anchor* are lists of ``TrajectoryEvalRecord``.  Returns a
    dict keyed by fixture name.  Fixtures present only in the candidate get a
    ``no_anchor`` comparison; fixtures only in the anchor are omitted (they are
    not regressions in the candidate).
    """
    out, _, _, _, _, _, _ = _compare_with_meta(
        candidate,
        anchor,
        fixture_splits=fixture_splits,
        candidate_model=candidate_model,
        anchor_model=anchor_model,
        candidate_fixture_set_hash=candidate_fixture_set_hash,
        anchor_fixture_set_hash=anchor_fixture_set_hash,
    )
    return out


def _summarize_holdout(
    holdout_comparisons: list[FixtureComparison],
    *,
    comparable: bool,
) -> HoldoutAggregateSummary:
    """Compute strictly aggregate metrics for the holdout slice."""
    zero_outcomes = {name: 0 for name in RUN_OUTCOME_CLASSES}
    if not holdout_comparisons:
        return HoldoutAggregateSummary(
            n_fixtures=0,
            n_candidate_runs=0,
            n_anchor_runs=0,
            candidate_composite_median=None,
            anchor_composite_median=None,
            composite_delta=None,
            baseline_spread=None,
            candidate_hard_pass_rate=None,
            anchor_hard_pass_rate=None,
            n_regressions=0,
            n_improvements=0,
            n_within_noise=0,
            n_uncalibrated=0,
            n_incomparable=0,
            n_no_anchor=0,
            n_environment_issue_fixtures=0,
            n_limit_stop_fixtures=0,
            n_timed_out_runs=0,
            n_capped_runs=0,
            n_failed_runs=0,
            outcome_counts=zero_outcomes,
            decision="empty",
            significance="empty",
            regression_verdict="empty",
        )

    n_fixtures = len(holdout_comparisons)
    n_cand_runs = sum(c.candidate.n for c in holdout_comparisons)
    anchored = [c for c in holdout_comparisons if c.anchor is not None]
    n_anch_runs = sum(c.anchor.n for c in anchored if c.anchor is not None)
    cand_med = round(
        statistics.median([c.candidate.composite_median for c in holdout_comparisons]), 4
    )
    anch_med = (
        round(
            statistics.median(
                [c.anchor.composite_median for c in anchored if c.anchor is not None]
            ),
            4,
        )
        if anchored
        else None
    )
    comp_delta = (
        round(cand_med - anch_med, 4) if anch_med is not None else None
    )
    calibrated_spreads = [
        c.baseline_spread
        for c in anchored
        if c.anchor is not None and c.anchor.n >= 2 and c.baseline_spread is not None
    ]
    all_anchored_calibrated = bool(anchored) and all(
        c.anchor is not None and c.anchor.n >= 2 for c in anchored
    )
    agg_spread = (
        round(max(calibrated_spreads), 4)
        if all_anchored_calibrated and calibrated_spreads
        else None
    )
    cand_hp_total = sum(c.candidate.hard_pass_count for c in holdout_comparisons)
    cand_hp_rate = round(cand_hp_total / n_cand_runs, 4) if n_cand_runs else None
    anch_hp_total = sum(
        c.anchor.hard_pass_count for c in anchored if c.anchor is not None
    )
    anch_hp_rate = round(anch_hp_total / n_anch_runs, 4) if n_anch_runs else None

    n_regressions = sum(1 for c in holdout_comparisons if c.is_regression)
    n_improvements = sum(1 for c in holdout_comparisons if c.decision == "improvement")
    n_within_noise = sum(1 for c in holdout_comparisons if c.significance == "within_noise")
    n_uncalibrated = sum(
        1 for c in holdout_comparisons if c.significance == "uncalibrated_single_run"
    )
    n_incomparable = sum(1 for c in holdout_comparisons if c.significance == "incomparable")
    n_no_anchor = sum(1 for c in holdout_comparisons if c.decision == "no_anchor")
    n_env_fixtures = sum(1 for c in holdout_comparisons if c.has_environment_issues)
    n_limit_fixtures = sum(1 for c in holdout_comparisons if c.has_limit_stops)
    n_timed_out = sum(c.timed_out_count for c in holdout_comparisons)
    n_capped = sum(c.capped_count for c in holdout_comparisons)
    n_failed = sum(c.failed_count for c in holdout_comparisons)
    outcomes = {
        name: sum(c.candidate.outcome_counts.get(name, 0) for c in holdout_comparisons)
        for name in RUN_OUTCOME_CLASSES
    }

    if not comparable:
        agg_dec = "incomparable"
        agg_sig = "incomparable"
        verdict = "incomparable"
    elif not anchored:
        agg_dec = "no_anchor"
        agg_sig = "no_anchor"
        verdict = "no_anchor"
    else:
        min_anchor_n = min(c.anchor.n for c in anchored if c.anchor is not None)
        agg_sig = classify_shift(
            comp_delta,
            baseline_runs=min_anchor_n,
            baseline_spread=agg_spread,
            comparable=comparable,
        )
        agg_dec = (
            _decision_for_delta(
                comp_delta,
                baseline_spread=agg_spread,
                baseline_runs=min_anchor_n,
                comparable=comparable,
            )
            if comp_delta is not None
            else "no_anchor"
        )
        if n_regressions > 0:
            verdict = "regression"
            if any(
                c.is_regression and c.significance == "more_than_chance"
                for c in anchored
            ):
                agg_sig = "more_than_chance"
        elif min_anchor_n < 2:
            verdict = "uncalibrated_single_run"
            agg_sig = "uncalibrated_single_run"
        elif agg_sig == "more_than_chance" or any(
            c.significance == "more_than_chance" for c in anchored
        ):
            agg_sig = "more_than_chance"
            verdict = "no_regression"
        else:
            agg_sig = "within_noise"
            verdict = "within_noise"

    return HoldoutAggregateSummary(
        n_fixtures=n_fixtures,
        n_candidate_runs=n_cand_runs,
        n_anchor_runs=n_anch_runs,
        candidate_composite_median=cand_med,
        anchor_composite_median=anch_med,
        composite_delta=comp_delta,
        baseline_spread=agg_spread,
        candidate_hard_pass_rate=cand_hp_rate,
        anchor_hard_pass_rate=anch_hp_rate,
        n_regressions=n_regressions,
        n_improvements=n_improvements,
        n_within_noise=n_within_noise,
        n_uncalibrated=n_uncalibrated,
        n_incomparable=n_incomparable,
        n_no_anchor=n_no_anchor,
        n_environment_issue_fixtures=n_env_fixtures,
        n_limit_stop_fixtures=n_limit_fixtures,
        n_timed_out_runs=n_timed_out,
        n_capped_runs=n_capped,
        n_failed_runs=n_failed,
        outcome_counts=outcomes,
        decision=agg_dec,
        significance=agg_sig,
        regression_verdict=verdict,
    )


def build_report(
    candidate: list,  # type: ignore[type-arg]
    anchor: list,  # type: ignore[type-arg]
    *,
    candidate_path: str,
    anchor_path: str,
    fixture_splits: Mapping[str, str] | None = None,
    candidate_model: str | None = None,
    anchor_model: str | None = None,
    candidate_fixture_set_hash: str | None = None,
    anchor_fixture_set_hash: str | None = None,
    blind_holdout: bool = False,
) -> ComparisonReport:
    """Build a full ``ComparisonReport`` from candidate + anchor record lists."""
    _validate_records(candidate, "candidate")
    _validate_records(anchor, "anchor")
    (
        comparisons_map,
        comparable,
        reasons,
        cand_model,
        anch_model,
        cand_hash,
        anch_hash,
    ) = _compare_with_meta(
        candidate,
        anchor,
        fixture_splits=fixture_splits,
        candidate_model=candidate_model,
        anchor_model=anchor_model,
        candidate_fixture_set_hash=candidate_fixture_set_hash,
        anchor_fixture_set_hash=anchor_fixture_set_hash,
    )
    all_comparisons = list(comparisons_map.values())
    tuning_comparisons = [c for c in all_comparisons if c.split != "holdout"]
    holdout_comparisons = [c for c in all_comparisons if c.split == "holdout"]
    holdout_summary = (
        _summarize_holdout(holdout_comparisons, comparable=comparable)
        if (blind_holdout or holdout_comparisons)
        else None
    )
    visible_comparisons = tuning_comparisons if blind_holdout else all_comparisons
    return ComparisonReport(
        candidate_path=candidate_path,
        anchor_path=anchor_path,
        comparisons=visible_comparisons,
        comparability=("comparable" if comparable else "incomparable"),
        incomparable_reasons=reasons,
        candidate_model=cand_model,
        anchor_model=anch_model,
        candidate_fixture_set_hash=cand_hash,
        anchor_fixture_set_hash=anch_hash,
        blind_holdout=bool(blind_holdout),
        holdout_summary=holdout_summary,
    )


def _validate_records(records: list, label: str) -> None:  # type: ignore[type-arg]
    from mapify_cli.skills_eval.trajectory.eval_schema import (
        TrajectoryEvalRecord,
    )

    if not all(isinstance(r, TrajectoryEvalRecord) for r in records):
        raise TypeError(f"{label} must be a list of TrajectoryEvalRecord")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>MAP Trajectory Eval — Candidate vs Anchor</title>
<style>
  body { font-family: -apple-system, Segoe UI, sans-serif; margin: 2rem; color: #222; }
  h1 { font-size: 1.4rem; }
  .paths { color: #666; font-size: 0.85rem; margin-bottom: 1.5rem; }
  table { border-collapse: collapse; width: 100%%; margin-bottom: 2rem; }
  th, td { border: 1px solid #ddd; padding: 0.45rem 0.6rem; text-align: left; font-size: 0.85rem; }
  th { background: #f5f5f5; }
  .decision-regression { color: #b00020; font-weight: bold; }
  .decision-improvement { color: #1a7f37; font-weight: bold; }
  .decision-tie { color: #6e7781; }
  .decision-small { color: #9a6700; }
  .decision-within_noise { color: #9a6700; }
  .decision-incomparable { color: #b00020; font-weight: bold; }
  .decision-no_anchor { color: #6e7781; font-style: italic; }
  .regressions { background: #ffeef0; border: 1px solid #ffb3b9; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .incomparable-warning { background: #ffeef0; border: 1px solid #d1242f; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .uncalibrated-warning { background: #f6f8fa; border: 1px solid #d0d7de; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .holdout-summary { background: #f8fafc; border: 1px solid #cbd5e1; padding: 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .env-warning { background: #fff8c5; border: 1px solid #d4a72c; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .limit-warning { background: #fff1e5; border: 1px solid #d17b24; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .failure-origin { color: #57606a; font-size: 0.85rem; margin-top: 0.25rem; }
  .ok { background: #effff4; border: 1px solid #b3e6c0; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  code { background: #f6f8fa; padding: 0.1rem 0.25rem; border-radius: 3px; }
  .flaky { color: #9a6700; font-size: 0.75rem; }
  details { margin-top: 0.5rem; }
  summary { cursor: pointer; font-size: 0.8rem; }
</style></head><body>
<h1>MAP Trajectory Eval — Candidate vs Anchor{% if report.blind_holdout %} (blind-holdout){% endif %}</h1>
<div class="paths">
  <div><strong>candidate:</strong> <code>{{ candidate_path }}</code></div>
  <div><strong>anchor:</strong> <code>{{ anchor_path }}</code></div>
</div>
{% if report.comparability == "incomparable" %}
<div class="incomparable-warning">⚠ Candidate and anchor are <strong>incomparable</strong> ({{ report.incomparable_reasons|join(", ") }}).</div>
{% endif %}
{% if report.has_uncalibrated_single_run %}
<div class="uncalibrated-warning">ℹ Anchor includes single-run fixtures (<code>uncalibrated_single_run</code>): baseline variance cannot be calibrated from 1 repeat.</div>
{% endif %}
{% if report.n_regressions > 0 %}
<div class="regressions">⚠ <strong>{{ report.n_regressions }}</strong> fixture(s) regressed vs anchor — see decision column.</div>
{% else %}
<div class="ok">No regressions vs anchor across {{ report.n_fixtures }} fixture(s).</div>
{% endif %}
{% if report.n_environment_issue_fixtures > 0 %}
<div class="env-warning">⚠ Environment or harness issues were reported in <strong>{{ report.n_environment_issue_fixtures }}</strong> fixture(s) — separate stand/fixture failures from task-logic regressions before concluding a model regression.</div>
{% endif %}
{% if report.n_timed_out_runs > 0 or report.n_capped_runs > 0 %}
<div class="limit-warning">⏱ Limit stops detected across candidate runs: <strong>timed_out={{ report.n_timed_out_runs }}</strong>, <strong>capped={{ report.n_capped_runs }}</strong> (failed={{ report.n_failed_runs }}) — separate limit stops from functional failures.</div>
{% endif %}
{% if report.holdout_summary is not none and (report.blind_holdout or report.holdout_summary.n_fixtures > 0) %}
<div class="holdout-summary">
  <h2>Holdout Slice Summary{% if report.blind_holdout %} (blind){% endif %}</h2>
  <table>
    <tr><th>fixtures</th><th>candidate composite median</th><th>anchor composite median</th><th>delta</th><th>baseline spread</th><th>candidate hard pass rate</th><th>anchor hard pass rate</th><th>significance</th><th>regression verdict</th><th>regressions</th></tr>
    <tr>
      <td>{{ report.holdout_summary.n_fixtures }}</td>
      <td>{{ "%.3f"|format(report.holdout_summary.candidate_composite_median) if report.holdout_summary.candidate_composite_median is not none else "—" }}</td>
      <td>{{ "%.3f"|format(report.holdout_summary.anchor_composite_median) if report.holdout_summary.anchor_composite_median is not none else "—" }}</td>
      <td>{{ "%+.3f"|format(report.holdout_summary.composite_delta) if report.holdout_summary.composite_delta is not none else "—" }}</td>
      <td>{{ "%.3f"|format(report.holdout_summary.baseline_spread) if report.holdout_summary.baseline_spread is not none else "—" }}</td>
      <td>{{ "%.3f"|format(report.holdout_summary.candidate_hard_pass_rate) if report.holdout_summary.candidate_hard_pass_rate is not none else "—" }}</td>
      <td>{{ "%.3f"|format(report.holdout_summary.anchor_hard_pass_rate) if report.holdout_summary.anchor_hard_pass_rate is not none else "—" }}</td>
      <td><code>{{ report.holdout_summary.significance }}</code></td>
      <td class="decision-{{ report.holdout_summary.regression_verdict }}">{{ report.holdout_summary.regression_verdict }}</td>
      <td>{{ report.holdout_summary.n_regressions }}</td>
    </tr>
  </table>
</div>
{% endif %}
{% for c in report.comparisons %}
<h2>{{ c.fixture }} — <span class="decision-{{ c.decision }}">{{ c.decision }}</span> <small>(<code>{{ c.significance }}</code>)</small></h2>
<table>
<tr><th>metric</th><th>candidate median</th><th>anchor median</th><th>delta</th><th>baseline spread</th><th>decision</th><th>significance</th></tr>
<tr>
  <td><strong>composite</strong></td>
  <td>{{ "%.3f"|format(c.candidate.composite_median) }}</td>
  <td>{{ "%.3f"|format(c.anchor.composite_median) if c.anchor else "—" }}</td>
  <td>{{ "%+.3f"|format(c.composite_delta) if c.composite_delta is not none else "—" }}</td>
  <td>{{ "%.3f"|format(c.baseline_spread) if c.baseline_spread is not none else "—" }}</td>
  <td class="decision-{{ c.decision }}">{{ c.decision }}</td>
  <td><code>{{ c.significance }}</code></td>
</tr>
{% for d in c.component_deltas %}
<tr>
  <td>{{ d.name }}</td>
  <td>{{ "%.3f"|format(d.candidate) if d.candidate is not none else "—" }}</td>
  <td>{{ "%.3f"|format(d.anchor) if d.anchor is not none else "—" }}</td>
  <td>{{ "%+.3f"|format(d.delta) if d.delta is not none else "—" }}</td>
  <td>{{ "%.3f"|format(d.baseline_spread) if d.baseline_spread is not none else "—" }}</td>
  <td class="decision-{{ d.decision }}">{{ d.decision }}</td>
  <td><code>{{ d.significance }}</code></td>
</tr>
{% endfor %}
</table>
<div>
  candidate: hard_pass {{ c.candidate.hard_pass_count }}/{{ c.candidate.n }},
  outcomes: completed={{ c.candidate.completed_count }}, failed={{ c.candidate.failed_count }}, timed_out={{ c.candidate.timed_out_count }}, capped={{ c.candidate.capped_count }},
  stddev {{ "%.3f"|format(c.candidate.composite_stddev) }}{% if c.anchor %}, anchor n={{ c.anchor.n }}{% endif %}
  {% if c.candidate.flaky %}<span class="flaky">⚠ flaky ({{ c.candidate.flaky_reasons|join("; ") }})</span>{% endif %}
</div>
{% if c.regression_components %}
<div class="decision-regression">regressed components: {{ c.regression_components|join(", ") }}</div>
{% endif %}
{% if c.failure_origin != "none" %}
<div class="failure-origin">failure origin: <code>{{ c.failure_origin }}</code></div>
{% endif %}
{% if c.candidate.environment_issues %}
<details open>
  <summary>Environment issues reported ({{ c.candidate.environment_issues|length }})</summary>
  <ul>
  {% for item in c.candidate.environment_issues %}
    <li><code>[{{ item.category }}]</code> <strong>{{ item.component }}</strong>: {{ item.summary }} (x{{ item.count }})</li>
  {% endfor %}
  </ul>
</details>
{% endif %}
{% endfor %}
</body></html>"""


def render_comparison_html(report: ComparisonReport) -> str:
    """Render a ``ComparisonReport`` to an HTML string (autoescaped)."""
    import jinja2  # type: ignore[import-untyped]

    env = jinja2.Environment(autoescape=True, undefined=jinja2.StrictUndefined)
    template = env.from_string(_HTML_TEMPLATE)
    # ``html.escape`` import keeps the module's escape capability explicit even
    # though jinja2 autoescape is the primary defense; left available for any
    # future non-template callers.
    _ = html.escape
    return template.render(
        candidate_path=report.candidate_path,
        anchor_path=report.anchor_path,
        report=report,
    )


def render_comparison_to_path(report: ComparisonReport, html_path: Path) -> Path:
    """Render *report* to *html_path*; returns the path. Creates parents."""
    html_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(render_comparison_html(report), encoding="utf-8")
    return html_path
