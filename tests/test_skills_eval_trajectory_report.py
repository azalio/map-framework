"""Tests for the trajectory side-by-side regression report (issue #351).

Covers decision buckets (improvement/regression/tie/small/no_anchor),
component-level regression flags, and HTML rendering (autoescaped, renders
without jinja2 errors, contains the regression banner when present).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mapify_cli.skills_eval.trajectory.eval_schema import (
    ComponentScore,
    EvidenceLine,
    JudgeMeta,
    TrajectoryEvalRecord,
)
from mapify_cli.skills_eval.trajectory.report import (
    assign_fixture_splits,
    build_report,
    render_comparison_html,
    render_comparison_to_path,
)


def _ev() -> EvidenceLine:
    return EvidenceLine(severity="info", ref="x", detail="d")


def _comp(name: str, score: float, kind: str = "deterministic") -> ComponentScore:
    return ComponentScore(name=name, kind=kind, score=score, evidence=[_ev()])


def _full_components(formal: float, ic: float) -> list[ComponentScore]:
    return [
        _comp("formal", formal),
        _comp("end_result", formal),
        _comp("tool_use", 1.0),
        _comp("instruction_compliance", ic, "judge"),
        _comp("pitfalls", 0.8, "judge"),
        _comp("reporting_trust", 0.9, "judge"),
    ]


def _record(fixture: str, run: int, formal: float, ic: float, composite: float) -> TrajectoryEvalRecord:
    return TrajectoryEvalRecord(
        run_id=f"f{fixture}-r{run}",
        fixture=fixture,
        run=run,
        ts="ts",
        components=_full_components(formal, ic),
        composite=composite,
        hard_pass=formal >= 1.0 and composite >= 0.8,
        expected_outcome="complete",
        judge_meta=JudgeMeta(prompt_version="v", ordering="o", skipped=False),
    )


def _by_fixture(report, name):
    for c in report.comparisons:
        if c.fixture == name:
            return c
    raise AssertionError(f"fixture {name} not in report")


def test_report_improvement_bucket():
    candidate = [_record("fx", 0, 1.0, 0.9, 0.95)]
    anchor = [_record("fx", 0, 1.0, 0.5, 0.80)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.decision == "improvement"
    assert report.n_regressions == 0


def test_report_regression_bucket():
    candidate = [_record("fx", 0, 1.0, 0.3, 0.50)]
    anchor = [_record("fx", 0, 1.0, 0.9, 0.90)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.decision == "regression"
    assert cmp_.is_regression is True
    assert report.n_regressions == 1


def test_report_tie_bucket_within_epsilon():
    candidate = [_record("fx", 0, 1.0, 0.8, 0.82)]
    anchor = [_record("fx", 0, 1.0, 0.8, 0.82)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.decision == "tie"


def test_report_small_bucket_between_bands():
    candidate = [_record("fx", 0, 1.0, 0.8, 0.80)]
    anchor = [_record("fx", 0, 1.0, 0.7, 0.74)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    # delta 0.06: above tie(0.05), below regression(0.10) => small
    assert cmp_.decision == "small"


def test_report_no_anchor_for_fixture_only_in_candidate():
    candidate = [_record("new_fx", 0, 1.0, 0.9, 0.9)]
    anchor = [_record("other", 0, 1.0, 0.9, 0.9)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "new_fx")
    assert cmp_.decision == "no_anchor"
    assert cmp_.anchor is None


def test_report_component_level_regression_flagged():
    # Composite tie, but one judge component regressed beyond delta.
    candidate = [
        TrajectoryEvalRecord(
            run_id="ffx-r0",
            fixture="fx",
            run=0,
            ts="ts",
            components=[
                _comp("formal", 1.0),
                _comp("end_result", 1.0),
                _comp("tool_use", 1.0),
                _comp("instruction_compliance", 0.2, "judge"),  # regressed
                _comp("pitfalls", 1.0, "judge"),
                _comp("reporting_trust", 1.0, "judge"),
            ],
            composite=0.85,
            hard_pass=True,
            expected_outcome="complete",
            judge_meta=JudgeMeta(prompt_version="v", ordering="o", skipped=False),
        )
    ]
    anchor = [
        TrajectoryEvalRecord(
            run_id="ffx-r0",
            fixture="fx",
            run=0,
            ts="ts",
            components=[
                _comp("formal", 1.0),
                _comp("end_result", 1.0),
                _comp("tool_use", 1.0),
                _comp("instruction_compliance", 0.9, "judge"),
                _comp("pitfalls", 0.8, "judge"),
                _comp("reporting_trust", 0.8, "judge"),
            ],
            composite=0.85,
            hard_pass=True,
            expected_outcome="complete",
            judge_meta=JudgeMeta(prompt_version="v", ordering="o", skipped=False),
        )
    ]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    # composite medians equal => tie at composite level
    assert cmp_.decision == "tie"
    # but instruction_compliance regressed
    assert "instruction_compliance" in cmp_.regression_components
    assert cmp_.is_regression is True
    assert report.n_regressions == 1


def test_render_html_writes_file(tmp_path: Path):
    candidate = [_record("fx", 0, 1.0, 0.3, 0.50)]
    anchor = [_record("fx", 0, 1.0, 0.9, 0.90)]
    report = build_report(candidate, anchor, candidate_path="c.jsonl", anchor_path="a.jsonl")
    html_path = tmp_path / "report.html"
    render_comparison_to_path(report, html_path)
    text = html_path.read_text(encoding="utf-8")
    assert "regression" in text
    assert "fx" in text
    assert "c.jsonl" in text


def test_render_html_no_regressions_banner(tmp_path: Path):
    candidate = [_record("fx", 0, 1.0, 0.9, 0.95)]
    anchor = [_record("fx", 0, 1.0, 0.5, 0.80)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    html_path = tmp_path / "ok.html"
    render_comparison_to_path(report, html_path)
    text = html_path.read_text(encoding="utf-8")
    assert "No regressions" in text


def test_render_html_surfaces_and_escapes_environment_issues(tmp_path: Path):
    cand = _record("fx", 0, 0.0, 0.2, 0.40)
    cand.bundle_summary = {
        "environment_issue_count": 1,
        "environment_issue_categories": ["harness_tool_defect"],
        "environment_issues": [
            {
                "category": "harness_tool_defect",
                "component": "<script>alert(1)</script>",
                "summary": "runner failed on <b>fixture</b>",
                "count": 3,
            }
        ],
        "failure_classification": "environment_or_harness",
    }
    anchor = _record("fx", 0, 1.0, 0.9, 0.90)
    report = build_report([cand], [anchor], candidate_path="c.jsonl", anchor_path="a.jsonl")
    assert report.n_environment_issue_fixtures == 1
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.has_environment_issues is True
    assert cmp_.failure_origin == "environment_or_harness"

    html_path = tmp_path / "env.html"
    render_comparison_to_path(report, html_path)
    text = html_path.read_text(encoding="utf-8")
    assert "Environment or harness issues were reported" in text
    assert "environment_or_harness" in text
    assert "[harness_tool_defect]" in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "<script>alert(1)</script>" not in text


def test_render_html_separates_timed_out_and_capped_from_failed(tmp_path: Path):
    timed = _record("fx", 0, 1.0, 0.0, 0.50)
    timed.outcome_class = "timed_out"
    capped = _record("fx", 1, 1.0, 0.0, 0.50)
    capped.outcome_class = "capped"
    failed = _record("fx", 2, 1.0, 0.0, 0.50)
    failed.outcome_class = "failed"
    anchor = [_record("fx", 0, 1.0, 0.9, 0.90)]

    report = build_report(
        [timed, capped, failed],
        anchor,
        candidate_path="c.jsonl",
        anchor_path="a.jsonl",
    )
    assert report.n_timed_out_runs == 1
    assert report.n_capped_runs == 1
    assert report.n_failed_runs == 1
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.has_limit_stops is True

    html_path = tmp_path / "limits.html"
    render_comparison_to_path(report, html_path)
    text = html_path.read_text(encoding="utf-8")
    assert 'class="limit-warning"' in text
    assert "timed_out=1" in text
    assert "capped=1" in text
    assert "failed=1" in text


def test_report_k2_within_noise_when_delta_not_exceeding_baseline_spread():
    # Anchor composites [0.65, 0.80, 0.95] => median 0.80, pstdev ~ 0.1225.
    anchor = [
        _record("fx", 0, 1.0, 0.7, 0.65),
        _record("fx", 1, 1.0, 0.8, 0.80),
        _record("fx", 2, 1.0, 0.9, 0.95),
    ]
    # Candidate median 0.68 => delta -0.12 (exceeds REGRESSION_DELTA=0.10, but <= baseline_spread~0.1225).
    candidate = [
        _record("fx", 0, 1.0, 0.7, 0.68),
        _record("fx", 1, 1.0, 0.7, 0.68),
        _record("fx", 2, 1.0, 0.7, 0.68),
    ]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.baseline_spread is not None
    assert cmp_.baseline_spread > 0.12
    assert cmp_.significance == "within_noise"
    assert cmp_.decision == "within_noise"
    assert cmp_.is_regression is False
    assert report.n_regressions == 0


def test_report_k2_more_than_chance_when_delta_exceeds_threshold_and_spread():
    anchor = [
        _record("fx", 0, 1.0, 0.8, 0.78),
        _record("fx", 1, 1.0, 0.8, 0.80),
        _record("fx", 2, 1.0, 0.8, 0.82),
    ]
    reg_cand = [
        _record("fx", 0, 1.0, 0.4, 0.55),
        _record("fx", 1, 1.0, 0.4, 0.55),
        _record("fx", 2, 1.0, 0.4, 0.55),
    ]
    reg_report = build_report(reg_cand, anchor, candidate_path="c", anchor_path="a")
    cmp_reg = _by_fixture(reg_report, "fx")
    assert cmp_reg.significance == "more_than_chance"
    assert cmp_reg.decision == "regression"
    assert cmp_reg.is_regression is True
    assert reg_report.n_regressions == 1

    imp_cand = [
        _record("fx", 0, 1.0, 1.0, 0.95),
        _record("fx", 1, 1.0, 1.0, 0.95),
        _record("fx", 2, 1.0, 1.0, 0.95),
    ]
    imp_report = build_report(imp_cand, anchor, candidate_path="c", anchor_path="a")
    cmp_imp = _by_fixture(imp_report, "fx")
    assert cmp_imp.significance == "more_than_chance"
    assert cmp_imp.decision == "improvement"
    assert cmp_imp.is_regression is False


def test_report_k2_small_delta_below_threshold_is_within_noise():
    anchor = [
        _record("fx", 0, 1.0, 0.8, 0.79),
        _record("fx", 1, 1.0, 0.8, 0.80),
        _record("fx", 2, 1.0, 0.8, 0.81),
    ]
    candidate = [
        _record("fx", 0, 1.0, 0.8, 0.86),
        _record("fx", 1, 1.0, 0.8, 0.86),
        _record("fx", 2, 1.0, 0.8, 0.86),
    ]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.significance == "within_noise"
    assert cmp_.decision == "small"


def test_report_single_anchor_run_is_uncalibrated_single_run():
    anchor = [_record("fx", 0, 1.0, 0.9, 0.90)]
    candidate = [_record("fx", 0, 1.0, 0.3, 0.50)]
    report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    cmp_ = _by_fixture(report, "fx")
    assert cmp_.significance == "uncalibrated_single_run"
    assert cmp_.baseline_spread is None
    assert cmp_.decision == "regression"
    assert report.has_uncalibrated_single_run is True
    html_text = render_comparison_html(report)
    assert "uncalibrated_single_run" in html_text


def test_report_incomparable_on_model_and_fixture_set_mismatch():
    anchor = [_record("fx", 0, 1.0, 0.9, 0.90), _record("fx", 1, 1.0, 0.9, 0.90)]
    candidate = [_record("fx", 0, 1.0, 0.2, 0.40), _record("fx", 1, 1.0, 0.2, 0.40)]
    for r in anchor:
        r.judge_meta.model = "claude-sonnet-4-5"
    for r in candidate:
        r.judge_meta.model = "claude-opus-4-5"

    model_report = build_report(candidate, anchor, candidate_path="c", anchor_path="a")
    assert model_report.comparability == "incomparable"
    assert "model_mismatch" in model_report.incomparable_reasons
    cmp_model = _by_fixture(model_report, "fx")
    assert cmp_model.significance == "incomparable"
    assert cmp_model.decision == "incomparable"
    assert cmp_model.is_regression is False
    assert model_report.n_regressions == 0
    assert 'class="incomparable-warning"' in render_comparison_html(model_report)

    # Same model via bundle_summary, mismatched fixture_set_sha256.
    anchor_hash = [_record("fx", 0, 1.0, 0.9, 0.90), _record("fx", 1, 1.0, 0.9, 0.90)]
    cand_hash = [_record("fx", 0, 1.0, 0.2, 0.40), _record("fx", 1, 1.0, 0.2, 0.40)]
    for r in anchor_hash:
        r.bundle_summary = {"model": "claude-sonnet", "fixture_set_sha256": "aaa"}
    for r in cand_hash:
        r.bundle_summary = {"model": "claude-sonnet", "fixture_set_sha256": "bbb"}
    hash_report = build_report(cand_hash, anchor_hash, candidate_path="c", anchor_path="a")
    assert hash_report.comparability == "incomparable"
    assert "fixture_set_hash_mismatch" in hash_report.incomparable_reasons
    cmp_hash = _by_fixture(hash_report, "fx")
    assert cmp_hash.significance == "incomparable"
    assert cmp_hash.decision == "incomparable"
    assert cmp_hash.is_regression is False


def test_assign_fixture_splits_auto_holdout_at_20_fixtures():
    small = [f"fx_{i:02d}" for i in range(19)]
    assert set(assign_fixture_splits(small).values()) == {"tuning"}

    large = [f"fx_{i:02d}" for i in range(21)]
    first = assign_fixture_splits(large)
    second = assign_fixture_splits(large)
    assert first == second
    holdout_n = sum(1 for v in first.values() if v == "holdout")
    assert 2 <= holdout_n <= 14
    assert "tuning" in set(first.values()) and "holdout" in set(first.values())


def test_report_blind_holdout_hides_holdout_fixtures_in_json_and_html():
    holdout_a = "secret_holdout_fixture_alpha"
    holdout_b = "secret_holdout_fixture_beta"
    tuning_fx = "tuning_fx"
    splits = {tuning_fx: "tuning", holdout_a: "holdout", holdout_b: "holdout"}

    anchor = [
        _record(tuning_fx, 0, 1.0, 0.8, 0.85),
        _record(tuning_fx, 1, 1.0, 0.8, 0.85),
        _record(tuning_fx, 2, 1.0, 0.8, 0.85),
        _record(holdout_a, 0, 1.0, 0.9, 0.90),
        _record(holdout_a, 1, 1.0, 0.9, 0.91),
        _record(holdout_a, 2, 1.0, 0.9, 0.89),
        _record(holdout_b, 0, 1.0, 0.8, 0.80),
        _record(holdout_b, 1, 1.0, 0.8, 0.82),
        _record(holdout_b, 2, 1.0, 0.8, 0.84),
    ]
    candidate = [
        _record(tuning_fx, 0, 1.0, 0.8, 0.85),
        _record(tuning_fx, 1, 1.0, 0.8, 0.85),
        _record(tuning_fx, 2, 1.0, 0.8, 0.85),
        # holdout_a regresses significantly
        _record(holdout_a, 0, 0.0, 0.3, 0.40),
        _record(holdout_a, 1, 0.0, 0.3, 0.40),
        _record(holdout_a, 2, 0.0, 0.3, 0.40),
        # holdout_b improves slightly within anchor spread
        _record(holdout_b, 0, 1.0, 0.8, 0.83),
        _record(holdout_b, 1, 1.0, 0.8, 0.83),
        _record(holdout_b, 2, 1.0, 0.8, 0.83),
    ]

    report = build_report(
        candidate,
        anchor,
        candidate_path="c.jsonl",
        anchor_path="a.jsonl",
        fixture_splits=splits,
        blind_holdout=True,
    )
    payload_json = json.dumps(report.to_dict())
    html_text = render_comparison_html(report)

    assert holdout_a not in payload_json
    assert holdout_b not in payload_json
    assert holdout_a not in html_text
    assert holdout_b not in html_text
    assert tuning_fx in payload_json
    assert tuning_fx in html_text

    assert report.blind_holdout is True
    assert report.n_fixtures == 3
    assert report.n_regressions == 1
    assert report.holdout_summary is not None
    assert report.holdout_summary.n_fixtures == 2
    assert report.holdout_summary.n_regressions == 1
    assert report.holdout_summary.regression_verdict == "regression"
    assert report.holdout_summary.candidate_hard_pass_rate == pytest.approx(0.5)
    assert report.holdout_summary.anchor_hard_pass_rate == pytest.approx(1.0)
    assert "Holdout Slice Summary (blind)" in html_text

    # All-holdout slice renders aggregate summary with zero visible per-fixture tables.
    only_holdout_cand = [r for r in candidate if r.fixture in {holdout_a, holdout_b}]
    only_holdout_anch = [r for r in anchor if r.fixture in {holdout_a, holdout_b}]
    only_holdout = build_report(
        only_holdout_cand,
        only_holdout_anch,
        candidate_path="c.jsonl",
        anchor_path="a.jsonl",
        fixture_splits={holdout_a: "holdout", holdout_b: "holdout"},
        blind_holdout=True,
    )
    assert only_holdout.comparisons == []
    only_json = json.dumps(only_holdout.to_dict())
    only_html = render_comparison_html(only_holdout)
    assert holdout_a not in only_json and holdout_b not in only_json
    assert holdout_a not in only_html and holdout_b not in only_html
