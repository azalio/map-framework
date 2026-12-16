"""Native reader deadlines include bounded local work and verified cleanup."""
import fcntl
import importlib
import json
import os
import subprocess
import sys
import time
from unittest.mock import MagicMock, Mock

import pytest

from tests import test_review_changed_scope as scope
from tests.load_tolerance import LOAD_DEADLINE, run_ps
from tests.review_process_lifecycle import ReviewProcessLifecycle
from tests.test_codex_review_host import host, runner
from tests.test_review_trusted_policy import SCRIPTS

timing = importlib.import_module("codex_review_budget")
repo = scope.repo
pytestmark = pytest.mark.timeout(180)


@pytest.mark.parametrize("fail", [False, True])
def test_host_idle_residual_after_duplicate_or_failed_validation(fail):
    clock = Mock(return_value=10.0)
    budget = timing.Budget(timing.Limits.parse(inactivity_timeout=5, host_timeout=8), clock=clock)
    budget.select("default:monitor")
    client = object.__new__(host.CodexReviewHost)
    client.thread_id, client.active_turn = "thread", "turn"
    client.record_events = False
    client.budget, client.on_event = budget, None
    client.stdin = Mock()
    clock.return_value += 3

    def validate(params):
        assert params["callId"] == "duplicate"
        clock.return_value += 1
        with budget.host_work("nested"):
            clock.return_value += 1
        if fail:
            raise ValueError("lookup denied")
        return {"success": False, "contentItems": []}

    client.on_tool = validate
    event = {"method": "item/tool/call", "id": 1, "params": {
        "threadId": "thread", "turnId": "turn", "tool": "review_context", "callId": "duplicate"}}
    if fail:
        with pytest.raises(ValueError, match="lookup denied"):
            client.handle(event)
    else:
        client.handle(event)
        client.stdin.flush.assert_called_once()
    assert budget.remaining()["inactivity"] == 2
    assert (budget.job.host_time, budget.job.delivery, budget.overall) == (2, 5, 5)
    clock.return_value += 2
    with pytest.raises(timing.BudgetExpired) as expired:
        budget.check()
    assert expired.value.reasons == ("inactivity",)


def test_rpc_write_suspends_idle_but_wait_consumes_it():
    clock = Mock(return_value=0.0)
    budget = timing.Budget(timing.Limits.parse(inactivity_timeout=5, host_timeout=8), clock=clock)
    budget.select("default:monitor")
    client = object.__new__(host.CodexReviewHost)
    client.stdin, client.sequence, client.budget = Mock(), 0, budget
    clock.return_value += 2

    def write(data):
        assert json.loads(data)["method"] == "thread/read"
        clock.return_value += 1

    def receive(deadline):
        assert deadline == 6
        clock.return_value += 2
        return {"id": 1, "result": {"confirmed": True}}

    client.stdin.write.side_effect = write
    client.receive = receive
    assert client.call("thread/read", {}) == {"confirmed": True}
    assert (budget.remaining()["inactivity"], budget.job.host_time, budget.overall) == (1, 1, 5)


def test_transcript_drain_and_flush_are_bounded_host_work():
    clock = Mock(return_value=0.0)
    budget = timing.Budget(timing.Limits.parse(host_timeout=6), clock=clock)
    budget.select("default:monitor")
    client = object.__new__(host.CodexReviewHost)
    client.budget, client.record_events = budget, False
    client.thread_id, client.rollout_turn = "thread", "turn"
    client.rollout = MagicMock()
    client.rollout.is_symlink.return_value = False
    client.rollout.stat.return_value.st_size = 100
    client.rollout_offset, client.on_event = 0, None
    stream = client.rollout.open.return_value.__enter__.return_value
    stream.tell.return_value = 100
    lines = iter([b"", b'{"type":"event_msg","payload":{"type":"task_complete"}}\n', b""])

    def readline():
        clock.return_value += 1
        return next(lines)

    stream.readline.side_effect = readline
    client.call = Mock(return_value={"turn": {"id": "turn"}})
    client.receive = Mock(return_value={"method": "turn/completed", "params": {
        "threadId": "thread", "turn": {"id": "turn", "status": "completed"}}})
    client.turn("review")
    assert client.rollout_complete and stream.readline.call_count == 3
    assert (budget.remaining()["inactivity"], budget.job.host_time, budget.overall) == (120, 3, 3)


@pytest.mark.parametrize(("phase", "overall", "reason"), [(12, 30, "delivery"), (30, 12, "overall"), (30, 30, "host")])
def test_nested_host_work_shares_earliest_deadline(phase, overall, reason):
    clock = Mock(return_value=0.0)
    budget = timing.Budget(timing.Limits.parse(
        delivery_timeout=phase, overall_timeout=overall, host_timeout=4), clock=clock)
    budget.select("default:monitor")
    clock.return_value += 10
    with pytest.raises(timing.BudgetExpired) as expired, budget.host_work("validation") as outer:
        clock.return_value += 1
        with budget.host_work("write") as inner:
            assert outer == inner == min(phase, overall, 14)
            clock.return_value = inner
    assert expired.value.reasons == (reason,)


# Use the installed JSON-RPC driver and an actual child. Injection replaces
# only the model capability probe. No credentials or real service are used.
_SERVER = """
import json, os, signal, sys, time
from pathlib import Path
root = Path(__file__).parent
signal.signal(signal.SIGTERM, signal.SIG_IGN)
(root / "native.pid").write_text(str(os.getpid()))
def emit(**event):
    print(json.dumps(event), flush=True)
ids = {"threadId": "thread", "turnId": "turn"}
for line in sys.stdin:
    event = json.loads(line)
    method = event.get("method")
    if method == "initialized":
        continue
    if method == "turn/interrupt":
        (root / "interrupted").write_text(json.dumps(event["params"]))
        emit(id=event["id"], result={})
    elif method == "turn/start":
        emit(id=event["id"], result={"turn": {"id": "turn"}})
        emit(method="item/tool/call", id="read", params={**ids, "callId": "read",
             "tool": "review_context", "arguments": {}})
    elif event.get("id") == "read":
        response = event["result"]
        (root / "served").touch()
        while not (root / "echo").exists():
            time.sleep(.01)
        emit(method="item/completed", params={**ids, "item": {**response, "type": "dynamicToolCall",
             "tool": "review_context", "id": "read", "status": "completed"}})
        emit(method="rawResponseItem/completed", params={**ids, "item": {"type": "custom_tool_call_output",
             "call_id": "read", "output": [{"text": response["contentItems"][0]["text"]}]}})
    else:
        result = {"initialize": {}, "config/read": {"config": {}},
                  "thread/start": {"thread": {"id": "thread", "environments": []},
                                   "sandbox": {"type": "readOnly", "networkAccess": False}},
                  "mcpServerStatus/list": {"data": []}}[method]
        emit(id=event["id"], result=result)
while not (root / "release").exists():
    time.sleep(.02)
"""

_INJECT = """
import os, sys
from pathlib import Path
root = Path(__file__).parent
original = os.killpg
def checked(group, sig):
    if (root / "deny").exists():
        raise PermissionError("group signalling temporarily unavailable")
    return original(group, sig)
os.killpg = checked
if "codex_review" in Path(sys.argv[0]).name:
    import codex_review_host, map_step_runner
    def probe(self, context_id):
        return {"context_id": context_id, "boundary": "codex_no_environments",
                "thread_id": self.thread_id, "environments": [], "mcp_servers": [],
                "source_read": "host_witnessed", "canary_write": "host_denied_no_environment"}
    codex_review_host.CodexReviewHost.probe = probe
    ack = map_step_runner.ack_review_context
    def observe_ack(*args, **kwargs):
        (root / "validating").touch()
        return ack(*args, **kwargs)
    map_step_runner.ack_review_context = observe_ack
"""


def _alive(pid):
    try:
        status = run_ps(["/bin/ps", "-p", str(pid), "-o", "stat="]).stdout.strip()
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return False
    return bool(status) and not status.startswith("Z")


def _leased(path):
    with path.open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


@pytest.mark.parametrize("kill_parent", [False, True])
def test_locked_ledger_expiry(repo, monkeypatch, kill_parent):
    (repo / "first.py").write_text("value = 2\n")
    admission = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="blocked")
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    directory = repo / ".map/feature"
    injection = directory / "faults"
    injection.mkdir()
    binary = injection / "codex"
    binary.write_text("#!/usr/bin/env python3\n" + _SERVER)
    binary.chmod(0o755)
    (injection / "sitecustomize.py").write_text(_INJECT)
    monkeypatch.setenv("PATH", str(injection) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(injection) + os.pathsep + str(SCRIPTS))
    checkpoint = directory / "codex-review-supervisor.json"
    lease = directory / ".codex-review-driver.lock"
    command = [sys.executable, str(SCRIPTS / "codex_review_runner.py"), "--branch", "feature",
               "--host-timeout", "8", "--inactivity-timeout", "60"]
    log = injection / "driver.log"
    with ReviewProcessLifecycle(directory, supervisor="codex_review_supervisor.py") as lifecycle, log.open("w") as output:
        lifecycle.recover(lambda: (injection / "release").touch())
        lifecycle.recover(lambda: (injection / "echo").touch())
        lifecycle.recover(lambda: (injection / "deny").unlink(missing_ok=True))
        process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + LOAD_DEADLINE
            while process.poll() is None and not (injection / "served").exists() and time.monotonic() < deadline:
                time.sleep(.03)
            assert (injection / "served").exists(), log.read_text()
            pid = int((injection / "native.pid").read_text())
            with (directory / ".review-ledger.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                ledger = directory / "review-verdict-ledger.json"
                before = ledger.read_bytes()
                (session_id, session), = json.loads(before)["convergence"]["rounds"][-1]["context_sessions"].items()
                assert session["pending"]["offset"] == 0
                assert _alive(pid) and _leased(lease)
                if kill_parent:
                    (injection / "deny").touch()
                (injection / "echo").touch()
                lifecycle.wait_for_file(injection / "validating", timeout=LOAD_DEADLINE)
                if kill_parent:
                    process.kill()
                    process.wait(timeout=LOAD_DEADLINE)
                # The operation has eight seconds. Even one cleanup allowance
                # must finish well before the unrelated 60-second idle limit.
                deadline = time.monotonic() + 16
                expected = "blocked" if kill_parent else "complete"
                evidence = {}
                while time.monotonic() < deadline:
                    if checkpoint.exists():
                        evidence = json.loads(checkpoint.read_text())
                        if evidence.get("cleanup") == expected:
                            break
                    time.sleep(.04)
                assert evidence.get("cleanup") == expected, (evidence, log.read_text())
                assert evidence["collection_status"] == "pending"
                if kill_parent:
                    assert _alive(pid) and _leased(lease)
                    other = lifecycle.run(command, timeout=12)
                    assert other.returncode and "another" in other.stdout.lower(), other
                    assert _alive(pid) and _leased(lease)
                    (injection / "deny").unlink()
                else:
                    assert evidence["reason"] == "host"
                    assert json.loads((injection / "interrupted").read_text()) == {
                        "threadId": "thread", "turnId": "turn"}
                    assert process.wait(timeout=5) != 0
                assert ledger.read_bytes() == before
            deadline = time.monotonic() + LOAD_DEADLINE
            while (_leased(lease) or _alive(pid)) and time.monotonic() < deadline:
                time.sleep(.05)
            assert not _alive(pid) and not _leased(lease)
            assert json.loads(checkpoint.read_text())["cleanup"] == "complete"
            row = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
            assert row["context_sessions"][session_id]["pending"] == session["pending"]
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=LOAD_DEADLINE)


def test_finalization_refreshes_owner_and_alarm_before_checkpoint(tmp_path):
    supervisor = host.supervisor
    budget = timing.Budget(timing.Limits.parse(delivery_timeout=10, review_timeout=50, host_timeout=20))
    budget.select("default:monitor")
    with supervisor.supervising(budget, tmp_path, -1) as control:
        import signal
        reader = control.reader = Mock()
        observations = []

        def observe():
            update = reader.update.call_args.args[0]
            observations.append((update["snapshot"]["phase"], update["deadline"] - time.monotonic(),
                                 signal.getitimer(signal.ITIMER_REAL)[0]))

        budget.on_transition = observe
        with supervisor.work(budget, "ack"):
            observe()
            budget.progress(finalized=True)
        old, new = observations
        assert old[0] == "delivery" and 0 < old[1] <= 10
        assert new[0] == "review" and 10 < new[1] <= 20 and 10 < new[2] <= 20


def test_catalog_cleanup_interruption_never_releases_reader(tmp_path):
    supervisor = host.supervisor
    control = supervisor.Driver(timing.Budget(timing.Limits()), tmp_path, -1)
    reader = object.__new__(supervisor.Reader)
    reader.driver = control
    reader.stopped = False
    reader.control = Mock()
    control.reader = reader
    reader.wait = Mock(side_effect=[timing.BudgetExpired(("host",)), 0])
    with pytest.raises(timing.BudgetExpired):
        reader.close(None)
    assert control.reader is reader and control.cleanup != "complete"
    reader.close(timing.BudgetExpired(("host",)))
    assert control.reader is None and control.cleanup == "complete"


@pytest.mark.parametrize("isolated", [False, True])
def test_preflight_timeout_is_retryable_on_both_paths(tmp_path, monkeypatch, isolated):
    supervisor = host.supervisor
    monkeypatch.setattr(supervisor, "_live_group", Mock(side_effect=subprocess.TimeoutExpired("ps", 1)))
    launch = Mock(side_effect=AssertionError("launch without inspection"))
    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    with (supervisor.supervising(timing.Budget(timing.Limits()), tmp_path, -1),
          pytest.raises(host.TransportInterrupted)):
        host.CodexReviewHost(executable=sys.executable, timeout=5, isolated=isolated)
    launch.assert_not_called()
