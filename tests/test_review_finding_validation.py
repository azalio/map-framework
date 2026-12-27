"""Evidence validation through captured review rounds, not private helpers."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from tests.review_paraphrase_helpers import with_paraphrase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts"))
import map_step_runner  # type: ignore[import-not-found]


@pytest.fixture()
def evidence_review(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(map_step_runner, "get_branch_name", lambda: "change")
    subprocess.run(["git", "init", "-b", "main"], check=True, capture_output=True)
    for key, value in (("user.email", "test@example.com"), ("user.name", "Test")):
        subprocess.run(["git", "config", key, value], check=True)
    Path(".gitignore").write_text(".map/\n")
    Path("divide.py").write_text("def divide(value):\n    if value == 0:\n        return 0\n    return 10 / value\n")
    subprocess.run(["git", "add", "."], check=True)
    subprocess.run(["git", "commit", "-m", "guarded baseline"], check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "change"], check=True, capture_output=True)
    Path("divide.py").write_text("def divide(value):\n    return 10 / value\n")
    profile = Path(".claude/agents/review-reader.md")
    profile.parent.mkdir(parents=True)
    profile.write_text("---\nname: review-reader\ntools: Read, Glob, Grep\n---\nRead only.\n")
    return tmp_path / ".map/change/review-verdict-ledger.json"


def _issue():
    current = {"file_path": "divide.py", "revision": "current", "quote": "return 10 / value"}
    baseline = {"file_path": "divide.py", "revision": "baseline", "quote": "if value == 0:\n        return 0"}
    return {"severity": "HIGH", "category": "correctness", "description": "divide(0) raises ZeroDivisionError",
            "reach_evidence": "public divide accepts zero", "was_present_before_pr": False,
            "bug_class": "zero_division", "cause": "removed zero guard", "failure_scenario": "call divide(0)",
            "evidence_refs": [current], "reachability": {"status": "reachable",
                "reason": "divide accepts value=0 without a guard before division", "evidence_refs": [current]},
            "baseline_attribution": {"status": "introduced", "reason": "baseline returns 0 before division",
                                     "evidence_refs": [current, baseline]}}


def _round(runner, round_id, issues, resolutions=None):
    """Collect verified Monitor evidence for one admitted review iteration."""
    admission = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id=round_id, provider="claude")
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle()["status"] == "success"
    payload = {"issues": issues, "resolved_findings": resolutions or [], "receipt": {
        "covered_files": admission["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []}}
    runner.capture_review_output("monitor", json.dumps(with_paraphrase(payload)), round_id)
    return runner.write_review_verdict_ledger(current_run=True)


@pytest.mark.parametrize("defect", ["empty_scope", "unresolved_occurrence", "wrong_file_reference", "uncertainty"])
def test_sibling_search_does_not_close_without_bounded_checked_disposition(evidence_review, defect):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"
    search = {"searched_scope": ["divide.py"], "method": "inspect each division and its guards",
              "uncertainty": "", "scope_expansion": [], "occurrences": [{"file_path": "divide.py",
                  "disposition": "fixed", "evidence_refs": _issue()["evidence_refs"]}]}
    if defect == "empty_scope":
        search["searched_scope"] = []
    elif defect == "unresolved_occurrence":
        search["occurrences"][0]["disposition"] = "unresolved"
    elif defect == "wrong_file_reference":
        search["occurrences"][0]["file_path"] = ".gitignore"
    else:
        search["uncertainty"] = "dynamic callers remain unknown"
    issue = _issue()
    resolution = {**issue, "finding_id": original["id"], "evidence": "guard reviewed",
        "reachability": {**issue["reachability"], "status": "unreachable"}, "sibling_search": search}
    _round(runner, "resolve", [], [resolution])
    ledger = json.loads(evidence_review.read_text())
    assert ledger["findings_registry"][0]["validation"]["verdict"] == "insufficient_evidence"
    assert ledger["findings_verdict"] != "PROCEED"


@pytest.mark.parametrize("builder", ["build_review_prompts", "build_role_review_prompts", "build_adversarial_review_prompts"])
def test_reviewer_dispatch_includes_evidence_contract_before_capture(builder, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = cast(Any, map_step_runner)
    result = getattr(runner, builder)(git_diff_text="diff")
    prompts = result["prompts"]
    for reviewer, entry in prompts.items():
        if reviewer == "complexity_lens":
            continue
        assert "baseline_attribution" in entry["prompt"], reviewer
        assert "failure_scenario" in entry["prompt"], reviewer
        assert "evidence_refs" in entry["prompt"], reviewer
        assert "cause" in entry["prompt"], reviewer


def test_new_file_attribution_uses_runner_checked_baseline_absence(evidence_review):
    runner = cast(Any, map_step_runner)
    Path("new_divide.py").write_text("def divide(value):\n    return 10 / value\n")
    issue = _issue()
    current = {"file_path": "new_divide.py", "revision": "current", "quote": "return 10 / value"}
    issue["evidence_refs"] = [current]
    issue["reachability"]["evidence_refs"] = [current]
    issue["baseline_attribution"]["evidence_refs"] = [current, {
        "file_path": "new_divide.py", "revision": "baseline", "absent": True}]
    _round(runner, "new-file", [issue])
    assert json.loads(evidence_review.read_text())["findings_registry"][0]["validation"]["verdict"] == "confirmed"


@pytest.mark.parametrize("concrete_defect", [False, True])
def test_low_risk_predictor_only_creates_a_finding_for_a_concrete_defect(concrete_defect):
    predictor = {"risk_assessment": "low", "predicted_state": {"breaking_changes": []}}
    if concrete_defect:
        predictor.update(_issue())
    ledger = map_step_runner.normalize_review_verdict(predictor_result=predictor)
    findings = [row for row in ledger["findings_registry"] if row["source_agent"] == "predictor"]
    if concrete_defect:
        assert len(findings) == 1
        assert findings[0]["bug_class"] == "zero_division"
        assert findings[0]["cause"] == "removed zero guard"
        assert findings[0]["failure_scenario"] == "call divide(0)"
    else:
        assert findings == []


def test_same_description_different_causes_keep_their_metadata():
    first = _issue()
    second = {**first, "cause": "different underlying cause"}
    ledger = map_step_runner.normalize_review_verdict(monitor_result={"issues": [first, second]})
    assert [row["cause"] for row in ledger["findings_registry"]] == [
        "removed zero guard", "different underlying cause"]


def test_resolution_cannot_replace_the_finding_cause(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    finding = json.loads(evidence_review.read_text())["findings_registry"][0]
    resolution = {**_issue(), "finding_id": finding["id"], "evidence": "another cause is fixed",
                  "cause": "different underlying cause"}
    result = _round(runner, "substitute", [], [resolution])
    assert result["status"] == "success"
    assert [item["fields"] for item in result["rejected_resolutions"]] == [["cause"]]
    preserved = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert preserved["cause"] == "removed zero guard"
    assert preserved["status"] != "tombstoned"


def _resolution(finding_id, issue=None):
    issue = issue or _issue()
    return {**issue, "finding_id": finding_id, "evidence": "reviewed guard and all division occurrences",
            "reachability": {**issue["reachability"], "status": "unreachable"},
            "sibling_search": {"searched_scope": ["divide.py"], "method": "inspect every division",
                "uncertainty": "", "scope_expansion": [], "occurrences": [{"file_path": "divide.py",
                    "symbol": "divide", "disposition": "fixed", "evidence_refs": issue["evidence_refs"]}]}}


def test_reachable_resolution_explains_why_finding_stays_confirmed(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["reasons"] == []
    resolution = _resolution(original["id"])
    resolution["reachability"]["status"] = "reachable"
    _round(runner, "still-reachable", [], [resolution])
    ledger = json.loads(evidence_review.read_text())
    row = ledger["findings_registry"][0]
    assert row["validation"]["verdict"] == "confirmed"
    assert row["status"] != "tombstoned"
    assert ledger["computed_verdict"] == "BLOCK"
    assert any("failure_scenario" in reason and "reachable" in reason for reason in row["validation"]["reasons"])


def test_resolution_prompts_explain_defect_and_prior_test_scope():
    runner = cast(Any, map_step_runner)
    row = {"id": "RVF-001", "source_agent": "monitor", "affected_files": ["a.go", "a_test.go"]}
    request = runner._review_resolution_request("", {"unresolved_findings": [row]}, "monitor")
    for prompt in (runner.REVIEW_EVIDENCE_CONTRACT, request):
        assert "reachability.status" in prompt and "original failure_scenario" in prompt
        assert 'requires "unreachable"' in prompt
    assert "test files cited only as evidence" in request and "a_test.go" in request
    assert "searched_scope and occurrences" in request


def test_fresh_free_text_resolution_cannot_reuse_prior_structured_closure(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    finding_id = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    _round(runner, "closed", [], [_resolution(finding_id)])
    assert json.loads(evidence_review.read_text())["findings_registry"][0]["validation"]["verdict"] == "refuted"
    Path("divide.py").write_text("def divide(value):\n    return 10 / value\n\n# changed snapshot\n")
    _round(runner, "stale-closure", [], [{"finding_id": finding_id, "evidence": "still fixed"}])
    row = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert row["validation"]["verdict"] == "insufficient_evidence"
    assert row["status"] != "tombstoned"


def test_changed_snapshot_omission_does_not_preserve_prior_refutation(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    finding_id = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    _round(runner, "closed", [], [_resolution(finding_id)])
    assert json.loads(evidence_review.read_text())["findings_registry"][0]["validation"]["verdict"] == "refuted"
    Path("divide.py").write_text("def divide(value):\n    return 10 / value\n\n# changed snapshot\n")
    _round(runner, "omitted", [])
    ledger = json.loads(evidence_review.read_text())
    row = ledger["findings_registry"][0]
    assert row["validation"]["verdict"] == "insufficient_evidence"
    assert row["status"] != "tombstoned"
    assert any(item["finding"].get("validation", {}).get("verdict") == "refuted"
               for item in ledger["finding_history"])


@pytest.mark.parametrize("defect", ["dropped_occurrence", "unrelated_scope", "replaced_evidence"])
def test_resolution_cannot_shrink_known_sibling_occurrences(evidence_review, defect):
    runner = cast(Any, map_step_runner)
    issue = _issue()
    issue["sibling_search"] = _resolution("unused")["sibling_search"]
    issue["sibling_search"]["occurrences"].append({
        "file_path": "divide.py", "symbol": "divide_other", "disposition": "unresolved",
        "evidence_refs": issue["evidence_refs"]})
    if defect == "replaced_evidence":
        issue.pop("sibling_search")
    _round(runner, "found", [issue])
    finding_id = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    resolution = _resolution(finding_id)
    if defect in {"unrelated_scope", "replaced_evidence"}:
        resolution["sibling_search"].update(searched_scope=[".gitignore"], occurrences=[{
            "file_path": ".gitignore", "disposition": "not_affected",
            "evidence_refs": [{"file_path": ".gitignore", "revision": "current", "quote": ".map/"}]}])
    if defect == "replaced_evidence":
        refs = resolution["sibling_search"]["occurrences"][0]["evidence_refs"]
        resolution["evidence_refs"] = refs
        resolution["reachability"]["evidence_refs"] = refs
        resolution["baseline_attribution"]["evidence_refs"] = [*refs, {
            "file_path": ".gitignore", "revision": "baseline", "quote": ".map/"}]
    _round(runner, "resolve", [], [resolution])
    row = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert row["validation"]["verdict"] == "insufficient_evidence"
    assert row["status"] != "tombstoned"


def test_reworded_finding_keeps_identity_and_author_reactions(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    finding_id = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    assert runner.record_review_reaction(finding_id, "intentional", "caller contract under discussion")["status"] == "success"
    reworded = {**_issue(), "description": "Zero input reaches unguarded division"}
    _round(runner, "reworded", [reworded])
    rows = json.loads(evidence_review.read_text())["findings_registry"]
    assert len(rows) == 1
    assert rows[0]["id"] == finding_id
    assert rows[0]["author_reactions"][0]["reaction"] == "intentional"
    _round(runner, "distinct-cause", [reworded, {**reworded, "cause": "different guard removed"}])
    assert len(json.loads(evidence_review.read_text())["findings_registry"]) == 2


@pytest.mark.parametrize("legacy_pin", [False, True], ids=["fresh", "saved-key"])
def test_predictor_citation_updates_the_published_finding(evidence_review, legacy_pin):
    runner = cast(Any, map_step_runner)
    Path("test_divide.py").write_text("assert divide(0) == 0\n")
    issue = {**_issue(), "risk_assessment": "high"}

    def capture(round_id):
        admission = runner.begin_review_run(provider="claude", scheduled_reviewers=list(runner.NORMAL_REVIEWERS),
                                           round_id=round_id)
        assert admission["status"] == "success", admission
        assert runner.create_review_bundle()["status"] == "success"
        receipt = {"covered_files": admission["required_files"], "skipped_files": [],
                   "denied_access": [], "check_evidence": []}
        reports = {"monitor": {"issues": [], "verdict": "approved"}, "predictor": issue}
        for reviewer in runner.NORMAL_REVIEWERS:
            report = reports.get(reviewer, {"findings": [], "all_clear": True, "checks_performed": ["divide"]})
            payload = with_paraphrase({**report, "receipt": receipt})
            captured = runner.capture_review_output(reviewer, json.dumps(payload), round_id)
            assert captured["status"] == "success", captured
        assert runner.write_review_verdict_ledger(current_run=True)["status"] == "success"

    capture("first")
    if legacy_pin:
        # The citation-dependent key stored by the previous runner for this report.
        saved = json.loads(evidence_review.read_text())
        saved["findings_registry"][0]["identity_key"] = "d6cc6d1aedb108a8ccbcb37e6190ff2eb9546b5232491c434acd593c70651ddc"
        evidence_review.write_text(json.dumps(saved))
    runner.record_review_reaction("RVF-001", "wrong", "Caller contract is disputed")
    first = runner.review_publication("test-destination")["publishable"][0]["revision_id"]
    runner.review_publication("test-destination", [first])
    prior = json.loads(evidence_review.read_text())
    extra = {"file_path": "test_divide.py", "revision": "current", "quote": "assert divide(0) == 0"}
    issue["evidence_refs"] = [extra, *issue["evidence_refs"]]
    capture("corroborated")

    runner.record_review_reaction("RVF-001", "wrong", "Caller contract is disputed")
    ledger = json.loads(evidence_review.read_text())
    (row,) = ledger["findings_registry"]
    assert row["id"] == "RVF-001"
    assert row["author_reactions"] == prior["findings_registry"][0]["author_reactions"]
    assert row["evidence_refs"] == issue["evidence_refs"]
    assert row["validation"]["verdict"] == "confirmed"
    assert ledger["publication_history"] == prior["publication_history"]
    assert ledger["finding_history"][:-1] == prior["finding_history"]
    (revision,) = runner.review_publication("test-destination")["publishable"]
    assert revision["finding"]["id"] == row["id"]
    assert revision["revision_id"] != first


@pytest.mark.parametrize("first_risk,second_risk", [("high", "high"), ("medium", "high"), ("high", "medium")])
def test_current_round_retains_citations_from_both_reports(first_risk, second_risk):
    runner = cast(Any, map_step_runner)
    issue = _issue()
    extra = {"file_path": "test_divide.py", "revision": "current", "quote": "assert divide(0) == 0"}
    issue["evidence"] = [{"source": "code", "quote": "first report"}]
    additional = {**issue, "risk_assessment": second_risk, "evidence_refs": [extra],
                  "evidence": [{"source": "test", "quote": "second report"}]}
    ledger = runner.normalize_review_verdict(predictor_result={
        **issue, "risk_assessment": first_risk, "additional_defects": [additional]})
    runner._retain_review_findings(ledger, {})
    (row,) = ledger["findings_registry"]
    assert row["evidence_refs"] == [*issue["evidence_refs"], extra]
    assert row["affected_files"] == ["divide.py", "test_divide.py"]
    assert row["evidence"] == [*issue["evidence"], *additional["evidence"]]


def test_upgrade_keeps_previously_issued_ids_addressable():
    runner = cast(Any, map_step_runner)
    issue = {**_issue(), "risk_assessment": "high"}
    first = runner.normalize_review_verdict(predictor_result=issue)["findings_registry"][0]
    second = {**first, "id": "RVF-002", "evidence_refs": [], "author_reactions": [
        {"reaction": "intentional", "evidence": "second publication"}]}
    prior = {"findings_registry": [first, second]}
    different = {**issue, "failure_scenario": "divide an empty batch"}
    ledger = runner.normalize_review_verdict(predictor_result={**issue, "additional_defects": [different]})
    runner._retain_review_findings(ledger, prior)
    rows = ledger["findings_registry"]
    assert [row["id"] for row in rows] == ["RVF-001", "RVF-002", "RVF-003"]
    assert rows[1]["author_reactions"] == second["author_reactions"]
    assert rows[2]["failure_scenario"] == different["failure_scenario"]


@pytest.mark.parametrize("revision", ["exact", "reordered", "expanded"])
def test_repeat_keeps_its_previously_published_duplicate_id(revision):
    runner = cast(Any, map_step_runner)
    issue = {**_issue(), "risk_assessment": "high"}
    first = runner.normalize_review_verdict(predictor_result=issue)["findings_registry"][0]
    extra = {"file_path": "test_divide.py", "revision": "current", "quote": "assert divide(0) == 0"}
    issue["evidence_refs"] = [*issue["evidence_refs"], extra]
    ledger = runner.normalize_review_verdict(predictor_result=issue)
    second = {**ledger["findings_registry"][0], "id": "RVF-002", "author_reactions": [
        {"reaction": "intentional", "evidence": "second publication"}], "affected_files": ["divide.py", "test_divide.py"]}
    if revision == "reordered":
        ledger["findings_registry"][0]["evidence_refs"] = list(reversed(issue["evidence_refs"]))
    elif revision == "expanded":
        ledger["findings_registry"][0]["evidence_refs"] = [*issue["evidence_refs"], {**extra, "file_path": "caller.py"}]
    runner._retain_review_findings(ledger, {"findings_registry": [first, second]})
    original, repeated = ledger["findings_registry"]
    assert original == first
    assert repeated["id"] == second["id"] and repeated["author_reactions"] == second["author_reactions"]
    if revision == "exact":
        assert repeated == second


def test_adversarial_paraphrase_preserves_durable_id_and_reaction(evidence_review):
    """Retain finding identity and author reactions across paraphrased reports."""
    runner = cast(Any, map_step_runner)
    finding_id = ""
    for round_id, wording in (("first", "zero input crashes"), ("second", "division fails for zero")):
        assert runner.begin_review_run(review_mode="adversarial", arguments="--adversarial", round_id=round_id)["status"] == "success"
        issue = {**_issue(), "severity": "IMPORTANT", "file_path": "divide.py", "symbol": "divide", "failure_mode": wording}
        clean = json.dumps(with_paraphrase({"all_clear": True, "findings": [], "checks_performed": ["division path"],
                            "receipt": {"covered_files": [], "skipped_files": [], "denied_access": [], "check_evidence": []}}))
        report = runner.aggregate_adversarial_findings(blind_json=json.dumps(with_paraphrase({
            "all_clear": False, "findings": [issue], "checks_performed": ["division path"]})),
            edge_case_json=clean, acceptance_json=clean,
            role_json={role: clean for role in ("user_experience", "maintainer")})
        assert runner.capture_review_output("adversarial", json.dumps(report), round_id)["status"] == "success"
        assert runner.write_review_verdict_ledger(current_run=True, round_id=round_id)["status"] == "success"
        if round_id == "first":
            finding_id = next(row["id"] for row in json.loads(evidence_review.read_text())["findings_registry"]
                              if row["source_agent"] == "adversarial")
            assert runner.record_review_reaction(finding_id, "wrong", "reviewing zero input contract")["status"] == "success"
            assert runner.abandon_review_round(round_id, reason="Continue findings review in a new attempt")["status"] == "success"
    rows = [row for row in json.loads(evidence_review.read_text())["findings_registry"]
            if row["source_agent"] == "adversarial"]
    assert len(rows) == 1
    assert rows[0]["id"] == finding_id
    assert rows[0]["author_reactions"][0]["reaction"] == "wrong"


@pytest.mark.parametrize("finding_id,evidence", [("missing", "checked"), ("RVF-001", "")])
def test_reaction_cli_invalid_input_returns_nonzero(evidence_review, finding_id, evidence):
    _round(cast(Any, map_step_runner), "found", [_issue()])
    before = evidence_review.read_bytes()
    runner_file = map_step_runner.__file__
    assert isinstance(runner_file, str)
    result = subprocess.run([sys.executable, runner_file, "record_review_reaction",
        "--branch", "change", "--finding-id", finding_id, "--reaction", "fixed", "--evidence", evidence],
        capture_output=True, text=True, check=False)
    assert json.loads(result.stdout)["status"] == "error"
    assert result.returncode != 0
    assert evidence_review.read_bytes() == before


def test_adversarial_captures_archive_and_preserve_round_coverage(evidence_review):
    """Retain completed coverage while archiving captures for a new revision."""
    runner = cast(Any, map_step_runner)
    reviewers = ["blind", "edge_case", "acceptance", "user_experience", "maintainer"]
    admission = runner.begin_review_run(review_mode="adversarial", arguments="--adversarial", scheduled_reviewers=reviewers, round_id="first", provider="claude")
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle()["status"] == "success"
    envelopes = {}
    for reviewer in reviewers:
        payload = {"all_clear": True, "findings": [], "checks_performed": ["division"], "receipt": {
            "covered_files": admission["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []}}
        envelopes[reviewer] = json.dumps(with_paraphrase(payload))
        assert runner.capture_review_output(reviewer, envelopes[reviewer], "first")["status"] == "success"
    report = runner.aggregate_adversarial_findings(blind_json=envelopes["blind"],
        edge_case_json=envelopes["edge_case"], acceptance_json=envelopes["acceptance"],
        role_json={role: envelopes[role] for role in ("user_experience", "maintainer")})
    assert runner.capture_review_output("adversarial", json.dumps(report), "first")["status"] == "success"
    assert runner.write_review_verdict_ledger(current_run=True, round_id="first")["status"] == "success"
    ledger = json.loads(evidence_review.read_text())
    assert ledger["convergence"]["rounds"][0]["covered_files"] == sorted(admission["required_files"])
    Path("divide.py").write_text(Path("divide.py").read_text() + "\n# next revision\n")
    assert runner.begin_review_run(review_mode="adversarial", arguments="--adversarial", scheduled_reviewers=reviewers, round_id="second", provider="claude")["status"] == "success"
    for reviewer in reviewers:
        assert not (evidence_review.parent / f"review-agent-{reviewer}.json").exists()
        assert list((evidence_review.parent / "review-input-archive").rglob(f"review-agent-{reviewer}.json"))


@pytest.mark.usefixtures("evidence_review")
def test_sibling_publication_replays_are_stable_across_three_rounds():
    runner = cast(Any, map_step_runner)
    issue = _issue()
    issue["sibling_search"] = _resolution("unused")["sibling_search"]
    first_revision = ""
    for round_id in ("first", "second", "third"):
        _round(runner, round_id, [issue])
        publication = runner.review_publication("github:pr/522")
        if round_id == "first":
            first_revision = publication["publishable"][0]["revision_id"]
            runner.review_publication("github:pr/522", [first_revision])
        else:
            assert publication["publishable"] == []
            assert publication["suppressed"] == [first_revision]


@pytest.mark.usefixtures("evidence_review")
def test_new_sibling_occurrence_changes_publication_revision():
    runner = cast(Any, map_step_runner)
    issue = _issue()
    issue["sibling_search"] = _resolution("unused")["sibling_search"]
    _round(runner, "found", [issue])
    publication = runner.review_publication("github:pr/522")
    first_revision = publication["publishable"][0]["revision_id"]
    runner.review_publication("github:pr/522", [first_revision])
    issue["sibling_search"]["occurrences"].append({"file_path": "divide.py", "symbol": "other_divide",
        "disposition": "unresolved", "evidence_refs": issue["evidence_refs"]})
    _round(runner, "new-occurrence", [issue])
    publication = runner.review_publication("github:pr/522")
    assert len(publication["publishable"]) == 1
    assert publication["publishable"][0]["revision_id"] != first_revision


def test_omitted_finding_cannot_borrow_an_unrelated_fresh_capture(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "found", [_issue()])
    assert json.loads(evidence_review.read_text())["findings_registry"][0]["validation"]["verdict"] == "confirmed"
    _round(runner, "omitted", [])
    ledger = json.loads(evidence_review.read_text())
    finding = ledger["findings_registry"][0]
    assert finding["validation"]["verdict"] == "insufficient_evidence"
    assert finding["validation"]["capture_receipts"] == {}
    assert ledger["findings_verdict"] != "PROCEED"


def test_sibling_prompt_and_diagnostics_expose_required_same_file_sites(evidence_review):
    runner = cast(Any, map_step_runner)
    identity = {"file_path": "divide.py", "symbol": "keep", "line_range": "1-2"}
    finding = {"id": "RVF-001", "source_agent": "monitor", "affected_files": ["divide.py"],
               "known_sibling_occurrences": [identity]}
    assert runner._review_known_occurrences({**finding, "sibling_search": {"occurrences": None}}) == [identity]
    prompt = runner._review_resolution_request(runner.REVIEW_EVIDENCE_CONTRACT, {"unresolved_findings": [finding]}, "monitor")
    for value in ("keep", "1-2", "not_affected", 'uncertainty: ""', "scope_expansion: []"):
        assert value in prompt
    target = {"context_files": ["divide.py"]}
    site = {**identity, "disposition": "not_affected", "evidence_refs": _issue()["evidence_refs"]}
    repair = {**site, "symbol": "repair", "disposition": "fixed"}
    search = {"searched_scope": ["divide.py"], "occurrences": [repair, site],
              "method": "inspect both sites", "uncertainty": "", "scope_expansion": []}
    assert runner._review_sibling_search_checked(search, target, finding)
    for field, value, diagnostic in [
        ("uncertainty", False, "uncertainty"), ("scope_expansion", False, "scope_expansion"),
        ("occurrences", [repair], "keep"), ("occurrences", [repair, {**site, "disposition": "safe"}], "disposition"),
        ("occurrences", [repair, {**site, "evidence_refs": []}], "evidence_refs"),
    ]:
        invalid = {**search, field: value}
        assert not runner._review_sibling_search_checked(invalid, target, finding)
        assert diagnostic in runner._review_sibling_search_error(invalid, target, finding)


def _new_branch_file_issue(rel_path: str) -> dict[str, Any]:
    current = {"file_path": rel_path, "revision": "current", "quote": "return 10 / value"}
    baseline = {"file_path": rel_path, "revision": "baseline", "absent": True}
    return {
        "severity": "HIGH",
        "category": "correctness",
        "description": "divide(0) raises ZeroDivisionError",
        "reach_evidence": "public divide accepts zero",
        "was_present_before_pr": False,
        "bug_class": "zero_division",
        "cause": "missing zero guard",
        "failure_scenario": "call divide(0)",
        "evidence_refs": [current],
        "reachability": {
            "status": "reachable",
            "reason": "divide accepts value=0 without a guard before division",
            "evidence_refs": [current],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "file did not exist on baseline",
            "evidence_refs": [current, baseline],
        },
        "sibling_search": {
            "searched_scope": [rel_path],
            "method": "inspect every division in the added file",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{
                "file_path": rel_path,
                "symbol": "divide",
                "disposition": "unresolved",
                "evidence_refs": [current],
            }],
        },
    }


def _git_commit_all(message: str) -> None:
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-m", message], check=True, capture_output=True)


def test_renamed_new_file_can_be_resolved_with_absent_old_path(evidence_review):
    runner = cast(Any, map_step_runner)
    old_path = "pkg/old_validator.go"
    new_path = "pkg/new_validator.go"
    Path("pkg").mkdir()
    Path(old_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add old validator")

    _round(runner, "round-1", [_new_branch_file_issue(old_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"
    assert original["affected_files"] == [old_path]
    assert original["known_sibling_occurrences"][0]["file_path"] == old_path

    subprocess.run(["git", "mv", old_path, new_path], check=True, capture_output=True)
    Path(new_path).write_text(
        "package pkg\nfunc divide(value int) int {\n    if value == 0 { return 0 }\n    return 10 / value\n}\n"
    )
    _git_commit_all("rename validator and add zero guard")

    old_absent_cur = {"file_path": old_path, "revision": "current", "absent": True}
    old_absent_base = {"file_path": old_path, "revision": "baseline", "absent": True}
    new_cur = {"file_path": new_path, "revision": "current", "quote": "if value == 0 { return 0 }"}
    resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "renamed file now guards zero before division and old path is gone",
        "evidence_refs": [old_absent_cur, new_cur],
        "reachability": {
            "status": "unreachable",
            "reason": "old path is absent and new path returns 0 when value == 0",
            "evidence_refs": [old_absent_cur, new_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "old path did not exist on baseline and is now absent",
            "evidence_refs": [old_absent_cur, old_absent_base],
        },
        "sibling_search": {
            "searched_scope": [old_path, new_path],
            "method": "verified old path is deleted and new path guards zero",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {
                    "file_path": old_path,
                    "symbol": "divide",
                    "disposition": "fixed",
                    "evidence_refs": [old_absent_cur],
                },
                {
                    "file_path": new_path,
                    "symbol": "divide",
                    "disposition": "fixed",
                    "evidence_refs": [new_cur],
                },
            ],
        },
    }
    _round(runner, "round-2", [], [resolution])
    ledger = json.loads(evidence_review.read_text())
    row = ledger["findings_registry"][0]
    assert row["validation"]["verdict"] == "refuted", row["validation"]
    assert row["status"] == "tombstoned"
    assert ledger["findings_verdict"] == "PROCEED", ledger["not_verified"]


def test_renamed_new_file_omitting_old_path_still_fails(evidence_review):
    runner = cast(Any, map_step_runner)
    old_path = "pkg/old_validator.go"
    new_path = "pkg/new_validator.go"
    Path("pkg").mkdir()
    Path(old_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add old validator")

    _round(runner, "round-1", [_new_branch_file_issue(old_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"

    subprocess.run(["git", "mv", old_path, new_path], check=True, capture_output=True)
    Path(new_path).write_text(
        "package pkg\nfunc divide(value int) int {\n    if value == 0 { return 0 }\n    return 10 / value\n}\n"
    )
    _git_commit_all("rename validator and add zero guard")

    old_absent_cur = {"file_path": old_path, "revision": "current", "absent": True}
    old_absent_base = {"file_path": old_path, "revision": "baseline", "absent": True}
    new_cur = {"file_path": new_path, "revision": "current", "quote": "if value == 0 { return 0 }"}
    resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "new path guards zero",
        "evidence_refs": [old_absent_cur, new_cur],
        "reachability": {
            "status": "unreachable",
            "reason": "new path returns 0 when value == 0",
            "evidence_refs": [old_absent_cur, new_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "old path did not exist on baseline",
            "evidence_refs": [old_absent_cur, old_absent_base],
        },
        "sibling_search": {
            "searched_scope": [new_path],
            "method": "checked new path only",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{
                "file_path": new_path,
                "symbol": "divide",
                "disposition": "fixed",
                "evidence_refs": [new_cur],
            }],
        },
    }
    _round(runner, "round-2", [], [resolution])
    row = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert row["validation"]["verdict"] == "insufficient_evidence"
    assert f"sibling_search.searched_scope missing {old_path}" in row["validation"]["reasons"]


def test_deleted_new_file_can_be_resolved_without_replacement(evidence_review):
    runner = cast(Any, map_step_runner)
    deleted_path = "pkg/temp_helper.go"
    Path("pkg").mkdir()
    Path(deleted_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add temp helper")

    _round(runner, "round-1", [_new_branch_file_issue(deleted_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"

    subprocess.run(["git", "rm", deleted_path], check=True, capture_output=True)
    _git_commit_all("remove temp helper")

    absent_cur = {"file_path": deleted_path, "revision": "current", "absent": True}
    absent_base = {"file_path": deleted_path, "revision": "baseline", "absent": True}
    resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "deleted helper file; no replacement exists",
        "evidence_refs": [absent_cur],
        "reachability": {
            "status": "unreachable",
            "reason": "file containing divide was removed",
            "evidence_refs": [absent_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "file was absent on baseline and removed from branch",
            "evidence_refs": [absent_cur, absent_base],
        },
        "sibling_search": {
            "searched_scope": [deleted_path],
            "method": "verified deleted helper is absent",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{
                "file_path": deleted_path,
                "symbol": "divide",
                "disposition": "fixed",
                "evidence_refs": [absent_cur],
            }],
        },
    }
    _round(runner, "round-2", [], [resolution])
    ledger = json.loads(evidence_review.read_text())
    row = ledger["findings_registry"][0]
    assert row["validation"]["verdict"] == "refuted", row["validation"]
    assert row["status"] == "tombstoned"
    assert ledger["findings_verdict"] == "PROCEED", ledger["not_verified"]


@pytest.mark.parametrize(
    "case",
    [
        "unrelated_nonexistent",
        "new_finding_unadmitted",
        "carried_recreated_on_disk",
        "carried_broken_symlink",
        "carried_quote_instead_of_absent",
        "carried_baseline_only_occurrence",
    ],
)
def test_absent_carried_path_boundaries_fail_closed(evidence_review, case):
    runner = cast(Any, map_step_runner)
    old_path = "pkg/old_validator.go"
    new_path = "pkg/new_validator.go"
    Path("pkg").mkdir()
    Path(old_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add old validator")

    if case == "new_finding_unadmitted":
        fake = "pkg/made_up.go"
        issue = _new_branch_file_issue(fake)
        absent_cur = {"file_path": fake, "revision": "current", "absent": True}
        issue["evidence_refs"] = [absent_cur]
        issue["reachability"]["evidence_refs"] = [absent_cur]
        issue["baseline_attribution"]["evidence_refs"] = [
            absent_cur,
            {"file_path": fake, "revision": "baseline", "absent": True},
        ]
        _round(runner, "round-1", [issue])
        row = json.loads(evidence_review.read_text())["findings_registry"][0]
        assert row["validation"]["verdict"] == "insufficient_evidence"
        return

    _round(runner, "round-1", [_new_branch_file_issue(old_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"

    subprocess.run(["git", "mv", old_path, new_path], check=True, capture_output=True)
    Path(new_path).write_text(
        "package pkg\nfunc divide(value int) int {\n    if value == 0 { return 0 }\n    return 10 / value\n}\n"
    )
    _git_commit_all("rename validator and add zero guard")

    if case == "carried_recreated_on_disk":
        Path(".gitignore").write_text(".map/\npkg/old_validator.go\n")
        _git_commit_all("ignore old validator")
        Path(old_path).write_text("stale untracked copy\n")
    elif case == "carried_broken_symlink":
        Path(old_path).symlink_to("missing-target")

    old_absent_cur = {"file_path": old_path, "revision": "current", "absent": True}
    old_absent_base = {"file_path": old_path, "revision": "baseline", "absent": True}
    new_cur = {"file_path": new_path, "revision": "current", "quote": "if value == 0 { return 0 }"}
    search_scope = [old_path, new_path]
    old_occ_refs = [old_absent_cur]
    ev_refs = [old_absent_cur, new_cur]
    if case == "unrelated_nonexistent":
        fake = "pkg/made_up.go"
        fake_absent = {"file_path": fake, "revision": "current", "absent": True}
        search_scope = [old_path, new_path, fake]
        ev_refs = [old_absent_cur, new_cur, fake_absent]
    elif case == "carried_quote_instead_of_absent":
        old_occ_refs = [{"file_path": old_path, "revision": "current", "quote": "return 10 / value"}]
    elif case == "carried_baseline_only_occurrence":
        old_occ_refs = [old_absent_base]

    resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "checked renamed validator",
        "evidence_refs": ev_refs,
        "reachability": {
            "status": "unreachable",
            "reason": "old path absent and new path guards zero",
            "evidence_refs": [old_absent_cur, new_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "old path absent on baseline and current",
            "evidence_refs": [old_absent_cur, old_absent_base],
        },
        "sibling_search": {
            "searched_scope": search_scope,
            "method": "checked old and new paths",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {
                    "file_path": old_path,
                    "symbol": "divide",
                    "disposition": "fixed",
                    "evidence_refs": old_occ_refs,
                },
                {
                    "file_path": new_path,
                    "symbol": "divide",
                    "disposition": "fixed",
                    "evidence_refs": [new_cur],
                },
            ],
        },
    }
    _round(runner, "round-2", [], [resolution])
    row = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert row["validation"]["verdict"] == "insufficient_evidence", (case, row["validation"])
    assert row["status"] != "tombstoned"


def test_failed_resolution_cannot_promote_bogus_path_into_absent_allowlist(evidence_review):
    runner = cast(Any, map_step_runner)
    old_path = "pkg/old_validator.go"
    new_path = "pkg/new_validator.go"
    bogus_path = "pkg/bogus.go"
    Path("pkg").mkdir()
    Path(old_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add old validator")

    _round(runner, "round-1", [_new_branch_file_issue(old_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"

    subprocess.run(["git", "mv", old_path, new_path], check=True, capture_output=True)
    Path(new_path).write_text(
        "package pkg\nfunc divide(value int) int {\n    if value == 0 { return 0 }\n    return 10 / value\n}\n"
    )
    _git_commit_all("rename validator and add zero guard")

    old_absent_cur = {"file_path": old_path, "revision": "current", "absent": True}
    old_absent_base = {"file_path": old_path, "revision": "baseline", "absent": True}
    bogus_absent_cur = {"file_path": bogus_path, "revision": "current", "absent": True}
    new_cur = {"file_path": new_path, "revision": "current", "quote": "if value == 0 { return 0 }"}
    bogus_resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "attempt with bogus path",
        "evidence_refs": [old_absent_cur, new_cur, bogus_absent_cur],
        "reachability": {
            "status": "unreachable",
            "reason": "old path absent and new path guards zero",
            "evidence_refs": [old_absent_cur, new_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "old path absent on baseline and current",
            "evidence_refs": [old_absent_cur, old_absent_base],
        },
        "sibling_search": {
            "searched_scope": [old_path, new_path, bogus_path],
            "method": "checked old, new, and bogus paths",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {"file_path": old_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [old_absent_cur]},
                {"file_path": new_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [new_cur]},
                {"file_path": bogus_path, "symbol": "nope", "disposition": "not_affected", "evidence_refs": [bogus_absent_cur]},
            ],
        },
    }
    _round(runner, "round-2", [], [bogus_resolution])
    after_r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r2["validation"]["verdict"] == "insufficient_evidence"

    # Re-submit the same bogus path on round 3: it must not have been promoted.
    _round(runner, "round-3", [], [bogus_resolution])
    after_r3 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r3["validation"]["verdict"] == "insufficient_evidence"
    assert bogus_path not in after_r3.get("affected_files", [])
    assert all(
        item.get("file_path") != bogus_path
        for item in after_r3.get("known_sibling_occurrences", [])
    )


def test_failed_resolution_re_report_cannot_promote_bogus_path(evidence_review):
    runner = cast(Any, map_step_runner)
    old_path = "pkg/old_validator.go"
    new_path = "pkg/new_validator.go"
    bogus_path = "pkg/bogus.go"
    Path("pkg").mkdir()
    Path(old_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add old validator")

    _round(runner, "round-1", [_new_branch_file_issue(old_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"

    subprocess.run(["git", "mv", old_path, new_path], check=True, capture_output=True)
    _git_commit_all("rename validator without fixing defect")

    old_absent_cur = {"file_path": old_path, "revision": "current", "absent": True}
    old_absent_base = {"file_path": old_path, "revision": "baseline", "absent": True}
    bogus_absent_cur = {"file_path": bogus_path, "revision": "current", "absent": True}
    new_cur = {"file_path": new_path, "revision": "current", "quote": "return 10 / value"}
    bogus_resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "failed attempt referencing bogus path",
        "evidence_refs": [old_absent_cur, new_cur, bogus_absent_cur],
        "reachability": {
            "status": "unreachable",
            "reason": "claimed fixed with bogus path",
            "evidence_refs": [old_absent_cur, new_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "old path absent on baseline and current",
            "evidence_refs": [old_absent_cur, old_absent_base],
        },
        "sibling_search": {
            "searched_scope": [old_path, new_path, bogus_path],
            "method": "checked old, new, and bogus paths",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {"file_path": old_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [old_absent_cur]},
                {"file_path": new_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [new_cur]},
                {"file_path": bogus_path, "symbol": "nope", "disposition": "not_affected", "evidence_refs": [bogus_absent_cur]},
            ],
        },
    }
    _round(runner, "round-2", [], [bogus_resolution])
    after_r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r2["validation"]["verdict"] == "insufficient_evidence"

    # Re-report the same finding in round 3 via the reuse branch.
    re_reported = _new_branch_file_issue(new_path)
    re_reported["evidence_refs"] = [new_cur]
    re_reported["reachability"]["evidence_refs"] = [new_cur]
    re_reported["baseline_attribution"]["evidence_refs"] = [
        new_cur,
        {"file_path": new_path, "revision": "baseline", "absent": True},
    ]
    _round(runner, "round-3", [re_reported])
    after_r3 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r3["id"] == original["id"]
    assert bogus_path not in after_r3.get("affected_files", [])
    assert all(
        item.get("file_path") != bogus_path
        for item in after_r3.get("known_sibling_occurrences", [])
    )

    # Round 4 resolution citing bogus_path with absent: true must still be rejected.
    _round(runner, "round-4", [], [bogus_resolution])
    after_r4 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r4["validation"]["verdict"] == "insufficient_evidence"
    assert any(bogus_path in reason for reason in after_r4["validation"]["reasons"]), after_r4["validation"]


def test_rejected_re_report_cannot_promote_unadmitted_path(evidence_review):
    runner = cast(Any, map_step_runner)
    old_path = "pkg/old_validator.go"
    new_path = "pkg/new_validator.go"
    bogus_path = "pkg/bogus.go"
    Path("pkg").mkdir()
    Path(old_path).write_text("package pkg\nfunc divide(value int) int {\n    return 10 / value\n}\n")
    _git_commit_all("add old validator")

    _round(runner, "round-1", [_new_branch_file_issue(old_path)])
    original = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert original["validation"]["verdict"] == "confirmed"

    subprocess.run(["git", "mv", old_path, new_path], check=True, capture_output=True)
    _git_commit_all("rename validator without fixing defect")

    new_cur = {"file_path": new_path, "revision": "current", "quote": "return 10 / value"}
    bogus_absent_cur = {"file_path": bogus_path, "revision": "current", "absent": True}
    re_reported = _new_branch_file_issue(new_path)
    re_reported["evidence_refs"] = [new_cur, bogus_absent_cur]
    re_reported["reachability"]["evidence_refs"] = [new_cur]
    re_reported["baseline_attribution"]["evidence_refs"] = [
        new_cur,
        {"file_path": new_path, "revision": "baseline", "absent": True},
    ]
    re_reported["sibling_search"]["searched_scope"] = [new_path, bogus_path]
    re_reported["sibling_search"]["occurrences"].append({
        "file_path": bogus_path,
        "symbol": "nope",
        "disposition": "unresolved",
        "evidence_refs": [bogus_absent_cur],
    })
    _round(runner, "round-2", [re_reported])
    after_r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r2["id"] == original["id"]
    assert after_r2["validation"]["verdict"] == "insufficient_evidence"
    assert bogus_path not in after_r2.get("affected_files", [])
    assert all(
        item.get("file_path") != bogus_path
        for item in after_r2.get("known_sibling_occurrences", [])
    )

    Path(new_path).write_text(
        "package pkg\nfunc divide(value int) int {\n    if value == 0 { return 0 }\n    return 10 / value\n}\n"
    )
    _git_commit_all("fix zero guard in renamed validator")

    old_absent_cur = {"file_path": old_path, "revision": "current", "absent": True}
    old_absent_base = {"file_path": old_path, "revision": "baseline", "absent": True}
    new_fixed_cur = {"file_path": new_path, "revision": "current", "quote": "if value == 0 { return 0 }"}
    bogus_resolution = {
        "finding_id": original["id"],
        "bug_class": original["bug_class"],
        "cause": original["cause"],
        "evidence": "attempt citing bogus path from rejected re-report",
        "evidence_refs": [old_absent_cur, new_fixed_cur, bogus_absent_cur],
        "reachability": {
            "status": "unreachable",
            "reason": "old path absent and new path guards zero",
            "evidence_refs": [old_absent_cur, new_fixed_cur],
        },
        "baseline_attribution": {
            "status": "introduced",
            "reason": "old path absent on baseline and current",
            "evidence_refs": [old_absent_cur, old_absent_base],
        },
        "sibling_search": {
            "searched_scope": [old_path, new_path, bogus_path],
            "method": "checked old, new, and bogus paths",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {"file_path": old_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [old_absent_cur]},
                {"file_path": new_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [new_fixed_cur]},
                {"file_path": bogus_path, "symbol": "nope", "disposition": "not_affected", "evidence_refs": [bogus_absent_cur]},
            ],
        },
    }
    _round(runner, "round-3", [], [bogus_resolution])
    after_r3 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert after_r3["validation"]["verdict"] == "insufficient_evidence"
    assert any(bogus_path in reason for reason in after_r3["validation"]["reasons"]), after_r3["validation"]

    clean_resolution = {
        **bogus_resolution,
        "evidence": "old path absent and new path guards zero",
        "evidence_refs": [old_absent_cur, new_fixed_cur],
        "sibling_search": {
            "searched_scope": [old_path, new_path],
            "method": "checked old path is absent and new path guards zero",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {"file_path": old_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [old_absent_cur]},
                {"file_path": new_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [new_fixed_cur]},
            ],
        },
    }
    _round(runner, "round-4", [], [clean_resolution])
    ledger4 = json.loads(evidence_review.read_text())
    after_r4 = ledger4["findings_registry"][0]
    assert after_r4["validation"]["verdict"] == "refuted", after_r4["validation"]
    assert after_r4["status"] == "tombstoned"
    assert ledger4["findings_verdict"] == "PROCEED", ledger4["not_verified"]


def _doc_and_divide_setup(evidence_review):
    """Add DESIGN.md (modified on branch) alongside modified divide.py."""
    subprocess.run(["git", "checkout", "main"], check=True, capture_output=True)
    Path("DESIGN.md").write_text("# Design\nOriginal spec.\n")
    subprocess.run(["git", "add", "DESIGN.md"], check=True)
    subprocess.run(["git", "commit", "-m", "add design doc"], check=True, capture_output=True)
    subprocess.run(["git", "checkout", "change"], check=True, capture_output=True)
    subprocess.run(["git", "merge", "--no-edit", "main"], check=True, capture_output=True)
    Path("DESIGN.md").write_text("# Design\nUpdated claim.\n")
    Path("divide.py").write_text("def divide(value):\n    return 10 / value\n")

    d_cur = {"file_path": "DESIGN.md", "revision": "current", "quote": "Updated claim."}
    d_base = {"file_path": "DESIGN.md", "revision": "baseline", "quote": "Original spec."}
    doc_issue = {
        "severity": "HIGH",
        "category": "correctness",
        "description": "Design mismatch",
        "reach_evidence": "spec reader",
        "was_present_before_pr": False,
        "bug_class": "doc_mismatch",
        "cause": "outdated wording",
        "failure_scenario": "reader misled",
        "evidence_refs": [d_cur],
        "reachability": {"status": "reachable", "reason": "public doc", "evidence_refs": [d_cur]},
        "baseline_attribution": {"status": "introduced", "reason": "changed wording", "evidence_refs": [d_cur, d_base]},
    }
    return doc_issue, d_cur


def _doc_resolution(finding_id, doc_issue, d_cur, *, extra_reach_refs=None, extra_scope=None):
    reach_refs = list(doc_issue["reachability"]["evidence_refs"])
    if extra_reach_refs:
        reach_refs.extend(extra_reach_refs)
    scope = ["DESIGN.md"]
    if extra_scope:
        scope.extend(extra_scope)
    return {
        **doc_issue,
        "finding_id": finding_id,
        "evidence": "verified doc claim is unreachable",
        "reachability": {**doc_issue["reachability"], "status": "unreachable", "evidence_refs": reach_refs},
        "sibling_search": {
            "searched_scope": scope,
            "method": "read doc and references",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{"file_path": "DESIGN.md", "disposition": "not_affected", "evidence_refs": [d_cur]}],
        },
    }


def _divide_fix_resolution(finding_id):
    p_fix = {"file_path": "divide.py", "revision": "current", "quote": "if value == 0:\n        return 0"}
    p_base = {"file_path": "divide.py", "revision": "baseline", "quote": "if value == 0:\n        return 0"}
    return {
        **_issue(),
        "finding_id": finding_id,
        "evidence": "guard restored",
        "evidence_refs": [p_fix],
        "reachability": {"status": "unreachable", "reason": "guard restored", "evidence_refs": [p_fix]},
        "baseline_attribution": {"status": "introduced", "reason": "fixed", "evidence_refs": [p_fix, p_base]},
        "sibling_search": {
            "searched_scope": ["divide.py"],
            "method": "read divide",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{"file_path": "divide.py", "disposition": "fixed", "evidence_refs": [p_fix]}],
        },
    }


def test_untouched_tombstoned_finding_survives_round_3_proceed(evidence_review):
    runner = cast(Any, map_step_runner)
    doc_issue, d_cur = _doc_and_divide_setup(evidence_review)
    _round(runner, "round-1", [doc_issue, _issue()])
    ledger1 = json.loads(evidence_review.read_text())
    by_class = {row["bug_class"]: row["id"] for row in ledger1["findings_registry"]}

    _round(runner, "round-2", [], [_doc_resolution(by_class["doc_mismatch"], doc_issue, d_cur)])
    ledger2 = json.loads(evidence_review.read_text())
    r2_doc = next(row for row in ledger2["findings_registry"] if row["id"] == by_class["doc_mismatch"])
    assert r2_doc["status"] == "tombstoned"
    assert r2_doc["validation"]["verdict"] == "refuted"
    assert "DESIGN.md" in r2_doc["validation"]["file_digests"]

    # Round 3 fixes only divide.py; DESIGN.md stays untouched.
    Path("divide.py").write_text("def divide(value):\n    if value == 0:\n        return 0\n    return 10 / value\n")
    adm3 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-3", provider="claude")
    assert adm3["status"] == "success", adm3
    scope3 = runner._scoped_review_diff("change", None)[1]
    carried_ids = [row["id"] for row in scope3["unresolved_findings"]]
    assert by_class["doc_mismatch"] not in carried_ids
    assert by_class["zero_division"] in carried_ids
    prompt3 = runner._review_resolution_request("", scope3, "monitor")
    assert by_class["doc_mismatch"] not in prompt3
    assert by_class["zero_division"] in prompt3

    assert runner.create_review_bundle()["status"] == "success"
    payload3 = {
        "issues": [],
        "resolved_findings": [_divide_fix_resolution(by_class["zero_division"])],
        "receipt": {"covered_files": adm3["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []},
    }
    runner.capture_review_output("monitor", json.dumps(with_paraphrase(payload3)), "round-3")
    runner.write_review_verdict_ledger(current_run=True)

    ledger3 = json.loads(evidence_review.read_text())
    r3_doc = next(row for row in ledger3["findings_registry"] if row["id"] == by_class["doc_mismatch"])
    assert r3_doc["status"] == "tombstoned"
    assert r3_doc["validation"]["verdict"] == "refuted"
    assert ledger3["findings_verdict"] == "PROCEED", ledger3["not_verified"]


@pytest.mark.parametrize("trigger", ["primary_file", "secondary_ref"])
def test_touched_tombstoned_finding_is_invalidated_and_recarried(evidence_review, trigger):
    runner = cast(Any, map_step_runner)
    doc_issue, d_cur = _doc_and_divide_setup(evidence_review)
    extra_reach_refs = None
    extra_scope = None
    if trigger == "secondary_ref":
        Path("caller.py").write_text("def call_site():\n    return 'safe'\n")
        extra_reach_refs = [{"file_path": "caller.py", "revision": "current", "quote": "return 'safe'"}]
        extra_scope = ["caller.py"]

    _round(runner, "round-1", [doc_issue])
    finding_id = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    _round(
        runner,
        "round-2",
        [],
        [_doc_resolution(finding_id, doc_issue, d_cur, extra_reach_refs=extra_reach_refs, extra_scope=extra_scope)],
    )
    r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert r2["status"] == "tombstoned"
    assert r2["validation"]["verdict"] == "refuted"

    if trigger == "primary_file":
        Path("DESIGN.md").write_text("# Design\nUpdated claim.\nRevised note.\n")
    else:
        Path("caller.py").write_text("def call_site():\n    return 'changed'\n")

    adm3 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-3", provider="claude")
    assert adm3["status"] == "success", adm3
    scope3 = runner._scoped_review_diff("change", None)[1]
    assert finding_id in [row["id"] for row in scope3["unresolved_findings"]]
    assert finding_id in runner._review_resolution_request("", scope3, "monitor")

    # Omitting the invalidated finding fails closed.
    assert runner.create_review_bundle()["status"] == "success"
    payload3 = {
        "issues": [],
        "resolved_findings": [],
        "receipt": {"covered_files": adm3["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []},
    }
    runner.capture_review_output("monitor", json.dumps(with_paraphrase(payload3)), "round-3")
    runner.write_review_verdict_ledger(current_run=True)
    r3 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert r3["validation"]["verdict"] == "insufficient_evidence"
    assert r3["status"] == "downgraded"
    assert r3["severity"] == "needs_investigation"

    # Re-confirming in Round 4 closes it with fresh file_digests.
    if trigger == "secondary_ref":
        extra_reach_refs = [{"file_path": "caller.py", "revision": "current", "quote": "return 'changed'"}]
    _round(
        runner,
        "round-4",
        [],
        [_doc_resolution(finding_id, doc_issue, d_cur, extra_reach_refs=extra_reach_refs, extra_scope=extra_scope)],
    )
    ledger4 = json.loads(evidence_review.read_text())
    r4 = ledger4["findings_registry"][0]
    assert r4["status"] == "tombstoned"
    assert r4["validation"]["verdict"] == "refuted"
    assert "file_digests" in r4["validation"]
    assert ledger4["findings_verdict"] == "PROCEED", ledger4["not_verified"]


def test_legacy_tombstoned_finding_without_file_digests_is_recarried_and_fails_closed(evidence_review):
    runner = cast(Any, map_step_runner)
    doc_issue, d_cur = _doc_and_divide_setup(evidence_review)
    _round(runner, "round-1", [doc_issue])
    finding_id = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    _round(runner, "round-2", [], [_doc_resolution(finding_id, doc_issue, d_cur)])

    ledger2 = json.loads(evidence_review.read_text())
    ledger2["findings_registry"][0]["validation"].pop("file_digests", None)
    evidence_review.write_text(json.dumps(ledger2))

    # Modify an unrelated file so snapshot changes while DESIGN.md stays untouched.
    Path("divide.py").write_text("def divide(value):\n    if value == 0:\n        return 0\n    return 10 / value\n")
    adm3 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-3", provider="claude")
    assert adm3["status"] == "success", adm3
    scope3 = runner._scoped_review_diff("change", None)[1]
    assert finding_id in [row["id"] for row in scope3["unresolved_findings"]]

    assert runner.create_review_bundle()["status"] == "success"
    payload3 = {
        "issues": [],
        "resolved_findings": [],
        "receipt": {"covered_files": adm3["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []},
    }
    runner.capture_review_output("monitor", json.dumps(with_paraphrase(payload3)), "round-3")
    runner.write_review_verdict_ledger(current_run=True)
    r3 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert r3["validation"]["verdict"] == "insufficient_evidence"
    assert r3["status"] == "downgraded"
    assert r3["severity"] == "needs_investigation"


def test_adversarial_quorum_tombstoned_preserves_until_quorum_file_changes(evidence_review):
    runner = cast(Any, map_step_runner)
    Path("helper.py").write_text("def guard(v):\n    return v != 0\n")
    Path("other.py").write_text("VALUE = 1\n")
    current = {"file_path": "divide.py", "revision": "current", "quote": "return 10 / value"}
    baseline = {"file_path": "divide.py", "revision": "baseline", "quote": "if value == 0:\n        return 0"}
    helper_ref = {"file_path": "helper.py", "revision": "current", "quote": "return v != 0"}
    finding = {
        "severity": "IMPORTANT",
        "category": "correctness",
        "file_path": "divide.py",
        "failure_mode": "divide by zero",
        "bug_class": "zero_division",
        "cause": "removed zero guard",
        "failure_scenario": "call divide(0)",
        "evidence_refs": [current],
        "reachability": {"status": "reachable", "reason": "no guard", "evidence_refs": [current]},
        "baseline_attribution": {"status": "introduced", "reason": "guard removed", "evidence_refs": [current, baseline]},
    }

    reviewers = ["blind", "acceptance", "user_experience", "maintainer"]

    def run_adv(round_id, blind_payload, acc_payload):
        adm = runner.begin_review_run(
            review_mode="adversarial", arguments="--adversarial --quick",
            scheduled_reviewers=reviewers, round_id=round_id, provider="claude",
        )
        assert adm["status"] == "success", adm
        assert runner.create_review_bundle()["status"] == "success"
        receipt = {"covered_files": adm["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []}
        first = json.dumps(with_paraphrase({**blind_payload, "receipt": receipt}))
        second = json.dumps(with_paraphrase({**acc_payload, "receipt": receipt}))
        role_envelopes = {}
        for role in ("user_experience", "maintainer"):
            env = json.dumps(with_paraphrase({"all_clear": True, "findings": [], "receipt": receipt}))
            role_envelopes[role] = env
            assert runner.capture_review_output(role, env, round_id)["status"] == "success"
        assert runner.capture_review_output("blind", first, round_id)["status"] == "success"
        assert runner.capture_review_output("acceptance", second, round_id)["status"] == "success"
        report = runner.aggregate_adversarial_findings(
            blind_json=first, acceptance_json=second, role_json=role_envelopes,
        )
        assert runner.capture_review_output("adversarial", json.dumps(report), round_id)["status"] == "success"
        return runner.write_review_verdict_ledger(current_run=True, round_id=round_id)

    run_adv("r1", {"all_clear": False, "findings": [finding]}, {"all_clear": False, "findings": [finding]})
    fid = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]

    base_res = {
        "finding_id": fid,
        "bug_class": "zero_division",
        "cause": "removed zero guard",
        "evidence": "checked guard",
        "evidence_refs": [current],
        "reachability": {"status": "unreachable", "reason": "guarded upstream", "evidence_refs": [current]},
        "baseline_attribution": {"status": "introduced", "reason": "base compared", "evidence_refs": [current, baseline]},
        "sibling_search": {
            "searched_scope": ["divide.py"],
            "method": "inspect divide",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{"file_path": "divide.py", "disposition": "fixed", "evidence_refs": [current]}],
        },
    }
    acc_res = {
        **base_res,
        "sibling_search": {
            "searched_scope": ["divide.py", "helper.py"],
            "method": "inspect divide and helper",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [
                {"file_path": "divide.py", "disposition": "fixed", "evidence_refs": [current]},
                {"file_path": "helper.py", "disposition": "not_affected", "evidence_refs": [helper_ref]},
            ],
        },
    }
    run_adv("r2", {"all_clear": True, "findings": [], "resolved_findings": [base_res]},
            {"all_clear": True, "findings": [], "resolved_findings": [acc_res]})
    r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert r2["status"] == "tombstoned"
    assert r2["validation"]["verdict"] == "refuted"
    assert {"divide.py", "helper.py"} <= set(r2["validation"]["file_digests"])

    # Unrelated change preserves quorum tombstoned finding.
    Path("other.py").write_text("VALUE = 2\n")
    adm3 = runner.begin_review_run(
        review_mode="adversarial", arguments="--adversarial --quick",
        scheduled_reviewers=reviewers, round_id="r3", provider="claude",
    )
    assert adm3["status"] == "success", adm3
    scope3 = runner._scoped_review_diff("change", None)[1]
    assert fid not in [row["id"] for row in scope3["unresolved_findings"]]
    run_adv("r3", {"all_clear": True, "findings": []}, {"all_clear": True, "findings": []})
    ledger3 = json.loads(evidence_review.read_text())
    assert ledger3["findings_registry"][0]["status"] == "tombstoned"
    assert ledger3["findings_verdict"] == "PROCEED", ledger3["not_verified"]

    # Editing helper.py cited by acceptance invalidates quorum closure and re-carries to both reviewers.
    Path("helper.py").write_text("def guard(v):\n    return True\n")
    adm4 = runner.begin_review_run(
        review_mode="adversarial", arguments="--adversarial --quick",
        scheduled_reviewers=reviewers, round_id="r4", provider="claude",
    )
    assert adm4["status"] == "success", adm4
    scope4 = runner._scoped_review_diff("change", None)[1]
    assert fid in [row["id"] for row in scope4["unresolved_findings"]]
    assert fid in runner._review_resolution_request("", scope4, "blind")
    assert fid in runner._review_resolution_request("", scope4, "acceptance")


def test_policy_change_invalidates_tombstoned_closure_and_recarries(evidence_review):
    runner = cast(Any, map_step_runner)
    _round(runner, "round-1", [_issue()])
    fid = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    _round(runner, "round-2", [], [_resolution(fid)])
    assert json.loads(evidence_review.read_text())["findings_registry"][0]["status"] == "tombstoned"

    adm3 = runner.begin_review_run(
        scheduled_reviewers=["monitor"],
        round_id="round-3",
        provider="claude",
        required_checks=["pytest"],
    )
    assert adm3["status"] == "success", adm3
    scope3 = runner._scoped_review_diff("change", None)[1]
    assert fid in [row["id"] for row in scope3["unresolved_findings"]]


def test_deleted_file_tombstoned_closure_preserves_until_recreated(evidence_review):
    runner = cast(Any, map_step_runner)
    deleted_path = "pkg/obsolete.py"
    Path("pkg").mkdir()
    Path(deleted_path).write_text("def divide(value):\n    return 10 / value\n")
    _git_commit_all("add obsolete file")

    _round(runner, "round-1", [_new_branch_file_issue(deleted_path)])
    fid = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    subprocess.run(["git", "rm", deleted_path], check=True, capture_output=True)
    Path("pkg").mkdir(exist_ok=True)
    absent_cur = {"file_path": deleted_path, "revision": "current", "absent": True}
    absent_base = {"file_path": deleted_path, "revision": "baseline", "absent": True}
    resolution = {
        **_new_branch_file_issue(deleted_path),
        "finding_id": fid,
        "evidence": "deleted newly added file",
        "evidence_refs": [absent_cur],
        "reachability": {"status": "unreachable", "reason": "file removed", "evidence_refs": [absent_cur]},
        "baseline_attribution": {"status": "introduced", "reason": "absent in base and now", "evidence_refs": [absent_cur, absent_base]},
        "sibling_search": {
            "searched_scope": [deleted_path],
            "method": "verify deletion",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{"file_path": deleted_path, "symbol": "divide", "disposition": "fixed", "evidence_refs": [absent_cur]}],
        },
    }
    _round(runner, "round-2", [], [resolution])
    r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert r2["status"] == "tombstoned"
    assert r2["validation"]["file_digests"][deleted_path]["current"] == "absent"

    # Editing an unrelated file while deleted_path stays absent preserves closure.
    Path("divide.py").write_text("def divide(value):\n    if value == 0:\n        return 0\n    return 10 / value\n")
    adm3 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-3", provider="claude")
    assert adm3["status"] == "success", adm3
    assert fid not in [row["id"] for row in runner._scoped_review_diff("change", None)[1]["unresolved_findings"]]
    assert runner.create_review_bundle()["status"] == "success"
    payload3 = {
        "issues": [],
        "resolved_findings": [],
        "receipt": {"covered_files": adm3["required_files"], "skipped_files": [], "denied_access": [], "check_evidence": []},
    }
    runner.capture_review_output("monitor", json.dumps(with_paraphrase(payload3)), "round-3")
    runner.write_review_verdict_ledger(current_run=True)
    ledger3 = json.loads(evidence_review.read_text())
    assert ledger3["findings_registry"][0]["status"] == "tombstoned"
    assert ledger3["findings_verdict"] == "PROCEED", ledger3["not_verified"]

    # Recreating deleted_path invalidates the closure and re-carries it.
    Path("pkg").mkdir(exist_ok=True)
    Path(deleted_path).write_text("def divide(value):\n    return 10 / value\n")
    adm4 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-4", provider="claude")
    assert adm4["status"] == "success", adm4
    assert fid in [row["id"] for row in runner._scoped_review_diff("change", None)[1]["unresolved_findings"]]


def test_non_resolved_tombstoned_finding_is_not_recarried_on_snapshot_change(evidence_review):
    runner = cast(Any, map_step_runner)
    ledger = {
        "findings_registry": [
            {
                "id": "RVF-001",
                "source_agent": "role",
                "status": "tombstoned",
                "transition_reason": "contract_incomplete",
                "affected_files": ["divide.py"],
            },
            {
                "id": "RVF-002",
                "source_agent": "monitor",
                "status": "tombstoned",
                "transition_reason": "new_evidence",
                "validation": {"verdict": "refuted", "snapshot": "old", "policy_hash": "p"},
                "affected_files": ["divide.py"],
            },
        ]
    }
    carried = runner._review_carried_findings(ledger, target={"base": "main", "files": []}, policy_hash="p")
    assert carried == []


def test_mode_change_invalidates_tombstoned_closure_and_recarries(evidence_review):
    runner = cast(Any, map_step_runner)
    subprocess.run(["git", "checkout", "main"], check=True, capture_output=True)
    script = Path("script.sh")
    script.write_text("#!/bin/sh\necho ok\n")
    script.chmod(0o644)
    _git_commit_all("add non-executable script on baseline")
    subprocess.run(["git", "checkout", "change"], check=True, capture_output=True)
    subprocess.run(["git", "merge", "--no-edit", "main"], check=True, capture_output=True)
    script.chmod(0o755)

    current = {"file_path": "script.sh", "revision": "current", "quote": "echo ok"}
    baseline = {"file_path": "script.sh", "revision": "baseline", "quote": "echo ok"}
    issue = {
        "severity": "HIGH",
        "category": "correctness",
        "description": "script missing exec bit",
        "reach_evidence": "runner invokes script.sh",
        "was_present_before_pr": False,
        "bug_class": "missing_exec_mode",
        "cause": "script not executable",
        "failure_scenario": "exec script.sh fails with PermissionError",
        "evidence_refs": [current],
        "reachability": {"status": "reachable", "reason": "invoked directly", "evidence_refs": [current]},
        "baseline_attribution": {"status": "introduced", "reason": "mode checked", "evidence_refs": [current, baseline]},
    }
    _round(runner, "round-1", [issue])
    fid = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    res = {
        **issue,
        "finding_id": fid,
        "evidence": "execute bit set to 0755",
        "reachability": {**issue["reachability"], "status": "unreachable"},
        "sibling_search": {
            "searched_scope": ["script.sh"],
            "method": "inspect mode of script.sh",
            "uncertainty": "",
            "scope_expansion": [],
            "occurrences": [{"file_path": "script.sh", "disposition": "fixed", "evidence_refs": [current]}],
        },
    }
    _round(runner, "round-2", [], [res])
    r2 = json.loads(evidence_review.read_text())["findings_registry"][0]
    assert r2["status"] == "tombstoned"
    assert r2["validation"]["file_digests"]["script.sh"]["current"].startswith("mode:0755:sha256:")

    # Remove execute permission without changing content; must invalidate and re-carry.
    script.chmod(0o644)
    adm3 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-3", provider="claude")
    assert adm3["status"] == "success", adm3
    scope3 = runner._scoped_review_diff("change", None)[1]
    assert fid in [row["id"] for row in scope3["unresolved_findings"]]


def test_lazy_finding_resource_allows_admitted_stale_tombstone(evidence_review):
    runner = cast(Any, map_step_runner)
    doc_issue, d_cur = _doc_and_divide_setup(evidence_review)
    _round(runner, "round-1", [doc_issue])
    fid = json.loads(evidence_review.read_text())["findings_registry"][0]["id"]
    _round(runner, "round-2", [], [_doc_resolution(fid, doc_issue, d_cur)])

    Path("DESIGN.md").write_text("# Design\nUpdated claim.\nNew edit.\n")
    adm3 = runner.begin_review_run(scheduled_reviewers=["monitor"], round_id="round-3", provider="claude")
    assert adm3["status"] == "success", adm3
    branch_dir = evidence_review.parent
    round_row = json.loads(evidence_review.read_text())["convergence"]["rounds"][-1]

    meta, created = runner._review_lazy_finding_resource(
        branch_dir, round_row, {"context_access": "full"}, "monitor", f"finding:{fid}",
    )
    assert created is True
    served = json.loads(runner._review_context_read(branch_dir, meta))
    assert served["id"] == fid
    assert served["status"] == "tombstoned"
    assert served["validation"]["verdict"] == "refuted"

    # Preserve diff_only reviewer access restriction.
    with pytest.raises(runner._ReviewResourceDenied):
        runner._review_lazy_finding_resource(
            branch_dir, round_row, {"context_access": "diff_only"}, "other_reviewer", f"finding:{fid}",
        )
    # A diff_only originating_reviewer can read its own admitted stale tombstone.
    diff_only_dir = branch_dir
    diff_only_row = dict(round_row)
    authored = {**served, "originating_reviewer": "blind"}
    diff_only_row["carried_snapshot"] = runner._review_context_store(
        diff_only_dir, json.dumps({"findings": [authored]}),
    )
    diff_only_row.pop("context_lazy", None)
    with pytest.raises(runner._ReviewResourceDenied):
        runner._review_lazy_finding_resource(
            diff_only_dir, diff_only_row, {"context_access": "diff_only"}, "other_reviewer", f"finding:{fid}",
        )
    allowed_meta, allowed_created = runner._review_lazy_finding_resource(
        diff_only_dir, diff_only_row, {"context_access": "diff_only"}, "blind", f"finding:{fid}",
    )
    assert allowed_created is True
    assert json.loads(runner._review_context_read(diff_only_dir, allowed_meta))["id"] == fid


