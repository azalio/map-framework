"""Progress and interruption diagnostics through the installed review driver."""
import json
import runpy
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import test_codex_review_host as transport
from tests.test_review_trusted_policy import SCRIPTS

repo = transport.repo
driver, host, runner = transport.driver, transport.host, transport.runner
ROOT = Path(".map/feature")
PROGRESS = ROOT / "codex-review-progress.json"
MARKER = "synthetic-private-content-1729"


@pytest.fixture(autouse=True)
def isolate_transport(monkeypatch):
    monkeypatch.setattr(transport.SimulatedHost, "resumed", [])
    monkeypatch.setattr(transport.SimulatedHost, "interrupt_once", False)


def admit(mode="lightweight"):
    Path("first.py").write_text(f"value = '{MARKER}'\n")
    admission = runner.begin_review_run(branch="feature", provider="codex", mode=mode, round_id="progress")
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    return admission


def row():
    current, = runner._read_review_ledger(ROOT)["convergence"]["rounds"]
    assert current["round_id"] == "progress"
    return current


def records(capsys):
    log = capsys.readouterr()
    assert MARKER not in log.out + log.err
    return [json.loads(line) for line in log.out.splitlines() if line.strip()]


def summary():
    assert PROGRESS.is_file(), "No persisted progress record for the next process"
    raw = PROGRESS.read_text()
    assert MARKER not in raw
    result = json.loads(raw)
    assert result["round_id"] == "progress"
    assert 0 <= result["completed"] <= result["scheduled"]
    assert result["wall_time"] > 0
    return result


def advance(budget, seconds):
    clock = budget.clock
    budget.clock = lambda: clock() + seconds
    budget.check()
    pytest.fail("A reader continued past its deadline")


def incomplete(reason, **options):
    try:
        result = driver.run("feature", **options)
    except driver.BudgetExpired as exc:
        assert exc.reasons == (reason,)
    else:
        assert result["status"] == "incomplete"
    stopped = summary()
    assert stopped["reason"] == reason
    assert stopped["collection_status"] == "pending" and stopped["cleanup"] == "complete"
    assert isinstance(stopped["resumable"], bool)
    assert "--extend-reason" in stopped["recovery"]
    assert not runner._review_round_terminal(row()) and not row().get("aborted_at")
    return stopped


def test_idle_preserves_last_committed_bytes_and_pending_chunk(repo, monkeypatch, capsys):
    admit()
    calls = []

    class Idle(transport.SimulatedHost):
        def turn(self, message):
            calls.append(message)
            reply = self.on_tool({"arguments": {}, "callId": "first"})
            transport.complete_result(self.on_event.__self__, reply, "first")
            self.on_tool({"arguments": {}, "callId": "pending"})
            advance(self.budget, 120)

    monkeypatch.setattr(driver, "CodexReviewHost", Idle)
    stopped = incomplete("inactivity")
    output = records(capsys)
    assert output[0]["mode"] == stopped["mode"] == "progress"
    assert {k: output[0]["limits"][k] for k in ("delivery", "review", "host", "inactivity", "overall")} == {
        "delivery": 900, "review": 900, "host": 60, "inactivity": 120, "overall": 7200}
    assert any(event.get("reason") == "inactivity" for event in output)
    session, = row()["context_sessions"].values()
    assert len(calls) == stopped["reviewer_invocations"] == stopped["scheduled"] == 1
    assert not row().get("receipts") and not runner._review_round_consumes_attempt(row())
    assert session["pending"] and stopped["completed"] == 0
    assert stopped["reviewer"] == "monitor" and stopped["phase"] == "delivery"
    assert stopped["acknowledged_bytes"] == sum(session["offsets"].values())
    assert stopped["required_bytes"] == sum(meta["bytes"] for meta in session["required"].values())
    assert 0 < stopped["acknowledged_bytes"] < stopped["required_bytes"]
    assert stopped["inactivity"] >= 120 and stopped["remaining"]["inactivity"] == 0
    assert stopped["phase_elapsed"] >= 120 and stopped["remaining"]["overall"] < 7200
    assert stopped["host_time"] > 0 and stopped["last_progress_age"] >= 0
    assert {"ordering", "shard"} <= stopped.keys()
    assert "--inactivity-timeout" in stopped["recovery"]


@pytest.mark.parametrize("reason", ["delivery", "review", "host"])
def test_timeout_instruction_matches_the_exhausted_clock(repo, monkeypatch, reason):
    admit()

    class Slow(transport.SimulatedHost):
        def turn(self, message):
            if reason == "review":
                super().turn(message)
                self.budget.progress(finalized=True)
            if reason == "host":
                with self.budget.host_work("validation"):
                    advance(self.budget, 65)
            advance(self.budget, 65)

    monkeypatch.setattr(driver, "CodexReviewHost", Slow)
    stopped = incomplete(reason, **{reason + "_timeout": 60})
    assert stopped["completed"] == 0 and stopped["reviewer_invocations"] == 1
    assert f"--{reason}-timeout" in stopped["recovery"]


def test_deferred_retry_and_backoff_share_the_round_cap(repo, monkeypatch, capsys):
    admit()
    waits, attempts = [], []

    def unavailable(*args):
        budget = args[-1]
        attempts.append(budget)
        assert len(attempts) <= 3, "Deferred retry reacquired the overall budget"
        raise host.ReaderUnavailable(MARKER)

    def sleep(seconds):
        budget = attempts[-1]
        if not waits:
            # Leave half a second after the first backoff.
            origin = budget._last - budget.overall
            budget.clock = lambda: origin + 58.5 + sum(waits)
        waits.append(seconds)

    monkeypatch.setattr(driver, "_collect_role", unavailable)
    monkeypatch.setattr(driver, "time", SimpleNamespace(sleep=sleep, time=time.time, monotonic=time.monotonic))
    stopped = incomplete("overall", overall_timeout=60)
    assert waits == pytest.approx([1, .5]) and len(attempts) == 2
    assert stopped["completed"] == 0 and "--overall-timeout" in stopped["recovery"]
    assert stopped["remaining"]["overall"] == 0
    records(capsys)


def test_periodic_reporting_during_wait_and_host_work(repo, monkeypatch, capsys):
    admit()
    # Shorten the proposed reporting cadence only. A blocked callback cannot
    # drive the reporting loop itself.
    progress = sys.modules.get("codex_review_progress")
    if progress is not None:
        monkeypatch.setattr(progress, "INTERVAL_SECONDS", .05, raising=False)
    turns = []

    def observe(operation=None):
        records(capsys)
        start = time.monotonic()
        periodic = []
        while len(periodic) < 2 and time.monotonic() - start < 5:
            time.sleep(.01)
            periodic.extend(item for item in records(capsys)
                            if item.get("phase") == "delivery" and item["operation"] == operation)
        assert 2 <= len(periodic) <= 2 + (time.monotonic() - start) / .05
        assert all(event["completed"] == 0 and event["scheduled"] == 1 for event in periodic)
        return periodic

    class Waiting(transport.SimulatedHost):
        def turn(self, message):
            turns.append(message)
            waiting = observe()
            assert waiting[-1]["inactivity"] > waiting[0]["inactivity"]
            with driver.supervisor.work(self.budget, "validation"):
                processing = observe("validation")
                assert processing[-1]["host_time"] > processing[0]["host_time"]
                assert processing[-1]["inactivity"] == pytest.approx(processing[0]["inactivity"], abs=.01)
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Waiting)
    assert driver.run("feature")["status"] == "success"
    assert summary()["completed"] == 1
    assert len(turns) == 1


def test_legacy_cli_reconnect_redaction_and_capture_reuse(repo, monkeypatch, capsys):
    admit()
    calls = []

    class Flaky(transport.SimulatedHost):
        def turn(self, message):
            calls.append(message)
            if len(calls) == 1:
                reply = self.on_tool({"arguments": {}, "callId": "first"})
                transport.complete_result(self.on_event.__self__, reply, "first")
                raise host.TransportInterrupted(MARKER)
            return super().turn(message)

    script = str(SCRIPTS / "codex_review_runner.py")
    monkeypatch.setattr(host, "CodexReviewHost", Flaky)
    monkeypatch.setattr(sys, "argv", [script, "--branch", "feature", "--timeout", "45"])
    for invocations in (2, 0):
        runpy.run_path(script, run_name="__main__")
        output = records(capsys)
        assert output[0]["mode"] == "legacy" and output[0]["limits"]["timeout"] == 45
        report = summary()
        assert report["collection_status"] == "complete"
        assert report["completed"] == report["scheduled"] == len(row()["receipts"]) == 1
        assert report["reviewer_invocations"] == invocations and len(calls) == 2
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["completeness"]["status"] == "COMPLETE"


def test_schedule_does_not_count_uncaptured_success_or_unavailable_advisory(repo, monkeypatch, capsys):
    admit("full")
    roles = row()["binding"]["scheduled_reviewers"]
    visited = []

    def collect(branch, round_id, role, *args):
        visited.append(role)
        if role == "complexity_lens":
            raise host.ReaderUnavailable(MARKER)
        if role == roles[0]:
            raise host.RejectedTurn(MARKER)
        return {"status": "success", "reviewer": role}

    monkeypatch.setattr(driver, "_collect_role", collect)
    result = driver.run("feature")
    assert result["status"] == "incomplete" and visited == [*roles, "complexity_lens"]
    assert row()["advisory_results"]["default:complexity_lens"]["status"] == "unavailable"
    report = summary()
    assert report["completed"] == 0 and report["scheduled"] == len(visited)
    assert [(entry["reviewer"], entry["status"]) for entry in report["reviewers"]] == [
        (entry["reviewer"], entry["status"]) for entry in result["reviewers"]]
    assert all(set(entry) <= {"reviewer", "status", "ordering", "shard", "reused", "chunks"}
               for entry in report["reviewers"])
    assert report["collection_status"] == "pending" and not row().get("receipts")
    records(capsys)
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert verdict["completeness"]["status"] == "INCOMPLETE" and not verdict["code_approval"]["approved"]


def test_timed_out_shard_cannot_claim_healthy_peer_captures(repo, monkeypatch):
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(
        runner.REVIEW_CONTEXT_RESERVE_BYTES + runner.REVIEW_ROLE_RUBRIC_RESERVE_BYTES + 60_000))
    transport.scope_tests.write_many(6)
    shards = admit()["shard_ids"]
    assert len(shards) >= 2
    visited = []

    class Readers(transport.SimulatedHost):
        def turn(self, message):
            visited.append(self.budget.key)
            if len(visited) == 1:
                advance(self.budget, 120)
            assert self.budget.job.inactivity < 120
            response = json.loads(super().turn(message))
            response["issues"] = [{"severity": "IMPORTANT", "category": "correctness",
                                   "file_path": self.covered_files()[0], "description": "Peer detected a lost value"}]
            return json.dumps(response)

    monkeypatch.setattr(driver, "CodexReviewHost", Readers)
    stopped = incomplete("inactivity")
    assert visited == [f"default:monitor#{shard}" for shard in shards]
    captured = row()["shard_receipts"]["default:monitor"]
    assert set(captured) == set(shards[1:])
    assert stopped["scheduled"] == len(shards) and stopped["completed"] == len(captured)
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert not verdict["code_approval"]["approved"] and verdict["completeness"]["status"] == "INCOMPLETE"
    findings = runner._read_review_ledger(ROOT)["findings_registry"]
    assert any("Peer detected a lost value" in finding["claim"] for finding in findings)


def test_terminal_cli_does_not_recommend_resuming(repo, monkeypatch, capsys):
    admit()
    assert runner.abandon_review_round("progress", "operator decision", branch="feature")["status"] == "success"
    before = (ROOT / "review-verdict-ledger.json").read_bytes()
    script = str(SCRIPTS / "codex_review_runner.py")
    monkeypatch.setattr(sys, "argv", [script, "--branch", "feature"])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(script, run_name="__main__")
    assert stopped.value.code == 1
    record = records(capsys)[-1]
    assert "rerun this command" not in record["recovery"].lower()
    assert record["resumable"] is False
    assert (ROOT / "review-verdict-ledger.json").read_bytes() == before


def test_advisory_inactivity_does_not_request_required_resume(repo, monkeypatch):
    admit("full")

    def collect(branch, round_id, role, *args):
        if role == "complexity_lens":
            # The owner exited but its nearly spent allowance must not be
            # inherited by the normal checkpoint and final summary.
            driver.supervisor.current().cleanup_until = time.monotonic() - 1
            raise driver.BudgetExpired(("inactivity",))
        control = driver.supervisor.current()
        control.report.captures.add(control.budget.key)
        return {"status": "success", "reviewer": role}

    monkeypatch.setattr(driver, "_collect_role", collect)
    assert driver.run("feature")["status"] == "success"
    assert row()["advisory_results"]["default:complexity_lens"]["status"] == "timeout"
    report = summary()
    assert report["collection_status"] == "complete"
    assert report["status"] == "collected" and not report["resumable"]
    assert report["reasons"] == [] and "verdict" in report["recovery"]


@pytest.mark.parametrize("delivery, overall, extra", [(900, 70, "overall"), (70, 900, "delivery"), (900, 900, None)])
def test_cleanup_exhausts_secondary_limits(repo, monkeypatch, delivery, overall, extra):
    admit()

    class Slow(transport.SimulatedHost):
        def turn(self, message):
            with self.budget.host_work("validation"):
                advance(self.budget, 65)

        def close(self):
            clock = self.budget.clock
            self.budget.clock = lambda: clock() + 10

    monkeypatch.setattr(driver, "CodexReviewHost", Slow)
    stopped = incomplete("host", host_timeout=60, delivery_timeout=delivery, overall_timeout=overall)
    assert "--host-timeout" in stopped["recovery"]
    for name in ("delivery", "overall"):
        assert (f"--{name}-timeout" in stopped["recovery"]) == (name == extra)


def test_progress_pipe_compacts_large_records(monkeypatch):
    import os

    read, write = os.pipe()
    with os.fdopen(read, "rb") as source, os.fdopen(write, "wb") as target:
        monkeypatch.setattr(sys, "stdout", target)
        limit = os.fpathconf(write, "PC_PIPE_BUF")
        oversized = {"status": "incomplete", "reviewers": ["monitor"] * (limit * 2)}
        driver.progress.emit(oversized)
        assert os.get_blocking(write)
        driver.progress.emit({"status": "progress", "completed": 2})
        target.close()
        lines = source.read().splitlines(keepends=True)
        assert lines and json.loads(lines[0])["status"] == "incomplete"
        assert all(len(line) <= limit and line.endswith(b"\n") and json.loads(line)["status"] for line in lines)


def test_full_pipe_drops_whole_records_without_waiting(monkeypatch):
    import os
    import threading

    read, write = os.pipe()
    with os.fdopen(read, "rb") as source, os.fdopen(write, "wb") as target:
        monkeypatch.setattr(sys, "stdout", target)
        os.set_blocking(write, False)
        filled = 0
        with pytest.raises(BlockingIOError):
            while True:
                filled += os.write(write, b"x" * os.fpathconf(write, "PC_PIPE_BUF"))
        with pytest.raises(BlockingIOError):
            while True:
                filled += os.write(write, b"x")
        os.set_blocking(write, True)
        worker = threading.Thread(target=driver.progress.emit, args=({"status": "progress"},))
        worker.start()
        worker.join(timeout=2)
        blocked = worker.is_alive()
        assert source.read(filled) == b"x" * filled
        worker.join(timeout=2)
        assert not blocked and os.get_blocking(write)
        driver.progress.emit({"status": "complete"})
        target.close()
        assert json.loads(source.read()) == {"status": "complete"}


def test_stream_socket_uses_saved_summary(repo, monkeypatch):
    import socket

    sender, receiver = socket.socketpair()
    with sender, receiver, sender.makefile("w") as stream:
        monkeypatch.setattr(sys, "stdout", stream)
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        driver.progress.emit({"status": "progress", "reviewers": ["monitor"] * 4000})
        admit()
        monkeypatch.setattr(driver, "CodexReviewHost", transport.SimulatedHost)
        assert driver.run("feature")["status"] == "success"
        assert summary()["collection_status"] == "complete"
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            receiver.recv(1)


def test_socket_stdout_refusal_reaches_stderr(tmp_path):
    import socket
    import subprocess

    sender, receiver = socket.socketpair()
    with sender, receiver:
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "codex_review_runner.py"), "--branch", MARKER, "--delivery-timeout", "-1"],
            check=False, stdout=sender, stderr=subprocess.PIPE, cwd=tmp_path, timeout=15, text=True)
        sender.close()
        assert result.returncode == 1 and not receiver.recv(1)
        assert MARKER not in result.stderr
        refusal = json.loads(result.stderr)
        assert refusal["reason"] == "refused" and "positive" in refusal["recovery"]


def test_cleanup_timeout_after_capture(repo, monkeypatch):
    admit()

    class Blocked(transport.SimulatedHost):
        def close(self):
            driver.supervisor.current().cleanup = "blocked"
            raise driver.BudgetExpired(("cleanup",))

    monkeypatch.setattr(driver, "CodexReviewHost", Blocked)
    with pytest.raises(driver.BudgetExpired):
        driver.run("feature")
    report = summary()
    assert report["cleanup"] == "blocked" and report["reason"] == "cleanup"
    assert report["completed"] == 1 and report["reviewers"][0]["status"] == "success"
    assert "default:monitor" in row()["receipts"]


@pytest.mark.parametrize("confirmed", [True, False])
def test_lens_reconnect_after_finalization(repo, monkeypatch, confirmed):
    admit("full")
    collect = driver._collect_role

    def lens_only(branch, round_id, role, *args):
        if role == "complexity_lens":
            return collect(branch, round_id, role, *args)
        control = driver.supervisor.current()
        control.report.captures.add(control.budget.key)
        return {"status": "success", "reviewer": role}

    class Lens(transport.SimulatedHost):
        def turn(self, message):
            if len(self.resumed) == 1:
                super().turn(message)
                response = self.on_tool({"arguments": {}, "callId": "finish"})
                if confirmed:
                    transport.complete_result(self.on_event.__self__, response, "finish")
                raise ConnectionError("disconnect")
            return "The complexity lens found no issues."

    monkeypatch.setattr(driver, "_collect_role", lens_only)
    monkeypatch.setattr(driver, "CodexReviewHost", Lens)
    result = driver.run("feature")
    assert Lens.resumed == ["", "thread"]
    lens, = (r for r in result["reviewers"] if r["reviewer"] == "complexity_lens")
    assert lens["status"] == ("success" if confirmed else "unavailable")


@pytest.mark.parametrize("fallback", [False, True])
def test_terminal_output_is_nonblocking(monkeypatch, fallback):
    import os
    import socket

    master, slave = os.openpty()
    sender, receiver = socket.socketpair()
    with os.fdopen(master, "rb"), os.fdopen(slave, "w") as terminal, sender, receiver, sender.makefile("w") as stream:
        monkeypatch.setattr(sys, "stdout", stream if fallback else terminal)
        monkeypatch.setattr(sys, "stderr", terminal)
        modes = []

        def short_write(fd, data):
            modes.append((fd, os.get_blocking(fd), data))
            return 1

        monkeypatch.setattr(os, "write", short_write)
        driver.progress.emit({"status": "error", "reason": "refused"} if fallback else {"status": "starting"})
        (fd, blocking, payload), = modes
        assert fd == slave and not blocking and payload.startswith(b"\rMAP review ")
        assert os.get_blocking(slave)


def test_periodic_frame_cannot_follow_final_result(tmp_path, monkeypatch, capsys):
    import threading

    control = driver.supervisor.Driver(driver.Budget(driver.Limits()), tmp_path, -1)
    report = driver.progress.Reporter(control, tmp_path)
    sample, release = threading.Event(), threading.Event()
    frame = report.frame

    def delayed():
        record = frame()
        if threading.current_thread() is report.worker:
            sample.set()
            release.wait(5)
        return record

    monkeypatch.setattr(report, "frame", delayed)
    monkeypatch.setattr(driver.progress, "INTERVAL_SECONDS", .01)
    try:
        with report.recording():
            report.start()
            assert sample.wait(5)
    finally:
        release.set()
        report.worker.join(5)
    assert not report.worker.is_alive()
    assert [r["status"] for r in records(capsys)] == ["starting", "incomplete"]


@pytest.mark.parametrize("reason", ["host", "review"])
def test_timeout_at_committed_capture(repo, monkeypatch, reason):
    admit()
    monkeypatch.setattr(driver, "CodexReviewHost", transport.SimulatedHost)
    capture = runner.capture_review_output

    def interrupt(*args, **kwargs):
        result = capture(*args, **kwargs)
        assert result["status"] == "success"
        raise driver.BudgetExpired((reason,))

    monkeypatch.setattr(runner, "capture_review_output", interrupt)
    with pytest.raises(driver.BudgetExpired):
        driver.run("feature")
    report = summary()
    assert "default:monitor" in row()["receipts"]
    assert report["status"] == "timeout" and report["reason"] == reason
    assert report["completed"] == 1 and report["reviewers"][0]["status"] == "success"


def test_timeout_before_recheck_cannot_credit_previous_receipt(repo, monkeypatch):
    admit()
    monkeypatch.setattr(driver, "CodexReviewHost", transport.SimulatedHost)
    assert driver.run("feature")["status"] == "success"
    before = row()["receipts"]["default:monitor"]
    monkeypatch.setattr(driver, "_candidate_recheck_messages", lambda *args: {"": "recheck"})
    capture = runner.capture_review_output

    def interrupt(*args, **kwargs):
        def stop(_):
            raise driver.BudgetExpired(("host",))

        token = runner._review_publish_guard.set(stop)
        try:
            return capture(*args, **kwargs)
        finally:
            runner._review_publish_guard.reset(token)

    monkeypatch.setattr(runner, "capture_review_output", interrupt)
    with pytest.raises(driver.BudgetExpired):
        driver.run("feature")
    assert row()["receipts"]["default:monitor"] == before
    assert (ROOT / "review-agent-monitor.recheck.json").exists()
    assert summary()["completed"] == 0 and summary()["reviewers"][0]["status"] == "timeout"
