"""Exercise review continuation through persisted sessions and the installed driver."""
import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests import test_codex_review_host as transport
from tests.test_review_trusted_policy import SCRIPTS

repo = transport.repo
driver, host, runner = transport.driver, transport.host, transport.runner
ROOT = Path(".map/feature")
LEDGER = ROOT / "review-verdict-ledger.json"
BUDGET = ROOT / "codex-review-budget.json"
JOB = "default:monitor"
EXTENSION = {"delivery_timeout": 1800, "extend_reason": "Allow one longer immutable delivery"}
REFUSALS = (host.HostError, ValueError, driver.BudgetExpired)


def row():
    current, = runner._read_review_ledger(ROOT)["convergence"]["rounds"]
    assert current["round_id"] == "resume"
    return current


def saved():
    assert BUDGET.is_file(), "The admitted driver lost its accounting checkpoint"
    data = json.loads(BUDGET.read_bytes())
    assert data["round_id"] == "resume" and data["mode"] == "progress"
    return data


def spend(reader, seconds):
    # Advance only this invocation's monotonic clock, leaving subprocess timers alone.
    clock = reader.budget.clock
    reader.budget.clock = lambda: clock() + seconds
    reader.budget.check()


@pytest.fixture
def admitted(repo, monkeypatch):
    (repo / "first.py").write_text("value = 2\n")
    result = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="resume")
    assert result["status"] == "success", result
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    monkeypatch.setattr(transport.SimulatedHost, "resumed", [])
    monkeypatch.setattr(transport.SimulatedHost, "interrupt_once", False)
    monkeypatch.setattr(driver, "CodexReviewHost", transport.SimulatedHost)
    return transport.SimulatedHost


@pytest.fixture
def paused(admitted, monkeypatch):
    monkeypatch.setattr(admitted, "interrupt_once", True)
    with pytest.raises(host.HostError, match="interrupted"):
        driver.run("feature")
    assert admitted.resumed == [""]
    return admitted


@pytest.mark.parametrize(("committed", "jump"), [(False, 86400), (True, -86400)])
def test_restart_on_either_side_of_ack(admitted, monkeypatch, committed, jump):
    original = runner.ack_review_context
    seen = []

    def interrupt(session_id, agent_id, payload, *args, **kwargs):
        nonlocal journal
        journal = ROOT / "review-context-delivery" / session_id / "codex-pending.json"
        seen.append(json.loads(payload))
        if committed:
            original(session_id, agent_id, payload, *args, **kwargs)
        raise host.HostError("cut at ACK")

    class Reader(admitted):
        def turn(self, message):
            if not seen:
                spend(self, 40)
            else:
                assert self.budget.job.delivery >= 40
                assert 40 <= self.budget.overall < 7200
            return super().turn(message)

    journal = None
    monkeypatch.setattr(driver, "CodexReviewHost", Reader)
    with monkeypatch.context() as fault:
        fault.setattr(runner, "ack_review_context", interrupt)
        with pytest.raises(host.HostError, match="cut at ACK"):
            driver.run("feature")
    chunk, = seen
    before = row()
    session = before["context_sessions"][chunk["session_id"]]
    assert session["offsets"].get(chunk["resource_id"], 0) == (chunk["next_offset"] if committed else 0)
    assert (session["pending"] is None) == committed
    assert journal is not None
    evidence = json.loads(journal.read_bytes())
    assert evidence["chunk"] == chunk and evidence["host_completed"] is True
    first = saved()
    assert first["status"] == "paused" and first["jobs"][JOB]["delivery"] >= 40
    assert first["overall"] >= first["jobs"][JOB]["delivery"]
    assert not runner._review_round_consumes_attempt(before)
    now = time.time()
    with monkeypatch.context() as skew:
        skew.setattr(time, "time", lambda: now + jump)
        assert driver.run("feature")["status"] == "success"
    after = row()
    assert admitted.resumed == ["", "thread"]
    assert after["context_active"] == before["context_active"]
    assert after["context_sessions"][chunk["session_id"]]["offsets"][chunk["resource_id"]] >= chunk["next_offset"]
    assert runner._review_capability_verified(after, ROOT)
    assert not runner._review_round_consumes_attempt(after)
    second = saved()
    assert second["generation"] != first["generation"]
    assert first["overall"] <= second["overall"] < 7200
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["completeness"]["status"] == "COMPLETE"


def test_checkpoint_damage_refused_before_any_mutation(paused, monkeypatch):
    assert saved()["status"] == "paused"
    original = BUDGET.read_bytes()
    ledger = LEDGER.read_bytes()
    launch = Mock(side_effect=AssertionError("damaged accounting reached a reader"))
    monkeypatch.setattr(driver, "CodexReviewHost", launch)
    for bad in (None, original[:-3], b'{"overall":0,' + original.lstrip()[1:],
                *[json.dumps({**json.loads(original), **patch}).encode() for patch in (
                    {"round_id": "unrelated"}, {"overall": True}, {"overall": float("nan")},
                    {"jobs": []}, {"extensions": "none"}, {"jobs": {JOB: {**saved()["jobs"][JOB], "review": -2}}}
                )]):
        if bad is None:
            BUDGET.unlink()
        else:
            BUDGET.write_bytes(bad)
        for options in ({}, EXTENSION):
            with pytest.raises(REFUSALS):
                driver.run("feature", **options)
            assert (BUDGET.read_bytes() if BUDGET.exists() else None) == bad
            assert LEDGER.read_bytes() == ledger
            launch.assert_not_called()


def test_extension_is_absolute_and_reuses_capture(paused):
    first = saved()
    assert first["limits"]["delivery"] == 900
    for options in ({"delivery_timeout": 1800}, {"timeout": 900}, {**EXTENSION, "extend_reason": "  "}):
        with pytest.raises(REFUSALS):
            driver.run("feature", **options)
        assert paused.resumed == [""]
    assert driver.run("feature", **EXTENSION)["status"] == "success"
    complete = saved()
    assert complete["jobs"][JOB]["delivery"] >= first["jobs"][JOB]["delivery"]
    entry, = complete["extensions"]
    assert entry["reason"] == EXTENSION["extend_reason"]
    assert entry["old"]["delivery"] == 900 and entry["new"]["delivery"] == 1800
    before = row()
    assert driver.run("feature", **EXTENSION)["reviewers"][0]["reused"]
    assert paused.resumed == ["", "thread"]
    assert row()["receipts"] == before["receipts"]
    assert saved()["extensions"] == [entry] and saved()["limits"]["delivery"] == 1800
    witness = ROOT / before["receipts"][JOB]["artifact"]
    witness.write_text("{}")
    with pytest.raises(host.HostError, match="Captured reviewer output changed"):
        driver.run("feature", **EXTENSION)
    assert witness.read_text() == "{}" and paused.resumed == ["", "thread"]


def test_exhaustion_cannot_silently_grant_a_new_delivery(admitted, monkeypatch):
    class Stalled(admitted):
        def turn(self, message):
            spend(self, 65)
            pytest.fail("The exhausted delivery was allowed to continue")

    def cannot_finish():
        try:
            result = driver.run("feature", delivery_timeout=60)
        except driver.BudgetExpired as exc:
            assert exc.reasons == ("delivery",)
        else:
            assert result["status"] == "incomplete"

    monkeypatch.setattr(driver, "CodexReviewHost", Stalled)
    cannot_finish()
    assert saved()["jobs"][JOB]["delivery"] >= 60
    cannot_finish()
    assert admitted.resumed == [""]
    monkeypatch.setattr(driver, "CodexReviewHost", admitted)
    assert driver.run("feature", **EXTENSION)["status"] == "success"
    assert admitted.resumed == ["", "thread"]
    assert saved()["jobs"][JOB]["delivery"] >= 60


def test_uncertain_exit_cannot_restart_fresh(admitted):
    script = """
import os, sys
sys.path.insert(0, sys.argv[1])
import codex_review_runner as driver
class Crash:
    def __init__(self, **kwargs):
        os._exit(47)
driver.CodexReviewHost = Crash
driver.run("feature")
"""
    proc = subprocess.run([sys.executable, "-c", script, str(SCRIPTS)], check=False, timeout=120)
    assert proc.returncode == 47
    assert saved()["status"] == "running"
    with pytest.raises(REFUSALS):
        driver.run("feature")
    assert not admitted.resumed and not runner._review_round_consumes_attempt(row())


@pytest.mark.parametrize("reason", ["source", "policy", "abandon", "probe", "access"])
def test_extension_preserves_failure_disposition(paused, monkeypatch, reason):
    assert saved()["status"] == "paused"
    before = row()
    if reason == "source":
        Path("first.py").write_text("value = 7\n")
    elif reason == "policy":
        monkeypatch.setattr(runner, "_review_policy", lambda *args, **kwargs: "a" * 64)
    elif reason == "abandon":
        assert runner.abandon_review_round("resume", "operator decision", branch="feature")["status"] == "success"
    elif reason == "probe":
        monkeypatch.setattr(paused, "probe", Mock(side_effect=host.UnverifiedReader("unproved reader")))
    else:
        monkeypatch.setattr(runner, "serve_review_context", Mock(return_value={
            "status": "error", "reason": "not_permitted", "message": "required resource denied"}))
    if reason == "probe":
        result = driver.run("feature", **EXTENSION)
        assert result["status"] == "incomplete" and result["reviewers"][0]["status"] == "unverified"
    else:
        with pytest.raises((host.HostError, ValueError)) as error:
            driver.run("feature", **EXTENSION)
        assert "timeout" not in str(error.value).lower()
        if reason == "access":
            assert "required resource denied" in str(error.value)
        else:
            assert paused.resumed == [""]
    after = row()
    assert after["context_active"] == before["context_active"]
    session_id = before["context_active"][JOB]
    assert after["context_sessions"][session_id]["offsets"] == before["context_sessions"][session_id]["offsets"]
    assert not runner._review_round_consumes_attempt(after) and not after.get("receipts")
    if reason == "abandon":
        assert after["abandon_reason"] == "operator decision"


def page(reader, identity, **arguments):
    response = reader.on_tool({"arguments": arguments, "callId": identity})
    assert response["success"]
    transport.complete_result(reader.on_event.__self__, response, identity)
    return json.loads(response["contentItems"][0]["text"])


def test_missing_thread_replays_delivery_then_uses_remaining_review(admitted, monkeypatch):
    class Interrupted(admitted):
        def turn(self, message):
            spend(self, 24)
            super().turn(message)
            assert page(self, "finish")["status"] == "context_ready"
            spend(self, 35)
            raise host.HostError("pause in review")

    class Replacement(admitted):
        def start(self, thread_id=""):
            self.resumed.append(thread_id)
            if thread_id:
                raise host.MissingThread("thread missing")
            return "replacement"

        def probe(self, context_id):
            return {**super().probe(context_id), "thread_id": "replacement"}

        def turn(self, message):
            current = row()
            active = current["context_sessions"][current["context_active"][JOB]]
            assert active["agent_id"] == "replacement" and set(active["offsets"]) <= {"prompt"}
            assert self.budget.job.phase == "delivery"
            assert self.budget.remaining()["delivery"] <= 900 - 24
            report = super().turn(message)
            assert page(self, "new-finish")["status"] == "context_ready"
            assert self.budget.job.phase == "review"
            assert self.budget.remaining()["review"] <= 900 - 35
            return report

    monkeypatch.setattr(driver, "CodexReviewHost", Interrupted)
    with pytest.raises(host.HostError, match="pause in review"):
        driver.run("feature")
    prior = row()
    assert saved()["jobs"][JOB]["review"] >= 35
    monkeypatch.setattr(driver, "CodexReviewHost", Replacement)
    assert driver.run("feature")["status"] == "success"
    assert admitted.resumed == ["", "thread", ""]
    assert prior["context_active"][JOB] != row()["context_active"][JOB]
    assert runner._review_capability_verified(row(), ROOT)


def test_restart_inside_optional_unicode_page_and_ignore_overlapping_replay(repo, monkeypatch):
    source = "é" * 54000 + "\nsecond\nthird\n"
    (repo / "dependency.py").write_text(source)
    transport.scope_tests.git("commit", "-qam", "unchanged Unicode dependency")
    transport.scope_tests.git("branch", "-f", "main", "HEAD")
    (repo / "first.py").write_text("value = 2\n")
    assert runner.begin_review_run(branch="feature", provider="codex", mode="lightweight",
                                   round_id="resume")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    pages = []

    class Paged(transport.SimulatedHost):
        def turn(self, message):
            if not pages:
                super().turn(message)
                assert page(self, "finalize")["status"] == "context_ready"
                part = page(self, "one", resource_id="repo:dependency.py", start_line=1, end_line=3)
                assert not part["eof"]
                pages.append(part["content"])
                spend(self, 15)
                raise host.HostError("pause during lookup")
            assert self.budget.job.phase == "review" and self.budget.job.review >= 15
            rest = page(self, "two")
            assert rest["eof"] and pages[0] + rest["content"] == source
            spend(self, 3)
            residual = self.budget.remaining()["inactivity"]
            replay = page(self, "overlap", resource_id="repo:dependency.py", start_line=1, end_line=2)
            assert replay["content"] == pages[0]
            assert self.budget.remaining()["inactivity"] <= residual
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Paged)
    with pytest.raises(host.HostError, match="pause during lookup"):
        driver.run("feature")
    before = row()
    assert driver.run("feature")["status"] == "success"
    after = row()
    assert before["context_active"] == after["context_active"]
    session = before["context_active"][JOB]
    assert before["context_sessions"][session]["offsets"] == after["context_sessions"][session]["offsets"]
