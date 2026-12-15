"""Offline paired review evaluation with independently adjudicated before/after claims."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mapify_cli.skills_eval.review_corpus import _path, _read_json, _record

VERDICTS = {"confirmed", "refuted", "insufficient_evidence", "pre_existing"}
EXPECTED = {"defect": "confirmed", "safe": "refuted", "unknown": "insufficient_evidence", "pre_existing": "pre_existing"}
PRIORITIES = ("P0", "P1", "P2", "P3")
IMPORTANT_PRIORITIES = frozenset({"P0", "P1", "P2"})
REPORTED_PRIORITIES = frozenset(PRIORITIES)
IMPORTANT_SEVERITIES = frozenset({"critical", "high", "important", "P0", "P1", "P2"})
MINOR_SEVERITIES = frozenset({"minor", "nit", "low", "P3"})
REPORTED_SEVERITIES = IMPORTANT_SEVERITIES | MINOR_SEVERITIES
STAGES = ("before", "after")
SPLITS = frozenset({"tuning", "holdout"})
AUTO_HOLDOUT_MIN_CASES = 20
DEFAULT_MIN_SHIFT_THRESHOLD = 0.05
_FLOAT_EPS = 1e-9


@dataclass(frozen=True)
class _RunSummary:
    run_id: str
    corpus_sha256: str
    stage_predictions: dict[str, set[tuple[str, str]]]
    stage_important_defects: dict[str, set[tuple[str, str]]]
    stage_recall: dict[str, float | None]
    stage_important_recall: dict[str, float | None]
    stage_noise: dict[str, float | None]
    clean_fp_count: dict[str, int]
    important_clean_fp_count: dict[str, int | None]


@dataclass(frozen=True)
class _ValidatedRun:
    run_id: str
    model: str
    prompt_sha256: str
    corpus_sha256: str
    case_records: dict[str, dict[str, Any]]


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_corpus(path: Path) -> dict[str, Any]:
    data = _read_json(path)
    _record(data, {"schema_version": int, "cases": list})
    if data["schema_version"] != 1 or not data["cases"]:
        raise ValueError("unsupported or empty quality corpus")
    seen = set()
    pairs: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for case in data["cases"]:
        _record(case, {"id": str, "input": dict, "targets": list})
        _path(case["id"])
        if "/" in case["id"] or case["id"] in seen:
            raise ValueError("duplicate or unsafe case id")
        seen.add(case["id"])
        _record(case["input"], {"base": str, "head": str, "contract": str})
        if set(case["input"]) != {"base", "head", "contract"}:
            raise ValueError("reviewer input must contain only base, head and contract")
        truths = {}
        for target in case["targets"]:
            _record(target, {"id": str, "truth": str, "priority": str, "rationale": str})
            if target["id"] in truths or target["truth"] not in EXPECTED or target["priority"] not in {"P0", "P1", "P2", "P3"}:
                raise ValueError("invalid or duplicate target")
            truths[target["id"]] = target["truth"]
        if not truths:
            raise ValueError("case needs an adjudicated target")
        if "pair_id" in case:
            _record(case, {"pair_id": str})
            primary = next(iter(truths.values())) if len(truths) == 1 else truths.get("primary")
            if primary is None:
                raise ValueError("paired cases with multiple targets require a target named 'primary'")
            pairs.setdefault(case["pair_id"], []).append((primary, case["input"]))
    for members in pairs.values():
        if sorted(truth for truth, _ in members) != ["defect", "safe"]:
            raise ValueError("each pair requires exactly one defective and one safe primary target")
        first, second = (inputs for _, inputs in members)
        changed = {key for key in first if first[key] != second[key]}
        if changed not in ({"head"}, {"contract"}):
            raise ValueError("counterfactual pair must share its baseline and vary only the head or contract")
    _validate_corpus_splits(data)
    return data


def _unit_key(case: dict[str, Any]) -> str:
    """Return the split-grouping key so paired counterfactual cases stay together."""
    if "pair_id" in case:
        return f"pair:{case['pair_id']}"
    return f"case:{case['id']}"


def _validate_corpus_splits(corpus: dict[str, Any]) -> None:
    """Validate optional ``split`` labels and forbid splitting a ``pair_id``."""
    raw_cases = corpus.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("unsupported or empty quality corpus")
    pair_splits: dict[str, set[str | None]] = {}
    for case in raw_cases:
        if not isinstance(case, dict):
            raise ValueError("expected object")
        split_val: str | None = None
        if "split" in case:
            _record(case, {"split": str})
            split_val = str(case["split"])
            if split_val not in SPLITS:
                raise ValueError("invalid case split; expected 'tuning' or 'holdout'")
        if "pair_id" in case:
            _record(case, {"pair_id": str})
            pair_splits.setdefault(str(case["pair_id"]), set()).add(split_val)
    for splits_seen in pair_splits.values():
        if len(splits_seen) > 1:
            raise ValueError("counterfactual pair members must share the same split")


def assign_splits(corpus: dict[str, Any]) -> dict[str, str]:
    """Assign each corpus case to ``tuning`` or ``holdout`` deterministically."""
    _validate_corpus_splits(corpus)
    cases = corpus["cases"]
    has_explicit = any("split" in case for case in cases)
    if has_explicit:
        return {str(case["id"]): str(case.get("split", "tuning")) for case in cases}
    if len(cases) < AUTO_HOLDOUT_MIN_CASES:
        return {str(case["id"]): "tuning" for case in cases}

    units = sorted({_unit_key(case) for case in cases})
    unit_split = {
        unit: (
            "holdout"
            if int.from_bytes(hashlib.sha256(unit.encode("utf-8")).digest()[:8], "big") % 3 == 0
            else "tuning"
        )
        for unit in units
    }
    if len(units) >= 2 and len(set(unit_split.values())) < 2:
        ordered = sorted(units, key=lambda u: hashlib.sha256(u.encode("utf-8")).hexdigest())
        holdout_n = max(1, len(ordered) // 3)
        holdout_units = set(ordered[:holdout_n])
        unit_split = {unit: ("holdout" if unit in holdout_units else "tuning") for unit in units}
    return {str(case["id"]): unit_split[_unit_key(case)] for case in cases}


def prepare(corpus: dict[str, Any], output: Path) -> dict[str, Any]:
    """Export neutral inputs only; keep adjudication and pair labels out of reviewer context."""
    output.mkdir(parents=True, exist_ok=False)
    manifest: dict[str, Any] = {"schema_version": 1, "corpus_sha256": digest(corpus), "cases": []}
    for index, case in enumerate(corpus["cases"], 1):
        name = f"case-{index:03d}.json"
        content = json.dumps(case["input"], indent=2) + "\n"
        (output / name).write_text(content)
        manifest["cases"].append({"case_id": case["id"], "input": name,
                                  "sha256": hashlib.sha256(content.encode()).hexdigest()})
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def _evidence(value: Any, root: Path) -> Path:
    _record(value, {"path": str, "sha256": str, "complete": bool})
    relative = _path(value["path"])
    path = root / relative
    if value["complete"] is not True or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("incomplete or unsafe report evidence")
    raw = path.read_bytes()
    if not raw.strip() or hashlib.sha256(raw).hexdigest() != value["sha256"]:
        raise ValueError("missing, empty or changed report evidence")
    return path.resolve()


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _candidate_important(candidate: dict[str, Any]) -> bool | None:
    """Resolve optional reported_severity/reported_priority into important+ bool."""
    sev_important: bool | None = None
    pri_important: bool | None = None
    if "reported_severity" in candidate:
        severity = candidate["reported_severity"]
        if not isinstance(severity, str) or severity not in REPORTED_SEVERITIES:
            raise ValueError("invalid reported_severity")
        sev_important = severity in IMPORTANT_SEVERITIES
    if "reported_priority" in candidate:
        priority = candidate["reported_priority"]
        if not isinstance(priority, str) or priority not in REPORTED_PRIORITIES:
            raise ValueError("invalid reported_priority")
        pri_important = priority in IMPORTANT_PRIORITIES
    if sev_important is not None and pri_important is not None and sev_important != pri_important:
        raise ValueError("conflicting reported_severity and reported_priority")
    return sev_important if sev_important is not None else pri_important


def _is_important_defect(
    key: tuple[str, str],
    explicit: set[bool] | None,
    truths: dict[tuple[str, str], dict[str, Any]],
) -> bool:
    """Use explicit severity when present; otherwise fall back to corpus priority."""
    if explicit:
        return True in explicit
    return truths[key]["priority"] in IMPORTANT_PRIORITIES


def _noise_ratios(
    fp_count: int,
    important_fp_count: int | None,
    clean_reviews: int,
) -> tuple[float | None, float | None, float | None]:
    """Compute per-clean-review noise, important+ noise, and important+ share."""
    if clean_reviews == 0:
        return (None, None, None)
    noise = fp_count / clean_reviews
    if important_fp_count is None:
        return (noise, None, None)
    return (noise, important_fp_count / clean_reviews, _ratio(important_fp_count, fp_count))


def _truth_class(
    key: tuple[str, str],
    truths: dict[tuple[str, str], dict[str, Any]],
) -> tuple[str, str | None]:
    """Return ground-truth class and priority for a corpus target or false positive."""
    if key in truths:
        return (str(truths[key]["truth"]), str(truths[key]["priority"]))
    return ("false_positive", None)


def _parse_config_ref(value: str) -> tuple[str, str]:
    """Parse a '<model>@<64-hex-prompt-sha256>' configuration selector."""
    if "@" not in value:
        raise ValueError("configuration selector must be '<model>@<64-hex-prompt-sha256>'")
    model, prompt_sha = value.rsplit("@", 1)
    if not model.strip() or not re.fullmatch(r"[0-9a-f]{64}", prompt_sha):
        raise ValueError("configuration selector must be '<model>@<64-hex-prompt-sha256>'")
    return (model, prompt_sha)


def _select_comparison_pairs(
    config_keys: list[tuple[str, str]],
    baseline: tuple[str, str] | None,
    candidate: tuple[str, str] | None,
) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """Resolve baseline-vs-candidate pairs for disappeared_findings."""
    if candidate is not None and baseline is None:
        raise ValueError("candidate configuration requires an explicit baseline")
    if baseline is not None and baseline not in config_keys:
        raise ValueError("unknown baseline configuration")
    if candidate is not None and candidate not in config_keys:
        raise ValueError("unknown candidate configuration")
    if baseline is not None and candidate is not None:
        if baseline == candidate:
            raise ValueError("baseline and candidate configurations must differ")
        return [(baseline, candidate)]
    if baseline is not None:
        return [(baseline, key) for key in config_keys if key != baseline]
    if len(config_keys) < 2:
        return []
    return [(config_keys[0], key) for key in config_keys[1:]]


def _validate_min_threshold(value: float) -> float:
    """Validate minimum shift threshold is a finite float within [0, 1]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("min_threshold must be a finite number between 0 and 1")
    num = float(value)
    if not math.isfinite(num) or not 0.0 <= num <= 1.0:
        raise ValueError("min_threshold must be a finite number between 0 and 1")
    return num


def _classify_metric_shift(
    delta: float | None,
    *,
    baseline_repeats: int,
    baseline_spread: float | None,
    min_threshold: float,
    comparable: bool,
) -> str:
    """Classify a metric shift against comparability and empirical baseline spread."""
    if not comparable:
        return "incomparable"
    if baseline_repeats < 2:
        return "uncalibrated_single_run"
    if delta is None or baseline_spread is None:
        return "unavailable"
    if abs(delta) > min_threshold + _FLOAT_EPS and abs(delta) > baseline_spread + _FLOAT_EPS:
        return "more_than_chance"
    return "within_noise"


def _compare_metric_series(
    base_vals: list[float | None],
    cand_vals: list[float | None],
    *,
    comparable: bool,
    min_threshold: float,
    higher_is_better: bool,
) -> dict[str, Any]:
    """Compare baseline vs candidate repeat distributions for a single metric."""
    base_repeats = len(base_vals)
    if (
        not base_vals
        or not cand_vals
        or any(v is None for v in base_vals)
        or any(v is None for v in cand_vals)
    ):
        return {
            "baseline_median": None,
            "candidate_median": None,
            "delta": None,
            "baseline_spread": None,
            "baseline_stddev": None,
            "classification": _classify_metric_shift(
                None,
                baseline_repeats=base_repeats,
                baseline_spread=None,
                min_threshold=min_threshold,
                comparable=comparable,
            ),
            "direction": None,
        }
    b_floats = [float(v) for v in base_vals if v is not None]
    c_floats = [float(v) for v in cand_vals if v is not None]
    b_med = statistics.median(b_floats)
    c_med = statistics.median(c_floats)
    delta = c_med - b_med
    if base_repeats >= 2:
        spread: float | None = max(b_floats) - min(b_floats)
        stddev: float | None = statistics.pstdev(b_floats)
    else:
        spread = None
        stddev = None
    classification = _classify_metric_shift(
        delta,
        baseline_repeats=base_repeats,
        baseline_spread=spread,
        min_threshold=min_threshold,
        comparable=comparable,
    )
    if abs(delta) <= _FLOAT_EPS:
        direction = "unchanged"
    elif (delta > 0) == higher_is_better:
        direction = "improvement"
    else:
        direction = "regression"
    return {
        "baseline_median": b_med,
        "candidate_median": c_med,
        "delta": delta,
        "baseline_spread": spread,
        "baseline_stddev": stddev,
        "classification": classification,
        "direction": direction,
    }


def _summarize_comparison_entry(
    *,
    baseline_ref: dict[str, str],
    candidate_ref: dict[str, str],
    base_series: dict[str, dict[str, list[float | None]]],
    cand_series: dict[str, dict[str, list[float | None]]],
    base_repeats: int,
    cand_repeats: int,
    comparable: bool,
    incomparable_reasons: list[str],
    min_threshold: float,
) -> dict[str, Any]:
    """Build one baseline-vs-candidate variance comparison entry."""
    stages: dict[str, dict[str, dict[str, Any]]] = {}
    metric_specs = (
        ("recall", True),
        ("important_recall", True),
        ("noise_per_clean_case", False),
    )
    for stage in STAGES:
        stages[stage] = {
            metric_name: _compare_metric_series(
                base_series[stage][metric_name],
                cand_series[stage][metric_name],
                comparable=comparable,
                min_threshold=min_threshold,
                higher_is_better=higher_is_better,
            )
            for metric_name, higher_is_better in metric_specs
        }
    after_metrics = stages["after"]
    metric_names = ("recall", "important_recall", "noise_per_clean_case")
    if not comparable:
        classification = "incomparable"
        regression_verdict = "incomparable"
    elif base_repeats < 2:
        classification = "uncalibrated_single_run"
        regression_verdict = "uncalibrated_single_run"
    elif any(after_metrics[m]["classification"] == "more_than_chance" for m in metric_names):
        classification = "more_than_chance"
        if any(
            after_metrics[m]["classification"] == "more_than_chance"
            and after_metrics[m]["direction"] == "regression"
            for m in metric_names
        ):
            regression_verdict = "regression"
        else:
            regression_verdict = "no_regression"
    else:
        classification = "within_noise"
        regression_verdict = "within_noise"
    return {
        "baseline": baseline_ref,
        "candidate": candidate_ref,
        "comparable": comparable,
        "incomparable_reasons": list(incomparable_reasons),
        "baseline_repeats": base_repeats,
        "candidate_repeats": cand_repeats,
        "classification": classification,
        "regression_verdict": regression_verdict,
        "stages": stages,
    }


def _series_from_summaries(group: list[_RunSummary]) -> dict[str, dict[str, list[float | None]]]:
    """Extract stage metric series from grouped _RunSummary objects."""
    return {
        stage: {
            "recall": [rec.stage_recall[stage] for rec in group],
            "important_recall": [rec.stage_important_recall[stage] for rec in group],
            "noise_per_clean_case": [rec.stage_noise[stage] for rec in group],
        }
        for stage in STAGES
    }


def _validate_runs(
    cases: dict[str, dict[str, Any]],
    truths: dict[tuple[str, str], dict[str, Any]],
    results: dict[str, Any],
    evidence_root: Path,
) -> list[_ValidatedRun]:
    """Validate all runs, evidence digests, and candidates before slicing or scoring."""
    validated: list[_ValidatedRun] = []
    run_ids: set[str] = set()
    for run in results["runs"]:
        _record(run, {"run_id": str, "model": str, "prompt_sha256": str, "cases": list})
        if run["run_id"] in run_ids or not re.fullmatch(r"[0-9a-f]{64}", run["prompt_sha256"]):
            raise ValueError("duplicate run or invalid prompt fingerprint")
        run_ids.add(run["run_id"])
        run_corpus_sha = str(results["corpus_sha256"])
        if "corpus_sha256" in run:
            _record(run, {"corpus_sha256": str})
            run_corpus_sha = str(run["corpus_sha256"])
        observed_cases: set[str] = set()
        case_records: dict[str, dict[str, Any]] = {}
        for result in run["cases"]:
            _record(result, {"case_id": str, "candidates": list, "before_report": dict, "after_report": dict})
            case_id = str(result["case_id"])
            if case_id in observed_cases or case_id not in cases:
                raise ValueError("duplicate or unknown case")
            observed_cases.add(case_id)
            before_path = _evidence(result["before_report"], evidence_root)
            after_path = _evidence(result["after_report"], evidence_root)
            if before_path.samefile(after_path):
                raise ValueError("before and after stages require separate raw artifacts")
            ids: set[str] = set()
            verdicts: dict[tuple[str, str], str] = {}
            for cand in result["candidates"]:
                _record(
                    cand,
                    {
                        "candidate_id": str,
                        "target_id": str,
                        "reviewer_claimed": bool,
                        "verdict": str,
                        "adjudication": str,
                    },
                )
                if cand["candidate_id"] in ids or cand["verdict"] not in VERDICTS:
                    raise ValueError("duplicate candidate or invalid verdict")
                ids.add(cand["candidate_id"])
                _candidate_important(cand)
                key = (case_id, str(cand["target_id"]))
                target = truths.get(key)
                # Unknown real defects must be adjudicated into the corpus before scoring.
                if target is None and not str(cand["target_id"]).startswith("false-positive:"):
                    raise ValueError("unknown target; correct the corpus before scoring")
                if target is None and not str(cand["target_id"]).removeprefix("false-positive:").strip():
                    raise ValueError("false-positive target needs a stable adjudicated identity")
                if key in verdicts and verdicts[key] != cand["verdict"]:
                    raise ValueError("conflicting verdicts for one adjudicated target")
                verdicts[key] = str(cand["verdict"])
            case_records[case_id] = result
        if observed_cases != set(cases):
            raise ValueError("incomplete run; missing cases are not clean reviews")
        validated.append(
            _ValidatedRun(
                run_id=str(run["run_id"]),
                model=str(run["model"]),
                prompt_sha256=str(run["prompt_sha256"]),
                corpus_sha256=run_corpus_sha,
                case_records=case_records,
            )
        )
    return validated


def _score_slice(
    case_ids: set[str],
    cases: dict[str, dict[str, Any]],
    validated_runs: list[_ValidatedRun],
    pairs: list[tuple[tuple[str, str], tuple[str, str]]],
    min_threshold: float,
    *,
    include_case_details: bool,
) -> dict[str, Any]:
    """Score one corpus slice (all, tuning, or holdout); optionally strip per-case data."""
    slice_cases = {cid: case for cid, case in cases.items() if cid in case_ids}
    truths = {(cid, target["id"]): target for cid, case in slice_cases.items() for target in case["targets"]}
    defects = {key for key, target in truths.items() if target["truth"] == "defect"}
    important_defects = {key for key in defects if truths[key]["priority"] in IMPORTANT_PRIORITIES}
    clean_cases = {
        cid
        for cid, case in slice_cases.items()
        if case["targets"] and all(target["truth"] == "safe" for target in case["targets"])
    }
    output: list[dict[str, Any]] = []
    grouped: dict[tuple[str, str], list[_RunSummary]] = {}
    for run in validated_runs:
        before: set[tuple[str, str]] = set()
        after: set[tuple[str, str]] = set()
        covered: set[tuple[str, str]] = set()
        verdicts: dict[tuple[str, str], str] = {}
        stage_explicit: dict[str, dict[tuple[str, str], set[bool]]] = {"before": {}, "after": {}}
        unknown: set[tuple[str, str]] = set()
        for case_id in slice_cases:
            result = run.case_records[case_id]
            for cand in result["candidates"]:
                candidate_important = _candidate_important(cand)
                key = (case_id, str(cand["target_id"]))
                target = truths.get(key)
                verdicts[key] = str(cand["verdict"])
                if target:
                    covered.add(key)
                if target and target["truth"] == "unknown":
                    unknown.add(key)
                    continue
                if cand["reviewer_claimed"]:
                    before.add(key)
                    if candidate_important is not None:
                        stage_explicit["before"].setdefault(key, set()).add(candidate_important)
                if cand["verdict"] == "confirmed":
                    after.add(key)
                    if candidate_important is not None:
                        stage_explicit["after"].setdefault(key, set()).add(candidate_important)
        before_true, after_true = before & defects, after & defects
        metrics: dict[str, Any] = {
            "run_id": run.run_id,
            "model": run.model,
            "prompt_sha256": run.prompt_sha256,
            "known_defects": len(defects),
        }
        stage_predictions = {"before": before, "after": after}
        stage_important_defects: dict[str, set[tuple[str, str]]] = {}
        stage_recall: dict[str, float | None] = {}
        stage_important_recall: dict[str, float | None] = {}
        clean_fp_count: dict[str, int] = {}
        important_clean_fp_count: dict[str, int | None] = {}
        noise_map: dict[str, float | None] = {}
        imp_noise_map: dict[str, float | None] = {}
        imp_share_map: dict[str, float | None] = {}
        for stage in STAGES:
            predictions = stage_predictions[stage]
            true = predictions & defects
            recall_val = _ratio(len(true), len(defects))
            metrics[stage] = {
                "true_positive": len(true),
                "false_positive": len(predictions - defects),
                "precision": _ratio(len(true), len(predictions)),
                "recall": recall_val,
            }
            stage_recall[stage] = recall_val
            imp_set = {
                key for key in true if _is_important_defect(key, stage_explicit[stage].get(key), truths)
            }
            stage_important_defects[stage] = imp_set
            stage_important_recall[stage] = _ratio(len(imp_set & important_defects), len(important_defects))
            clean_fp = {key for key in (predictions - defects) if key[0] in clean_cases}
            fp_total = len(clean_fp)
            all_annotated = all(bool(stage_explicit[stage].get(key)) for key in clean_fp)
            imp_fp_total = (
                sum(1 for key in clean_fp if True in stage_explicit[stage][key]) if all_annotated else None
            )
            noise, imp_noise, imp_share = _noise_ratios(fp_total, imp_fp_total, len(clean_cases))
            clean_fp_count[stage] = fp_total
            important_clean_fp_count[stage] = imp_fp_total
            noise_map[stage] = noise
            imp_noise_map[stage] = imp_noise
            imp_share_map[stage] = imp_share
        lost = sorted(before_true - after_true)
        metrics.update(
            lost_true_defects=lost,
            loss_rate=_ratio(len(lost), len(before_true)),
            recovered_true_defects=sorted(after_true - before_true),
            target_coverage=_ratio(len(covered), len(truths)),
            missing_targets=sorted(set(truths) - covered),
            excluded_unknown=len(unknown),
            verdict_accuracy=_ratio(sum(verdicts[key] == EXPECTED[truths[key]["truth"]] for key in covered), len(covered)),
            clean_case_count=len(clean_cases),
            important_recall=dict(stage_important_recall),
            noise_per_clean_case=noise_map,
            important_noise_per_clean_case=imp_noise_map,
            important_noise_share=imp_share_map,
        )
        metrics["recall_by_priority"] = {}
        for priority in PRIORITIES:
            selected = {key for key in defects if truths[key]["priority"] == priority}
            metrics["recall_by_priority"][priority] = {
                "before": _ratio(len(before_true & selected), len(selected)),
                "after": _ratio(len(after_true & selected), len(selected)),
            }
        output.append(metrics)
        config_key = (run.model, run.prompt_sha256)
        grouped.setdefault(config_key, []).append(
            _RunSummary(
                run_id=run.run_id,
                corpus_sha256=run.corpus_sha256,
                stage_predictions=stage_predictions,
                stage_important_defects=stage_important_defects,
                stage_recall=stage_recall,
                stage_important_recall=stage_important_recall,
                stage_noise=noise_map,
                clean_fp_count=clean_fp_count,
                important_clean_fp_count=important_clean_fp_count,
            )
        )

    configurations: list[dict[str, Any]] = []
    config_finding_counts: dict[tuple[str, str], dict[str, dict[tuple[str, str], int]]] = {}
    for config_key, group in grouped.items():
        model, prompt_sha256 = config_key
        repeats = len(group)
        threshold = (repeats // 2) + 1
        majority_defects: dict[str, list[tuple[str, str]]] = {}
        important_majority_defects: dict[str, list[tuple[str, str]]] = {}
        majority_recall: dict[str, float | None] = {}
        important_majority_recall: dict[str, float | None] = {}
        median_recall: dict[str, float | None] = {}
        cfg_noise_map: dict[str, float | None] = {}
        cfg_imp_noise_map: dict[str, float | None] = {}
        cfg_imp_share_map: dict[str, float | None] = {}
        stage_counts: dict[str, dict[tuple[str, str], int]] = {}
        for stage in STAGES:
            finding_counts: dict[tuple[str, str], int] = {}
            imp_counts: dict[tuple[str, str], int] = {}
            for rec in group:
                for key in rec.stage_predictions[stage]:
                    finding_counts[key] = finding_counts.get(key, 0) + 1
                for key in rec.stage_important_defects[stage]:
                    imp_counts[key] = imp_counts.get(key, 0) + 1
            stage_counts[stage] = finding_counts
            maj_def = sorted(key for key in defects if finding_counts.get(key, 0) >= threshold)
            imp_maj_def = sorted(key for key in important_defects if imp_counts.get(key, 0) >= threshold)
            majority_defects[stage] = maj_def
            important_majority_defects[stage] = imp_maj_def
            majority_recall[stage] = _ratio(len(maj_def), len(defects))
            important_majority_recall[stage] = _ratio(len(imp_maj_def), len(important_defects))
            stage_recalls = [rec.stage_recall[stage] for rec in group]
            median_recall[stage] = (
                statistics.median(float(r) for r in stage_recalls if r is not None)
                if stage_recalls and all(r is not None for r in stage_recalls)
                else None
            )

            total_clean_fp = sum(rec.clean_fp_count[stage] for rec in group)
            imp_values = [rec.important_clean_fp_count[stage] for rec in group]
            total_imp_fp = sum(v for v in imp_values if v is not None) if all(v is not None for v in imp_values) else None
            cfg_noise, cfg_imp_noise, cfg_imp_share = _noise_ratios(
                total_clean_fp, total_imp_fp, repeats * len(clean_cases)
            )
            cfg_noise_map[stage] = cfg_noise
            cfg_imp_noise_map[stage] = cfg_imp_noise
            cfg_imp_share_map[stage] = cfg_imp_share
        config_finding_counts[config_key] = stage_counts
        if include_case_details:
            configurations.append(
                {
                    "model": model,
                    "prompt_sha256": prompt_sha256,
                    "repeats": repeats,
                    "majority_threshold": threshold,
                    "run_ids": [rec.run_id for rec in group],
                    "known_defects": len(defects),
                    "known_important_defects": len(important_defects),
                    "clean_case_count": len(clean_cases),
                    "majority_recall": majority_recall,
                    "important_majority_recall": important_majority_recall,
                    "majority_defects": majority_defects,
                    "important_majority_defects": important_majority_defects,
                    "noise_per_clean_case": cfg_noise_map,
                    "important_noise_per_clean_case": cfg_imp_noise_map,
                    "important_noise_share": cfg_imp_share_map,
                }
            )
        else:
            configurations.append(
                {
                    "model": model,
                    "prompt_sha256": prompt_sha256,
                    "repeats": repeats,
                    "majority_threshold": threshold,
                    "known_defects": len(defects),
                    "known_important_defects": len(important_defects),
                    "clean_case_count": len(clean_cases),
                    "recall": median_recall,
                    "majority_recall": majority_recall,
                    "important_majority_recall": important_majority_recall,
                    "noise_per_clean_case": cfg_noise_map,
                    "important_noise_per_clean_case": cfg_imp_noise_map,
                    "important_noise_share": cfg_imp_share_map,
                }
            )

    comparisons: list[dict[str, Any]] = []
    disappeared_findings: dict[str, list[dict[str, Any]]] = {"before": [], "after": []}
    for base_key, cand_key in pairs:
        base_group = grouped[base_key]
        cand_group = grouped[cand_key]
        base_shas = {rec.corpus_sha256 for rec in base_group}
        cand_shas = {rec.corpus_sha256 for rec in cand_group}
        base_corpus_sha = next(iter(base_shas)) if len(base_shas) == 1 else None
        cand_corpus_sha = next(iter(cand_shas)) if len(cand_shas) == 1 else None
        incomparable_reasons: list[str] = []
        if base_key[0] != cand_key[0]:
            incomparable_reasons.append("model_mismatch")
        if base_corpus_sha is None or cand_corpus_sha is None or base_corpus_sha != cand_corpus_sha:
            incomparable_reasons.append("corpus_sha256_mismatch")
        comparable = not incomparable_reasons
        comparisons.append(
            _summarize_comparison_entry(
                baseline_ref={"model": base_key[0], "prompt_sha256": base_key[1]},
                candidate_ref={"model": cand_key[0], "prompt_sha256": cand_key[1]},
                base_series=_series_from_summaries(base_group),
                cand_series=_series_from_summaries(cand_group),
                base_repeats=len(base_group),
                cand_repeats=len(cand_group),
                comparable=comparable,
                incomparable_reasons=incomparable_reasons,
                min_threshold=min_threshold,
            )
        )
        if include_case_details:
            base_total = len(base_group)
            base_threshold = (base_total // 2) + 1
            cand_total = len(cand_group)
            for stage in STAGES:
                base_counts = config_finding_counts[base_key][stage]
                cand_counts = config_finding_counts[cand_key][stage]
                for finding_key in sorted(base_counts):
                    if base_counts[finding_key] > 0 and cand_counts.get(finding_key, 0) == 0:
                        truth_class, finding_priority = _truth_class(finding_key, truths)
                        disappeared_findings[stage].append(
                            {
                                "baseline": {"model": base_key[0], "prompt_sha256": base_key[1]},
                                "candidate": {"model": cand_key[0], "prompt_sha256": cand_key[1]},
                                "case_id": finding_key[0],
                                "target_id": finding_key[1],
                                "truth_class": truth_class,
                                "priority": finding_priority,
                                "baseline_repeats": base_counts[finding_key],
                                "baseline_total": base_total,
                                "candidate_repeats": 0,
                                "candidate_total": cand_total,
                                "was_majority": base_counts[finding_key] >= base_threshold,
                            }
                        )

    if include_case_details:
        return {
            "runs": output,
            "configurations": configurations,
            "disappeared_findings": disappeared_findings,
            "comparisons": comparisons,
        }
    return {
        "case_count": len(slice_cases),
        "known_defects": len(defects),
        "known_important_defects": len(important_defects),
        "clean_case_count": len(clean_cases),
        "configurations": configurations,
        "comparisons": comparisons,
    }


def compare_reports(
    baseline_report: dict[str, Any],
    candidate_report: dict[str, Any],
    *,
    min_threshold: float = DEFAULT_MIN_SHIFT_THRESHOLD,
) -> dict[str, Any]:
    """Compare two scored review_quality reports with model, corpus-hash, and variance checks."""
    threshold = _validate_min_threshold(min_threshold)
    _record(baseline_report, {"schema_version": int, "corpus_sha256": str, "runs": list})
    _record(candidate_report, {"schema_version": int, "corpus_sha256": str, "runs": list})
    base_runs = baseline_report["runs"]
    cand_runs = candidate_report["runs"]
    if not base_runs or not cand_runs:
        raise ValueError("baseline and candidate reports must each include at least one run")

    base_models = sorted({str(r["model"]) for r in base_runs if isinstance(r.get("model"), str)})
    cand_models = sorted({str(r["model"]) for r in cand_runs if isinstance(r.get("model"), str)})
    base_prompts = sorted({str(r["prompt_sha256"]) for r in base_runs if isinstance(r.get("prompt_sha256"), str)})
    cand_prompts = sorted({str(r["prompt_sha256"]) for r in cand_runs if isinstance(r.get("prompt_sha256"), str)})

    incomparable_reasons: list[str] = []
    if len(base_models) != 1 or len(cand_models) != 1 or base_models != cand_models:
        incomparable_reasons.append("model_mismatch")
    if baseline_report["corpus_sha256"] != candidate_report["corpus_sha256"]:
        incomparable_reasons.append("corpus_sha256_mismatch")
    comparable = not incomparable_reasons

    def _extract_series(runs: list[dict[str, Any]]) -> dict[str, dict[str, list[float | None]]]:
        return {
            stage: {
                "recall": [
                    (float(r[stage]["recall"]) if isinstance(r.get(stage), dict) and r[stage].get("recall") is not None else None)
                    for r in runs
                ],
                "important_recall": [
                    (
                        float(r["important_recall"][stage])
                        if isinstance(r.get("important_recall"), dict) and r["important_recall"].get(stage) is not None
                        else None
                    )
                    for r in runs
                ],
                "noise_per_clean_case": [
                    (
                        float(r["noise_per_clean_case"][stage])
                        if isinstance(r.get("noise_per_clean_case"), dict)
                        and r["noise_per_clean_case"].get(stage) is not None
                        else None
                    )
                    for r in runs
                ],
            }
            for stage in STAGES
        }

    entry = _summarize_comparison_entry(
        baseline_ref={
            "model": base_models[0] if len(base_models) == 1 else "<multiple>",
            "prompt_sha256": base_prompts[0] if len(base_prompts) == 1 else "<multiple>",
        },
        candidate_ref={
            "model": cand_models[0] if len(cand_models) == 1 else "<multiple>",
            "prompt_sha256": cand_prompts[0] if len(cand_prompts) == 1 else "<multiple>",
        },
        base_series=_extract_series(base_runs),
        cand_series=_extract_series(cand_runs),
        base_repeats=len(base_runs),
        cand_repeats=len(cand_runs),
        comparable=comparable,
        incomparable_reasons=incomparable_reasons,
        min_threshold=threshold,
    )
    entry["schema_version"] = 1
    entry["baseline_corpus_sha256"] = baseline_report["corpus_sha256"]
    entry["candidate_corpus_sha256"] = candidate_report["corpus_sha256"]
    return entry


def score(
    corpus: dict[str, Any],
    results: dict[str, Any],
    evidence_root: Path,
    *,
    baseline: tuple[str, str] | None = None,
    candidate: tuple[str, str] | None = None,
    blind_holdout: bool = False,
    min_threshold: float = DEFAULT_MIN_SHIFT_THRESHOLD,
) -> dict[str, Any]:
    """Compute metrics from explicit semantic adjudication, never string-match findings."""
    threshold = _validate_min_threshold(min_threshold)
    _record(results, {"schema_version": int, "corpus_sha256": str, "runs": list})
    if results["schema_version"] != 1 or results["corpus_sha256"] != digest(corpus) or not results["runs"]:
        raise ValueError("missing runs or stale corpus binding")
    _validate_corpus_splits(corpus)
    case_splits = assign_splits(corpus)
    cases = {str(case["id"]): case for case in corpus["cases"]}
    truths = {(str(case["id"]), str(target["id"])): target for case in cases.values() for target in case["targets"]}
    validated_runs = _validate_runs(cases, truths, results, evidence_root)

    config_keys: list[tuple[str, str]] = []
    for run in validated_runs:
        key = (run.model, run.prompt_sha256)
        if key not in config_keys:
            config_keys.append(key)
    pairs = _select_comparison_pairs(config_keys, baseline, candidate)

    tuning_case_ids = {cid for cid, split in case_splits.items() if split == "tuning"}
    holdout_case_ids = {cid for cid, split in case_splits.items() if split == "holdout"}
    auto_split = not any("split" in case for case in corpus["cases"]) and len(corpus["cases"]) >= AUTO_HOLDOUT_MIN_CASES

    holdout_summary: dict[str, Any] | None = None
    if holdout_case_ids or blind_holdout:
        if holdout_case_ids:
            holdout_summary = _score_slice(
                holdout_case_ids,
                cases,
                validated_runs,
                pairs,
                threshold,
                include_case_details=False,
            )
        else:
            holdout_summary = {
                "case_count": 0,
                "known_defects": 0,
                "known_important_defects": 0,
                "clean_case_count": 0,
                "configurations": [],
                "comparisons": [],
            }

    if blind_holdout:
        if tuning_case_ids:
            primary_slice = _score_slice(
                tuning_case_ids,
                cases,
                validated_runs,
                pairs,
                threshold,
                include_case_details=True,
            )
        else:
            primary_slice = {
                "runs": [],
                "configurations": [],
                "disappeared_findings": {"before": [], "after": []},
                "comparisons": [],
            }
    else:
        primary_slice = _score_slice(
            set(cases),
            cases,
            validated_runs,
            pairs,
            threshold,
            include_case_details=True,
        )

    return {
        "schema_version": 1,
        "corpus_sha256": digest(corpus),
        "blind_holdout": bool(blind_holdout),
        "split_summary": {
            "tuning_cases": len(tuning_case_ids),
            "holdout_cases": len(holdout_case_ids),
            "auto_split": auto_split,
        },
        "runs": primary_slice["runs"],
        "configurations": primary_slice["configurations"],
        "disappeared_findings": primary_slice["disappeared_findings"],
        "comparisons": primary_slice["comparisons"],
        "holdout": holdout_summary,
        "limitations": "Manual semantic adjudication; synthetic pairs and correlated repeats do not prove general review quality.",
    }


_HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>MAP Review Quality Report</title>
<style>
  body { font-family: -apple-system, Segoe UI, sans-serif; margin: 2rem; color: #222; }
  h1 { font-size: 1.4rem; }
  table { border-collapse: collapse; width: 100%; margin-bottom: 1.5rem; }
  th, td { border: 1px solid #ddd; padding: 0.45rem 0.6rem; text-align: left; font-size: 0.85rem; }
  th { background: #f5f5f5; }
  code { background: #f6f8fa; padding: 0.1rem 0.25rem; border-radius: 3px; }
  .badge { display: inline-block; padding: 0.15rem 0.5rem; border-radius: 4px; font-size: 0.8rem; background: #eef; }
  .holdout-box { background: #f8fafc; border: 1px solid #cbd5e1; padding: 1rem; border-radius: 6px; margin-bottom: 1.5rem; }
  .cls-more_than_chance { color: #1a7f37; font-weight: bold; }
  .cls-regression { color: #b00020; font-weight: bold; }
  .cls-within_noise { color: #9a6700; }
  .cls-uncalibrated_single_run { color: #6e7781; }
  .cls-incomparable { color: #b00020; font-weight: bold; }
</style></head><body>
<h1>MAP Review Quality Report</h1>
<p>
  <strong>corpus:</strong> <code>{{ report.corpus_sha256 }}</code>
  {% if report.blind_holdout %}<span class="badge">blind-holdout</span>{% endif %}
  | tuning={{ report.split_summary.tuning_cases }}, holdout={{ report.split_summary.holdout_cases }}
  {% if report.split_summary.auto_split %}(auto ~1/3 split){% endif %}
</p>
{% if report.holdout is not none %}
<div class="holdout-box">
  <h2>Holdout Slice Summary (aggregate only)</h2>
  <p>cases={{ report.holdout.case_count }}, known_defects={{ report.holdout.known_defects }}, known_important_defects={{ report.holdout.known_important_defects }}, clean_cases={{ report.holdout.clean_case_count }}</p>
  {% if report.holdout.configurations %}
  <table>
    <tr><th>model</th><th>prompt</th><th>repeats</th><th>recall (before/after)</th><th>majority recall (before/after)</th><th>important majority recall</th><th>noise / clean (before/after)</th></tr>
    {% for cfg in report.holdout.configurations %}
    <tr>
      <td>{{ cfg.model }}</td>
      <td><code>{{ cfg.prompt_sha256[:12] }}</code></td>
      <td>{{ cfg.repeats }}</td>
      <td>{{ "%.3f"|format(cfg.recall.before) if cfg.recall.before is not none else "—" }} / {{ "%.3f"|format(cfg.recall.after) if cfg.recall.after is not none else "—" }}</td>
      <td>{{ "%.3f"|format(cfg.majority_recall.before) if cfg.majority_recall.before is not none else "—" }} / {{ "%.3f"|format(cfg.majority_recall.after) if cfg.majority_recall.after is not none else "—" }}</td>
      <td>{{ "%.3f"|format(cfg.important_majority_recall.after) if cfg.important_majority_recall.after is not none else "—" }}</td>
      <td>{{ "%.3f"|format(cfg.noise_per_clean_case.before) if cfg.noise_per_clean_case.before is not none else "—" }} / {{ "%.3f"|format(cfg.noise_per_clean_case.after) if cfg.noise_per_clean_case.after is not none else "—" }}</td>
    </tr>
    {% endfor %}
  </table>
  {% endif %}
  {% if report.holdout.comparisons %}
  <table>
    <tr><th>baseline</th><th>candidate</th><th>classification</th><th>regression verdict</th><th>after recall delta (spread)</th><th>after noise delta (spread)</th><th>incomparable reasons</th></tr>
    {% for cmp in report.holdout.comparisons %}
    <tr>
      <td>{{ cmp.baseline.model }}@<code>{{ cmp.baseline.prompt_sha256[:8] }}</code></td>
      <td>{{ cmp.candidate.model }}@<code>{{ cmp.candidate.prompt_sha256[:8] }}</code></td>
      <td class="cls-{{ cmp.classification }}">{{ cmp.classification }}</td>
      <td class="cls-{{ cmp.regression_verdict }}">{{ cmp.regression_verdict }}</td>
      <td>{{ "%+.3f"|format(cmp.stages.after.recall.delta) if cmp.stages.after.recall.delta is not none else "—" }} ({{ "%.3f"|format(cmp.stages.after.recall.baseline_spread) if cmp.stages.after.recall.baseline_spread is not none else "—" }})</td>
      <td>{{ "%+.3f"|format(cmp.stages.after.noise_per_clean_case.delta) if cmp.stages.after.noise_per_clean_case.delta is not none else "—" }} ({{ "%.3f"|format(cmp.stages.after.noise_per_clean_case.baseline_spread) if cmp.stages.after.noise_per_clean_case.baseline_spread is not none else "—" }})</td>
      <td>{{ cmp.incomparable_reasons|join(", ") if cmp.incomparable_reasons else "—" }}</td>
    </tr>
    {% endfor %}
  </table>
  {% endif %}
</div>
{% endif %}
{% if report.comparisons %}
<h2>Configuration Comparisons</h2>
<table>
  <tr><th>baseline</th><th>candidate</th><th>classification</th><th>regression verdict</th><th>after recall delta (spread)</th><th>after noise delta (spread)</th><th>incomparable reasons</th></tr>
  {% for cmp in report.comparisons %}
  <tr>
    <td>{{ cmp.baseline.model }}@<code>{{ cmp.baseline.prompt_sha256[:8] }}</code></td>
    <td>{{ cmp.candidate.model }}@<code>{{ cmp.candidate.prompt_sha256[:8] }}</code></td>
    <td class="cls-{{ cmp.classification }}">{{ cmp.classification }}</td>
    <td class="cls-{{ cmp.regression_verdict }}">{{ cmp.regression_verdict }}</td>
    <td>{{ "%+.3f"|format(cmp.stages.after.recall.delta) if cmp.stages.after.recall.delta is not none else "—" }} ({{ "%.3f"|format(cmp.stages.after.recall.baseline_spread) if cmp.stages.after.recall.baseline_spread is not none else "—" }})</td>
    <td>{{ "%+.3f"|format(cmp.stages.after.noise_per_clean_case.delta) if cmp.stages.after.noise_per_clean_case.delta is not none else "—" }} ({{ "%.3f"|format(cmp.stages.after.noise_per_clean_case.baseline_spread) if cmp.stages.after.noise_per_clean_case.baseline_spread is not none else "—" }})</td>
    <td>{{ cmp.incomparable_reasons|join(", ") if cmp.incomparable_reasons else "—" }}</td>
  </tr>
  {% endfor %}
</table>
{% endif %}
{% if report.runs %}
<h2>{% if report.blind_holdout %}Tuning Runs{% else %}Runs{% endif %}</h2>
<table>
  <tr><th>run_id</th><th>model</th><th>after recall</th><th>noise / clean</th><th>lost true defects</th></tr>
  {% for run in report.runs %}
  <tr>
    <td><code>{{ run.run_id }}</code></td>
    <td>{{ run.model }}</td>
    <td>{{ "%.3f"|format(run.after.recall) if run.after.recall is not none else "—" }}</td>
    <td>{{ "%.3f"|format(run.noise_per_clean_case.after) if run.noise_per_clean_case.after is not none else "—" }}</td>
    <td>{{ run.lost_true_defects|join(", ") if run.lost_true_defects else "—" }}</td>
  </tr>
  {% endfor %}
</table>
{% endif %}
{% if report.disappeared_findings.after %}
<h2>{% if report.blind_holdout %}Tuning Disappeared Findings (after){% else %}Disappeared Findings (after){% endif %}</h2>
<table>
  <tr><th>case_id</th><th>target_id</th><th>truth_class</th><th>priority</th><th>baseline repeats</th></tr>
  {% for item in report.disappeared_findings.after %}
  <tr>
    <td><code>{{ item.case_id }}</code></td>
    <td><code>{{ item.target_id }}</code></td>
    <td>{{ item.truth_class }}</td>
    <td>{{ item.priority or "—" }}</td>
    <td>{{ item.baseline_repeats }}/{{ item.baseline_total }}</td>
  </tr>
  {% endfor %}
</table>
{% endif %}
</body></html>"""


def render_report_html(report: dict[str, Any]) -> str:
    """Render a scored ``review_quality`` report to autoescaped HTML."""
    import jinja2  # type: ignore[import-untyped]

    env = jinja2.Environment(autoescape=True, undefined=jinja2.StrictUndefined)
    template = env.from_string(_HTML_TEMPLATE)
    return template.render(report=report)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "prepare", "score"):
        command = commands.add_parser(name)
        command.add_argument("--corpus", type=Path, required=True)
        if name == "prepare":
            command.add_argument("--out", type=Path, required=True)
        if name == "score":
            command.add_argument("--results", type=Path, required=True)
            command.add_argument(
                "--baseline",
                type=str,
                default=None,
                help="Baseline configuration as '<model>@<prompt_sha256>'",
            )
            command.add_argument(
                "--candidate",
                type=str,
                default=None,
                help="Candidate configuration as '<model>@<prompt_sha256>'",
            )
            command.add_argument(
                "--blind-holdout",
                action="store_true",
                help="Report only aggregate metrics for holdout cases and hide holdout case details.",
            )
            command.add_argument(
                "--min-threshold",
                type=float,
                default=DEFAULT_MIN_SHIFT_THRESHOLD,
                help="Minimum delta required alongside baseline spread for more_than_chance (default 0.05).",
            )
            command.add_argument(
                "--html-out",
                type=Path,
                default=None,
                help="Optional path to write autoescaped HTML summary report.",
            )
    args = parser.parse_args()
    try:
        corpus = load_corpus(args.corpus)
        if args.command == "prepare":
            result = prepare(corpus, args.out)
        elif args.command == "score":
            baseline_ref = _parse_config_ref(args.baseline) if args.baseline is not None else None
            candidate_ref = _parse_config_ref(args.candidate) if args.candidate is not None else None
            result = score(
                corpus,
                _read_json(args.results),
                args.results.parent,
                baseline=baseline_ref,
                candidate=candidate_ref,
                blind_holdout=bool(args.blind_holdout),
                min_threshold=float(args.min_threshold),
            )
            if args.html_out is not None:
                args.html_out.parent.mkdir(parents=True, exist_ok=True)
                args.html_out.write_text(render_report_html(result), encoding="utf-8")
        else:
            result = {"cases": len(corpus["cases"]), "corpus_sha256": digest(corpus)}
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
