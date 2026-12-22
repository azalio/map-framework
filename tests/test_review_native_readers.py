import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.load_tolerance import LOAD_DEADLINE
from tests.review_paraphrase_helpers import with_paraphrase
from tests.test_codex_review_isolation import observations
from tests.test_review_context_delivery import (
    bind,
    deliver_all,
    delivery_round,
    prepare,
    serve,
)
from tests.test_review_context_delivery import repository as _repository
from tests.test_review_hot_scope import _capture_roster, _git, runner
from tests.test_review_hot_scope import hot_scope_repo as _repo
from tests.test_review_trusted_policy import SCRIPTS

hot_scope_repo = _repo
repository = _repository


@pytest.fixture(autouse=True)
def validate_replies(monkeypatch):
    """Run the skill's response validator on each reader handback before capture."""
    capture = runner.capture_review_output

    def checked_capture(role, payload, *args, **kwargs):
        if role != "adversarial":  # Produced by the aggregator from validated replies.
            kind = "review-monitor" if role == "monitor" else role
            checked = runner.detect_truncated_agent_output(payload, agent_kind=kind)
            assert checked["truncated"] is False, checked
        return capture(role, payload, *args, **kwargs)

    monkeypatch.setattr(runner, "capture_review_output", checked_capture)


def _ready(*, enforce):
    env = {**os.environ, "MAP_REVIEW_LEDGER_ENFORCE": enforce}
    env.pop("MAP_REVIEW_HOST", None)
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "map_step_runner.py"), "write_stage_gate", "review", "ready", "review.md"],
        env=env, text=True, capture_output=True, timeout=LOAD_DEADLINE, check=False,
    )
    status = json.loads(result.stdout)["status"]
    if status == "success":
        assert result.returncode == 0, result
    return status


@pytest.mark.parametrize("defect,check", [
    ("valid", None),
    ("unknown", "outer"), ("unknown", "nested"),
    ("missing", "outer"), ("missing", "nested"),
    ("malformed", "outer"), ("malformed", "nested"),
    ("enabled", "external_mcp"), ("enabled", "network"), ("enabled", "shell"),
    ("enabled", "approvals"), ("enabled", "delegation"), ("unsupported", "host_evidence"),
])
def test_isolation_failures(repository, monkeypatch, defect, check):
    """One broken host observation prevents both delivery and ready, including legacy opt-out."""
    def faulty(*args):
        host = {**observations(*args), "codex_version": "0.177.4"}
        if defect == "unsupported":
            return None
        if defect == "unknown":
            host[check].append("unexpected.tool")
        elif defect == "missing":
            del host[check]
        elif defect == "malformed":
            host[check] = {"private": "do not log"}
        elif defect == "enabled":
            host[check] = True
        return host

    admitted = runner.begin_review_run(mode="lightweight", round_id="delivery-round", provider="codex", branch="feature")
    assert admitted["status"] == "success" and admitted["scheduled_reviewers"] == ["monitor"], admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    monkeypatch.setattr(runner, "_codex_host_observations", faulty)
    state = bind(entry)
    diagnostic = state["isolation"]
    if defect == "valid":
        assert diagnostic["status"] == "verified"
        ready = deliver_all(state)
        capture = runner.capture_review_output("monitor", _monitor_reply(ready), "delivery-round", branch="feature")
        assert capture["status"] == "success", capture
        assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["status"] == "success"
        ledger = runner._read_review_ledger(repository / ".map/feature")
        assert ledger["completeness"]["status"] == "COMPLETE", ledger["completeness"]
        assert ledger["code_approval"]["approved"] and ledger["computed_verdict"] == "PROCEED"
        assert _ready(enforce="1") == "success"
        assert delivery_round()["receipts"]["default:monitor"]["capability_enforcement"] == "verified"
        return
    assert diagnostic["status"] == ("unsupported" if defect == "unsupported" else "failed")
    assert diagnostic["failures"] == [check]
    assert diagnostic["map_version"] == "unknown" and diagnostic["reviewer"] == "monitor"
    assert diagnostic["codex_version"] == ("unknown" if defect == "unsupported" else "0.177.4")
    assert diagnostic["recovery"] == "host_change"
    assert diagnostic["write_status"] == ("missing_evidence" if defect == "unsupported" else "recognized_denial")
    assert diagnostic["unexpected_tools"] == {
        surface: ["unexpected.tool"] if defect == "unknown" and surface == check else []
        for surface in ("outer", "nested")
    }
    assert "do not log" not in json.dumps(diagnostic)
    assert "value = 2" not in entry["prompt"]
    refused = serve(state, "source_000000", 0)
    assert refused["status"] == "error" and "content" not in refused and "path" not in refused
    session = delivery_round()["context_sessions"][state["session_id"]]
    assert session["offsets"] == {} and session["pending"] is None
    assert "finalization_token" not in session
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["status"] == "success"
    ledger = runner._read_review_ledger(repository / ".map/feature")
    assert ledger["completeness"]["status"] == "INCOMPLETE"
    assert ledger["computed_verdict"] != "PROCEED" and not ledger["code_approval"]["approved"]
    assert all(f["source_agent"] == "operator" and f["category"] == "workflow" for f in ledger["findings_registry"])
    assert "unexpected.tool" not in json.dumps(ledger["findings_registry"])
    assert _ready(enforce="0") == "error"
    assert not (repository / ".map/feature/review-gate.json").exists()


def _monitor_reply(state, *, finding=False):
    issues = [{
        "severity": "HIGH", "category": "correctness", "description": "Unexpected change to the default",
        "file_path": "code.py", "was_present_before_pr": False, "reach_evidence": "code.py:1 changes value",
    }] if finding else []
    return json.dumps(with_paraphrase({
        "verdict": "needs_revision" if finding else "approved", "issues": issues, "valid": not finding,
        "summary": "The default is now 2.", "passed_checks": [], "failed_checks": ["default"] if finding else [],
        "evidence": [{"file_path": "code.py", "line_range": "1", "quote": "value = 2", "relevance": "Default"}],
        "receipt": {"covered_files": ["code.py"], "skipped_files": [], "denied_access": [], "check_evidence": []},
        "context_receipt": {"session_id": state["session_id"], "finalization_token": state["finalization_token"]},
    }))


@pytest.mark.parametrize("renew", [False, True])
def test_capture_after_continuity_loss(repository, monkeypatch, renew):
    entry = prepare()["monitor"]
    state = deliver_all(bind(entry))
    payload = _monitor_reply(state)
    with monkeypatch.context() as lost:
        lost.setattr(runner, "_codex_host_observations", lambda *_: None)
        if renew:
            assert bind(entry)["isolation"]["status"] == "unsupported"
        capture = runner.capture_review_output("monitor", payload, "delivery-round", branch="feature")
    assert capture["status"] == "error"
    assert state["finalization_token"] not in json.dumps(capture)
    assert not (repository / ".map/feature/review-agent-monitor.json").exists()
    assert "default:monitor" not in delivery_round()["receipts"]


def test_failed_reader_preserves_verified_findings(repository, monkeypatch):
    entries = prepare()
    state = deliver_all(bind(entries["monitor"]))
    accepted = runner.capture_review_output("monitor", _monitor_reply(state, finding=True), "delivery-round", branch="feature")
    assert accepted["status"] == "success", accepted
    directory = repository / ".map/feature"
    receipt = delivery_round()["receipts"]["default:monitor"]
    report = (directory / receipt["artifact"]).read_bytes()
    monkeypatch.setattr(runner, "_codex_host_observations", lambda *_: None)
    peer = bind(entries["predictor"], role="predictor", agent="other-thread")
    assert peer["isolation"]["status"] == "unsupported"
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["status"] == "success"
    ledger = runner._read_review_ledger(directory)
    assert ledger["completeness"]["status"] == "INCOMPLETE"
    assert not ledger["code_approval"]["approved"] and ledger["computed_verdict"] != "PROCEED"
    assert delivery_round()["receipts"]["default:monitor"] == receipt
    assert (directory / receipt["artifact"]).read_bytes() == report
    finding, = [f for f in ledger["findings_registry"] if f["category"] != "workflow"]
    assert finding["source_agent"] == "monitor" and finding["claim"] == "Unexpected change to the default"
    assert receipt["capability_enforcement"] == "verified"


@pytest.mark.parametrize("provider", ["codex", "native", "claude"])
@pytest.mark.parametrize("gates", ["strict", "shadow"])
@pytest.mark.parametrize("mode", ["normal", "adversarial", "compare_orderings"])
@pytest.mark.usefixtures("hot_scope_repo")
def test_native_readers_can_approve(provider, gates, mode, monkeypatch):
    if provider == "codex":
        monkeypatch.setattr(runner, "_codex_host_observations", observations)
    _git("checkout", "main")
    Path(".map").mkdir(exist_ok=True)
    Path(".map/config.yaml").write_text(f"review:\n  security_gates: {gates}\n")
    profile = Path(".codex/agents/review-reader.toml")
    profile.parent.mkdir(parents=True)
    profile.write_bytes((Path(__file__).resolve().parents[1] / profile).read_bytes())
    _git("add", "-f", ".map/config.yaml", str(profile))
    _git("commit", "-qm", "policy")
    _git("checkout", "feature")
    _git("merge", "--ff-only", "main")
    Path("src/other/helper.py").write_text("def noop():\n    return 42\n")
    _git("commit", "-qam", "change")
    arguments = {"normal": "", "adversarial": "--adversarial",
                 "compare_orderings": "--adversarial --compare-orderings"}[mode]
    admission = runner.begin_review_run(
        branch="feature", round_id="native-1", provider=provider, arguments=arguments,
        required_checks=["suite"], check_specs={"suite": [sys.executable, "-I", "-c", "print(42)"]},
        check_timeouts={"suite": 15},
    )
    assert admission["status"] == "success" and admission["review_mode"] == mode, admission
    assert admission["target"]["security_gate_policy"]["mode"] == gates
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    assert runner.run_test_gate(check_id="suite", branch="feature")["passed"]
    builder = runner.build_review_prompts if mode == "normal" else runner.build_adversarial_review_prompts
    prompts = builder(branch="feature")
    assert prompts["status"] == "success", prompts
    for ordering in (["default", "reverse"] if mode == "compare_orderings" else [""]):
        _capture_roster(
            admission, prompts["prompts"], "native-1", ordering=ordering,
            monitor_payload={
                "verdict": "approved", "issues": [], "valid": True, "summary": "The helper returns 42.",
                "passed_checks": ["src/other/helper.py"], "failed_checks": [],
                "evidence": [{"file_path": "src/other/helper.py", "line_range": "2",
                              "quote": "return 42", "relevance": "Return value"}],
            },
            role_payloads={"predictor": {
                "risk_assessment": "low", "confidence": 0.95,
                "evidence": [{"source": "git_diff", "quote": "return 42"}],
                "predicted_state": {"breaking_changes": []},
            }},
        )
        directory = Path(".map/feature")
        pending = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
        for role in admission["scheduled_reviewers"]:
            receipt = pending["receipts"][f"{ordering or 'default'}:{role}"]
            payload = (directory / receipt["artifact"]).read_text()
            kind = "review-monitor" if role == "monitor" else role
            checked = runner.detect_truncated_agent_output(payload, agent_kind=kind)
            assert checked["truncated"] is False, checked
    result = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert result["status"] == "success", result
    ledger = runner._read_review_ledger(Path(".map/feature"))
    assert ledger["completeness"]["status"] == "COMPLETE", ledger["completeness"]
    assert ledger["computed_verdict"] == "PROCEED", result
    assert ledger["code_approval"]["approved"]
    row = ledger["convergence"]["rounds"][-1]
    assert row["capability"]["runtime_isolation"] == "unverified"
    assert row["capability"]["provider"] == provider
    if provider == "codex":
        assert row["capability"]["sandbox_mode"] == "read-only"
    enforcement = "verified" if provider == "codex" else "unverified"
    assert all(r["capability_enforcement"] == enforcement for r in row["receipts"].values())
    assert runner.write_stage_gate("review", "ready", branch="feature")["status"] == "success"
    assert _ready(enforce="1") == "success"
