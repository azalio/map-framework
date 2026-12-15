"""Single-hunk before/after verification gate for prompt template edits.

Verifies one atomic ``templates_src/`` diff + ``make check-render`` parity
against baseline ``trajectory`` and/or ``review_quality`` evaluations,
rejecting candidates when ``hard_pass`` regresses, required-defect recall drops,
fixture median drops ``> 0.10``, or held-out median drops ``> 0.15``
(per ``docs/whole-skill-optimization-flow.md``).
"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mapify_cli.delivery.template_renderer import diff_rendered_trees
from mapify_cli.skills_eval import review_quality
from mapify_cli.skills_eval.trajectory.eval_schema import TrajectoryEvalRecord
from mapify_cli.skills_eval.trajectory.repeated import (
    FixtureAggregate,
    aggregate_repeated,
)
from mapify_cli.skills_eval.trajectory.report import compare as compare_trajectory

MAX_FIXTURE_MEDIAN_DROP = 0.10
MAX_HELD_OUT_MEDIAN_DROP = 0.15
DEFAULT_REQUIRED_PRIORITIES: tuple[str, ...] = ("P0", "P1")
_FLOAT_EPS = 1e-9

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.MULTILINE)
_TEMPLATE_PATH_RE = re.compile(
    r"^(?:src/mapify_cli/)?templates_src/(?:skills|agents)/.+/[^/]+\.md\.jinja$"
    r"|^(?:src/mapify_cli/)?templates_src/agents/[^/]+\.md\.jinja$"
)
_GIT_ENV_STRIP_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


@dataclass(frozen=True)
class AtomicDiffCheck:
    """Validation result confirming an edit touches one template with one hunk."""

    ok: bool
    touched_files: tuple[str, ...]
    hunk_count: int
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "touched_files": list(self.touched_files),
            "hunk_count": self.hunk_count,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class RenderCheckResult:
    """Result of running ``diff_rendered_trees`` for Claude and Codex trees."""

    ok: bool
    stale_paths: tuple[str, ...]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stale_paths": list(self.stale_paths),
            "error": self.error,
        }


@dataclass(frozen=True)
class TrajectoryGateResult:
    """Before/after trajectory regression decision across regular + held-out fixtures."""

    accepted: bool
    reasons: tuple[str, ...]
    regular_fixtures: dict[str, dict[str, Any]]
    held_out_fixtures: dict[str, dict[str, Any]]
    held_out_overall_baseline_median: float | None
    held_out_overall_candidate_median: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reasons": list(self.reasons),
            "regular_fixtures": self.regular_fixtures,
            "held_out_fixtures": self.held_out_fixtures,
            "held_out_overall_baseline_median": self.held_out_overall_baseline_median,
            "held_out_overall_candidate_median": self.held_out_overall_candidate_median,
        }


@dataclass(frozen=True)
class ReviewQualityGateResult:
    """Before/after ``review_quality`` regression decision."""

    accepted: bool
    reasons: tuple[str, ...]
    corpus_sha256: str | None
    baseline_recall: float | None
    candidate_recall: float | None
    priority_recalls: dict[str, dict[str, float | None]]
    baseline_verdict_accuracy: float | None
    candidate_verdict_accuracy: float | None
    is_held_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reasons": list(self.reasons),
            "corpus_sha256": self.corpus_sha256,
            "baseline_recall": self.baseline_recall,
            "candidate_recall": self.candidate_recall,
            "priority_recalls": self.priority_recalls,
            "baseline_verdict_accuracy": self.baseline_verdict_accuracy,
            "candidate_verdict_accuracy": self.candidate_verdict_accuracy,
            "is_held_out": self.is_held_out,
        }


@dataclass(frozen=True)
class CandidateEvaluationResult:
    """Combined single-hunk candidate evaluation gate verdict."""

    accepted: bool
    reasons: tuple[str, ...]
    atomic_diff: AtomicDiffCheck
    render_check: RenderCheckResult
    trajectory_gate: TrajectoryGateResult | None = None
    review_quality_gate: ReviewQualityGateResult | None = None
    held_out_review_quality_gate: ReviewQualityGateResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reasons": list(self.reasons),
            "atomic_diff": self.atomic_diff.to_dict(),
            "render_check": self.render_check.to_dict(),
            "trajectory_gate": (
                self.trajectory_gate.to_dict()
                if self.trajectory_gate is not None
                else None
            ),
            "review_quality_gate": (
                self.review_quality_gate.to_dict()
                if self.review_quality_gate is not None
                else None
            ),
            "held_out_review_quality_gate": (
                self.held_out_review_quality_gate.to_dict()
                if self.held_out_review_quality_gate is not None
                else None
            ),
        }


def _strip_diff_header_path(raw: str, prefix: str) -> str:
    cleaned = raw.split("\t", 1)[0].strip()
    if cleaned.startswith(prefix):
        return cleaned[len(prefix) :]
    return cleaned


def validate_atomic_template_diff(diff_text: str) -> AtomicDiffCheck:
    """Verify *diff_text* edits exactly one ``templates_src/(skills|agents)/*.md.jinja`` hunk."""
    if not diff_text.strip():
        return AtomicDiffCheck(
            ok=False,
            touched_files=(),
            hunk_count=0,
            reasons=("empty_diff",),
        )

    reasons: list[str] = []
    touched: list[str] = []
    saw_delete = False
    pending_minus: str | None = None

    for line in diff_text.splitlines():
        if line.startswith("--- "):
            pending_minus = _strip_diff_header_path(line[4:], "a/")
            continue
        if line.startswith("+++ "):
            plus_path = _strip_diff_header_path(line[4:], "b/")
            if plus_path == "/dev/null":
                saw_delete = True
                if pending_minus and pending_minus != "/dev/null":
                    touched.append(pending_minus)
            else:
                touched.append(plus_path)
            pending_minus = None

    unique_files = tuple(dict.fromkeys(touched))
    hunk_count = len(_HUNK_HEADER_RE.findall(diff_text))

    if saw_delete:
        reasons.append("template_file_deletion_forbidden")
    if len(unique_files) != 1:
        reasons.append(f"expected_single_file_diff:got_{len(unique_files)}")
    else:
        target = unique_files[0]
        parts = Path(target).parts
        if ".." in parts or target.startswith("/"):
            reasons.append(f"unsafe_diff_path:{target}")
        elif not _TEMPLATE_PATH_RE.match(target):
            reasons.append(f"path_outside_prompt_templates_src:{target}")

    if hunk_count != 1:
        reasons.append(f"expected_single_hunk:got_{hunk_count}")

    return AtomicDiffCheck(
        ok=not reasons,
        touched_files=unique_files,
        hunk_count=hunk_count,
        reasons=tuple(reasons),
    )


def read_templates_src_git_diff(
    repo_root: Path,
    templates_src_rel: str = "src/mapify_cli/templates_src",
) -> str:
    """Read unstaged+staged diff against ``HEAD`` for ``templates_src``."""
    env = dict(os.environ)
    for var in _GIT_ENV_STRIP_VARS:
        env.pop(var, None)
    proc = subprocess.run(
        ["git", "diff", "HEAD", "--", templates_src_rel],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(
            f"git diff HEAD failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout


def verify_check_render(
    *,
    repo_root: Path,
    templates_src_root: Path | None = None,
) -> RenderCheckResult:
    """Run non-destructive ``check-render`` parity checks for Claude and Codex."""
    from jinja2 import TemplateError

    stale: list[str] = []
    try:
        for provider in ("claude", "codex"):
            for path in diff_rendered_trees(
                provider,
                repo_root=repo_root,
                templates_src_root=templates_src_root,
            ):
                try:
                    stale.append(path.relative_to(repo_root.resolve()).as_posix())
                except ValueError:
                    stale.append(path.as_posix())
    except (RuntimeError, ValueError, OSError, LookupError, TemplateError) as exc:
        return RenderCheckResult(ok=False, stale_paths=(), error=str(exc))

    unique_stale = tuple(sorted(dict.fromkeys(stale)))
    return RenderCheckResult(ok=not unique_stale, stale_paths=unique_stale, error=None)


def _eval_trajectory_group(
    baseline_aggs: dict[str, FixtureAggregate],
    candidate_aggs: dict[str, FixtureAggregate],
    comparisons: dict[str, Any],
    *,
    fixture_names: list[str],
    max_drop: float,
    is_held_out: bool,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    summary: dict[str, dict[str, Any]] = {}
    reasons: list[str] = []
    missing_prefix = "missing_held_out_fixture" if is_held_out else "missing_baseline_fixture"
    hp_prefix = "held_out_hard_pass_regression" if is_held_out else "hard_pass_regression"
    drop_prefix = "held_out_median_drop" if is_held_out else "fixture_median_drop"

    for name in fixture_names:
        base = baseline_aggs[name]
        cand = candidate_aggs.get(name)
        if cand is None:
            reasons.append(f"{missing_prefix}:{name}")
            summary[name] = {
                "baseline_median": round(base.composite_median, 4),
                "candidate_median": None,
                "delta": None,
                "baseline_hard_pass_rate": round(base.hard_pass_rate, 4),
                "candidate_hard_pass_rate": None,
                "decision": "missing",
            }
            continue

        delta = cand.composite_median - base.composite_median
        drop = base.composite_median - cand.composite_median
        cmp_obj = comparisons.get(name)
        decision = cmp_obj.decision if cmp_obj is not None else "compared"
        summary[name] = {
            "baseline_median": round(base.composite_median, 4),
            "candidate_median": round(cand.composite_median, 4),
            "delta": round(delta, 4),
            "baseline_hard_pass_rate": round(base.hard_pass_rate, 4),
            "candidate_hard_pass_rate": round(cand.hard_pass_rate, 4),
            "decision": decision,
        }
        if cand.hard_pass_rate + _FLOAT_EPS < base.hard_pass_rate:
            reasons.append(
                f"{hp_prefix}:{name} "
                f"({cand.hard_pass_rate:.4f} < {base.hard_pass_rate:.4f})"
            )
        if drop > max_drop + _FLOAT_EPS:
            reasons.append(
                f"{drop_prefix}:{name} (drop={drop:.4f} > {max_drop:.2f})"
            )

    return summary, reasons


def evaluate_trajectory_candidate(
    baseline_records: list[TrajectoryEvalRecord],
    candidate_records: list[TrajectoryEvalRecord],
    *,
    held_out_fixtures: set[str] | frozenset[str] | None = None,
    baseline_held_out_records: list[TrajectoryEvalRecord] | None = None,
    candidate_held_out_records: list[TrajectoryEvalRecord] | None = None,
    max_fixture_drop: float = MAX_FIXTURE_MEDIAN_DROP,
    max_held_out_drop: float = MAX_HELD_OUT_MEDIAN_DROP,
) -> TrajectoryGateResult:
    """Compare candidate trajectory outcomes against baseline records."""
    if not baseline_records or not candidate_records:
        return TrajectoryGateResult(
            accepted=False,
            reasons=("empty_trajectory_records",),
            regular_fixtures={},
            held_out_fixtures={},
            held_out_overall_baseline_median=None,
            held_out_overall_candidate_median=None,
        )

    held_out_names = set(held_out_fixtures or ())
    base_agg = aggregate_repeated(baseline_records)
    cand_agg = aggregate_repeated(candidate_records)
    comparisons = compare_trajectory(candidate_records, baseline_records)

    base_map = {f.fixture: f for f in base_agg.fixtures}
    cand_map = {f.fixture: f for f in cand_agg.fixtures}

    regular_names = sorted(name for name in base_map if name not in held_out_names)
    tagged_held_out_names = sorted(name for name in base_map if name in held_out_names)

    regular_summary, reasons = _eval_trajectory_group(
        base_map,
        cand_map,
        comparisons,
        fixture_names=regular_names,
        max_drop=max_fixture_drop,
        is_held_out=False,
    )

    if regular_names:
        base_hp_total = sum(base_map[n].hard_pass_count for n in regular_names)
        base_n_total = sum(base_map[n].n for n in regular_names)
        cand_hp_total = sum(
            cand_map[n].hard_pass_count for n in regular_names if n in cand_map
        )
        cand_n_total = sum(cand_map[n].n for n in regular_names if n in cand_map)
        if base_n_total and cand_n_total:
            base_hp_rate = base_hp_total / base_n_total
            cand_hp_rate = cand_hp_total / cand_n_total
            if cand_hp_rate + _FLOAT_EPS < base_hp_rate:
                reasons.append(
                    f"overall_hard_pass_regression ({cand_hp_rate:.4f} < {base_hp_rate:.4f})"
                )

    held_out_base_map: dict[str, FixtureAggregate] = {
        name: base_map[name] for name in tagged_held_out_names
    }
    held_out_cand_map: dict[str, FixtureAggregate] = {
        name: cand_map[name] for name in tagged_held_out_names if name in cand_map
    }
    held_out_comparisons: dict[str, Any] = dict(comparisons)

    if baseline_held_out_records is not None or candidate_held_out_records is not None:
        if not baseline_held_out_records or not candidate_held_out_records:
            reasons.append("empty_held_out_trajectory_records")
        else:
            ho_base_agg = aggregate_repeated(baseline_held_out_records)
            ho_cand_agg = aggregate_repeated(candidate_held_out_records)
            ho_cmps = compare_trajectory(
                candidate_held_out_records, baseline_held_out_records
            )
            for f in ho_base_agg.fixtures:
                held_out_base_map[f.fixture] = f
            for f in ho_cand_agg.fixtures:
                held_out_cand_map[f.fixture] = f
            held_out_comparisons.update(ho_cmps)

    all_held_out_names = sorted(held_out_base_map)
    held_out_summary, ho_reasons = _eval_trajectory_group(
        held_out_base_map,
        held_out_cand_map,
        held_out_comparisons,
        fixture_names=all_held_out_names,
        max_drop=max_held_out_drop,
        is_held_out=True,
    )
    reasons.extend(ho_reasons)

    ho_base_overall: float | None = None
    ho_cand_overall: float | None = None
    if all_held_out_names:
        ho_base_overall = statistics.median(
            held_out_base_map[n].composite_median for n in all_held_out_names
        )
        present_cand = [
            held_out_cand_map[n].composite_median
            for n in all_held_out_names
            if n in held_out_cand_map
        ]
        if len(present_cand) == len(all_held_out_names):
            ho_cand_overall = statistics.median(present_cand)
            overall_drop = ho_base_overall - ho_cand_overall
            if overall_drop > max_held_out_drop + _FLOAT_EPS:
                reasons.append(
                    f"held_out_overall_median_drop (drop={overall_drop:.4f} > {max_held_out_drop:.2f})"
                )

    return TrajectoryGateResult(
        accepted=not reasons,
        reasons=tuple(dict.fromkeys(reasons)),
        regular_fixtures=regular_summary,
        held_out_fixtures=held_out_summary,
        held_out_overall_baseline_median=(
            round(ho_base_overall, 4) if ho_base_overall is not None else None
        ),
        held_out_overall_candidate_median=(
            round(ho_cand_overall, 4) if ho_cand_overall is not None else None
        ),
    )


def _validate_scored_review_quality(data: Any, source: Path) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"review_quality file must be a JSON object: {source}")
    if data.get("schema_version") != 1:
        raise ValueError(f"unsupported review_quality schema_version in {source}")
    if not isinstance(data.get("corpus_sha256"), str) or not data["corpus_sha256"]:
        raise ValueError(f"missing corpus_sha256 in {source}")
    runs = data.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError(f"missing or empty runs list in {source}")
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError(f"invalid run entry in {source}")
        if not isinstance(run.get("after"), dict) or not isinstance(
            run.get("recall_by_priority"), dict
        ):
            raise ValueError(
                f"expected pre-scored review_quality metrics (or pass --review-corpus): {source}"
            )
    return data


def score_or_load_review_quality(
    path: Path, corpus_path: Path | None = None
) -> dict[str, Any]:
    """Load pre-scored ``review_quality`` JSON or score raw results against *corpus_path*."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read review_quality file {path}: {exc}") from exc

    if corpus_path is not None:
        corpus = review_quality.load_corpus(corpus_path)
        return review_quality.score(corpus, raw, path.parent)
    return _validate_scored_review_quality(raw, path)


def _median_optional(values: list[float | None]) -> float | None:
    if not values or all(v is None for v in values):
        return None
    if any(v is None for v in values):
        return None
    numeric = [float(v) for v in values if v is not None]
    return statistics.median(numeric)


def evaluate_review_quality_candidate(
    baseline_scored: dict[str, Any],
    candidate_scored: dict[str, Any],
    *,
    required_priorities: tuple[str, ...] = DEFAULT_REQUIRED_PRIORITIES,
    is_held_out: bool = False,
    max_quality_drop: float | None = None,
) -> ReviewQualityGateResult:
    """Compare scored ``review_quality`` baseline vs candidate runs."""
    effective_max_drop = (
        max_quality_drop
        if max_quality_drop is not None
        else (MAX_HELD_OUT_MEDIAN_DROP if is_held_out else MAX_FIXTURE_MEDIAN_DROP)
    )

    base_runs = baseline_scored.get("runs") or []
    cand_runs = candidate_scored.get("runs") or []
    if not base_runs or not cand_runs:
        return ReviewQualityGateResult(
            accepted=False,
            reasons=("empty_review_quality_runs",),
            corpus_sha256=None,
            baseline_recall=None,
            candidate_recall=None,
            priority_recalls={},
            baseline_verdict_accuracy=None,
            candidate_verdict_accuracy=None,
            is_held_out=is_held_out,
        )

    base_sha = str(baseline_scored.get("corpus_sha256") or "")
    cand_sha = str(candidate_scored.get("corpus_sha256") or "")
    if not base_sha or base_sha != cand_sha:
        return ReviewQualityGateResult(
            accepted=False,
            reasons=("review_corpus_sha_mismatch",),
            corpus_sha256=base_sha or None,
            baseline_recall=None,
            candidate_recall=None,
            priority_recalls={},
            baseline_verdict_accuracy=None,
            candidate_verdict_accuracy=None,
            is_held_out=is_held_out,
        )

    reasons: list[str] = []

    base_recall = _median_optional(
        [r.get("after", {}).get("recall") for r in base_runs]
    )
    cand_recall = _median_optional(
        [r.get("after", {}).get("recall") for r in cand_runs]
    )
    if base_recall is not None and (
        cand_recall is None or cand_recall + _FLOAT_EPS < base_recall
    ):
        reasons.append(
            f"required_defect_recall_regression ({cand_recall} < {base_recall:.4f})"
        )

    priority_recalls: dict[str, dict[str, float | None]] = {}
    for prio in required_priorities:
        b_prio = _median_optional(
            [
                r.get("recall_by_priority", {}).get(prio, {}).get("after")
                for r in base_runs
            ]
        )
        c_prio = _median_optional(
            [
                r.get("recall_by_priority", {}).get(prio, {}).get("after")
                for r in cand_runs
            ]
        )
        priority_recalls[prio] = {"baseline": b_prio, "candidate": c_prio}
        if b_prio is not None and (c_prio is None or c_prio + _FLOAT_EPS < b_prio):
            reasons.append(
                f"required_priority_recall_regression:{prio} ({c_prio} < {b_prio:.4f})"
            )

    base_acc = _median_optional([r.get("verdict_accuracy") for r in base_runs])
    cand_acc = _median_optional([r.get("verdict_accuracy") for r in cand_runs])
    if base_acc is not None:
        if cand_acc is None:
            reasons.append("verdict_accuracy_missing")
        else:
            acc_drop = base_acc - cand_acc
            if acc_drop > effective_max_drop + _FLOAT_EPS:
                prefix = (
                    "held_out_verdict_accuracy_drop"
                    if is_held_out
                    else "fixture_verdict_accuracy_drop"
                )
                reasons.append(
                    f"{prefix} (drop={acc_drop:.4f} > {effective_max_drop:.2f})"
                )

    return ReviewQualityGateResult(
        accepted=not reasons,
        reasons=tuple(reasons),
        corpus_sha256=base_sha,
        baseline_recall=round(base_recall, 4) if base_recall is not None else None,
        candidate_recall=round(cand_recall, 4) if cand_recall is not None else None,
        priority_recalls=priority_recalls,
        baseline_verdict_accuracy=(
            round(base_acc, 4) if base_acc is not None else None
        ),
        candidate_verdict_accuracy=(
            round(cand_acc, 4) if cand_acc is not None else None
        ),
        is_held_out=is_held_out,
    )


def evaluate_prompt_candidate(
    *,
    diff_text: str,
    repo_root: Path,
    templates_src_root: Path | None = None,
    render_checker: Callable[[Path, Path | None], RenderCheckResult] | None = None,
    baseline_trajectory: list[TrajectoryEvalRecord] | None = None,
    candidate_trajectory: list[TrajectoryEvalRecord] | None = None,
    held_out_fixtures: set[str] | frozenset[str] | None = None,
    baseline_held_out_trajectory: list[TrajectoryEvalRecord] | None = None,
    candidate_held_out_trajectory: list[TrajectoryEvalRecord] | None = None,
    baseline_review_quality: dict[str, Any] | None = None,
    candidate_review_quality: dict[str, Any] | None = None,
    baseline_held_out_review_quality: dict[str, Any] | None = None,
    candidate_held_out_review_quality: dict[str, Any] | None = None,
    required_priorities: tuple[str, ...] = DEFAULT_REQUIRED_PRIORITIES,
) -> CandidateEvaluationResult:
    """Verify one atomic template edit + ``check-render`` against eval baselines."""
    reasons: list[str] = []

    atomic_diff = validate_atomic_template_diff(diff_text)
    if not atomic_diff.ok:
        reasons.extend(atomic_diff.reasons)

    if render_checker is not None:
        render_check = render_checker(repo_root, templates_src_root)
    else:
        render_check = verify_check_render(
            repo_root=repo_root, templates_src_root=templates_src_root
        )
    if not render_check.ok:
        if render_check.error:
            reasons.append(f"check_render_error:{render_check.error}")
        if render_check.stale_paths:
            reasons.append(
                f"stale_rendered_trees:{len(render_check.stale_paths)}"
            )

    has_traj = baseline_trajectory is not None or candidate_trajectory is not None
    has_rq = baseline_review_quality is not None or candidate_review_quality is not None
    has_ho_rq = (
        baseline_held_out_review_quality is not None
        or candidate_held_out_review_quality is not None
    )

    if not has_traj and not has_rq:
        reasons.append("missing_eval_baseline_pair")

    traj_gate: TrajectoryGateResult | None = None
    if has_traj:
        if baseline_trajectory is None or candidate_trajectory is None:
            reasons.append("incomplete_trajectory_pair")
        else:
            traj_gate = evaluate_trajectory_candidate(
                baseline_trajectory,
                candidate_trajectory,
                held_out_fixtures=held_out_fixtures,
                baseline_held_out_records=baseline_held_out_trajectory,
                candidate_held_out_records=candidate_held_out_trajectory,
            )
            if not traj_gate.accepted:
                reasons.extend(traj_gate.reasons)

    rq_gate: ReviewQualityGateResult | None = None
    if has_rq:
        if baseline_review_quality is None or candidate_review_quality is None:
            reasons.append("incomplete_review_quality_pair")
        else:
            rq_gate = evaluate_review_quality_candidate(
                baseline_review_quality,
                candidate_review_quality,
                required_priorities=required_priorities,
                is_held_out=False,
            )
            if not rq_gate.accepted:
                reasons.extend(rq_gate.reasons)

    ho_rq_gate: ReviewQualityGateResult | None = None
    if has_ho_rq:
        if (
            baseline_held_out_review_quality is None
            or candidate_held_out_review_quality is None
        ):
            reasons.append("incomplete_held_out_review_quality_pair")
        else:
            ho_rq_gate = evaluate_review_quality_candidate(
                baseline_held_out_review_quality,
                candidate_held_out_review_quality,
                required_priorities=required_priorities,
                is_held_out=True,
            )
            if not ho_rq_gate.accepted:
                reasons.extend(ho_rq_gate.reasons)

    unique_reasons = tuple(dict.fromkeys(reasons))
    return CandidateEvaluationResult(
        accepted=not unique_reasons,
        reasons=unique_reasons,
        atomic_diff=atomic_diff,
        render_check=render_check,
        trajectory_gate=traj_gate,
        review_quality_gate=rq_gate,
        held_out_review_quality_gate=ho_rq_gate,
    )


def render_candidate_gate_json(result: CandidateEvaluationResult) -> str:
    """Render deterministic JSON candidate-gate decision."""
    return json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n"


def render_candidate_gate_markdown(result: CandidateEvaluationResult) -> str:
    """Render deterministic Markdown summary for candidate-gate decision."""
    verdict = "ACCEPTED" if result.accepted else "REJECTED"
    lines: list[str] = [
        f"# Prompt Candidate Gate: {verdict}",
        "",
        (
            f"- Atomic single-hunk diff: `{str(result.atomic_diff.ok).lower()}` "
            f"(files={len(result.atomic_diff.touched_files)}, hunks={result.atomic_diff.hunk_count})"
        ),
        f"- Render parity (`check-render`): `{str(result.render_check.ok).lower()}`",
    ]
    if result.reasons:
        lines.append(f"- Rejection reasons: `{', '.join(result.reasons)}`")
    if result.trajectory_gate is not None:
        lines.extend(
            [
                "",
                "## Trajectory Gate",
                f"- Accepted: `{str(result.trajectory_gate.accepted).lower()}`",
                f"- Regular fixtures: {len(result.trajectory_gate.regular_fixtures)}",
                f"- Held-out fixtures: {len(result.trajectory_gate.held_out_fixtures)}",
            ]
        )
    if result.review_quality_gate is not None:
        lines.extend(
            [
                "",
                "## Review-Quality Gate",
                f"- Accepted: `{str(result.review_quality_gate.accepted).lower()}`",
                f"- Recall: `{result.review_quality_gate.baseline_recall}` -> `{result.review_quality_gate.candidate_recall}`",
                f"- Verdict accuracy: `{result.review_quality_gate.baseline_verdict_accuracy}` -> `{result.review_quality_gate.candidate_verdict_accuracy}`",
            ]
        )
    if result.held_out_review_quality_gate is not None:
        lines.extend(
            [
                "",
                "## Held-Out Review-Quality Gate",
                f"- Accepted: `{str(result.held_out_review_quality_gate.accepted).lower()}`",
                f"- Recall: `{result.held_out_review_quality_gate.baseline_recall}` -> `{result.held_out_review_quality_gate.candidate_recall}`",
                f"- Verdict accuracy: `{result.held_out_review_quality_gate.baseline_verdict_accuracy}` -> `{result.held_out_review_quality_gate.candidate_verdict_accuracy}`",
            ]
        )
    return "\n".join(lines).rstrip("\n") + "\n"
