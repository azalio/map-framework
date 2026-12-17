"""Exercise review continuation through persisted sessions and the installed driver."""
import hashlib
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
                assert (self.budget.job.inactivity < 40) == committed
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


@pytest.mark.parametrize("cut", ["after", "intact", "unconfirmed", "uncertain"])
def test_restart_inside_optional_unicode_page_and_ignore_overlapping_replay(repo, monkeypatch, cut):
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
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            if pages and cut == "intact":
                assert driver.supervisor.current().budget.job.inactivity < 15

        def turn(self, message):
            if not pages:
                super().turn(message)
                assert page(self, "finalize")["status"] == "context_ready"
                spend(self, 15)
                if cut != "after":
                    response = self.on_tool({"arguments": {"resource_id": "repo:dependency.py",
                                                            "start_line": 1, "end_line": 3}, "callId": "one"})
                    pages.append(json.loads(response["contentItems"][0]["text"])["content"])
                    if cut in ("intact", "uncertain"):
                        delivery = self.on_event.__self__
                        delivery._record_lookup = Mock(side_effect=host.HostError("pause during lookup"))
                        transport.complete_result(delivery, response, "one")
                    raise host.HostError("pause during lookup")
                part = page(self, "one", resource_id="repo:dependency.py", start_line=1, end_line=3)
                assert not part["eof"]
                pages.append(part["content"])
                spend(self, 15)
                raise host.HostError("pause during lookup")
            assert self.budget.job.phase == "review" and self.budget.job.review >= 15
            if cut == "unconfirmed":
                assert self.budget.job.inactivity >= 15
                assert page(self, "retry")["content"] == pages[0]
            elif cut == "intact":
                assert self.budget.job.inactivity < 15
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
    if cut == "uncertain":
        data = saved()
        data.pop("checksum")
        data.update(status="running", owner=1234, active=JOB)
        digest = data["jobs"][JOB]["journal_sha256"]
        data["jobs"][JOB]["journal_sha256"] = "0" * 64
        data["checksum"] = driver.checkpoint._digest(data)
        seal = ROOT / "review-context-delivery" / data["account"] / "generation.json"
        seal.write_text(json.dumps({key: data[key] for key in ("generation", "checksum")}))
        BUDGET.write_text(json.dumps(data))
        with monkeypatch.context() as fault:
            fault.setattr(driver, "CodexReviewHost", Mock(side_effect=host.HostError("stop before journal")))
            with pytest.raises(host.HostError, match="stop before journal"):
                driver.run("feature", overall_timeout=8000, review_timeout=1200,
                           inactivity_timeout=180, extend_reason="reconcile")
        job = saved()["jobs"][JOB]
        assert job["journal_sha256"] == digest == job["credited_ack"]
        assert job["inactivity"] >= 120
    assert driver.run("feature")["status"] == "success"
    after = row()
    assert before["context_active"] == after["context_active"]
    session = before["context_active"][JOB]
    assert before["context_sessions"][session]["offsets"] == after["context_sessions"][session]["offsets"]


def test_resealed_negative_counter_is_refused(paused, monkeypatch):
    data = saved()
    data.pop("checksum")
    data["jobs"][JOB]["review"] = -2
    data["checksum"] = driver.checkpoint._digest(data)
    seal = ROOT / "review-context-delivery" / data["account"] / "generation.json"
    seal.write_text(json.dumps({key: data[key] for key in ("generation", "checksum")}))
    BUDGET.write_text(json.dumps(data))
    before = [p.read_bytes() for p in (BUDGET, LEDGER, seal)]
    launch = Mock(side_effect=AssertionError("invalid counters reached a reader"))
    monkeypatch.setattr(driver, "CodexReviewHost", launch)
    with pytest.raises(REFUSALS):
        driver.run("feature")
    assert before == [p.read_bytes() for p in (BUDGET, LEDGER, seal)]
    launch.assert_not_called()


@pytest.mark.parametrize("cut", ["seal", "ledger"])
def test_initial_account_publication_retries(admitted, monkeypatch, cut):
    write = runner._write_json_file

    def fail(path, value):
        if (cut == "seal" and path.name == "generation.json") or (cut == "ledger" and path.name == LEDGER.name):
            raise OSError("publication interrupted")
        write(path, value)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_json_file", fail)
        with pytest.raises((OSError, host.HostError), match="publication interrupted"):
            driver.run("feature")
    assert "codex_budget_id" not in row() and not admitted.resumed
    assert driver.run("feature")["status"] == "success"


def test_failed_seal_keeps_last_matching_checkpoint(paused, monkeypatch):
    write = runner._write_json_file
    before = BUDGET.read_bytes()

    def fail(path, value):
        if path.name == "generation.json":
            raise OSError("seal interrupted")
        write(path, value)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_json_file", fail)
        with pytest.raises((OSError, host.HostError), match="seal interrupted"):
            driver.run("feature")
    assert BUDGET.read_bytes() == before
    assert driver.run("feature")["status"] == "success"


def test_completed_capture_reused_after_job_expiry(admitted, monkeypatch):
    class LateCleanup(admitted):
        def close(self):
            clock = self.budget.clock
            self.budget.clock = lambda: clock() + 1000

    monkeypatch.setattr(driver, "CodexReviewHost", LateCleanup)
    first = driver.run("feature")
    assert row()["receipts"][JOB] and saved()["jobs"][JOB]["inactivity"] >= 120
    assert first["status"] == "success"
    assert driver.run("feature")["reviewers"][0]["reused"]
    assert admitted.resumed == [""]


def test_rejected_capture_does_not_change_previous_report(admitted):
    assert driver.run("feature")["status"] == "success"
    prior = row()["receipts"][JOB]
    path = ROOT / prior["artifact"]
    before = path.read_bytes()
    candidate = json.loads(before)
    candidate["receipt"]["check_evidence"] = ["unpublished-check"]
    replacement = json.dumps({**candidate, "summary": "New review"})
    guard = runner._review_publish_guard.set(Mock(side_effect=driver.BudgetExpired(("review",))))
    try:
        with pytest.raises(driver.BudgetExpired):
            runner.capture_review_output("monitor", replacement, "resume", branch="feature")
    finally:
        runner._review_publish_guard.reset(guard)
    assert row()["receipts"][JOB] == prior and path.read_bytes() == before
    assert driver.run("feature")["reviewers"][0]["reused"]
    orphan = ROOT / "review-agent-monitor.recheck.json"
    orphan.write_text(replacement)
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert verdict["code_approval"]["approved"], verdict.get("verdict_basis")
    orphan.unlink()
    replay = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert replay["status"] == "success" and not replay["input_errors"]
    assert replay["code_approval"]["approved"]


def test_recheck_archived_on_next_admission(admitted):
    assert driver.run("feature")["status"] == "success"
    original = ROOT / row()["receipts"][JOB]["artifact"]
    replacement = {**json.loads(original.read_text()), "summary": "rechecked"}
    runner.capture_review_output("monitor", json.dumps(replacement), "resume", branch="feature")
    path = ROOT / row()["receipts"][JOB]["artifact"]
    assert path.name.endswith(".recheck.json")
    evidence = path.read_bytes()
    assert original.read_bytes() == evidence and json.loads(evidence) == replacement
    assert runner.abandon_review_round("resume", "new work", branch="feature")["status"] == "success"
    result = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="next")
    assert result["status"] == "success", result
    assert path.name in result["archived_inputs"]
    path.write_text("new capture")
    prior = runner._read_review_ledger(ROOT)["convergence"]["rounds"][0]
    assert (ROOT / prior["receipts"][JOB]["artifact"]).read_bytes() == evidence


def test_ambiguous_ledger_rejected_by_all_readers(admitted):
    bad = b'{"findings_registry":[],"findings_registry":[{"id":"RVF-001"}]}'
    LEDGER.write_bytes(bad)
    for check in (runner._read_review_ledger, runner._assert_shared_execution_ownership):
        with pytest.raises(ValueError, match="Duplicate"):
            check(ROOT)
    result = runner.record_review_objection("RVF-001", "no_new_fact", "same", branch="feature")
    assert result["status"] == "error" and "Duplicate" in result["message"]
    assert LEDGER.read_bytes() == bad and not (ROOT / "review-objections.json").exists()


def test_replacement_committed_before_bind_keeps_charges(paused, monkeypatch):
    prior = saved()["jobs"][JOB]
    probe_calls = []

    class Replacement(paused):
        def start(self, thread_id=""):
            if thread_id == "thread":
                raise host.MissingThread("thread missing")
            return "next"

        def probe(self, context_id):
            probe_calls.append(context_id)
            return {**super().probe(context_id), "thread_id": "next"}

        def turn(self, message):
            new = row()["context_sessions"][self.budget.job.session_id]
            assert new["agent_id"] == "next" and set(new["offsets"]) <= {"prompt"}
            assert self.budget.job.delivery >= prior["delivery"]
            assert self.budget.job.phase == "delivery"
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Replacement)
    with monkeypatch.context() as fault:
        fault.setattr(runner, "_record_codex_host_capability", Mock(side_effect=host.HostError("cut after bind")))
        with pytest.raises(host.HostError, match="cut after bind"):
            driver.run("feature")
    assert row()["context_active"][JOB] != saved()["jobs"][JOB]["session_id"]
    assert driver.run("feature")["status"] == "success"
    assert probe_calls == [prior["context_id"]] * 2
    assert runner._review_capability_verified(row(), ROOT)


def test_restart_after_resize_before_journal(repo, monkeypatch):
    delivery = transport.admitted_delivery()
    reply = delivery.respond({"arguments": {}, "callId": "call"})
    transport.complete_result(delivery, reply, text="truncated")
    original = delivery.refresh()["pending_chunk"]
    with monkeypatch.context() as fault:
        fault.setattr(delivery, "_journal", Mock(side_effect=OSError("cut on shrink")))
        with pytest.raises(OSError, match="cut on shrink"):
            delivery.respond({"arguments": {}, "callId": "smaller"})
    state = delivery.refresh()
    small = state["pending_chunk"]
    assert small["next_offset"] < original["next_offset"]
    resumed = driver.Delivery("feature", "host", state)
    reply = resumed.respond({"arguments": {}, "callId": "retry"})
    assert resumed.refresh()["pending_chunk"] == small
    assert len(json.loads(reply["contentItems"][0]["text"])["content"].encode()) == small["next_offset"]
    transport.complete_result(resumed, reply, "retry")
    assert resumed.refresh()["remaining"][0]["offset"] == small["next_offset"]


def test_acknowledged_revision_lookup_is_replay(admitted, monkeypatch):
    class Reread(admitted):
        def turn(self, message):
            report = super().turn(message)
            page(self, "finish")
            spend(self, 15)
            assert page(self, "diff", resource_id="diff", start_line=1, end_line=1)["content"]
            assert self.budget.job.inactivity >= 15
            assert "value = 2" in page(self, "same", resource_id="current:first.py")["content"]
            assert self.budget.job.inactivity >= 15
            page(self, "line", resource_id="current:first.py", start_line=1, end_line=1)
            assert self.budget.job.inactivity >= 15
            return report

    monkeypatch.setattr(driver, "CodexReviewHost", Reread)
    assert driver.run("feature")["status"] == "success"


def test_acknowledged_windows_leave_unseen_lines_eligible(repo, monkeypatch):
    from tests.test_review_windowed_sources import BIG, seed_big, sparse_edit
    def with_separator(lines):
        lines[0] = "prefix\u2028" + lines[0]
        return sparse_edit(lines)

    seed_big(with_separator)
    assert runner.begin_review_run(branch="feature", provider="codex", mode="lightweight",
                                   round_id="resume", base_ref="main")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"

    class Windows(transport.SimulatedHost):
        def turn(self, message):
            report = super().turn(message)
            page(self, "finish")
            spend(self, 15)
            seen = page(self, "seen", resource_id="current:" + BIG, start_line=101, end_line=101)
            assert "CHANGED" in seen["content"] and self.budget.job.inactivity >= 15
            current = row()
            session = current["context_sessions"][current["context_active"][JOB]]
            metadata = next(meta for meta in session["available"].values() if meta.get("path") == BIG)
            window = json.loads(runner._review_context_read(ROOT, metadata))
            hunk = next(item for item in window["hunks"] if "CHANGED" in item["current"])
            first = hunk["current_start"] - 1  # U+2028 precedes the hunk but is not LF.
            last = first + len(hunk["current"].splitlines()) - 1
            page(self, "edge", resource_id="current:" + BIG, start_line=first, end_line=first)
            assert self.budget.job.inactivity >= 15
            page(self, "unseen", resource_id="current:" + BIG, start_line=last + 1, end_line=last + 1)
            assert self.budget.job.inactivity < 15
            return report

    monkeypatch.setattr(Windows, "interrupt_once", False)
    monkeypatch.setattr(driver, "CodexReviewHost", Windows)
    assert driver.run("feature")["status"] == "success"


def test_recovery_after_seal_before_publish(paused, monkeypatch):
    replace = Path.replace

    def stop(source, target):
        if source.name == "pending-budget.json":
            raise OSError("sealed before rename")
        return replace(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", stop)
        with pytest.raises((OSError, host.HostError), match="sealed before rename"):
            driver.run("feature")
    with pytest.raises(REFUSALS, match="Uncertain review interruption"):
        driver.run("feature")
    assert driver.run("feature", overall_timeout=7300, extend_reason="reconcile")["status"] == "success"
    assert saved()["overall"] >= 7200


def test_resume_committed_ack_with_next_chunk_pending(admitted, monkeypatch):
    ack = runner.ack_review_context

    def stop_after_ack(*args, **kwargs):
        ack(*args, **kwargs)
        raise host.HostError("after ACK")

    with monkeypatch.context() as fault:
        fault.setattr(runner, "ack_review_context", stop_after_ack)
        with pytest.raises(host.HostError, match="after ACK"):
            driver.run("feature")

    def stop_before_journal(delivery):
        assert delivery.budget.job.inactivity < 15
        spend(delivery, 15)
        raise host.HostError("before journal")

    with monkeypatch.context() as fault:
        fault.setattr(driver.Delivery, "_journal", stop_before_journal)
        with pytest.raises(host.HostError, match="before journal"):
            driver.run("feature")
    current = row()
    pending = current["context_sessions"][current["context_active"][JOB]]["pending"]
    assert pending

    class Resume(admitted):
        def turn(self, message):
            assert self.budget.job.inactivity >= 15
            assert self.on_event.__self__.state["pending_chunk"] == pending
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Resume)
    assert driver.run("feature")["status"] == "success"


@pytest.mark.parametrize("cut", ["seal", "exit", "transition"])
def test_timeout_after_restore_commit_pauses_generation(paused, monkeypatch, cut):
    write = runner._write_json_file
    begin = driver.checkpoint.Account.begin
    prior = saved()

    def after_write(path, data):
        write(path, data)
        if path.name == "generation.json" and (cut == "seal" or (
                cut == "transition" and driver.supervisor.current().budget.key == JOB)):
            fault.setattr(runner, "_write_json_file", write)
            raise driver.BudgetExpired(("host",))

    def after_begin(account, *args, **kwargs):
        begin(account, *args, **kwargs)
        raise driver.BudgetExpired(("host",))

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_json_file", after_write)
        if cut == "exit":
            fault.setattr(driver.checkpoint.Account, "begin", after_begin)
        with pytest.raises(driver.BudgetExpired):
            driver.run("feature")
    assert saved()["generation"] != prior["generation"]
    assert saved()["status"] == "paused" and saved()["reasons"] == ["host"]
    assert driver.run("feature", host_timeout=120, extend_reason="restore")["status"] == "success"


def test_uncertain_replacement_floors_sealed_phase(paused, monkeypatch):
    class Replacement(paused):
        def start(self, thread_id=""):
            if thread_id:
                raise host.MissingThread("thread missing")
            return "next"

        def probe(self, context_id):
            return {**super().probe(context_id), "thread_id": "next"}

    monkeypatch.setattr(driver, "CodexReviewHost", Replacement)
    with monkeypatch.context() as fault:
        fault.setattr(runner, "_record_codex_host_capability", Mock(side_effect=host.HostError("cut")))
        with pytest.raises(host.HostError, match="cut"):
            driver.run("feature")
    data = saved()
    data.pop("checksum")
    data.update(status="running", owner=1234, active=JOB)
    data["jobs"][JOB]["phase"] = "review"
    data["checksum"] = driver.checkpoint._digest(data)
    seal = ROOT / "review-context-delivery" / data["account"] / "generation.json"
    seal.write_text(json.dumps({key: data[key] for key in ("generation", "checksum")}))
    BUDGET.write_text(json.dumps(data))
    options = {"overall_timeout": 7800, "inactivity_timeout": 180, "extend_reason": "reconcile"}
    with pytest.raises(host.HostError, match="overall, review, inactivity"):
        driver.run("feature", **options, delivery_timeout=1200)
    assert driver.run("feature", **options, review_timeout=1200)["status"] == "success"
    assert saved()["jobs"][JOB]["review"] >= 900


def test_restore_rearms_host_timer_for_saved_spend(paused):
    import signal

    budget = driver.Budget(driver.Limits())
    previous = saved()
    previous["overall"] = previous["limits"]["overall"] - 10
    with driver.supervisor.supervising(budget, ROOT, -1) as control:
        account = driver.checkpoint.Account(control, "feature")
        with driver.supervisor.work(budget, "restore"):
            account._restore(previous, {}, None)
            assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 10


def test_first_unpublished_capture_cannot_supply_findings(admitted, monkeypatch):
    capture = runner.capture_review_output

    def refuse(reviewer, payload, *args, **kwargs):
        issue = {"description": "Unpublished finding", "severity": "HIGH", "category": "correctness"}
        failed = {**json.loads(payload), "issues": [issue], "verdict": "rejected"}
        guard = runner._review_publish_guard.set(Mock(side_effect=driver.BudgetExpired(("host",))))
        try:
            return capture(reviewer, json.dumps(failed), *args, **kwargs)
        finally:
            runner._review_publish_guard.reset(guard)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "capture_review_output", refuse)
        with pytest.raises(driver.BudgetExpired):
            driver.run("feature")
    assert not row()["receipts"]
    assert "Unpublished finding" in (ROOT / "review-agent-monitor.json").read_text()
    pending = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert pending["input_errors"] and not pending["code_approval"]["approved"]
    assert "Unpublished finding" not in LEDGER.read_text()
    assert driver.run("feature", host_timeout=100, extend_reason="publication")["status"] == "success"
    complete = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert complete["code_approval"]["approved"] and not complete["input_errors"]
    assert "Unpublished finding" not in LEDGER.read_text()


def test_retirement_failure_preserves_success(admitted, monkeypatch):
    assert driver.run("feature")["status"] == "success"
    original = ROOT / row()["receipts"][JOB]["artifact"]
    payload = original.read_text()
    runner.capture_review_output("monitor", payload, "resume", branch="feature")
    alternate = ROOT / row()["receipts"][JOB]["artifact"]
    unlink = Path.unlink
    attempts = []

    def deny(path, *args, **kwargs):
        if path == alternate:
            attempts.append(path)
            raise OSError("retirement unavailable")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny)
    result = runner.capture_review_output("monitor", payload, "resume", branch="feature")
    assert attempts == [alternate]
    assert result["status"] == "success" and alternate.exists()
    assert ROOT / row()["receipts"][JOB]["artifact"] == original


@pytest.mark.parametrize("delivered", [True, False])
def test_finalization_saved_before_phase_timeout(admitted, monkeypatch, delivered):
    class Cut(admitted):
        def turn(self, message):
            super().turn(message)
            response = self.on_tool({"arguments": {}, "callId": "finish"})
            if delivered:
                self.budget.progress = lambda **kwargs: spend(self, 950)
                transport.complete_result(self.on_event.__self__, response, "finish")
            spend(self, 950)

    with monkeypatch.context() as fault:
        fault.setattr(driver, "CodexReviewHost", Cut)
        assert driver.run("feature", inactivity_timeout=1500)["status"] == "incomplete"
    assert saved()["jobs"][JOB]["delivery"] >= 900
    result = driver.run("feature")
    assert result["status"] == ("success" if delivered else "incomplete")
    assert saved()["jobs"][JOB]["phase"] == ("review" if delivered else "delivery")


@pytest.mark.parametrize("committed", [True, False])
def test_required_ack_retirement_cannot_lose_journal(admitted, monkeypatch, committed):
    write = runner._write_json_file
    cuts = []

    def interrupt(path, data):
        if path.name == "codex-pending.json" and "chunk" not in data and "finalization_token" not in data:
            if committed:
                write(path, data)
            cuts.append(path)
            raise driver.BudgetExpired(("host",))
        write(path, data)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_json_file", interrupt)
        with pytest.raises(driver.BudgetExpired):
            driver.run("feature")
    prior = saved()["jobs"][JOB]
    path, = cuts
    journal = json.loads(path.read_text())
    assert ("chunk" not in journal) == committed
    assert prior["credited_ack"] and prior["journal_sha256"] == journal["checksum"]
    assert driver.run("feature", host_timeout=100, extend_reason="resume")["status"] == "success"


def test_resume_requires_matching_cleanup_owner(paused):
    prior = saved()
    identity = {"round_id": prior["round_id"], "generation": prior["generation"], "owner_id": "b" * 32}
    marker = ROOT / "codex-review-owner.json"
    marker.write_text(json.dumps(identity))
    result = ROOT / "codex-review-supervisor.json"
    for owner, status in (("a" * 32, "complete"), ("b" * 32, "pending")):
        result.write_text(json.dumps({**identity, "owner_id": owner, "cleanup": status}))
        with pytest.raises(REFUSALS, match="cleanup"):
            driver.run("feature")
        assert saved() == prior and paused.resumed == [""]
    result.write_text(json.dumps({**identity, "cleanup": "complete"}))
    assert driver.run("feature")["status"] == "success"
    assert not marker.exists()


def test_changed_capture_is_rejected_before_ingesting_findings(admitted):
    assert driver.run("feature")["status"] == "success"
    path = ROOT / row()["receipts"][JOB]["artifact"]
    accepted = path.read_bytes()
    altered = json.loads(accepted)
    altered["issues"] = [{"description": "Unwitnessed edit", "category": "correctness", "severity": "HIGH"}]
    path.write_text(json.dumps(altered))
    result = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert result["input_errors"] and not result["code_approval"]["approved"]
    assert "Unwitnessed edit" not in LEDGER.read_text()
    path.write_bytes(accepted)
    replay = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert replay["code_approval"]["approved"] and not replay["input_errors"]


@pytest.mark.parametrize("acknowledged", [False, True])
def test_direct_lookup_of_packed_source(admitted, monkeypatch, acknowledged):
    class Lookup(admitted):
        def turn(self, message):
            if acknowledged:
                report = super().turn(message)
                page(self, "finish")
            session = row()["context_sessions"][self.on_event.__self__.state["session_id"]]
            assert "source_pack" in session["required"]
            spend(self, 15)
            assert "value = 2" in page(self, "lookup", resource_id="source_000000")["content"]
            assert (self.budget.job.inactivity >= 15) == acknowledged
            return report if acknowledged else super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Lookup)
    assert driver.run("feature")["status"] == "success"


def test_interrupted_legacy_cursor_replacement(paused, monkeypatch):
    data = saved()
    path = ROOT / "review-context-delivery" / data["jobs"][JOB]["session_id"] / "codex-pending.json"
    cursor = {"read": {"arguments": {"resource_id": "diff"}, "offset": 0, "limit": 65536}}
    path.write_text(json.dumps(cursor))
    data.pop("checksum")
    data["jobs"][JOB]["journal_sha256"] = driver.checkpoint._digest(cursor)
    data["checksum"] = driver.checkpoint._digest(data)
    seal = ROOT / "review-context-delivery" / data["account"] / "generation.json"
    seal.write_text(json.dumps({key: data[key] for key in ("generation", "checksum")}))
    BUDGET.write_text(json.dumps(data))
    write = runner._write_json_file
    attempts = []

    def interrupt(target, value):
        if target.name == "codex-pending.json":
            attempts.append(target)
            raise driver.BudgetExpired(("host",))
        write(target, value)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_json_file", interrupt)
        with pytest.raises(driver.BudgetExpired):
            driver.run("feature")
    assert attempts and attempts[0].samefile(path)
    assert saved()["status"] == "paused" and json.loads(path.read_text()) == cursor
    assert driver.run("feature", host_timeout=100, extend_reason="resume")["status"] == "success"


@pytest.fixture
def coverage_input(repo):
    from tests.test_map_step_runner import _coverage_blueprint

    ROOT.mkdir(parents=True, exist_ok=True)
    blueprint = _coverage_blueprint(["VC1 [AC-1]: timeout"], {"AC-1": "ST-001"})
    (ROOT / "blueprint.json").write_text(json.dumps(blueprint))


def test_coverage_follows_only_published_report(coverage_input, admitted):
    assert driver.run("feature")["status"] == "success"
    canonical = ROOT / row()["receipts"][JOB]["artifact"]
    candidate = json.loads(canonical.read_text())
    candidate["summary"] = "AC-1 verified"
    alternate = canonical.with_suffix(".recheck.json")
    alternate.write_text(json.dumps(candidate))

    def covered():
        return runner.build_acceptance_coverage_report(branch="feature")["summary"]["covered"]

    assert covered() == 0
    result = runner.capture_review_output("monitor", alternate.read_text(), "resume", branch="feature")
    assert result["status"] == "success", result
    assert covered() == 1
    alternate.write_text(json.dumps(candidate, indent=4))
    assert covered() == 0  # Neither changed bytes nor the compatibility copy can substitute.


def test_failed_mirror_retries_from_verified_receipt(admitted, monkeypatch):
    assert driver.run("feature")["status"] == "success"
    canonical = ROOT / row()["receipts"][JOB]["artifact"]
    before = canonical.read_bytes()
    candidate = json.loads(before)
    candidate["summary"] = "Rechecked"
    write = runner._write_text_file
    attempts = []

    def deny(path, content):
        if path == canonical:
            attempts.append(path)
            raise OSError("copy unavailable")
        write(path, content)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_text_file", deny)
        result = runner.capture_review_output("monitor", json.dumps(candidate), "resume", branch="feature")
        assert attempts == [canonical] and canonical.read_bytes() == before
        assert result["status"] == "success" and result["mirror_pending"]
        receipt = row()["receipts"][JOB]
        alternate = ROOT / receipt["artifact"]
        assert alternate != canonical and json.loads(alternate.read_text()) == candidate
        verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
        assert verdict["code_approval"]["approved"] and verdict["mirror_pending"]
        assert attempts == [canonical, canonical]
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert verdict["code_approval"]["approved"] and not verdict.get("mirror_pending")
    assert row()["receipts"][JOB] == receipt and canonical.read_bytes() == alternate.read_bytes()

    # The previous reader seals every report name, including the compatibility copy.
    def digest(paths):
        contents = [(str(p.relative_to(ROOT)), p.read_text()) for p in sorted(paths)]
        return hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()

    assert row()["submission_digest"] == digest(ROOT.glob("review-agent-*.json"))
    # Rounds sealed by the receipt-only version must still reopen after upgrade.
    ledger = json.loads(LEDGER.read_text())
    ledger["convergence"]["rounds"][-1]["submission_digest"] = digest([alternate])
    LEDGER.write_text(json.dumps(ledger))
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["code_approval"]["approved"]


def test_archive_uses_sealed_stage_after_interrupted_admission(paused, monkeypatch):
    def replace_round(previous, new):
        assert runner.abandon_review_round(previous, "new work", branch="feature")["status"] == "success"
        start = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id=new)
        assert start["status"] == "success", start
        assert runner.create_review_bundle(branch="feature")["status"] == "success"

    previous_bytes = BUDGET.read_bytes()
    previous = ROOT / "review-context-delivery" / saved()["account"]
    (previous / "pending-budget.json").write_text("incomplete")
    replace_round("resume", "second")
    replace = Path.replace

    def stop(source, target):
        if source.name == "pending-budget.json":
            raise OSError("promotion interrupted")
        return replace(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", stop)
        with pytest.raises(host.HostError, match="promotion interrupted"):
            driver.run("feature")
    assert BUDGET.read_bytes() == previous_bytes
    assert (previous / BUDGET.name).read_bytes() == previous_bytes
    second = runner._read_review_ledger(ROOT)["convergence"]["rounds"][-1]
    account = ROOT / "review-context-delivery" / second["codex_budget_id"]
    sealed = (account / "pending-budget.json").read_bytes()
    assert json.loads(sealed)["round_id"] == "second"
    replace_round("second", "third")
    assert driver.run("feature")["status"] == "success"
    assert (account / BUDGET.name).read_bytes() == sealed
    assert json.loads(BUDGET.read_bytes())["round_id"] == "third"


def test_restore_expiry_charges_validated_budget(paused, monkeypatch):
    data = saved()
    data.pop("checksum")
    data["overall"] = data["limits"]["overall"] - 1
    data["checksum"] = driver.checkpoint._digest(data)
    seal = ROOT / "review-context-delivery" / data["account"] / "generation.json"
    seal.write_text(json.dumps({key: data[key] for key in ("generation", "checksum")}))
    BUDGET.write_text(json.dumps(data))
    restore = driver.checkpoint.Account._restore

    def slow(account, *args):
        account.budget.overall += 2
        restore(account, *args)

    with monkeypatch.context() as fault:
        fault.setattr(driver.checkpoint.Account, "_restore", slow)
        with pytest.raises(driver.BudgetExpired, match="overall"):
            driver.run("feature")
    assert saved()["status"] == "paused" and saved()["overall"] >= data["limits"]["overall"]
    with pytest.raises(driver.BudgetExpired, match="overall"):
        driver.run("feature")
    assert driver.run("feature", overall_timeout=7800, extend_reason="more setup time")["status"] == "success"


def test_reused_capture_keeps_pending_mirror_warning(admitted, monkeypatch):
    assert driver.run("feature")["status"] == "success"
    canonical = ROOT / row()["receipts"][JOB]["artifact"]
    payload = json.dumps({**json.loads(canonical.read_text()), "summary": "rechecked"})
    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_text_file", Mock(side_effect=OSError("copy unavailable")))
        assert runner.capture_review_output("monitor", payload, "resume", branch="feature")["mirror_pending"]
    result = driver.run("feature")
    assert result["reviewers"][0]["reused"] and result.get("mirror_pending")
    assert json.loads((ROOT / "codex-review-progress.json").read_text())["mirror_pending"]
    canonical.write_bytes((ROOT / row()["receipts"][JOB]["artifact"]).read_bytes())
    assert not driver.run("feature").get("mirror_pending")
