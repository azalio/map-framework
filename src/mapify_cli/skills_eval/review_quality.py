"""Offline paired review evaluation with independently adjudicated before/after claims."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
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


@dataclass(frozen=True)
class _RunSummary:
    run_id: str
    stage_predictions: dict[str, set[tuple[str, str]]]
    stage_important_defects: dict[str, set[tuple[str, str]]]
    clean_fp_count: dict[str, int]
    important_clean_fp_count: dict[str, int | None]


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
    return data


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


def score(
    corpus: dict[str, Any],
    results: dict[str, Any],
    evidence_root: Path,
    *,
    baseline: tuple[str, str] | None = None,
    candidate: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Compute metrics from explicit semantic adjudication, never string-match findings."""
    _record(results, {"schema_version": int, "corpus_sha256": str, "runs": list})
    if results["schema_version"] != 1 or results["corpus_sha256"] != digest(corpus) or not results["runs"]:
        raise ValueError("missing runs or stale corpus binding")
    cases = {case["id"]: case for case in corpus["cases"]}
    truths = {(case["id"], target["id"]): target for case in cases.values() for target in case["targets"]}
    defects = {key for key, target in truths.items() if target["truth"] == "defect"}
    important_defects = {key for key in defects if truths[key]["priority"] in IMPORTANT_PRIORITIES}
    clean_cases = {
        case_id
        for case_id, case in cases.items()
        if case["targets"] and all(target["truth"] == "safe" for target in case["targets"])
    }
    output = []
    run_ids = set()
    grouped: dict[tuple[str, str], list[_RunSummary]] = {}
    for run in results["runs"]:
        _record(run, {"run_id": str, "model": str, "prompt_sha256": str, "cases": list})
        if run["run_id"] in run_ids or not re.fullmatch(r"[0-9a-f]{64}", run["prompt_sha256"]):
            raise ValueError("duplicate run or invalid prompt fingerprint")
        run_ids.add(run["run_id"])
        observed_cases = set()
        before: set[tuple[str, str]] = set()
        after: set[tuple[str, str]] = set()
        covered: set[tuple[str, str]] = set()
        verdicts: dict[tuple[str, str], str] = {}
        stage_explicit: dict[str, dict[tuple[str, str], set[bool]]] = {"before": {}, "after": {}}
        unknown = set()
        for result in run["cases"]:
            _record(result, {"case_id": str, "candidates": list, "before_report": dict, "after_report": dict})
            case_id = result["case_id"]
            if case_id in observed_cases or case_id not in cases:
                raise ValueError("duplicate or unknown case")
            observed_cases.add(case_id)
            before_path = _evidence(result["before_report"], evidence_root)
            after_path = _evidence(result["after_report"], evidence_root)
            if before_path.samefile(after_path):
                raise ValueError("before and after stages require separate raw artifacts")
            ids = set()
            for cand in result["candidates"]:
                _record(cand, {"candidate_id": str, "target_id": str, "reviewer_claimed": bool,
                               "verdict": str, "adjudication": str})
                if cand["candidate_id"] in ids or cand["verdict"] not in VERDICTS:
                    raise ValueError("duplicate candidate or invalid verdict")
                ids.add(cand["candidate_id"])
                candidate_important = _candidate_important(cand)
                key = (case_id, cand["target_id"])
                target = truths.get(key)
                # Unknown real defects must be adjudicated into the corpus before scoring.
                if target is None and not cand["target_id"].startswith("false-positive:"):
                    raise ValueError("unknown target; correct the corpus before scoring")
                if target is None and not cand["target_id"].removeprefix("false-positive:").strip():
                    raise ValueError("false-positive target needs a stable adjudicated identity")
                if key in verdicts and verdicts[key] != cand["verdict"]:
                    raise ValueError("conflicting verdicts for one adjudicated target")
                verdicts[key] = cand["verdict"]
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
        if observed_cases != set(cases):
            raise ValueError("incomplete run; missing cases are not clean reviews")
        before_true, after_true = before & defects, after & defects
        metrics: dict[str, Any] = {"run_id": run["run_id"], "model": run["model"],
                                   "prompt_sha256": run["prompt_sha256"], "known_defects": len(defects)}
        stage_predictions = {"before": before, "after": after}
        stage_important_defects: dict[str, set[tuple[str, str]]] = {}
        clean_fp_count: dict[str, int] = {}
        important_clean_fp_count: dict[str, int | None] = {}
        noise_map: dict[str, float | None] = {}
        imp_noise_map: dict[str, float | None] = {}
        imp_share_map: dict[str, float | None] = {}
        for stage in STAGES:
            predictions = stage_predictions[stage]
            true = predictions & defects
            metrics[stage] = {"true_positive": len(true), "false_positive": len(predictions - defects),
                              "precision": _ratio(len(true), len(predictions)), "recall": _ratio(len(true), len(defects))}
            stage_important_defects[stage] = {
                key for key in true if _is_important_defect(key, stage_explicit[stage].get(key), truths)
            }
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
        metrics.update(lost_true_defects=lost, loss_rate=_ratio(len(lost), len(before_true)),
                       recovered_true_defects=sorted(after_true - before_true),
                       target_coverage=_ratio(len(covered), len(truths)), missing_targets=sorted(set(truths) - covered),
                       excluded_unknown=len(unknown),
                       verdict_accuracy=_ratio(sum(verdicts[key] == EXPECTED[truths[key]["truth"]] for key in covered), len(covered)),
                       clean_case_count=len(clean_cases),
                       noise_per_clean_case=noise_map,
                       important_noise_per_clean_case=imp_noise_map,
                       important_noise_share=imp_share_map)
        metrics["recall_by_priority"] = {}
        for priority in PRIORITIES:
            selected = {key for key in defects if truths[key]["priority"] == priority}
            metrics["recall_by_priority"][priority] = {
                "before": _ratio(len(before_true & selected), len(selected)),
                "after": _ratio(len(after_true & selected), len(selected))}
        output.append(metrics)
        config_key = (run["model"], run["prompt_sha256"])
        grouped.setdefault(config_key, []).append(
            _RunSummary(
                run_id=run["run_id"],
                stage_predictions=stage_predictions,
                stage_important_defects=stage_important_defects,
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

    pairs = _select_comparison_pairs(list(grouped), baseline, candidate)
    disappeared_findings: dict[str, list[dict[str, Any]]] = {"before": [], "after": []}
    for base_key, cand_key in pairs:
        base_total = len(grouped[base_key])
        base_threshold = (base_total // 2) + 1
        cand_total = len(grouped[cand_key])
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

    return {
        "schema_version": 1,
        "corpus_sha256": digest(corpus),
        "runs": output,
        "configurations": configurations,
        "disappeared_findings": disappeared_findings,
        "limitations": "Manual semantic adjudication; synthetic pairs and correlated repeats do not prove general review quality.",
    }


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
            )
        else:
            result = {"cases": len(corpus["cases"]), "corpus_sha256": digest(corpus)}
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
