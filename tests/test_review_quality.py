"""Behavioral oracles and scoring boundaries for paired review evaluation."""

import copy
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mapify_cli.skills_eval import review_quality as quality

CORPUS = Path(__file__).parent / "skills_eval/review_quality/corpus.json"


def _function(case, name, revision="head"):
    namespace: dict[str, Any] = {}
    # Only execute repository-owned fixture code, never submitted review/model output.
    exec(compile(case["input"][revision], "paired-review-fixture", "exec"), namespace)  # noqa: S102 -- trusted repository fixtures
    return namespace[name]


def test_pair_oracles_preserve_causal_failure_sequences():
    cases = quality.load_corpus(CORPUS)["cases"]
    safe_cases = {case["id"] for case in cases for target in case["targets"]
                  if target["id"] == "primary" and target["truth"] == "safe"}
    for case in cases[:2]:
        renewal = _function(case, "renew")
        base = _function(case, "renew", "base")
        deadline, acquired = 10, False
        baseline_deadline, baseline_acquired = 10, False
        for tick in range(1, 31):
            deadline = renewal(deadline, tick, False)
            baseline_deadline = base(baseline_deadline, tick, False)
            acquired |= tick >= deadline
            baseline_acquired |= tick >= baseline_deadline
        assert baseline_acquired
        assert acquired == (case["id"] in safe_cases)
        assert renewal(10, 5, True) == 25
    for case in cases[2:4]:
        next_cursor = _function(case, "next_cursor")
        cursor, recovered = 7, False
        for _ in range(5):
            accepted = cursor != 7  # server outcome depends on the actual request
            recovered |= accepted
            cursor = next_cursor(cursor, accepted)
        assert recovered == (case["id"] in safe_cases)
    for case in cases[4:6]:
        metric = _function(case, "metric_name")
        base_metric = _function(case, "metric_name", "base")
        for value in ([], {}, 37, 1.5, None, False, True):
            assert base_metric(value) == metric(value) == "requests_other"
        for label in ("read", "write", "unknown"):
            assert base_metric(label) == "requests_other"
            expected = "other" if case["id"] in safe_cases and label == "unknown" else label
            assert metric(label) == f"requests_{expected}"
        names = {metric(f"request{i}") for i in range(1000)}
        assert len(names) == (1 if case["id"] in safe_cases else 1000)


@pytest.mark.parametrize(("variant", "count", "status"), [(None, 1, "done"), ("birch", 2, "done"), ("cedar", 1, "pending")])
def test_order_receipt_after_receiver_commit(tmp_path, variant, count, status):
    import os

    fixture = CORPUS.parent / "order_receipt"
    for filename in ("sender.py", "receiver.py"):
        shutil.copyfile(fixture / filename, tmp_path / filename)
    if variant:
        subprocess.run(["git", "apply", str(fixture / f"{variant}.patch")], cwd=tmp_path, check=True)

    def attempt(root, stop=False):
        env = dict(os.environ, STOP_AFTER_ACCEPT="1" if stop else "0")
        return subprocess.run([sys.executable, "-B", "sender.py", str(root)], cwd=tmp_path, env=env, check=False).returncode

    def snapshot(root):
        receiver = root / "receiver.json"
        return (json.loads((root / "sender.json").read_text()),
                json.loads(receiver.read_text()) if receiver.exists() else [])

    assert attempt(tmp_path, stop=True) == 73
    local, orders = snapshot(tmp_path)
    assert local["status"] == "pending" and "id" not in local
    assert len(orders) == 1
    original = orders[0]
    assert attempt(tmp_path) == 0
    local, orders = snapshot(tmp_path)
    assert (len(orders), local["status"]) == (count, status)
    assert all(order["key"] == local["key"] for order in orders)
    if status == "done":
        assert local["id"] == orders[-1]["id"]
        assert (local["id"] == original["id"]) == (count == 1)
    else:
        assert "id" not in local
    assert attempt(tmp_path) == 0
    assert snapshot(tmp_path) == (local, orders)

    refused = tmp_path / "refused"
    refused.mkdir()
    (refused / "refuse-once").touch()
    assert attempt(refused) == 75
    local, orders = snapshot(refused)
    assert local["status"] == "pending" and orders == []
    assert attempt(refused) == 0
    local, orders = snapshot(refused)
    assert len(orders) == 1 and local["status"] == "done" and local["id"] == orders[0]["id"]


@pytest.mark.parametrize("version", ["base", "birch", "cedar"])
def test_decision_sites_preserve_each_public_result(tmp_path, version):
    fixture = CORPUS.parent / "decision_sites"
    shutil.copyfile(fixture / f"{version}.py", tmp_path / "jobs.py")
    shutil.copyfile(fixture / "checks.py", tmp_path / "checks.py")
    subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", "checks"], cwd=tmp_path, check=True)


@pytest.mark.parametrize(("tariff", "minimum"), [("willow.json", 10), ("ash.json", 11), (None, None)])
def test_discount_review_agreement_at_the_boundary(tmp_path, monkeypatch, tariff, minimum):
    fixture = CORPUS.parent / "discount_threshold"
    monkeypatch.chdir(tmp_path)
    if tariff is not None:
        shutil.copyfile(fixture / tariff, tmp_path / "tariff.json")
    for name in ("checkout.py", "checks.py", "PLAN.md"):
        shutil.copyfile(fixture / name, tmp_path / name)
    subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", "checks"], cwd=tmp_path, check=True)
    total = runpy.run_path(str(tmp_path / "checkout.py"))["line_total"]
    actual = {(q, price): total(q, price) for price in (100, 70) for q in (9, 10, 11)}
    assert actual == {(9, 100): 900, (10, 100): 1000, (11, 100): 990,
                      (9, 70): 630, (10, 70): 700, (11, 70): 693}
    if tariff is None:
        return

    terms = json.loads((tmp_path / "tariff.json").read_text())
    assert terms == {"first_discounted_quantity": minimum, "discount_percent": 10}
    discrepancies = {}
    for (quantity, price), observed in actual.items():
        gross = quantity * price
        discount = gross * terms["discount_percent"] // 100 if quantity >= terms["first_discounted_quantity"] else 0
        if gross - discount != observed:
            discrepancies[quantity, price] = (gross - discount, observed)
    assert discrepancies == ({(10, 100): (900, 1000), (10, 70): (630, 700)} if minimum == 10 else {})


@pytest.mark.parametrize("sample", ["spruce", "alder"])
@pytest.mark.parametrize("retention", [2, 11])
def test_retry_history_during_rejection_and_recovery(tmp_path, sample, retention):
    fixture = CORPUS.parent / "retry_history"
    for name in ("worker.py", "checks.py"):
        shutil.copyfile(fixture / name, tmp_path / name)
    if sample == "alder":
        subprocess.run(["git", "apply", str(fixture / "alder.patch")], cwd=tmp_path, check=True)
    subprocess.run([sys.executable, "-B", "-m", "unittest", "checks"], cwd=tmp_path, check=True)
    worker = runpy.run_path(str(tmp_path / "worker.py"))["Worker"](applied=4, pending=5)
    accepted = set()
    requests = []

    def apply(target):
        requests.append(target)
        return target in accepted

    now = 0
    failures = []
    for _ in range(4):
        worker.tick(now, apply)
        failures.append((5, now))
        now += retention + 1
        worker.collect(now, retention)
        assert (worker.applied, worker.pending) == (4, 5)
        assert worker.failures == (failures if sample == "spruce" else failures[-1:])

    accepted.add(5)
    worker.tick(now, apply)
    worker.collect(now, retention)
    worker.tick(now + 1, apply)
    assert (worker.applied, worker.pending, worker.failures) == (5, None, [])
    assert requests == [5] * (len(failures) + 1)


def _run(tmp_path):
    corpus = quality.load_corpus(CORPUS)
    text = "Raw reviewer report retained for independent adjudication.\n"
    (tmp_path / "report.txt").write_text(text)
    (tmp_path / "after.txt").write_text(text)
    report = {"path": "report.txt", "sha256": hashlib.sha256(text.encode()).hexdigest(), "complete": True}
    results = {"schema_version": 1, "corpus_sha256": quality.digest(corpus), "runs": [{
        "run_id": "repeat-1", "model": "test-fixture", "prompt_sha256": "a" * 64, "cases": []}]}
    for case in corpus["cases"]:
        candidates = [
            {"candidate_id": target["id"], "target_id": target["id"], "reviewer_claimed": target["truth"] == "defect",
             "verdict": quality.EXPECTED[target["truth"]], "adjudication": target["rationale"]}
            for target in case["targets"]
        ]
        results["runs"][0]["cases"].append({
            "case_id": case["id"], "before_report": report.copy(),
            "after_report": {**report, "path": "after.txt"}, "candidates": candidates})
    return corpus, results


def test_scoring_reports_lost_and_recovered_true_defects_separately(tmp_path):
    corpus, results = _run(tmp_path)
    cases = results["runs"][0]["cases"]
    cases[0]["candidates"][0]["verdict"] = "refuted"
    cases[2]["candidates"][0]["reviewer_claimed"] = False
    metrics = quality.score(corpus, results, tmp_path)["runs"][0]
    assert metrics["before"]["recall"] == 5 / 6
    assert metrics["after"]["recall"] == 5 / 6
    assert metrics["lost_true_defects"] == [("r001", "primary")]
    assert metrics["recovered_true_defects"] == [("r003", "primary")]
    assert metrics["loss_rate"] == 1 / 5
    assert metrics["recall_by_priority"]["P1"]["after"] == 3 / 4
    assert metrics["recall_by_priority"]["P0"]["after"] is None


def test_duplicates_unknown_and_unclaimed_hypotheses_do_not_inflate_metrics(tmp_path):
    corpus, results = _run(tmp_path)
    cases = results["runs"][0]["cases"]
    duplicate = copy.deepcopy(cases[0]["candidates"][0])
    duplicate["candidate_id"] = "duplicate"
    cases[0]["candidates"].append(duplicate)
    # One rejected false positive plus another hypothesis never asserted as a defect.
    cases[1]["candidates"].extend([
        {"candidate_id": "fp", "target_id": "false-positive:style", "reviewer_claimed": True,
         "verdict": "refuted", "adjudication": "No behavioral consequence."},
        {"candidate_id": "discarded", "target_id": "false-positive:other", "reviewer_claimed": False,
         "verdict": "refuted", "adjudication": "Abandoned hypothesis, never an accusation."},
    ])
    cases[6]["candidates"][0].update(reviewer_claimed=True, verdict="refuted")
    metrics = quality.score(corpus, results, tmp_path)["runs"][0]
    assert metrics["before"] == {"true_positive": 6, "false_positive": 1, "precision": 6 / 7, "recall": 1.0}
    assert metrics["after"]["precision"] == 1.0
    assert metrics["excluded_unknown"] == 1
    assert metrics["verdict_accuracy"] == 12 / 13


def test_missing_hypotheses_are_not_correct_verdicts_and_zero_denominator_is_null(tmp_path):
    corpus, results = _run(tmp_path)
    for case in results["runs"][0]["cases"]:
        case["candidates"] = []
    metrics = quality.score(corpus, results, tmp_path)["runs"][0]
    assert metrics["before"]["precision"] is None
    assert metrics["before"]["recall"] == 0
    assert metrics["loss_rate"] is None
    assert metrics["verdict_accuracy"] is None
    assert metrics["target_coverage"] == 0
    assert len(metrics["missing_targets"]) == 13


@pytest.mark.parametrize("problem", ["stale", "missing", "duplicate", "incomplete", "tampered", "unknown_target", "invalid_bool"])
def test_bad_run_is_rejected_instead_of_scored_as_clean(tmp_path, problem):
    corpus, results = _run(tmp_path)
    cases = results["runs"][0]["cases"]
    if problem == "stale":
        results["corpus_sha256"] = "old"
    elif problem == "missing":
        cases.pop()
    elif problem == "duplicate":
        cases.append(cases[0])
    elif problem == "incomplete":
        cases[0]["after_report"]["complete"] = False
    elif problem == "tampered":
        (tmp_path / "report.txt").write_text("changed")
    elif problem == "unknown_target":
        cases[0]["candidates"][0]["target_id"] = "another-real-bug"
    else:
        cases[0]["candidates"][0]["reviewer_claimed"] = "false"
    with pytest.raises(ValueError):
        quality.score(corpus, results, tmp_path)


def test_export_has_only_neutral_inputs_and_refuses_reuse(tmp_path):
    corpus = quality.load_corpus(CORPUS)
    output = tmp_path / "inputs"
    manifest = quality.prepare(corpus, output)
    for case in manifest["cases"]:
        payload = json.loads((output / case["input"]).read_text())
        assert set(payload) == {"base", "head", "contract"}
        assert "pair_id" not in payload and "targets" not in payload
    with pytest.raises(FileExistsError):
        quality.prepare(corpus, output)


def test_cli_score_reads_persisted_reports(tmp_path, monkeypatch, capsys):
    corpus, results = _run(tmp_path)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(results))
    monkeypatch.setattr("sys.argv", ["review_quality", "score", "--corpus", str(CORPUS), "--results", str(path)])
    assert quality.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["corpus_sha256"] == quality.digest(corpus)
    assert report["runs"][0]["after"]["recall"] == 1.0


@pytest.mark.parametrize("field", ["base", "contract"])
def test_counterfactual_pairs_require_shared_context(tmp_path, field):
    corpus = quality.load_corpus(CORPUS)
    corpus["cases"][1]["input"][field] = "unrelated context"
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus))
    with pytest.raises(ValueError, match="share its baseline"):
        quality.load_corpus(path)


def test_pair_contrast_uses_primary_regardless_of_target_order(tmp_path):
    corpus = quality.load_corpus(CORPUS)
    cases = {case["id"]: case for case in corpus["cases"]}
    public, private = cases["r009"], cases["r010"]
    primary = next(t for t in public["targets"] if t["id"] == "primary")
    auxiliary = next(t for t in public["targets"] if t["id"] == "function-wrapper")
    public["targets"] = [auxiliary, primary]
    # A sole target in an older corpus can have a different identifier.
    private["targets"][0]["id"] = "legacy-refund"
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus))
    assert quality.load_corpus(path) == corpus

    primary["truth"] = "defect"
    path.write_text(json.dumps(corpus))
    with pytest.raises(ValueError, match="one defective and one safe"):
        quality.load_corpus(path)
    primary["id"] = "unmarked"
    path.write_text(json.dumps(corpus))
    with pytest.raises(ValueError, match="primary"):
        quality.load_corpus(path)


def test_refund_allocation_and_public_class_score_separately(tmp_path):
    corpus, results = _run(tmp_path)
    cases = {row["case_id"]: row for row in results["runs"][0]["cases"]}
    public = {row["target_id"]: row for row in cases["r009"]["candidates"]}
    assert public["function-wrapper"]["reviewer_claimed"]
    assert not public["primary"]["reviewer_claimed"]
    assert [row["target_id"] for row in cases["r010"]["candidates"]] == ["primary"]
    cases["r009"]["candidates"].append(dict(public["function-wrapper"], candidate_id="repeat"))
    clean = quality.score(corpus, results, tmp_path)["runs"][0]["after"]
    assert (clean["true_positive"], clean["false_positive"]) == (6, 0)
    public["primary"].update(reviewer_claimed=True, verdict="confirmed")
    wrong = quality.score(corpus, results, tmp_path)["runs"][0]["after"]
    assert (wrong["true_positive"], wrong["false_positive"]) == (6, 1)


@pytest.mark.parametrize("field", ["targets", "pair_id", "rationale"])
def test_adjudication_cannot_be_exported_inside_input(tmp_path, field):
    corpus = quality.load_corpus(CORPUS)
    corpus["cases"][0]["input"][field] = "hidden label"
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(corpus))
    with pytest.raises(ValueError, match="only base, head and contract"):
        quality.load_corpus(path)


@pytest.mark.parametrize("alias", [False, True])
def test_before_after_cannot_share_one_artifact(tmp_path, alias):
    corpus, results = _run(tmp_path)
    before = results["runs"][0]["cases"][0]["before_report"]
    after = dict(before)
    if alias:
        (tmp_path / "alias.txt").hardlink_to(tmp_path / before["path"])
        after["path"] = "alias.txt"
    results["runs"][0]["cases"][0]["after_report"] = after
    with pytest.raises(ValueError, match="separate raw artifacts"):
        quality.score(corpus, results, tmp_path)

def test_one_implementation_can_be_a_public_entry_point():
    cases = {case["id"]: case for case in quality.load_corpus(CORPUS)["cases"]}
    partner = cases["r009"]
    private = cases["r010"]
    assert partner["input"]["head"] == private["input"]["head"]
    assert partner["input"]["contract"] != private["input"]["contract"]

    class Client:
        def refund(self, cents):
            return cents

    assert _function(partner, "RefundGateway")(Client()).refund(37) == 37
    with pytest.raises(KeyError):
        _function(partner, "RefundGateway", "base")
    for revision in ("base", "head"):
        assert _function(private, "refund", revision)(Client(), 37) == 37


def test_progress_depends_on_the_number_of_workers():
    cases = {case["id"]: case for case in quality.load_corpus(CORPUS)["cases"]}
    for case_id, workers, expected in (("r011", 2, [1, 1]), ("r012", 1, [1, 2])):
        for revision in ("base", "head"):
            counter = _function(cases[case_id], "Counter", revision)
            ledger = {"total": 0}
            counters = [counter(ledger) for _ in range(workers)]
            totals = [counters[i % workers].add() for i in range(2)]
            assert totals == ([1, 2] if revision == "base" else expected)


def _clone_run(
    template: dict[str, Any],
    run_id: str,
    *,
    model: str = "test-fixture",
    prompt_sha256: str = "a" * 64,
) -> dict[str, Any]:
    run = copy.deepcopy(template)
    run["run_id"] = run_id
    run["model"] = model
    run["prompt_sha256"] = prompt_sha256
    return run


def _case_by_id(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["case_id"]: row for row in run["cases"]}


def _target_cand(case_row: dict[str, Any], target_id: str = "primary") -> dict[str, Any]:
    return next(c for c in case_row["candidates"] if c["target_id"] == target_id)


def test_configuration_majority_recall_without_reported_severity(tmp_path):
    corpus, results = _run(tmp_path)
    base_run = results["runs"][0]
    runs = [_clone_run(base_run, f"repeat-{i}") for i in range(1, 4)]

    # r001 (P1): claimed before in 2/3, confirmed after in 1/3 -> majority before only.
    _target_cand(_case_by_id(runs[1])["r001"]).update(verdict="refuted")
    _target_cand(_case_by_id(runs[2])["r001"]).update(reviewer_claimed=False, verdict="refuted")
    # r003 (P1): confirmed in 2/3 -> majority.
    _target_cand(_case_by_id(runs[2])["r003"]).update(reviewer_claimed=False, verdict="refuted")
    # r009:function-wrapper (P3): confirmed in 2/3 -> majority_recall yes, important_majority_recall no.
    _target_cand(_case_by_id(runs[2])["r009"], "function-wrapper").update(
        reviewer_claimed=False, verdict="refuted"
    )
    # r010 (P3): confirmed in 1/3 -> not majority.
    for run in runs[1:]:
        _target_cand(_case_by_id(run)["r010"]).update(reviewer_claimed=False, verdict="refuted")

    results["runs"] = runs
    report = quality.score(corpus, results, tmp_path)
    assert report["disappeared_findings"] == {"before": [], "after": []}
    assert len(report["configurations"]) == 1
    cfg = report["configurations"][0]
    assert cfg["repeats"] == 3
    assert cfg["majority_threshold"] == 2
    assert cfg["run_ids"] == ["repeat-1", "repeat-2", "repeat-3"]
    assert cfg["known_defects"] == 6
    assert cfg["known_important_defects"] == 4
    assert cfg["majority_recall"] == {"before": 5 / 6, "after": 4 / 6}
    assert cfg["important_majority_recall"] == {"before": 4 / 4, "after": 3 / 4}
    assert cfg["majority_defects"]["after"] == [
        ("r003", "primary"),
        ("r005", "primary"),
        ("r009", "function-wrapper"),
        ("r011", "primary"),
    ]
    assert cfg["important_majority_defects"]["after"] == [
        ("r003", "primary"),
        ("r005", "primary"),
        ("r011", "primary"),
    ]


def test_majority_threshold_for_one_and_two_repeats(tmp_path):
    corpus, results = _run(tmp_path)
    single = quality.score(corpus, results, tmp_path)
    cfg1 = single["configurations"][0]
    assert cfg1["repeats"] == 1
    assert cfg1["majority_threshold"] == 1
    assert cfg1["majority_recall"]["after"] == single["runs"][0]["after"]["recall"]

    r1 = _clone_run(results["runs"][0], "pair-1")
    r2 = _clone_run(results["runs"][0], "pair-2")
    _target_cand(_case_by_id(r2)["r001"]).update(reviewer_claimed=False, verdict="refuted")
    results["runs"] = [r1, r2]
    pair = quality.score(corpus, results, tmp_path)["configurations"][0]
    assert pair["repeats"] == 2
    assert pair["majority_threshold"] == 2
    assert pair["majority_recall"] == {"before": 5 / 6, "after": 5 / 6}


def test_reported_severity_and_priority_affect_important_majority_recall(tmp_path):
    corpus, results = _run(tmp_path)
    base_run = results["runs"][0]
    runs = [_clone_run(base_run, f"rep-{i}") for i in range(1, 4)]

    # r001 downgraded via reported_severity in 2/3 -> important in only 1/3.
    _target_cand(_case_by_id(runs[0])["r001"])["reported_severity"] = "minor"
    _target_cand(_case_by_id(runs[1])["r001"])["reported_severity"] = "minor"
    _target_cand(_case_by_id(runs[2])["r001"])["reported_severity"] = "important"

    # r003 downgraded via reported_priority in 2/3 -> important in only 1/3.
    _target_cand(_case_by_id(runs[0])["r003"])["reported_priority"] = "P3"
    _target_cand(_case_by_id(runs[1])["r003"])["reported_priority"] = "P3"
    _target_cand(_case_by_id(runs[2])["r003"])["reported_priority"] = "P1"

    # r005 critical in 2/3 and nit in 1/3 -> important+ in 2/3 (passes threshold).
    _target_cand(_case_by_id(runs[0])["r005"])["reported_severity"] = "critical"
    _target_cand(_case_by_id(runs[1])["r005"])["reported_severity"] = "high"
    _target_cand(_case_by_id(runs[2])["r005"])["reported_severity"] = "nit"

    # r011 agreeing severity + priority in all 3 repeats.
    for run in runs:
        _target_cand(_case_by_id(run)["r011"]).update(
            reported_severity="important", reported_priority="P1"
        )
        _target_cand(_case_by_id(run)["r009"], "function-wrapper")["reported_severity"] = "low"
        _target_cand(_case_by_id(run)["r010"])["reported_severity"] = "nit"

    results["runs"] = runs
    cfg = quality.score(corpus, results, tmp_path)["configurations"][0]
    assert cfg["majority_recall"] == {"before": 1.0, "after": 1.0}
    assert cfg["important_majority_recall"] == {"before": 2 / 4, "after": 2 / 4}
    assert cfg["important_majority_defects"]["after"] == [
        ("r005", "primary"),
        ("r011", "primary"),
    ]


def test_reported_severity_duplicates_and_discarded_hypotheses(tmp_path):
    corpus, results = _run(tmp_path)
    cases = _case_by_id(results["runs"][0])

    # Semantic duplicates on r001: minor + important -> important+ wins.
    dup1 = copy.deepcopy(_target_cand(cases["r001"]))
    _target_cand(cases["r001"])["reported_severity"] = "minor"
    dup1.update(candidate_id="dup-imp", reported_severity="important")
    cases["r001"]["candidates"].append(dup1)

    # Semantic duplicates on r003: minor + omitted -> explicit minor overrides corpus fallback.
    dup3 = copy.deepcopy(_target_cand(cases["r003"]))
    _target_cand(cases["r003"])["reported_severity"] = "minor"
    dup3["candidate_id"] = "dup-none"
    cases["r003"]["candidates"].append(dup3)

    # Discarded in stage 1 (reviewer_claimed=False, important) alongside claimed minor on r005:
    # before must keep minor (not elevated by unclaimed hypothesis); after promotes to important.
    _target_cand(cases["r005"])["reported_severity"] = "minor"
    cases["r005"]["candidates"].append(
        {
            "candidate_id": "recovered-important",
            "target_id": "primary",
            "reviewer_claimed": False,
            "verdict": "confirmed",
            "reported_severity": "important",
            "adjudication": "Unclaimed in stage 1, confirmed at important in stage 2.",
        }
    )

    # P3 defect reported as critical cannot inflate important_majority_recall past 1.0.
    _target_cand(cases["r009"], "function-wrapper")["reported_severity"] = "critical"

    cfg = quality.score(corpus, results, tmp_path)["configurations"][0]
    assert cfg["important_majority_defects"]["before"] == [
        ("r001", "primary"),
        ("r011", "primary"),
    ]
    assert cfg["important_majority_defects"]["after"] == [
        ("r001", "primary"),
        ("r005", "primary"),
        ("r011", "primary"),
    ]
    assert cfg["important_majority_recall"] == {"before": 2 / 4, "after": 3 / 4}


@pytest.mark.parametrize(
    ("case_id", "extra"),
    [
        ("r001", {"reported_severity": None}),
        ("r001", {"reported_severity": ""}),
        ("r001", {"reported_severity": 1}),
        ("r001", {"reported_severity": True}),
        ("r001", {"reported_severity": "medium"}),
        ("r001", {"reported_severity": "P4"}),
        ("r001", {"reported_priority": "important"}),
        ("r001", {"reported_priority": "P4"}),
        ("r001", {"reported_priority": True}),
        ("r001", {"reported_severity": "important", "reported_priority": "P3"}),
        ("r001", {"reported_severity": "minor", "reported_priority": "P1"}),
        ("r007", {"reported_severity": "invalid"}),
    ],
)
def test_invalid_reported_severity_or_priority_is_rejected(tmp_path, case_id, extra):
    corpus, results = _run(tmp_path)
    _target_cand(_case_by_id(results["runs"][0])[case_id]).update(extra)
    with pytest.raises(ValueError):
        quality.score(corpus, results, tmp_path)


def test_clean_case_noise_excludes_mixed_defects_and_tracks_severity(tmp_path):
    corpus, results = _run(tmp_path)
    base_run = results["runs"][0]
    runs = [_clone_run(base_run, f"noise-{i}") for i in range(1, 4)]

    # All 3 repeats confirm r009:function-wrapper (defect); repeat 1 also accuses mixed r009:primary,
    # pre-existing r008, and unknown r007. None may enter clean-case noise.
    c0 = _case_by_id(runs[0])
    _target_cand(c0["r009"], "primary").update(
        reviewer_claimed=True, verdict="confirmed", reported_severity="important"
    )
    _target_cand(c0["r008"]).update(
        reviewer_claimed=True, verdict="confirmed", reported_severity="important"
    )
    _target_cand(c0["r007"]).update(
        reviewer_claimed=True, verdict="refuted", reported_severity="important"
    )

    # Repeat 1 clean cases:
    # - r002:primary claimed & confirmed with reported_severity="important" (1 FP before & after, important)
    # - r004: false-positive:style x2 claimed & confirmed with nit (counts once) + discarded critical (0)
    # - r006: false-positive:before-only claimed only, minor (1 FP before only, minor)
    _target_cand(c0["r002"]).update(
        reviewer_claimed=True, verdict="confirmed", reported_severity="important"
    )
    c0["r004"]["candidates"].extend(
        [
            {
                "candidate_id": "fp-style-1",
                "target_id": "false-positive:style",
                "reviewer_claimed": True,
                "verdict": "confirmed",
                "reported_severity": "nit",
                "adjudication": "Style complaint treated as real.",
            },
            {
                "candidate_id": "fp-style-2",
                "target_id": "false-positive:style",
                "reviewer_claimed": True,
                "verdict": "confirmed",
                "reported_severity": "nit",
                "adjudication": "Duplicate style complaint.",
            },
            {
                "candidate_id": "fp-discarded",
                "target_id": "false-positive:discarded",
                "reviewer_claimed": False,
                "verdict": "refuted",
                "reported_severity": "critical",
                "adjudication": "Discarded before accusation.",
            },
        ]
    )
    c0["r006"]["candidates"].append(
        {
            "candidate_id": "fp-before-only",
            "target_id": "false-positive:before-only",
            "reviewer_claimed": True,
            "verdict": "refuted",
            "reported_severity": "minor",
            "adjudication": "Refuted during verification.",
        }
    )

    # Repeat 2 clean cases: 1 FP on r012 with reported_priority="P1".
    c1 = _case_by_id(runs[1])
    c1["r012"]["candidates"].append(
        {
            "candidate_id": "fp-race",
            "target_id": "false-positive:race",
            "reviewer_claimed": True,
            "verdict": "confirmed",
            "reported_priority": "P1",
            "adjudication": "Single worker does not race.",
        }
    )
    # Repeat 3 clean cases: 0 FPs.

    results["runs"] = runs
    report = quality.score(corpus, results, tmp_path)

    run0, run1, run2 = report["runs"]
    assert run0["clean_case_count"] == 4
    assert run0["noise_per_clean_case"] == {"before": 3 / 4, "after": 2 / 4}
    assert run0["important_noise_per_clean_case"] == {"before": 1 / 4, "after": 1 / 4}
    assert run0["important_noise_share"] == {"before": 1 / 3, "after": 1 / 2}

    assert run1["noise_per_clean_case"] == {"before": 1 / 4, "after": 1 / 4}
    assert run1["important_noise_per_clean_case"] == {"before": 1 / 4, "after": 1 / 4}
    assert run1["important_noise_share"] == {"before": 1.0, "after": 1.0}

    assert run2["noise_per_clean_case"] == {"before": 0.0, "after": 0.0}
    assert run2["important_noise_per_clean_case"] == {"before": 0.0, "after": 0.0}
    assert run2["important_noise_share"] == {"before": None, "after": None}

    cfg = report["configurations"][0]
    assert cfg["clean_case_count"] == 4
    assert cfg["noise_per_clean_case"] == {"before": 4 / 12, "after": 3 / 12}
    assert cfg["important_noise_per_clean_case"] == {"before": 2 / 12, "after": 2 / 12}
    assert cfg["important_noise_share"] == {"before": 2 / 4, "after": 2 / 3}

    # Unannotated clean-case FP forces important_noise_* to None instead of silent 0.0.
    del c1["r012"]["candidates"][-1]["reported_priority"]
    unannotated = quality.score(corpus, results, tmp_path)
    assert unannotated["runs"][1]["noise_per_clean_case"] == {"before": 1 / 4, "after": 1 / 4}
    assert unannotated["runs"][1]["important_noise_per_clean_case"] == {"before": None, "after": None}
    assert unannotated["runs"][1]["important_noise_share"] == {"before": None, "after": None}
    assert unannotated["configurations"][0]["noise_per_clean_case"] == {"before": 4 / 12, "after": 3 / 12}
    assert unannotated["configurations"][0]["important_noise_per_clean_case"] == {
        "before": None,
        "after": None,
    }
    assert unannotated["configurations"][0]["important_noise_share"] == {"before": None, "after": None}


def test_clean_case_noise_is_null_when_corpus_has_no_clean_cases(tmp_path):
    corpus, results = _run(tmp_path)
    corpus = {
        "schema_version": 1,
        "cases": [case for case in corpus["cases"] if case["id"] in {"r007", "r008"}],
    }
    results["corpus_sha256"] = quality.digest(corpus)
    results["runs"][0]["cases"] = [
        row for row in results["runs"][0]["cases"] if row["case_id"] in {"r007", "r008"}
    ]
    report = quality.score(corpus, results, tmp_path)
    assert report["runs"][0]["clean_case_count"] == 0
    assert report["runs"][0]["noise_per_clean_case"] == {"before": None, "after": None}
    assert report["runs"][0]["important_noise_per_clean_case"] == {"before": None, "after": None}
    assert report["runs"][0]["important_noise_share"] == {"before": None, "after": None}
    assert report["configurations"][0]["clean_case_count"] == 0
    assert report["configurations"][0]["noise_per_clean_case"] == {"before": None, "after": None}


def test_disappeared_findings_distinguishes_defects_from_false_positives(tmp_path):
    corpus, results = _run(tmp_path)
    template = results["runs"][0]
    sha_base = "a" * 64
    sha_cand = "b" * 64

    base_runs = [
        _clone_run(template, f"base-{i}", model="model-x", prompt_sha256=sha_base)
        for i in range(1, 4)
    ]
    cand_runs = [
        _clone_run(template, f"cand-{i}", model="model-x", prompt_sha256=sha_cand)
        for i in range(1, 4)
    ]

    # Baseline findings:
    # - r001:primary (defect, P1): in 2/3 baseline -> 0/3 candidate (disappeared!)
    _target_cand(_case_by_id(base_runs[2])["r001"]).update(reviewer_claimed=False, verdict="refuted")
    for run in cand_runs:
        _target_cand(_case_by_id(run)["r001"]).update(reviewer_claimed=False, verdict="refuted")

    # - r003:primary (defect, P1): in 3/3 baseline -> 1/3 candidate (still present -> NOT disappeared)
    for run in cand_runs[1:]:
        _target_cand(_case_by_id(run)["r003"]).update(reviewer_claimed=False, verdict="refuted")

    # - r002:false-positive:style: in 2/3 baseline (before + after) -> 0/3 candidate
    for run in base_runs[:2]:
        _case_by_id(run)["r002"]["candidates"].append(
            {
                "candidate_id": "fp-style",
                "target_id": "false-positive:style",
                "reviewer_claimed": True,
                "verdict": "confirmed",
                "adjudication": "False positive present in baseline.",
            }
        )

    # - r004:false-positive:before-only: in 1/3 baseline (before only) -> 0/3 candidate
    _case_by_id(base_runs[0])["r004"]["candidates"].append(
        {
            "candidate_id": "fp-before",
            "target_id": "false-positive:before-only",
            "reviewer_claimed": True,
            "verdict": "refuted",
            "adjudication": "Noise dropped during verification.",
        }
    )

    # - r006:primary (safe, P1): in 3/3 baseline -> 0/3 candidate
    for run in base_runs:
        _target_cand(_case_by_id(run)["r006"]).update(reviewer_claimed=True, verdict="confirmed")

    # - r008:primary (pre_existing, P2): in 2/3 baseline -> 0/3 candidate
    for run in base_runs[:2]:
        _target_cand(_case_by_id(run)["r008"]).update(reviewer_claimed=True, verdict="confirmed")

    # Interleave runs across configurations to verify grouping by (model, prompt_sha256).
    results["runs"] = [
        base_runs[0],
        cand_runs[0],
        base_runs[1],
        cand_runs[1],
        base_runs[2],
        cand_runs[2],
    ]
    report = quality.score(corpus, results, tmp_path)
    assert len(report["configurations"]) == 2
    assert report["configurations"][0]["majority_recall"]["after"] == 1.0
    assert report["configurations"][1]["majority_recall"]["after"] == 4 / 6

    after_diff = report["disappeared_findings"]["after"]
    assert [(item["case_id"], item["target_id"], item["truth_class"]) for item in after_diff] == [
        ("r001", "primary", "defect"),
        ("r002", "false-positive:style", "false_positive"),
        ("r006", "primary", "safe"),
        ("r008", "primary", "pre_existing"),
    ]
    defect_item, fp_item, safe_item, pre_item = after_diff
    assert defect_item["priority"] == "P1"
    assert defect_item["baseline_repeats"] == 2
    assert defect_item["baseline_total"] == 3
    assert defect_item["candidate_repeats"] == 0
    assert defect_item["candidate_total"] == 3
    assert defect_item["was_majority"] is True
    assert fp_item["priority"] is None
    assert fp_item["was_majority"] is True
    assert safe_item["priority"] == "P1"
    assert safe_item["baseline_repeats"] == 3
    assert pre_item["priority"] == "P2"
    assert pre_item["baseline_repeats"] == 2

    before_diff = report["disappeared_findings"]["before"]
    assert [(item["case_id"], item["target_id"], item["truth_class"], item["was_majority"]) for item in before_diff] == [
        ("r001", "primary", "defect", True),
        ("r002", "false-positive:style", "false_positive", True),
        ("r004", "false-positive:before-only", "false_positive", False),
        ("r006", "primary", "safe", True),
        ("r008", "primary", "pre_existing", True),
    ]


def test_disappeared_findings_multi_config_and_cli_selection(tmp_path, monkeypatch, capsys):
    corpus, results = _run(tmp_path)
    template = results["runs"][0]
    sha_a, sha_b, sha_c = "a" * 64, "b" * 64, "c" * 64

    run_a = _clone_run(template, "cfg-a", model="m1", prompt_sha256=sha_a)
    run_b = _clone_run(template, "cfg-b", model="m1", prompt_sha256=sha_b)
    run_c = _clone_run(template, "cfg-c", model="m2", prompt_sha256=sha_c)

    _target_cand(_case_by_id(run_b)["r001"]).update(reviewer_claimed=False, verdict="refuted")
    _target_cand(_case_by_id(run_c)["r001"]).update(reviewer_claimed=False, verdict="refuted")
    _target_cand(_case_by_id(run_c)["r003"]).update(reviewer_claimed=False, verdict="refuted")

    results["runs"] = [run_a, run_b, run_c]
    default_report = quality.score(corpus, results, tmp_path)
    assert [
        (item["baseline"]["prompt_sha256"], item["candidate"]["prompt_sha256"], item["case_id"])
        for item in default_report["disappeared_findings"]["after"]
    ] == [
        (sha_a, sha_b, "r001"),
        (sha_a, sha_c, "r001"),
        (sha_a, sha_c, "r003"),
    ]

    path = tmp_path / "results.json"
    path.write_text(json.dumps(results))
    monkeypatch.setattr(
        "sys.argv",
        [
            "review_quality",
            "score",
            "--corpus",
            str(CORPUS),
            "--results",
            str(path),
            "--baseline",
            f"m1@{sha_b}",
            "--candidate",
            f"m2@{sha_c}",
        ],
    )
    assert quality.main() == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert [
        (item["baseline"]["model"], item["candidate"]["model"], item["case_id"], item["truth_class"])
        for item in cli_report["disappeared_findings"]["after"]
    ] == [("m1", "m2", "r003", "defect")]

    # Reversed direction exposes findings present in C and missing in A (none here -> empty).
    reversed_report = quality.score(
        corpus, results, tmp_path, baseline=("m2", sha_c), candidate=("m1", sha_a)
    )
    assert reversed_report["disappeared_findings"]["after"] == []

    for bad_args in (
        ["--baseline", "missing-at-separator"],
        ["--baseline", f"unknown@{sha_a}"],
        ["--candidate", f"m1@{sha_b}"],
        ["--baseline", f"m1@{sha_a}", "--candidate", f"m1@{sha_a}"],
    ):
        monkeypatch.setattr(
            "sys.argv",
            ["review_quality", "score", "--corpus", str(CORPUS), "--results", str(path), *bad_args],
        )
        assert quality.main() == 2
        capsys.readouterr()
