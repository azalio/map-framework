"""Public timing policy and monotonic accounting for the installed review driver."""
import importlib
import math
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from tests.test_review_trusted_policy import SCRIPTS


def test_driver_exposes_separate_limits():
    help_text = subprocess.check_output(
        [sys.executable, str(SCRIPTS / "codex_review_runner.py"), "--help"], text=True
    )
    for name in ("delivery", "review", "inactivity", "host", "overall"):
        assert f"--{name}-timeout" in help_text
    assert "--timeout " in help_text


def test_progress_defaults_and_explicit_legacy():
    limits = importlib.import_module("codex_review_budget").Limits
    default = limits.parse()
    assert (default.mode, default.delivery, default.review, default.inactivity,
            default.host, default.overall) == ("progress", 900, 900, 120, 60, 7200)
    for seconds in (900, 37.5):
        explicit = limits.parse(timeout=seconds)
        assert (explicit.mode, explicit.timeout) == ("legacy", seconds)
        assert math.isfinite(explicit.overall) and explicit.overall > 0
    changed = limits.parse(delivery_timeout=1200, review_timeout=350, inactivity_timeout=67,
                           host_timeout=31, overall_timeout=2400)
    assert (changed.mode, changed.delivery, changed.review, changed.inactivity,
            changed.host, changed.overall) == ("progress", 1200, 350, 67, 31, 2400)


@pytest.mark.parametrize("option", ["delivery", "review", "inactivity", "host", "overall"])
def test_invalid_bounds_before_work(monkeypatch, option):
    driver = importlib.import_module("codex_review_runner")
    admission = Mock(side_effect=AssertionError("attempted admission"))
    monkeypatch.setattr(driver.runner, "_review_admitted_binding", admission)
    key = option + "_timeout"
    for value in (0, -1, float("inf"), float("nan")):
        with pytest.raises(driver.HostError):
            driver.run("feature", **{key: value})
    with pytest.raises(driver.HostError):
        driver.run("feature", timeout=900, **{key: 30})
    admission.assert_not_called()


@pytest.mark.parametrize("args", [
    ["--delivery-timeout=900", "--delivery-timeout", "901"],
    ["--timeout", "900", "--timeout=899"],
    ["--timeout", "45", "--review-timeout", "900"],
    ["--overall-timeout", "nan"],
])
def test_invalid_cli_rejects_before_work(tmp_path, args):
    result = subprocess.run([sys.executable, str(SCRIPTS / "codex_review_runner.py"),
                             "--branch", "feature", *args], check=False, cwd=tmp_path, text=True, capture_output=True)
    diagnostic = (result.stdout + result.stderr).lower()
    assert result.returncode != 0
    assert "timeout" in diagnostic and "unrecognized arguments" not in diagnostic
    assert "traceback" not in diagnostic
    assert not (tmp_path / ".map").exists()


def test_tied_clocks_expire_before_progress():
    timing = importlib.import_module("codex_review_budget")
    clock = Mock(return_value=4.0)
    budget = timing.Budget(timing.Limits.parse(delivery_timeout=120, overall_timeout=120), clock=clock)
    budget.select("default:monitor")
    clock.return_value += 120
    with pytest.raises(timing.BudgetExpired) as expired:
        budget.progress()
    assert set(expired.value.reasons) == {"delivery", "inactivity", "overall"}


def test_job_isolation_across_clock_jumps(monkeypatch):
    timing = importlib.import_module("codex_review_budget")
    clock = Mock(return_value=50.0)
    budget = timing.Budget(timing.Limits.parse(), clock=clock)
    first = "default:monitor#one"
    budget.select(first)
    clock.return_value += 80
    budget.progress()
    clock.return_value += 65
    monkeypatch.setattr(time, "time", lambda: 5.0)
    for job in ("default:monitor#two", "reverse:monitor#one", "default:predictor#one"):
        budget.select(job)
        assert budget.remaining()["delivery"] == 900
        assert budget.remaining()["inactivity"] == 120
        clock.return_value += 10
    monkeypatch.setattr(time, "time", lambda: 5e9)
    budget.select(first)
    remaining = budget.remaining()
    assert remaining["delivery"] == 755
    assert remaining["review"] == 900
    assert remaining["inactivity"] == 55
    assert remaining["overall"] == 7200 - 175
    clock.return_value += 55
    with pytest.raises(timing.BudgetExpired) as expired:
        budget.check()
    assert set(expired.value.reasons) == {"inactivity"}


review = importlib.import_module("tests.test_codex_review_host")
repo = review.repo
timing = importlib.import_module("codex_review_budget")


class BufferedReader(review.host.CodexReviewHost):
    """Supply JSON lines to the native RPC, turn, tool and delivery loops."""

    def __init__(self, *, timeout, **kwargs):
        self.timeout = timeout
        self.thread_id = "thread"
        self.record_events = False
        self.rollout = None
        self.active_turn = ""
        self.sequence = self.calls = 0
        self.on_event = self.on_tool = None
        self.buffer = b""

    def start(self, thread_id=""):
        return self.thread_id

    probe = review.SimulatedHost.probe

    def close(self):
        pass

    def send(self, message):
        if "method" in message:
            assert message["method"] == "turn/start"
            self.turn_id = str(message["id"])
            self.message = message["params"]["input"][0]["text"]
            self.stream = self.script(message["id"])
        else:
            self.reply = message["result"]

    def receive(self, deadline):
        import json

        self.windows.append(deadline - self.now)
        event = next(self.stream)
        self.buffer += json.dumps(event).encode() + b"\n"
        return super().receive(deadline)

    def accepted(self, request_id):
        return {"id": request_id, "result": {"turn": {"id": self.turn_id}}}

    def event(self, method, **params):
        return {"method": method, "params": {"threadId": self.thread_id, "turnId": self.turn_id, **params}}

    def done(self):
        return self.event("turn/completed", turn={"id": self.turn_id, "status": "completed"})

    def answer(self, text, phase="final_answer", **params):
        return self.event("item/completed", item={"id": "answer", "type": "agentMessage",
                          "phase": phase, "text": text}, **params)

    def read(self, arguments=None, *, intact=True):
        import json

        self.calls += 1
        call = f"call-{self.calls}"
        yield {"id": call, **self.event("item/tool/call", callId=call, tool="review_context",
                                        arguments=arguments or {})}
        assert self.reply["success"]
        text = self.reply["contentItems"][0]["text"]
        yield self.event("item/completed", item={"type": "dynamicToolCall", "tool": "review_context",
                                                 "id": call, "status": "completed", **self.reply})
        self.echo = self.event("rawResponseItem/completed", item={"type": "custom_tool_call_output",
                               "call_id": call, "output": [{"type": "input_text", "text": text}]})
        if intact:
            yield self.echo
        return json.loads(text)

    def deliver(self, *, slow=False):
        for _ in range(50):
            if slow:
                self.now = min(self.now + 100, 917)
            yield from self.read()
            row = review.runner._read_review_ledger(self.root / ".map/feature")["convergence"]["rounds"][-1]
            session, = row["context_sessions"].values()
            if session.get("finalization_token"):
                return
        pytest.fail("No finalization token after 50 ACKs")

    def report(self, ready, *, malformed=False):
        import json

        return json.dumps(review.with_paraphrase({
            "valid": True, "summary": "Reviewed", "evidence": {}, "verdict": "approved",
            "issues": [], "passed_checks": [], "failed_checks": [],
            "receipt": {} if malformed else {"covered_files": review.SimulatedHost.covered_files(self),
                                             "skipped_files": [], "denied_access": [], "check_evidence": []},
            "context_receipt": {key: ready[key] for key in ("session_id", "finalization_token")},
        }))


@pytest.mark.parametrize(("limits", "startup", "window"), [
    ({"host_timeout": 1}, 1, 119.375), ({}, 60, 119.375),
    ({"overall_timeout": 2}, 1.5, 1.375), ({"timeout": 0.25}, 0.25, 0.25),
])
def test_native_receiver_windows(monkeypatch, limits, startup, window):
    observed = []
    clock = Mock(return_value=100.0)
    budget = timing.Budget(timing.Limits.parse(**limits), clock=clock)
    budget.select("default:monitor")
    clock.return_value += 0.5

    def transport(**kwargs):
        observed.append(kwargs["timeout"])
        reader = BufferedReader(**kwargs)
        clock.return_value += 0.125
        reader.now = clock()
        reader.windows = observed
        reader.script = lambda identity: iter([reader.accepted(identity), reader.done()])
        return reader

    def read(reader, *args, **kwargs):
        reader.turn("measure RPC and native turn waits")
        return {"status": "success"}

    driver = review.driver
    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(driver, "CodexReviewHost", transport)
    monkeypatch.setattr(driver, "_saved_review", Mock(return_value=("", None)))
    monkeypatch.setattr(driver, "_review_one", read)
    ledger = {"convergence": {"rounds": [{"round_id": "r"}]}}
    monkeypatch.setattr(driver.runner, "_read_review_ledger", Mock(return_value=ledger))
    entry = {"context_transport": {"context_id": "context"}}
    driver._collect_role("main", "r", "monitor", entry, "", "", "", budget)
    assert observed == [startup, window, window]


@pytest.fixture
def collect(repo, monkeypatch):
    from types import SimpleNamespace

    def run(script, *, role="monitor", **limits):
        (repo / "first.py").write_text("value = 2\n")
        runner = review.runner
        admission = runner.begin_review_run(branch="feature", provider="codex", round_id="host",
                                            mode="full" if role == "complexity_lens" else "lightweight")
        assert admission["status"] == "success", admission
        assert runner.create_review_bundle(branch="feature")["status"] == "success"
        entry = runner.build_review_prompts(branch="feature")["prompts"][role]

        def transport(**kwargs):
            reader = BufferedReader(**kwargs)
            reader.root = repo
            reader.now = 0
            reader.windows = []
            reader.script = lambda identity: script(reader, identity)
            run.reader = reader
            return reader

        def clock():
            return run.reader.now if hasattr(run, "reader") else 0

        monkeypatch.setattr(review.host, "time", SimpleNamespace(monotonic=clock, sleep=time.sleep, time=time.time))
        monkeypatch.setattr(review.driver, "CodexReviewHost", transport)
        run.budget = timing.Budget(timing.Limits.parse(**limits), clock=clock)
        run.budget.select(f"default:{role}")
        return review.driver._collect_role("feature", "host", role, entry, "", "", "", run.budget)

    return run


@pytest.mark.parametrize(("limits", "reason"), [
    ({"delivery_timeout": 1000, "host_timeout": 1}, None),
    ({"delivery_timeout": 1000}, None),
    ({}, "delivery"), ({"timeout": 900}, "legacy"),
])
def test_active_delivery_legacy_control(repo, collect, limits, reason):
    for i in range(10):
        (repo / f"changed{i}.py").write_text(f"value = {i}\n")

    def script(reader, identity):
        yield reader.accepted(identity)
        yield from reader.deliver(slow=True)
        assert reader.now == 917
        ready = yield from reader.read()
        yield reader.answer(reader.report(ready))
        yield reader.done()

    if reason:
        with pytest.raises(timing.BudgetExpired) as expired:
            collect(script, **limits)
        assert expired.value.reasons == (reason,)
        assert collect.reader.now == 900
    else:
        assert collect(script, **limits)["status"] == "success"
        assert collect.reader.windows[:2] == [120, 120]
        assert max(collect.reader.windows[2:]) == 120
        assert collect.budget.job.delivery == 917
        assert collect.budget.job.phase == "review"


@pytest.mark.parametrize("kind", ["noise", "duplicate", "partial"])
def test_buffered_progress_replay(collect, kind):
    def script(reader, identity):
        yield reader.accepted(identity)
        yield from reader.deliver()
        yield from reader.read()
        if kind == "duplicate":
            reader.now = 1
            yield reader.answer("new")
        if kind == "partial":
            reader.rollout = reader.root / ".map/partial.jsonl"
            reader.rollout_offset = 0
            reader.rollout_turn = reader.turn_id
            reader.rollout.write_text('{"type":"response_item","payload":{"type":"custom_tool_call_output"')
        for _ in range(3):
            reader.now += 1
            yield reader.event("heartbeat")
            yield reader.event("thread/tokenUsage/updated", totalTokens=reader.now)
            yield reader.answer("other" * reader.now, turnId="stale")
            yield reader.answer("other" * reader.now, threadId="other")
            yield reader.answer("working" * reader.now, phase="commentary")
            yield reader.event("item/agentMessage/delta", itemId="unknown", delta="repeat")
            yield reader.echo
            if kind == "duplicate":
                yield reader.answer("new")
            yield from reader.read()
        pytest.fail("Buffered replay extended idle")

    with pytest.raises(timing.BudgetExpired) as expired:
        collect(script, inactivity_timeout=3)
    assert expired.value.reasons == ("inactivity",)
    assert collect.reader.now == (4 if kind == "duplicate" else 3)


@pytest.mark.parametrize(("review_limit", "overall", "reason"), [(5, 7, "review"), (7, 5, "overall")])
def test_endless_answer_phase_or_round(collect, review_limit, overall, reason):
    def script(reader, identity):
        yield reader.accepted(identity)
        yield from reader.deliver()
        yield from reader.read()
        for second in range(1, 6):
            reader.now = second
            yield reader.answer("é" * second)
        pytest.fail("New bytes extended absolute deadlines")

    with pytest.raises(timing.BudgetExpired) as expired:
        collect(script, inactivity_timeout=2, review_timeout=review_limit, overall_timeout=overall)
    assert expired.value.reasons == (reason,)
    assert collect.reader.now == 5


@pytest.mark.parametrize("path", ["tool", "followup", "advisory"])
def test_finalization_paths(repo, collect, path):
    def script(reader, identity):
        if identity == 1:
            yield reader.accepted(identity)
            yield from reader.deliver()
            reader.now = 2
            if path == "followup":
                yield reader.done()
                return
            ready = yield from reader.read(intact=False)
            assert ready["status"] == "context_ready"
            reader.now = 4
            yield reader.echo
            text = "Advisory text" if path == "advisory" else reader.report(ready)
        else:
            import json

            assert path == "followup" and identity == 2
            ready = json.loads(reader.message.split("context_receipt=")[1])
            reader.now = 4
            yield reader.accepted(identity)
            text = reader.report(ready)
        reader.now = 6
        yield reader.answer(text)
        yield reader.done()

    result = collect(script, role="complexity_lens" if path == "advisory" else "monitor",
                     review_timeout=3, delivery_timeout=5)
    assert result["status"] == "success"
    if path == "advisory":
        assert (repo / result["artifact"]).read_text() == "Advisory text"
    assert collect.budget.remaining()["review"] == 1
    assert collect.budget.remaining()["delivery"] == 1


def test_optional_page_and_correction_clock(repo, collect, monkeypatch):
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "2000000")
    (repo / "dependency.py").write_text("é" * 110000)
    review.scope_tests.git("commit", "-qam", "unchanged Unicode pages")
    review.scope_tests.git("branch", "-f", "main", "HEAD")

    def script(reader, identity):
        yield reader.accepted(identity)
        if identity == 1:
            yield from reader.deliver()
            ready = yield from reader.read()
            # Consume the metadata prefix before comparing the two interior pages.
            yield from reader.read({"resource_id": "repo:dependency.py"})
            reader.now = 2
            first = yield from reader.read()
            reader.now = 4
            second = yield from reader.read()
            assert first["content"] == second["content"] == "é" * 32768
            reader.now = 6
            yield reader.answer(reader.report(ready, malformed=True))
            yield reader.done()
            return
        assert identity == 2 and "receipt" in reader.message
        reader.now = 7
        yield reader.event("heartbeat")
        pytest.fail("Schema retry restarted review")

    with pytest.raises(timing.BudgetExpired) as expired:
        collect(script, inactivity_timeout=3, review_timeout=7)
    assert expired.value.reasons == ("review",)
    assert collect.reader.now == 7


def test_uncommitted_and_late_delivery_cannot_advance(repo, collect):
    bound_offsets = {}

    def script(reader, identity):
        yield reader.accepted(identity)
        # Binding already credits resources included in the initial prompt.
        row = review.runner._read_review_ledger(repo / ".map/feature")["convergence"]["rounds"][-1]
        bound_session, = row["context_sessions"].values()
        bound_offsets.update(bound_session["offsets"])
        reader.now = 1
        yield from reader.read(intact=False)
        reader.now = 2
        stale = {**reader.echo["params"], "turnId": "previous-turn"}
        yield {**reader.echo, "params": stale}
        reader.now = 3
        yield reader.echo
        pytest.fail("A stale or late delivery bypassed idle expiry")

    with pytest.raises(timing.BudgetExpired) as expired:
        collect(script, inactivity_timeout=3)
    assert expired.value.reasons == ("inactivity",)
    assert collect.reader.now == 3
    row = review.runner._read_review_ledger(repo / ".map/feature")["convergence"]["rounds"][-1]
    session, = row["context_sessions"].values()
    assert session["pending"]["offset"] == 0
    assert session["offsets"] == bound_offsets


@pytest.mark.parametrize("replay", [False, True])
def test_correlated_stream_before_completion(collect, replay):
    def script(reader, identity):
        yield reader.accepted(identity)
        yield from reader.deliver()
        ready = yield from reader.read()
        answer = reader.report(ready)
        yield reader.event("item/started", item={"id": "answer", "type": "agentMessage",
                                                 "phase": "final_answer", "text": ""})
        for i in range(3):
            reader.now += 70
            delta = answer[:10] if replay else answer[i * 10:(i + 1) * 10]
            yield reader.event("item/agentMessage/delta", itemId="answer", delta=delta)
        yield reader.answer(answer)
        yield reader.done()

    if replay:
        with pytest.raises(timing.BudgetExpired) as expired:
            collect(script)
        assert expired.value.reasons == ("inactivity",) and collect.reader.now == 210
    else:
        assert collect(script)["status"] == "success"


def test_long_selector_wait_rechecks_deadline(monkeypatch):
    client = object.__new__(review.host.CodexReviewHost)
    client.buffer = b""
    client.selector = Mock()
    client.stdout = Mock()
    now = Mock(return_value=100.0)
    monkeypatch.setattr(review.host.time, "monotonic", now)

    def poll(left):
        assert 0 < left <= 86400
        ready = client.selector.select.call_count > 1
        now.return_value += left / 2 if ready else left
        return [True] if ready else []

    client.selector.select.side_effect = poll
    monkeypatch.setattr(review.host.os, "read", Mock(return_value=b'{"id": 7}\n'))
    assert client.receive(100 + 86400 + 1) == {"id": 7}
    assert [call.args[0] for call in client.selector.select.call_args_list] == [86400, 1]
