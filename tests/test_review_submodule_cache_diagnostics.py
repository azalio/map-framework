"""Lookup telemetry reports real cache decisions without changing review evidence."""

import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.review_submodule_fixtures import (
    TargetCalls,
    git_at,
    git_path,
    make_repository,
)
from tests.test_review_context_delivery import bind, prepare
from tests.test_review_trusted_policy import runner

SCHEMA = "review_target_cache_diagnostic.v1"
FIELDS = {"schema", "outcome", "reason", "full_recomputations", "elapsed_ms"}
PRIVATE = "PRIVATE_DIAGNOSTIC_SOURCE_8bd631"
CREDENTIAL = "https://credential-user:credential-password-8bd631@example.invalid/private"
UNAVAILABLE = {
    "submodule_input_missing", "submodule_input_unreadable", "submodule_git_unavailable",
    "submodule_layout_unsupported", "submodule_checkout_replaced", "submodule_gitfile_invalid",
    "submodule_cycle", "submodule_path_unsupported", "submodule_unmerged",
    "submodule_metadata_unsupported", "submodule_promisor_unsupported", "review_inputs_unavailable",
}


def events(stderr):
    lines = stderr.splitlines()
    parsed = [json.loads(line) for line in lines]
    for event in parsed:
        assert isinstance(event, dict) and set(event) == FIELDS, stderr
        assert event["schema"] == SCHEMA
        assert event["outcome"] in {"hit", "miss", "invalidation", "fallback", "unverified"}
        assert isinstance(event["reason"], str) and re.fullmatch(r"[a-z][a-z0-9_]*", event["reason"])
        assert type(event["full_recomputations"]) is int and event["full_recomputations"] >= 0
        assert type(event["elapsed_ms"]) in {int, float}
        assert math.isfinite(event["elapsed_ms"]) and event["elapsed_ms"] >= 0
        assert PRIVATE not in json.dumps(event) and CREDENTIAL not in json.dumps(event)
    return parsed


def lookup(capsys, calls, binding=None):
    """Check only this lookup's event against its actual full-computation delta."""
    capsys.readouterr()
    before = calls.calls
    started = time.monotonic()
    target = runner._review_target(binding or {})
    duration = (time.monotonic() - started) * 1000
    captured = capsys.readouterr()
    assert captured.out == "", "lookup diagnostics must not write stdout"
    reported = events(captured.err)
    assert len(reported) == 1, "enabled lookup must emit exactly one terminal event"
    event = reported[0]
    assert event["full_recomputations"] == calls.calls - before
    assert event["elapsed_ms"] <= duration + 100, "duration must be lookup-local milliseconds"
    return target, event


@pytest.mark.parametrize("state", ["initialized", "nested", "dirty", "nested_dirty"])
def test_diagnostic_event_contract(tmp_path, monkeypatch, capsys, state):
    repo = make_repository(tmp_path, monkeypatch, nested="nested" in state)
    if "dirty" in state:
        source = repo.nested / "leaf.txt" if repo.nested else repo.child / "file.txt"
        source.write_text(PRIVATE + "\n")
    calls = TargetCalls(monkeypatch)
    expected = calls.warm()
    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    clock_reads = []
    for clock_name in ("monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns"):
        original = getattr(time, clock_name)

        def clock(*, _original=original):
            clock_reads.append(1)
            return _original()

        monkeypatch.setattr(time, clock_name, clock)
    # A wall-clock jump must not supply validation duration.
    monkeypatch.setattr(time, "time", lambda: -10**12)
    target, event = lookup(capsys, calls)
    assert (event["outcome"], event["reason"], event["full_recomputations"]) == ("hit", "cache_hit", 0)
    # lookup() itself takes two clock readings; the event must take its own pair.
    assert len(clock_reads) >= 4, "elapsed_ms must be measured using a monotonic clock"
    assert target == expected == calls.fresh()
    if "dirty" in state:
        assert target["reusable"] is False


@pytest.mark.parametrize("change,reason", [
    ("missing", "cache_missing"), ("corrupt", "cache_corrupt"),
    ("checksum", "cache_corrupt"), ("incompatible", "cache_incompatible"),
    ("source", "source_changed"), ("child_source", "source_changed"),
    ("policy", "policy_changed"), ("default_ref", "ref_changed"), ("explicit_ref", "ref_changed"),
])
def test_diagnostic_reasons_and_privacy(tmp_path, monkeypatch, capsys, change, reason):
    repo = make_repository(tmp_path, monkeypatch)
    binding = {"base_ref": "scope"} if change == "explicit_ref" else {}
    if binding:
        git_at(repo.parent, "branch", "scope", "main")
    # Real source/config sentinels must never enter otherwise valid telemetry.
    (repo.parent / "code.py").write_text(PRIVATE + "\n")
    git_at(repo.child, "config", "remote.private.url", CREDENTIAL)
    policy = repo.parent / ".map/config.json"
    if change == "policy":
        policy.parent.mkdir(exist_ok=True)
        policy.write_text(json.dumps({"private_diagnostic_test": "old"}))
    calls = TargetCalls(monkeypatch)
    old = calls.warm(binding)
    cache = runner._review_target_cache_path(binding)
    if change == "missing":
        cache.unlink()
    elif change == "corrupt":
        cache.write_text('{"broken":' + PRIVATE)
    elif change in {"checksum", "incompatible"}:
        envelope = json.loads(cache.read_text())
        if change == "checksum":
            envelope["target"]["local_digest"] = "0" * 64
        else:
            envelope["schema"] = "old-private-schema-" + PRIVATE
        cache.write_text(json.dumps(envelope))
    elif change == "source":
        (repo.parent / "code.py").write_text(PRIVATE + " changed\n")
    elif change == "child_source":
        (repo.child / "file.txt").write_text(PRIVATE + " changed\n")
    elif change == "policy":
        policy.write_text(json.dumps({"private_diagnostic_test": CREDENTIAL}))
    elif change in {"default_ref", "explicit_ref"}:
        # Move exactly the chosen ref. Parent HEAD/index/worktree and policy bytes stay fixed.
        tip = git_at(repo.parent, "commit-tree", "main^{tree}", "-p", "main", data=b"ref-only advance\n")
        git_at(repo.parent, "update-ref", "refs/heads/scope" if binding else "refs/heads/main", tip)
    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    observed, event = lookup(capsys, calls, binding)
    assert event["outcome"] == ("miss" if change in {"missing", "corrupt", "checksum", "incompatible"}
                                 else "invalidation")
    assert event["reason"] == reason
    assert event["full_recomputations"] > 0
    assert observed == calls.fresh(binding)
    if change in {"source", "child_source", "policy", "default_ref", "explicit_ref"}:
        assert observed != old
    else:
        assert observed == old


@pytest.mark.parametrize("state", ["uninitialized", "unsupported", "unobservable"])
def test_stable_unavailable_has_fallback_event(tmp_path, monkeypatch, capsys, state):
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    if state == "uninitialized":
        git_at(repo.parent, "submodule", "deinit", "-f", "--", "sm")
    elif state == "unsupported":
        moved = tmp_path / "moved-child"
        repo.child.rename(moved)
        repo.child.symlink_to(moved, target_is_directory=True)
    else:
        denied = os.path.abspath(git_path(repo.child, "index"))
        for name in ("stat", "lstat"):
            original = getattr(os, name)

            def stat(path, *args, _original=original, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)) and os.path.abspath(os.fsdecode(path)) == denied:
                    raise PermissionError(PRIVATE + CREDENTIAL)
                return _original(path, *args, **kwargs)

            monkeypatch.setattr(os, name, stat)
    observation = runner._review_target_observation({})
    assert observation["signature"] is None and observation["reason"] in UNAVAILABLE
    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    target, first = lookup(capsys, calls)
    again, second = lookup(capsys, calls)
    assert target == again == calls.fresh()
    assert first["outcome"] == second["outcome"] == "fallback"
    assert first["reason"] == second["reason"] and first["reason"] in UNAVAILABLE
    assert first["full_recomputations"] > 0 and second["full_recomputations"] > 0
    if state == "uninitialized":
        assert first["reason"] == "submodule_input_missing"
    elif state == "unsupported":
        assert first["reason"] == "submodule_checkout_replaced"
    else:
        assert first["reason"] in {"submodule_input_unreadable", "review_inputs_unavailable"}


@pytest.mark.parametrize("explicit", [False, True])
def test_continuing_drift_is_unverified_and_counts_both_computations(tmp_path, monkeypatch, capsys, explicit):
    repo = make_repository(tmp_path, monkeypatch)
    binding = {"base_ref": "main"} if explicit else {}
    calls = TargetCalls(monkeypatch)
    calls.warm(binding)
    runner._review_target_cache_path(binding).unlink()
    counted = runner._review_target_compute

    def compute_then_change(*args, **kwargs):
        target = counted(*args, **kwargs)
        (repo.parent / "code.py").write_text(f"{PRIVATE} {calls.calls}\n")
        return target

    monkeypatch.setattr(runner, "_review_target_compute", compute_then_change)
    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    capsys.readouterr()
    before = calls.calls
    if explicit:
        with pytest.raises(ValueError, match="Cannot verify explicit review target"):
            runner._review_target(binding)
    else:
        target = runner._review_target(binding)
        assert target["reusable"] is False and target.get("unverified_reason")
        assert "head" not in target
    captured = capsys.readouterr()
    assert captured.out == ""
    emitted = events(captured.err)
    assert len(emitted) == 1
    assert (emitted[0]["outcome"], emitted[0]["reason"]) == ("unverified", "review_observation_changed")
    assert emitted[0]["full_recomputations"] == calls.calls - before == 2


@pytest.mark.parametrize("loss", ["removed", "denied"])
def test_availability_loss_during_hit_is_unverified(tmp_path, monkeypatch, capsys, loss):
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    old = calls.warm()
    cache = runner._review_target_cache_path({}).resolve()
    read = Path.read_text
    child_observer = runner._review_observe_submodule
    lost = False

    def observe_child(*args, **kwargs):
        if lost and loss == "denied":
            raise PermissionError(PRIVATE + CREDENTIAL)
        return child_observer(*args, **kwargs)

    def read_then_lose(path, *args, **kwargs):
        nonlocal lost
        raw = read(path, *args, **kwargs)
        if path.resolve() == cache and not lost:
            lost = True
            if loss == "removed":
                repo.child.rename(tmp_path / "removed-child")
        return raw

    monkeypatch.setattr(Path, "read_text", read_then_lose)
    monkeypatch.setattr(runner, "_review_observe_submodule", observe_child)
    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    target, event = lookup(capsys, calls)
    assert lost and target != old
    assert target["reusable"] is False and target.get("unverified_reason")
    assert event["outcome"] == "unverified" and event["reason"] in UNAVAILABLE
    assert event["full_recomputations"] > 0


@pytest.mark.parametrize("explicit", [False, True])
def test_git_failure_emits_safe_event_and_preserves_existing_failure(tmp_path, monkeypatch, capsys, explicit):
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    if explicit:
        binding = {"base_ref": "missing-" + PRIVATE}
    else:
        binding = {}
        (repo.parent / ".git/HEAD").write_text("ref: refs/heads/missing-" + PRIVATE + "\n")
    raw_git = subprocess.run(["git", "rev-parse", "--verify", "--end-of-options",
                              f"{binding['base_ref']}^{{commit}}" if explicit else "HEAD"],
                             cwd=repo.parent, capture_output=True, text=True, check=False)
    assert raw_git.returncode != 0 and raw_git.stderr.strip()
    # Capture baseline result/exception independently of diagnostics first.
    baseline_message = ""
    baseline_target = None
    if explicit:
        with pytest.raises(ValueError) as baseline:
            runner._review_target(binding)
        baseline_message = str(baseline.value)
    else:
        baseline_target = runner._review_target(binding)
        assert baseline_target.get("unverified_reason") and baseline_target["reusable"] is False
    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    capsys.readouterr()
    before = calls.calls
    if explicit:
        with pytest.raises(ValueError) as enabled:
            runner._review_target(binding)
        assert str(enabled.value) == baseline_message
    else:
        assert runner._review_target(binding) == baseline_target
    captured = capsys.readouterr()
    assert captured.out == ""
    assert raw_git.stderr.strip() not in captured.err, "raw Git errors must not enter diagnostics"
    emitted = events(captured.err)
    assert len(emitted) == 1
    assert emitted[0]["outcome"] == "unverified"
    assert emitted[0]["reason"] in {"review_inputs_unavailable", "review_base_unavailable", "explicit_base_unavailable"}
    assert emitted[0]["full_recomputations"] == calls.calls - before == 1


@pytest.mark.parametrize("flag", [None, "0", "false", "true", "2", "01"])
def test_diagnostics_opt_out_is_silent_and_keeps_real_hits(tmp_path, monkeypatch, capsys, flag):
    make_repository(tmp_path, monkeypatch)
    if flag is None:
        monkeypatch.delenv("MAP_REVIEW_CACHE_DIAGNOSTICS", raising=False)
    else:
        monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", flag)
    calls = TargetCalls(monkeypatch)
    target = calls.warm()
    capsys.readouterr()
    before = calls.calls
    assert runner._review_target({}) == target == calls.fresh()
    assert calls.calls == before
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_fresh_process_multiple_lookups_preserve_stdout_target_and_local_counts(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch, nested=True)
    expected = TargetCalls(monkeypatch).warm()
    script = """
import json, sys
sys.path.insert(0, sys.argv[1])
import map_step_runner as runner
runner._REVIEW_RACY_NS = 0
count = 0
original = runner._review_target_compute
def compute(*args, **kwargs):
    global count
    count += 1
    return original(*args, **kwargs)
runner._review_target_compute = compute
results = []
for _ in range(2):
    before = count
    target = runner._review_target({})
    results.append({'target': target, 'computations': count - before})
print(json.dumps(results, sort_keys=True))
"""
    outputs = []
    for flag in ("0", "1"):
        process = subprocess.run([sys.executable, "-c", script, str(Path(runner.__file__).parent)],
                                 cwd=repo.parent, env={**os.environ, "MAP_REVIEW_CACHE_DIAGNOSTICS": flag},
                                 capture_output=True, text=True, timeout=60, check=False)
        assert process.returncode == 0, process.stdout + process.stderr
        outputs.append(process.stdout)
        results = json.loads(process.stdout)
        assert results == [{"target": expected, "computations": 0}] * 2
        emitted = events(process.stderr)
        assert len(emitted) == (2 if flag == "1" else 0)
        for event, result in zip(emitted, results):
            assert (event["outcome"], event["reason"]) == ("hit", "cache_hit")
            assert event["full_recomputations"] == result["computations"]
    assert outputs[0] == outputs[1], "stdout must remain byte-identical across the diagnostics switch"


@pytest.mark.parametrize("changed", [False, True])
def test_diagnostics_preserve_public_verdict_and_ledger(tmp_path, monkeypatch, capsys, changed):
    repo = make_repository(tmp_path, monkeypatch)
    state = bind(prepare(provider="native")["monitor"])
    ledger = repo.parent / ".map/feature/review-verdict-ledger.json"
    before = ledger.read_bytes()
    if changed:
        (repo.child / "file.txt").write_text(PRIVATE + " changed\n")
    decisions = []
    for flag in ("0", "1"):
        monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", flag)
        capsys.readouterr()
        result = runner.review_context_status(state["session_id"], "delivery-round", branch="feature")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert bool(events(captured.err)) is (flag == "1")
        assert result["status"] == ("error" if changed else "context_pending")
        decisions.append(result)
        assert ledger.read_bytes() == before
    assert decisions[0] == decisions[1]


@pytest.mark.parametrize("cold", [False, True])
def test_diagnostic_write_failure_does_not_change_lookup(tmp_path, monkeypatch, cold):
    make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    expected = calls.warm()
    if cold:
        runner._review_target_cache_path({}).unlink()
    attempts = []

    class BrokenStderr:
        def write(self, value):
            attempts.append(value)
            raise OSError("diagnostics sink unavailable")

        def flush(self):
            raise OSError("diagnostics flush unavailable")

    monkeypatch.setenv("MAP_REVIEW_CACHE_DIAGNOSTICS", "1")
    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    before = calls.calls
    assert runner._review_target({}) == expected == calls.fresh()
    assert attempts, "the opt-in diagnostic must attempt a write before its failure is suppressed"
    assert (calls.calls > before) is cold
