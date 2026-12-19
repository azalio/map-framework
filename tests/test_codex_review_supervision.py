"""Native reader deadlines include bounded local work and verified cleanup."""
import fcntl
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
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
    assert (budget.job.host_time, budget.job.delivery, budget.overall) == (2, 3, 5)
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


@pytest.mark.parametrize(("phase", "overall", "reason"), [(12, 30, "host"), (30, 12, "overall"), (30, 30, "host")])
def test_nested_host_work_shares_earliest_deadline(phase, overall, reason):
    clock = Mock(return_value=0.0)
    budget = timing.Budget(timing.Limits.parse(
        delivery_timeout=phase, overall_timeout=overall, host_timeout=4), clock=clock)
    budget.select("default:monitor")
    clock.return_value += 10
    with pytest.raises(timing.BudgetExpired) as expired, budget.host_work("validation") as outer:
        clock.return_value += 1
        with budget.host_work("write") as inner:
            assert outer == inner == min(overall, 14)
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
(root / "native.cwd").write_text(os.getcwd())
def emit(**event):
    print(json.dumps(event), flush=True)
ids = {"threadId": "thread", "turnId": "turn"}
for line in sys.stdin:
    event = json.loads(line)
    method = event.get("method")
    if method == "initialized":
        continue
    if method == "turn/interrupt":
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
import json, os, socket, sys
from pathlib import Path
root = Path(__file__).parent
send = socket.socket.send
def observe_send(sock, data, *args):
    if b'turn/interrupt' in data:
        (root / "interrupted").write_text(json.dumps(json.loads(data)["params"]))
    return send(sock, data, *args)
socket.socket.send = observe_send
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
            temporary = Path((injection / "native.cwd").read_text())
            assert temporary.is_dir() and temporary.name.startswith("map-codex-reader-")
            with (directory / ".review-ledger.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                ledger = directory / "review-verdict-ledger.json"
                before = ledger.read_bytes()
                progress = directory / f"review-delivery-{json.loads(before)['delivery_generation']}.json"
                progress_before = progress.read_bytes()
                (session_id, session), = json.loads(progress_before)["sessions"].items()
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
                assert progress.read_bytes() == progress_before
            deadline = time.monotonic() + LOAD_DEADLINE
            while (_leased(lease) or _alive(pid)) and time.monotonic() < deadline:
                time.sleep(.05)
            assert not _alive(pid) and not _leased(lease)
            confirmation = json.loads(checkpoint.read_text())
            assert confirmation["cleanup"] == "complete"
            assert not temporary.exists()
            assert confirmation["owner_id"] == evidence["owner_id"]
            if not kill_parent:
                report = json.loads((directory / "codex-review-progress.json").read_text())
                assert confirmation["owner_id"] == report["owner_id"]
            row = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
            assert row["context_sessions"][session_id]["pending"] == session["pending"]
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=LOAD_DEADLINE)


def test_finalization_refreshes_owner_and_alarm_before_checkpoint(tmp_path):
    supervisor = host.supervisor
    budget = timing.Budget(timing.Limits.parse(delivery_timeout=10, review_timeout=8, host_timeout=20))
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
        assert old[0] == "delivery" and 10 < old[1] <= 20 and 10 < old[2] <= 20
        assert new[0] == "review" and 0 < new[1] <= 8 and 0 < new[2] <= 8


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


@pytest.mark.parametrize("legacy", [False, True])
def test_control_publication_is_bounded(tmp_path, legacy):
    supervisor = host.supervisor
    budget = timing.Budget(timing.Limits(host=3 if legacy else .08))
    with supervisor.supervising(budget, tmp_path, -1) as control:
        control.reader = Mock()
        control.reader.update.side_effect = lambda frame: time.sleep(2)
        started = time.monotonic()
        with (pytest.raises(timing.BudgetExpired) as caught,
              supervisor.work(budget, "checkpoint", started + .08 if legacy else None)):
            pytest.fail("blocked publication must time out")
        assert caught.value.reasons == (("legacy",) if legacy else ("host",))
        assert time.monotonic() - started < 1


@pytest.mark.parametrize("sent,expected", [(9, []), (11, ["delivery"]), (None, ["delivery"])])
def test_owner_applies_timely_buffered_refresh(tmp_path, monkeypatch, sent, expected):
    supervisor = host.supervisor
    clock = Mock(return_value=1)
    monkeypatch.setattr(supervisor.time, "monotonic", clock)
    monkeypatch.setattr(supervisor.os, "close", Mock())
    def launch(*args, **kwargs):
        clock.return_value = 12
        return Mock()

    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    cleanup = Mock()
    monkeypatch.setattr(supervisor, "_cleanup", cleanup)
    transport = Mock()
    initial = {"deadline": 10, "reasons": ["delivery"], "sent": 1}

    def refresh(size):
        assert transport.settimeout.call_args.args == (0,)
        if sent is None:
            return b'{"sent":9'
        return (json.dumps({"deadline": 40, "reasons": ["review"], "sent": sent}) + '\n{"stop":true}\n').encode()

    def receive(size):
        if transport.recv.call_count == 1:
            return (json.dumps(initial) + "\n").encode()
        if transport.recv.call_count == 2:
            assert transport.settimeout.call_args.args == (0,)
            # The timely refresh is behind more than one 64 KiB receive.
            return (json.dumps(initial) + "\n").encode().ljust(65536, b" ")
        if transport.recv.call_count == 3:
            return refresh(size)
        raise BlockingIOError()

    transport.recv.side_effect = receive
    supervisor._own(tmp_path / "status", transport, Mock(), ["codex"], initial)
    assert cleanup.call_args.args[-1] == expected


def test_normal_stop_confirms_quiescence(tmp_path, monkeypatch):
    supervisor = host.supervisor
    path = tmp_path / "status"
    monkeypatch.setattr(supervisor.os, "killpg", Mock())
    monkeypatch.setattr(supervisor, "_live_group", Mock(return_value=False))
    snapshot = {"round_id": "test", "generation": "new"}
    supervisor._cleanup(path, Mock(pid=321), Mock(), {"snapshot": snapshot}, [])
    assert json.loads(path.read_text()).items() >= {**snapshot, "cleanup": "complete"}.items()


def test_host_closes_local_handles_after_blocked_owner(tmp_path):
    client = object.__new__(host.CodexReviewHost)
    client.process = Mock(spec=host.supervisor.Reader)
    client.process.close.side_effect = timing.BudgetExpired(("cleanup",))
    client.process.driver = Mock(reader=client.process)
    client.stdin, client.stdout, client.stderr, client.selector = Mock(), Mock(), Mock(), Mock()
    client.root = tmp_path / "host"
    client.root.mkdir()
    client.stdin.close.side_effect = BrokenPipeError()
    with pytest.raises(timing.BudgetExpired, match="cleanup"):
        client.close()
    for handle in (client.stdin, client.stdout, client.stderr, client.selector):
        handle.close.assert_called_once()
    assert client.root.is_dir()


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize("temporary", [True, False])
def test_native_launch_classification_across_owner(tmp_path, monkeypatch, isolated, temporary):
    supervisor = host.supervisor
    binary = tmp_path / "fake-codex"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o755)
    (tmp_path / "sitecustomize.py").write_text(f"""
import errno, subprocess
from pathlib import Path
original = subprocess.Popen
def launch(args, *a, **kw):
    if args[0] == {str(binary)!r}:
        error = errno.{"EAGAIN" if temporary else "EACCES"}
        Path({str(tmp_path / 'injected')!r}).write_text(str(error))
        raise OSError(error, "synthetic launch failure")
    return original(args, *a, **kw)
subprocess.Popen = launch
""")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    budget = timing.Budget(timing.Limits())
    with (tmp_path / "lease").open("w") as lease, supervisor.supervising(budget, tmp_path, lease.fileno()) as control:
        with pytest.raises((host.HostError, ValueError)) as caught:
            host.CodexReviewHost(executable=str(binary), isolated=isolated)
        import errno
        assert int((tmp_path / "injected").read_text()) == (errno.EAGAIN if temporary else errno.EACCES)
        assert isinstance(caught.value, host.TransportInterrupted) is temporary
        assert control.reader is None and control.cleanup == "complete"


def test_owner_waits_for_startup_budget_during_marker_write(tmp_path, monkeypatch):
    supervisor = host.supervisor
    budget = timing.Budget(timing.Limits(host=30))
    write = supervisor._write

    def slow_marker(path, value):
        if path.name == "codex-review-owner.json":
            time.sleep(supervisor.CLEANUP_SECONDS + 1)
        write(path, value)

    monkeypatch.setattr(supervisor, "_write", slow_marker)
    with (tmp_path.joinpath("lease").open("w") as lease,
          supervisor.supervising(budget, tmp_path, lease.fileno()) as control,
          budget.startup(), supervisor.work(budget, "catalog")):
        control.round_id, control.generation = "test", "new"
        assert supervisor.catalog(control, [sys.executable, "-c", "print('ready')"], tmp_path) == b"ready\n"


def test_stop_before_first_watch_confirms_cleanup(tmp_path, monkeypatch):
    supervisor = host.supervisor
    control = supervisor.Driver(timing.Budget(timing.Limits()), tmp_path, -1)
    identity = {"round_id": "test", "generation": "new", "owner_id": "current"}
    supervisor._write(control.owner_marker, identity)
    transport = Mock()
    transport.recv.return_value = b'{"stop":true,"reasons":[]}\n'
    launch = Mock()
    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    supervisor._own(control.checkpoint, transport, Mock(), ["codex"],
                    {"snapshot": identity, "deadline": time.monotonic() + 60, "reasons": ["host"]})
    launch.assert_not_called()
    assert json.loads(control.checkpoint.read_text())["reason"] == "cleanup"
    control.verify_cleanup()
    assert not control.owner_marker.exists()


def test_fallback_writer_releases_lock_before_signalling_cleanup(tmp_path, monkeypatch):
    supervisor = host.supervisor
    budget = timing.Budget(timing.Limits())
    path = tmp_path / "lease"
    resume = threading.Event()
    published = threading.Event()
    notify = published.set

    def signal_and_pause():
        # Force the retry to run as soon as the writer signals completion.
        notify()
        resume.wait(10)

    monkeypatch.setattr(published, "set", signal_and_pause)
    # Leave threading.Thread's internal startup event alone.
    monkeypatch.setattr(supervisor, "threading", Mock(wraps=threading, Event=lambda: published))
    try:
        with path.open("w") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            with pytest.raises(timing.BudgetExpired) as caught, supervisor.supervising(budget, tmp_path, lease.fileno()):
                raise timing.BudgetExpired(("host",))
        assert caught.value.cleanup == "complete"
        with path.open("a") as retry:
            fcntl.flock(retry, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        resume.set()


@pytest.mark.parametrize("failure", ["dup", "start"])
def test_fallback_writer_failure_preserves_timeout_and_releases_lock(tmp_path, monkeypatch, failure):
    supervisor = host.supervisor
    budget = timing.Budget(timing.Limits())
    path = tmp_path / "lease"
    with path.open("w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        with monkeypatch.context() as fault:
            if failure == "dup":
                fault.setattr(os, "dup", Mock(side_effect=OSError("descriptor limit")))
            else:
                fault.setattr(supervisor.threading.Thread, "start", Mock(side_effect=RuntimeError("thread limit")))
            error = timing.BudgetExpired(("host",))
            with pytest.raises(timing.BudgetExpired) as caught, supervisor.supervising(budget, tmp_path, lease.fileno()):
                raise error
        assert caught.value is error and error.cleanup == "blocked"
    with path.open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("stall", ["marker", "directory"])
def test_retirement_obeys_cleanup_deadline(tmp_path, monkeypatch, stall):
    supervisor = host.supervisor
    control = supervisor.Driver(timing.Budget(timing.Limits()), tmp_path, -1)
    reader = object.__new__(supervisor.Reader)
    reader.driver = control
    reader.stopped = False
    reader.control = Mock()
    reader.wait = Mock(return_value=0)
    control.reader = reader
    identity = {"round_id": "test", "generation": "new", "owner_id": "owner"}
    supervisor._write(control.owner_marker, identity)
    supervisor._write(control.checkpoint, {**identity, "cleanup": "complete"})
    client = object.__new__(host.CodexReviewHost)
    client.process = reader
    client.root = tmp_path / "reader"
    client.root.mkdir()
    attempted = []

    def delay(*args, **kwargs):
        attempted.append(True)
        time.sleep(1)
        pytest.fail("retirement outlived its deadline")

    with monkeypatch.context() as fault:
        fault.setattr(supervisor, "CLEANUP_SECONDS", .1)
        if stall == "marker":
            fault.setattr(Path, "unlink", delay)
        else:
            fault.setattr(host.shutil, "rmtree", delay)
        with pytest.raises(timing.BudgetExpired, match="cleanup"):
            client.close()
    assert attempted and json.loads(control.checkpoint.read_text())["cleanup"] == "complete"
    control.verify_cleanup()
