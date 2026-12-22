import sys
from pathlib import Path

import pytest

from tests.test_codex_review_isolation import observations
from tests.test_review_hot_scope import _capture_roster, _git, runner
from tests.test_review_hot_scope import hot_scope_repo as _repo

hot_scope_repo = _repo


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
    assert all(r["capability_enforcement"] == "unverified" for r in row["receipts"].values())
    assert runner.write_stage_gate("review", "ready", branch="feature")["status"] == "success"
