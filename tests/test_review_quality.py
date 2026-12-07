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
