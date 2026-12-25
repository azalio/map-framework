"""Incomplete evidence stays resumable until the round ends."""

import copy
import json
import sys
from pathlib import Path

import pytest

from tests import test_review_verdict_ledger as ledger_tests
from tests.review_context_helpers import install_test_codex_host
from tests.review_paraphrase_helpers import with_paraphrase

runner = ledger_tests.map_step_runner
branch_workspace = ledger_tests.branch_workspace
review_git_workspace = ledger_tests.review_git_workspace


def _record_computed_verdict(workspace: Path, round_id: str) -> None:
    """Stamp a pending round as having reached a (blocking) verdict, as a written ledger would."""
    path = workspace / "review-verdict-ledger.json"
    ledger = json.loads(path.read_text())
    row = next(item for item in ledger["convergence"]["rounds"] if item["round_id"] == round_id)
    row.update({"verdict": "BLOCK", "completeness": {"status": "INCOMPLETE", "reasons": ["earlier attempt"]}})
    path.write_text(json.dumps(ledger))


def _codex_receipt(role, prompt, ordering):
    """Deliver once, then renew the same reader and use its current token on retry."""
    context = prompt["context_transport"]["context_id"]
    agent = f"reader-{ordering}-{role}"
    state = runner.bind_review_context(role, context, agent, "3", ordering=ordering)
    assert state["isolation"]["status"] == "verified", state
    sid = state["session_id"]
    while state["status"] == "context_pending":
        pending = state["remaining"][0]
        request = {"type": "context_request", "context_id": context,
                   "resource_id": pending["resource_id"], "offset": pending["offset"]}
        chunk = runner.serve_review_context(role, json.dumps(request), "3", session_id=sid, agent_id=agent)
        assert chunk["status"] == "context_response", chunk
        state = runner.ack_review_context(sid, agent, json.dumps(chunk), "3")
    assert state["status"] == "context_ready", state
    return {"session_id": sid, "finalization_token": state["finalization_token"]}


def _capture_codex(prompts, receipt, flags):
    adversarial = "--adversarial" in flags
    if adversarial:
        statuses = ledger_tests._produced_adversarial_report(receipt=receipt)["reviewer_status"]
        replies = {role: {**status["raw"], "reviewer": role} for role, status in statuses.items()}
    else:
        replies = {"monitor": {**ledger_tests._codex_monitor(finding=True), "receipt": receipt}}
    for ordering in (("default", "reverse") if "--compare-orderings" in flags else ("",)):
        encoded = {}
        for role, reply in replies.items():
            proof = _codex_receipt(role, prompts[role], ordering)
            encoded[role] = json.dumps({**reply, "context_receipt": proof})
            kind = "review-monitor" if role == "monitor" else role
            checked = runner.detect_truncated_agent_output(encoded[role], agent_kind=kind)
            assert checked["truncated"] is False, checked
            result = runner.capture_review_output(role, encoded[role], "3", ordering=ordering)
            assert result["status"] == "success", result
        if adversarial:
            report = runner.aggregate_adversarial_findings(
                blind_json=encoded["blind"], edge_case_json=encoded["edge_case"],
                acceptance_json=encoded["acceptance"],
                role_json={role: encoded[role] for role in ("maintainer", "user_experience")},
            )
            result = runner.capture_review_output("adversarial", json.dumps(report), "3", ordering=ordering)
            assert result["status"] == "success", result
    return runner.write_review_verdict_ledger(current_run=True)


@pytest.mark.parametrize("flags", ["", "--compare-orderings", "--adversarial", "--adversarial --compare-orderings"])
@pytest.mark.parametrize("gap", ["scope", "denied", "check", "codex"])
def test_pending_third_round_resumes_across_restart(review_git_workspace, flags, gap, monkeypatch):
    """Keep incomplete third attempts resumable and count only terminal attempts."""
    workspace = review_git_workspace
    profile = Path(".claude/agents/review-reader.md")
    profile.parent.mkdir(parents=True)
    profile.write_text("---\nname: review-reader\ntools: Read, Glob, Grep\n---\n")
    provider = "codex" if gap == "codex" else "claude"
    if provider == "codex":
        install_test_codex_host(runner, monkeypatch)
    for round_id in ("1", "2"):
        assert runner.begin_review_run(arguments=flags, mode="lightweight", provider=provider, round_id=round_id)["status"] == "success"
        _record_computed_verdict(workspace, round_id)
        assert runner.abandon_review_round(round_id, reason="Explicitly cancel earlier attempt")["status"] == "success"
    admission = runner.begin_review_run(arguments=flags, mode="lightweight", provider=provider, round_id="3")
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle()["status"] == "success"
    if provider == "codex":
        builder = runner.build_adversarial_review_prompts if "--adversarial" in flags else runner.build_review_prompts
        prompts = builder()["prompts"]
    receipt = {"covered_files": admission["required_files"], "skipped_files": [],
               "denied_access": [], "check_evidence": []}
    incomplete = copy.deepcopy(receipt)
    if gap in {"scope", "codex"}:
        incomplete["covered_files"] = []
        incomplete["skipped_files"] = ["writer.py"]
    elif gap == "denied":
        incomplete["denied_access"] = [admission["required_files"][0]]
    elif gap == "check":
        incomplete["check_evidence"] = ["unrecorded-check"]

    def capture(value):
        """Capture the same finding with the supplied evidence receipt."""
        if provider == "codex":
            return _capture_codex(prompts, value, flags)
        if "--adversarial" in flags:
            report = ledger_tests._produced_adversarial_report(receipt=value)
            return ledger_tests._capture_aggregate(report, "3", flags)
        payload = {**with_paraphrase(ledger_tests._monitor_with_critical()), "receipt": value}
        for ordering in (("default", "reverse") if "--compare-orderings" in flags else ("",)):
            assert runner.capture_review_output("monitor", json.dumps(payload), "3", ordering=ordering)["status"] == "success"
        return runner.write_review_verdict_ledger(current_run=True)

    result = capture(incomplete)
    assert result["status"] == "success", result
    ledger = json.loads((workspace / "review-verdict-ledger.json").read_text())
    row = ledger["convergence"]["rounds"][-1]
    assert ledger["completeness"]["status"] == ("BLOCKED" if gap == "denied" else "INCOMPLETE")
    assert ledger["code_approval"]["approved"] is False
    assert ledger["findings_registry"]
    assert ledger["convergence"]["completed_rounds"] == 0
    assert ledger["convergence"]["attempted_rounds"] == 2
    assert ledger["convergence"]["outcome"] == "incomplete"
    assert not {"completed_at", "submission_digest", "covered_files"}.intersection(row)
    assert runner.review_round_scope()["kind"] == "full"
    _, gate = ledger_tests._review_cli("write_stage_gate", "review", "ready", "review.md", "pending")
    assert gate["status"] == "error"
    proc, resumed = ledger_tests._review_cli("begin_review_run", f"--arguments={flags}", "--mode", "lightweight",
                                            "--provider", provider, "--round-id", "3")
    assert proc.returncode == 0 and resumed["resumed"] and not resumed["completed"], resumed
    assert resumed["target"] == runner._review_cli_target(admission["target"])  # CLI stdout is compact (#627)
    assert runner.begin_review_run(arguments=flags, mode="lightweight", provider=provider, round_id="4")["status"] == "error"
    corrected = capture(receipt)
    assert corrected["status"] == "success", corrected
    after = runner._read_review_ledger(workspace)
    assert [f["id"] for f in after["findings_registry"]] == [f["id"] for f in ledger["findings_registry"]]
    assert after["completeness"]["status"] == "COMPLETE", after["completeness"]
    assert after["convergence"]["completed_rounds"] == 1
    assert after["convergence"]["attempted_rounds"] == 3
    assert after["convergence"]["outcome"] == "incomplete"
    assert runner.write_review_verdict_ledger(current_run=True)["convergence"] == after["convergence"]
    assert runner.capture_review_output("monitor", "{}", "3")["status"] == "error"
    assert runner.begin_review_run(arguments=flags, mode="lightweight", provider=provider, round_id="4")["status"] == "success"


@pytest.mark.parametrize("failed_first", [False, True])
def test_required_check_can_finish_after_pending_ledger(review_git_workspace, failed_first):
    """Allow missing or failed checks to be retried before sealing the round."""
    workspace = review_git_workspace
    marker = workspace / "check-ready"
    command = [sys.executable, "-c", f"from pathlib import Path; raise SystemExit(0 if Path({str(marker)!r}).exists() else 1)"]
    admission = ledger_tests._admit_receipt_review(runner, required_checks=["suite"], check_specs={"suite": command})
    payload = {**with_paraphrase(ledger_tests._monitor_no_issues()), "receipt": {
        "covered_files": admission["required_files"], "skipped_files": [],
        "denied_access": [], "check_evidence": ["suite"]}}
    # An authenticated failed observation plus completed reviewer receipts now
    # completes collection (but denies approval). Keep the reviewer pending while
    # exercising retry; a missing check may still follow an already-read receipt.
    if not failed_first:
        assert runner.capture_review_output("monitor", json.dumps(payload), "receipt")["status"] == "success"
    if failed_first:
        _, check = ledger_tests._review_cli("run_test_gate", "--check-id", "suite")
        assert check["passed"] is False
    result = runner.write_review_verdict_ledger(current_run=True)
    assert result["code_approval"]["approved"] is False
    assert result["convergence"].get("attempted_rounds", 0) == 0
    marker.touch()
    proc, check = ledger_tests._review_cli("run_test_gate", "--check-id", "suite")
    assert proc.returncode == 0 and check["passed"], check
    if failed_first:
        assert runner.capture_review_output("monitor", json.dumps(payload), "receipt")["status"] == "success"
    proc, completed = ledger_tests._review_cli("write_review_verdict_ledger", "--current-run")
    assert proc.returncode == 0 and completed["code_approval"]["approved"], completed
    assert completed["convergence"]["completed_rounds"] == 1
    ledger = json.loads((workspace / "review-verdict-ledger.json").read_text())
    assert ledger["execution_checks"]["suite"]["passed"] is True
    assert len(ledger["execution_check_history"]) == int(failed_first)


@pytest.mark.parametrize("changed", ["arguments", "provider", "checks", "round_id", "target"])
def test_inferred_mode_resume_preserves_all_other_bindings(review_git_workspace, changed):
    """Restore only the inferred mode; never silently rebind a pending review."""
    workspace = review_git_workspace
    admission = runner.begin_review_run(mode="lightweight", round_id="pending")
    assert admission["status"] == "success"
    assert runner.create_review_bundle()["status"] == "success"
    assert runner.capture_review_output("monitor", json.dumps(with_paraphrase(ledger_tests._monitor_no_issues())), "pending")["status"] == "success"
    runner.write_review_verdict_ledger(current_run=True)
    assert runner.begin_review_run(mode="full")["status"] == "error"
    resumed = runner.begin_review_run(mode="full", resume_admitted_mode=True)
    assert resumed["resumed"] and resumed["round_id"] == "pending"
    assert resumed["mode"] == "lightweight" and resumed["scheduled_reviewers"] == ["monitor"]
    before = (workspace / "review-verdict-ledger.json").read_bytes()
    kwargs = {"mode": "full", "resume_admitted_mode": True}
    if changed == "arguments":
        kwargs["arguments"] = "new focus"
    elif changed == "provider":
        kwargs["provider"] = "claude"
    elif changed == "checks":
        kwargs["required_checks"] = ["new-check"]
    elif changed == "round_id":
        kwargs["round_id"] = "different"
    else:
        Path("writer.py").write_text("VALUE = 2\n")
    assert runner.begin_review_run(**kwargs)["status"] == "error"
    assert (workspace / "review-verdict-ledger.json").read_bytes() == before
    assert runner.abandon_review_round("pending", reason="Review inputs intentionally changed")["status"] == "success"
    new = runner.begin_review_run(mode="full", resume_admitted_mode=True)
    assert new["status"] == "success" and new["resumed"] is False
    assert new["scheduled_reviewers"] == list(runner.NORMAL_REVIEWERS)
