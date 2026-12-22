"""Performance claims cross the Actor and Monitor steps using actual consumer results."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_review_context_delivery import bind, final_envelope, prepare, runner
from tests.test_review_context_delivery import repository as _repository
from tests.test_review_context_file_delivery import (
    acknowledge,
    file_ack,
    read_nonce,
    serve_batch,
    serve_file,
)
from tests.test_review_trusted_policy import SCRIPTS

repository = _repository
__all__ = ["repository"]


def measure_delivery(root, monkeypatch, *, batch, mode):
    monkeypatch.chdir(root)
    state = bind(prepare(base_ref="main", provider="native")["monitor"])
    ledger = json.loads((root / ".map/feature/review-verdict-ledger.json").read_text())
    session = ledger["convergence"]["rounds"][-1]["context_sessions"][state["session_id"]]
    required = sorted(session["required"])
    received = [name for name, resource in session["required"].items()
                if session["offsets"].get(name, 0) == resource["bytes"]]
    requests = 0
    expected_text = (root / "code.py").read_text().strip()
    observed_text = None
    while state["status"] == "context_pending":
        served = serve_batch(state) if batch and mode != "missing" else serve_file(state)
        requests += 1
        delivered = served.get("resources", [served["resource_id"]])
        received.extend(delivered)
        if any(name.startswith("source_") for name in delivered):
            lines = Path(served["path"]).read_text().splitlines()
            observed_text = next((line for line in lines if line == expected_text), None)
        state = acknowledge(state, file_ack(state, served, read_nonce(served)))
        if mode == "missing":
            break
    envelope = final_envelope(state) if state["status"] == "context_ready" else {"verdict": "approved"}
    if mode == "error":
        envelope["context_receipt"]["finalization_token"] = "wrong"
    capture = runner.capture_review_output("monitor", json.dumps(envelope), "delivery-round", branch="feature")
    return ({"resources": required, "source": expected_text},
            {"resources": sorted(received), "source": observed_text}, int(capture["status"] != "success"), requests)


def workflow_step(repo, *args, data=None):
    cmd = [sys.executable, str(SCRIPTS / "map_orchestrator.py"), *args, "--branch", "feature"]
    result = subprocess.run(cmd, cwd=repo, env={**os.environ, "CLAUDE_PROJECT_DIR": str(repo)},
                            input=json.dumps(data) if data is not None else None,
                            capture_output=True, text=True, timeout=30, check=False)
    assert result.stdout, result.stderr
    payload = json.loads(result.stdout)
    rejected = payload.get("valid") is False or payload.get("status") == "error"
    assert result.returncode == int(rejected), payload
    return payload


@pytest.mark.parametrize(("mode", "status", "reason"), [
    ("complete", "confirmed", "faster"),
    ("missing", "rejected", "result"),
    ("error", "rejected", "error"),
    ("overlap", "not_confirmed", "overlap"),
])
def test_monitor_speedup_from_delivery(repository, tmp_path_factory, monkeypatch, mode, status, reason):
    candidate = tmp_path_factory.mktemp("candidate") / "repo"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(candidate), "HEAD"], cwd=repository, check=True)
    expected, old_result, old_errors, old_requests = measure_delivery(
        repository, monkeypatch, batch=False, mode="complete")
    required, new_result, new_errors, new_requests = measure_delivery(
        candidate, monkeypatch, batch=True, mode=mode)
    assert required == expected
    assert old_errors == 0 and old_result == expected and new_requests < old_requests
    if mode == "missing":
        assert set(new_result["resources"]) < set(required["resources"]) and new_result["source"] is None
    if mode == "error":
        assert new_result == expected and new_errors > 0

    def samples(result, errors, durations):
        return {"workload": "feature review", "samples": [
            {"elapsed_ms": ms, "result": result, "errors": errors} for ms in durations]}

    claim = {"expected": expected,
             "baseline": samples(old_result, old_errors, [90, 92, 91]),
             "candidate": samples(new_result, new_errors, [88, 93, 89] if mode == "overlap" else [60, 59, 61])}
    state_path = repository / ".map/feature/step_state.json"
    state_path.write_text(json.dumps({"current_step_id": "2.3", "current_subtask_id": "ST-001",
                                      "subtask_sequence": ["ST-001"], "pending_steps": ["2.3", "2.4"]}))
    actor = workflow_step(repository, "validate_step", "2.3", "--benchmark", data=claim)
    assert actor["valid"], actor
    monitor = workflow_step(repository, "validate_step", "2.4", "--recommendation", "proceed")
    assert monitor["valid"] is (status == "confirmed"), monitor
    report = monitor["benchmark"]
    assert report["status"] == status and reason in report["reason"]
    assert report["measurements"] == claim
    assert ("2.4" in json.loads(state_path.read_text())["completed_steps"]) is monitor["valid"]
    if status == "confirmed":
        reopened = workflow_step(repository, "reopen_for_fixes")
        assert reopened["status"] == "reopened", reopened
        stale = workflow_step(repository, "validate_step", "2.4", "--recommendation", "proceed")
        assert not stale["valid"] and stale["benchmark"]["status"] == "not_confirmed"


@pytest.mark.parametrize(("change", "status"), [
    ("wrong-on-both", "rejected"), ("mixed-workloads", "not_confirmed"),
    ("single-pair", "not_confirmed"), ("confirmed", "confirmed"),
])
def test_wave_benchmark_gates_recording_and_completion(repository, change, status):
    directory = repository / ".map/feature"
    directory.mkdir(parents=True)
    state_path = directory / "step_state.json"
    state_path.write_text(json.dumps({"subtask_sequence": ["ST-001", "ST-002"],
                                      "subtask_phases": {"ST-001": "2.3", "ST-002": "2.4"}}))
    result = False if change == "wrong-on-both" else 0
    count = 1 if change == "single-pair" else 2
    before = {"workload": "read", "samples": [{"elapsed_ms": 70, "result": result, "errors": 0}] * count}
    after = {"workload": "write" if change == "mixed-workloads" else "read",
             "samples": [{"elapsed_ms": 50, "result": result, "errors": 0}] * count}
    evidence = {"expected": 0, "baseline": before, "candidate": after}
    actor = workflow_step(repository, "validate_wave_step", "ST-001", "2.3", "--benchmark", data=evidence)
    assert actor["valid"] and actor["benchmark"]["status"] == status
    record = workflow_step(repository, "record_subtask_result", "ST-001", "valid")
    assert (record["status"] == "success") is (status == "confirmed")
    monitor = workflow_step(repository, "validate_wave_step", "ST-001", "2.4")
    assert monitor["valid"] is (status == "confirmed") and monitor["benchmark"]["status"] == status
    other = workflow_step(repository, "validate_wave_step", "ST-002", "2.4")
    assert other["valid"] and "benchmark" not in other
    if status == "confirmed":
        state = json.loads(state_path.read_text())
        state["subtask_retry_counts"] = {"ST-001": 1}
        state_path.write_text(json.dumps(state))
        retry = workflow_step(repository, "validate_wave_step", "ST-001", "2.4")
        assert not retry["valid"] and retry["benchmark"]["status"] == "not_confirmed"
