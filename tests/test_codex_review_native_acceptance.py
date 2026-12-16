"""Verify the installed four-shard review from the evidence its next consumer reads."""
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests import test_codex_review_host as transport
from tests import test_codex_review_native as native

runner = transport.runner
repo = transport.repo


def _case(tmp_path, monkeypatch, *, collect):
    launch = getattr(native, "run_progress_case", None)
    assert callable(launch), "The installed native harness lacks a four-shard progress case"
    result = launch(tmp_path, monkeypatch, collect=collect)
    monkeypatch.chdir(tmp_path)
    directory = Path(".map/feature")
    row, = runner._read_review_ledger(directory)["convergence"]["rounds"]
    binding = row["binding"]
    assert binding["provider"] == "codex" and binding["mode"] == "full"
    assert set(binding["scheduled_reviewers"]) >= set(runner.NORMAL_REVIEWERS)
    changed = subprocess.check_output(["git", "diff", "--name-only", "main"], text=True).splitlines()
    assert len(changed) == 82 and sorted(row["required_files"]) == sorted(changed)
    assert len({shard["id"] for shard in row["shards"]}) == len(row["shards"]) == 4
    assert all(shard["files"] for shard in row["shards"])
    assert sorted(name for shard in row["shards"] for name in shard["files"]) == sorted(changed)
    return directory, row, result


def test_native_admission_shape_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.delenv("MAP_LIVE_CODEX_REVIEW", raising=False)
    directory, row, _ = _case(tmp_path, monkeypatch, collect=False)
    assert not row.get("context_sessions") and not row.get("shard_receipts")
    assert not (directory / "codex-review-budget.json").exists()


@pytest.mark.slow
@pytest.mark.timeout(8700)
@pytest.mark.skipif(os.environ.get("MAP_LIVE_CODEX_REVIEW") != "1", reason="Requires explicit native opt-in")
def test_native_progress_completes_every_required_shard(tmp_path, monkeypatch):
    assert shutil.which("codex"), "The opted-in native lane requires Codex"
    directory, row, result = _case(tmp_path, monkeypatch, collect=True)
    roles = row["binding"]["scheduled_reviewers"]
    shards = {item["id"] for item in row["shards"]}
    required = len(roles) * len(shards)
    assert runner._review_capability_verified(row, directory)
    assert set(row["shard_receipts"]) == {f"default:{role}" for role in roles}
    for role in roles:
        key = f"default:{role}"
        receipts = row["shard_receipts"][key]
        assert set(receipts) == shards
        assert not runner._review_shard_problems(row, directory, "default", role)
        # A missing capture must invalidate the same evidence even after publication.
        partial = dict(receipts)
        missing, _ = partial.popitem()
        damaged = {**row, "shard_receipts": {**row["shard_receipts"], key: partial}}
        problems = runner._review_shard_problems(damaged, directory, "default", role)
        assert any(missing in problem and "missing" in problem for problem in problems)
    progress = json.loads((directory / "codex-review-progress.json").read_bytes())
    account = json.loads((directory / "codex-review-budget.json").read_bytes())
    assert progress["round_id"] == account["round_id"] == row["round_id"]
    assert progress["generation"] == account["generation"]
    assert progress["mode"] == account["mode"] == "progress"
    assert progress["required_completed"] == progress["required_scheduled"] == required
    assert progress["scheduled"] == required + len(shards)
    assert progress["reviewer_invocations"] >= required
    assert progress["collection_status"] == "complete" and progress["cleanup"] == "complete"
    assert result["verdict"]["completeness"]["status"] == row["completeness"]["status"] == "COMPLETE"
    assert 0 < result["interrupt_seconds"] < float("inf")
    print(json.dumps({"files": len(row["required_files"]), "shards": len(shards),
                      "roles": roles, "probes": required, "coverage_receipts": required,
                      "interrupt_seconds": result["interrupt_seconds"], "verdict": "COMPLETE",
                      **{k: progress[k] for k in ("scheduled", "completed", "wall_time", "reviewer_invocations")}}))


@pytest.mark.parametrize("reason", ["host", "inactivity"])
def test_stalls_without_optimizations(repo, monkeypatch, reason):
    """Recompute snapshots and withhold the delivery echo even on repeated tool calls."""
    delivery = transport.admitted_delivery()
    clock = Mock(return_value=0.0)
    budget = transport.driver.Budget(transport.driver.Limits.parse(host_timeout=5, inactivity_timeout=3),
                                     clock=clock)
    budget.select("default:monitor")
    delivery.budget = budget
    client = object.__new__(transport.host.CodexReviewHost)
    client.thread_id, client.active_turn = "thread", "turn"
    client.record_events, client.budget = False, budget
    client.on_event, client.on_tool = delivery.observe, delivery.respond
    replies = []
    client.send = replies.append
    computations = 0

    def uncached(*args, **kwargs):
        nonlocal computations
        target = runner._review_target_compute(*args, **kwargs)
        computations += 1
        if reason == "host":
            clock.return_value += 5
            budget.check()
        return target

    monkeypatch.setattr(runner, "_review_target", uncached)
    with pytest.raises(transport.driver.BudgetExpired) as expired:
        for index in range(4):
            client.handle({"method": "item/tool/call", "id": index, "params": {
                "threadId": "thread", "turnId": "turn", "tool": "review_context",
                "arguments": {}, "callId": str(index)}})
            clock.return_value += 1
    assert expired.value.reasons == (reason,)
    before_inspection = computations
    assert before_inspection > 0 and delivery.transfers == 0
    if reason == "host":
        assert not replies and budget.job.host_time == 5
    else:
        pages = [json.loads(item["result"]["contentItems"][0]["text"]) for item in replies]
        assert len(pages) == 3 and len({page["content"] for page in pages}) == 1
        assert delivery.refresh()["pending_chunk"]["offset"] == 0
    print(json.dumps({"reason": reason, "uncached_computations": before_inspection,
                      "replays": max(0, len(replies) - 1), "elapsed": budget.overall}))


@pytest.mark.parametrize("reply_first", [False, True])
def test_interrupt_waits_for_outstanding_call_after_fast_turn(reply_first):
    client = Mock()

    def done(turn, status):
        return {"method": "turn/completed", "params": {"threadId": "thread",
                "turn": {"id": turn, "status": status}}}

    response = {"id": -3, "result": {"turn": {"id": "held"}}}
    request = {"method": "item/tool/call", "id": 8, "params": {"threadId": "thread",
               "turnId": "held", "tool": "review_context"}}
    success = {"id": -1, "result": {}}
    cancelled = done("held", "interrupted")
    client.receive.side_effect = [
        done("fast", "completed"), {"id": -2, "result": {"turn": {"id": "fast"}}},
        *([response, request] if reply_first else [request, response]),
        *([success, cancelled] if reply_first else [cancelled, success]),
    ]
    assert native._probe_interrupt(client, "thread") >= 0
    assert [call.args[0]["method"] for call in client.send.call_args_list] == [
        "turn/start", "turn/start", "turn/interrupt"]
    assert client.send.call_args.args[0]["params"]["turnId"] == "held"
    assert all(call.args[0] != request for call in client.handle.call_args_list)
