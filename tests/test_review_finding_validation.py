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
