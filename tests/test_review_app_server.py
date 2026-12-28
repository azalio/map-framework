import hashlib
import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.review_paraphrase_helpers import PARAPHRASE, with_paraphrase
from tests.test_review_context_delivery import repository as _repository
from tests.test_review_delivery_scaling import added_repository as _added_repository
from tests.test_review_trusted_policy import SCRIPTS, runner

repository = _repository
added_repository = _added_repository


@pytest.fixture
def review(repository, monkeypatch):
    profile = Path(".codex/agents/review-reader.toml")
    profile.parent.mkdir(parents=True)
    profile.write_bytes((SCRIPTS.parents[1] / "codex" / profile.relative_to(".codex")).read_bytes())
    monkeypatch.setenv("MAP_REVIEW_HOST", "codex")
    monkeypatch.delenv("MAP_CODEX_REVIEW_TRANSPORT", raising=False)
    monkeypatch.delenv("MAP_CODEX_REVIEW_FILE_READER", raising=False)
    return repository


def prepare(mode=""):
    admitted = runner.begin_review_run(provider="codex", round_id="r", arguments=mode)
    assert admitted["status"] == "success", admitted
    assert runner.create_review_bundle()["status"] == "success"
    if mode:
        return runner.build_adversarial_review_prompts(reviewers=admitted["scheduled_reviewers"])
    return runner.build_review_prompts()


def current():
    return runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]


def test_codex_defaults_to_app_server_and_pins_route(review, monkeypatch):
    assert prepare()["prompts"]["monitor"]["context_transport"]["route"] == "app-server"
    monkeypatch.setenv("MAP_CODEX_REVIEW_TRANSPORT", "native")
    assert runner.begin_review_run(provider="codex", round_id="r")["review_transport"] == "app-server"
    assert runner.build_review_prompts()["prompts"]["monitor"]["context_transport"]["route"] == "app-server"


def test_explicit_native_never_launches_app_server(review, monkeypatch):
    monkeypatch.setenv("MAP_CODEX_REVIEW_TRANSPORT", "native")
    prompts = prepare()
    assert prompts["prompts"]["monitor"]["context_transport"]["route"] == "native"
    adapter = importlib.import_module("map_review_codex")
    with pytest.raises(ValueError, match="transport"):
        adapter.collect("monitor", "r", prompts, host_factory=lambda: pytest.fail("launched"))


def test_invalid_route_stops_before_admission(review, monkeypatch):
    monkeypatch.setenv("MAP_CODEX_REVIEW_TRANSPORT", "custom")
    assert runner.begin_review_run(provider="codex", round_id="r")["status"] == "error"
    assert not Path(".map/feature/review-mode.json").exists()


class Reader:
    def __init__(self):
        self.started = []
        self.messages = []
        self.interrupt = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def start(self, prior, profile):
        self.started.append(prior)
        assert "read-only" in profile["developer_instructions"]
        return prior or "01941f29-7c00-7000-8000-000000000001"

    def turn(self, text):
        self.messages.append(text)
        request = json.loads(text)
        if request["type"] == "review_evidence":
            assert "finalization_token" not in request
            if self.interrupt:
                self.interrupt = False
                raise ConnectionError("interrupted")
            return '{"verdict":"early"}'
        assert request["type"] == "finalize"
        return json.dumps(with_paraphrase({
            "verdict": "approved", "issues": [], "valid": True, "summary": "Change checked.",
            "passed_checks": ["code.py"], "failed_checks": [],
            "evidence": [{"file_path": "code.py", "line_range": "1", "quote": "value = 2", "relevance": "check"}],
            "receipt": {"covered_files": ["code.py"], "denied_access": [], "skipped_files": [], "check_evidence": []},
            "context_receipt": request["context_receipt"],
        }))


def test_interrupted_reader_resumes_and_captures_with_one_invocation(review, monkeypatch):
    prompts = prepare()
    adapter = importlib.import_module("map_review_codex")
    host = Reader()
    writes = []
    commit = runner._review_chunk_progress

    def observe(directory, ledger):
        state, = ledger["convergence"]["rounds"][-1]["context_sessions"].values()
        writes.append((dict(state["offsets"]), bool(state["pending"])))
        return commit(directory, ledger)

    monkeypatch.setattr(runner, "_review_chunk_progress", observe)
    result = adapter.collect("monitor", "r", prompts, host_factory=lambda: host)
    assert result["status"] == "success", result
    assert host.started == ["", "01941f29-7c00-7000-8000-000000000001"]
    assert host.messages[0] == host.messages[1]
    assert len(host.messages) == 3
    assert "value = 2" in host.messages[0]
    assert len(writes) == 2 and writes[0] == ({}, True) and writes[-1][1] is False
    row = current()
    assert "default:monitor" in row["receipts"]
    session, = row["context_sessions"].values()
    assert session["finalization_token"] and not session["pending"]
    assert all(session["offsets"][key] == value["bytes"] for key, value in session["required"].items())
    again = adapter.collect("monitor", "r", prompts, host_factory=lambda: pytest.fail("duplicate dispatch"))
    assert again["status"] == "success" and again["reused"]
    assert result["paraphrase"] == again["paraphrase"] == PARAPHRASE


@pytest.mark.parametrize("wrong_model", [False, True])
def test_reader_profile_reaches_start_and_resume(review, monkeypatch, tmp_path, wrong_model):
    profile = Path(".codex/agents/review-reader.toml")
    profile.write_text('model = "test-reader"\nmodel_context_window = 400000\n' + profile.read_text())
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("MAP_REVIEW_CONTEXT_WINDOW_TOKENS", raising=False)
    prompts = prepare()
    adapter = importlib.import_module("map_review_codex")
    calls = []

    class Server(Reader, adapter.AppServer):
        work = tmp_path
        start = adapter.AppServer.start

        def send(self, value):
            assert value["method"] == "initialized"

        def call(self, method, **params):
            if method == "initialize":
                return {}
            if method == "config/read":
                return {"config": {"mcp_servers": {"tools": {}}}}
            calls.append((method, params))
            return {"thread": {"id": "01941f29-7c00-7000-8000-000000000001"},
                    "model": "other" if wrong_model else "test-reader", "sandbox": {"type": "readOnly"}}

    host = Server()
    if wrong_model:
        with pytest.raises(ValueError, match="different reader model"):
            adapter.collect("monitor", "r", prompts, host_factory=lambda: host)
        assert not host.messages and not current()["receipts"]
        return
    assert adapter.collect("monitor", "r", prompts, host_factory=lambda: host)["status"] == "success"
    assert current()["context_budget_tokens"] == 300000
    assert [method for method, _ in calls] == ["thread/start", "thread/resume"]
    for _, params in calls:
        assert params["model"] == "test-reader"
        assert params["config"]["model_context_window"] == 400000
        assert params["config"]["mcp_servers"]["tools"] == {"enabled": False}


def test_adversarial_parent_can_check_misread_before_aggregation(review):
    class Blind(Reader):
        def turn(self, text):
            message = json.loads(text)
            if message["type"] == "finalize":
                return json.dumps(with_paraphrase({
                    "reviewer": "blind", "all_clear": True, "all_clear_rationale": "Checked the diff",
                    "findings": [], "checks_performed": ["read diff"],
                    "context_receipt": message["context_receipt"],
                    "paraphrase": {**PARAPHRASE, "change": "The change deletes code.py."},
                }))
            return super().turn(text)

    adapter = importlib.import_module("map_review_codex")
    host = Blind()
    prompts = prepare("--adversarial")
    result = adapter.collect("blind", "r", prompts, host_factory=lambda: host)
    assert result["paraphrase"]["change"] == "The change deletes code.py."
    again = adapter.collect("blind", "r", prompts, host_factory=lambda: pytest.fail("duplicate dispatch"))
    assert again["reused"] and again["paraphrase"] == result["paraphrase"]
    assert result["all_clear"] is again["all_clear"] is True
    assert "default:adversarial" not in current()["receipts"]

    class Corrected(Blind):
        def turn(self, text):
            assert json.loads(text)["type"] == "finalize"
            assert "intent" in json.loads(text)["correction"]
            return super().turn(text).replace("The change deletes code.py.", "The change sets value to 2.")

    corrected = Corrected()
    updated = adapter.collect("blind", "r", prompts, recheck_intent=True, host_factory=lambda: corrected)
    assert updated["paraphrase"]["change"] == "The change sets value to 2."
    assert corrected.started == ["01941f29-7c00-7000-8000-000000000001"]


def test_wrong_role_is_rejected_before_launch(review):
    prompts = prepare()
    adapter = importlib.import_module("map_review_codex")
    prompts["prompts"]["monitor"] = prompts["prompts"]["predictor"]
    with pytest.raises(ValueError, match="context"):
        adapter.collect("monitor", "r", prompts, host_factory=lambda: pytest.fail("launched"))


def test_native_binding_and_chunk_relay_cannot_replace_app_server_proof(review):
    adapter = importlib.import_module("map_review_codex")
    prompts = prepare()
    ctx = prompts["prompts"]["monitor"]["context_transport"]["context_id"]
    assert runner.bind_review_context("monitor", ctx, "native", "r")["status"] == "error"
    host = Reader()
    adapter.collect("monitor", "r", prompts, host_factory=lambda: host)
    row = current()
    sid, session = next(iter(row["context_sessions"].items()))
    agent = session["agent_id"]
    assert runner.bind_review_context("monitor", ctx, agent, "r")["status"] == "error"
    assert runner.bind_review_context("monitor", ctx, "native", "r")["status"] == "error"
    req = json.dumps({"type": "context_request", "context_id": ctx, "resource_id": "diff", "offset": 0})
    assert runner.serve_review_context("monitor", req, "r", session_id=sid, agent_id=agent)["status"] == "error"
    assert current() == row
    report = runner._read_review_shard(Path(".map/feature"), row["receipts"]["default:monitor"])
    assert runner.capture_review_output("monitor", json.dumps(report), "r")["status"] == "error"
    assert runner.ack_review_context(sid, agent, "{}", "r")["status"] == "error"
    session["agent_id"] = "native"
    assert runner._review_delivery_problem(row, "monitor", report, "")


def test_missing_thread_restarts_unfinished_reader_from_zero_only_on_request(review):
    adapter = importlib.import_module("map_review_codex")
    prompts = prepare()
    peer_ctx = prompts["prompts"]["predictor"]["context_transport"]["context_id"]
    peer = runner.bind_review_context("predictor", peer_ctx, "app-server:01941f29-7c00-7000-8000-000000000004",
                                      "r", _app_server=True)
    peer_id = peer["session_id"]
    assert adapter.exchange(peer_id, peer["agent_id"], "r")["status"] == "batch"
    peer_session = current()["context_sessions"][peer_id]
    ctx = prompts["prompts"]["monitor"]["context_transport"]["context_id"]
    original = "01941f29-7c00-7000-8000-000000000003"
    first = runner.bind_review_context("monitor", ctx, "app-server:" + original, "r", _app_server=True)
    sid = first["session_id"]
    packet = adapter.exchange(sid, first["agent_id"], "r")
    adapter.exchange(sid, first["agent_id"], "r", packet["text"])
    assert current()["context_sessions"][sid]["finalization_token"]

    class Lost(Reader):
        def start(self, prior, profile):
            if prior == original:
                raise adapter.MissingThread("no rollout")
            return super().start(prior, profile)

    host = Lost()
    host.interrupt = False
    with pytest.raises(adapter.MissingThread):
        adapter.collect("monitor", "r", prompts, host_factory=lambda: host)
    assert current()["context_active"]["default:monitor"] == sid
    adapter.collect("monitor", "r", prompts, host_factory=lambda: host, replace_missing=True)
    assert json.loads(host.messages[0])["parts"][0]["offset"] == 0
    row = current()
    new = row["context_active"]["default:monitor"]
    assert row["context_active"]["default:predictor"] == peer_id
    assert row["context_sessions"][peer_id] == peer_session
    assert new != sid
    assert row["context_sessions"][new]["finalization_token"] != row["context_sessions"][sid]["finalization_token"]
    assert runner.review_context_status(sid, "r")["status"] == "error"
    assert adapter.collect("monitor", "r", prompts, replace_missing=True,
                           host_factory=lambda: pytest.fail("replaced a completed reader"))["reused"]


@pytest.mark.parametrize("interrupt_optional", [False, True])
@pytest.mark.parametrize("lost", [False, True])
def test_candidate_recheck_resumes_and_replaces_only_the_requested_report(
    review, added_repository, interrupt_optional, lost,
):
    adapter = importlib.import_module("map_review_codex")
    prompts = prepare()

    issue = {"severity": "minor", "category": "correctness", "description": "Unrelated dependency issue",
             "file_path": "dep.py", "line_range": "1",
             "evidence_refs": [{"file_path": "dep.py", "revision": "current", "quote": "DEP = 1"}]}

    class Audit(Reader):
        def start(self, prior, profile):
            if lost and prior and (not interrupt_optional or getattr(self, "disconnected", False)):
                raise adapter.MissingThread("no rollout")
            if not prior and self.started:
                self.started.append("")
                return "01941f29-7c00-7000-8000-000000000002"
            return super().start(prior, profile)

        def turn(self, text):
            message = json.loads(text)
            if message["type"] == "context_chunk":
                if not getattr(self, "disconnected", False):
                    self.disconnected = True
                    raise ConnectionError("interrupted optional delivery")
                return '{"type":"received"}'
            if interrupt_optional and message.get("recheck") and not getattr(self, "disconnected", False):
                return json.dumps({"type": "context_request", "context_id": json.loads(self.messages[0])["context_id"],
                                   "resource_id": "repo:dep.py", "offset": 0})
            answer = super().turn(text)
            if recheck := json.loads(text).get("recheck"):
                assert recheck["cause"] == "changed value" and recheck["failure_scenario"] == "stale consumer"
                assert "dismissal_reason" not in recheck
                previous = message["previous_report"]
                assert previous["issues"] == [issue] and "context_receipt" not in previous
                return json.dumps({**json.loads(answer), "summary": "Rechecked the consumer.",
                                   "issues": [] if getattr(self, "drop", False) else previous["issues"]})
            if message["type"] == "finalize":
                return json.dumps({**json.loads(answer), "issues": [issue]})
            return answer

    host = Audit()
    host.interrupt = False
    adapter.collect("monitor", "r", prompts, host_factory=lambda: host)
    path = Path(".map/feature/review-verdict-ledger.json")
    ledger = json.loads(path.read_bytes())
    row = current()
    original = row["receipts"]["default:monitor"]
    candidate = {"bug_class": "stale data", "cause": "changed value", "failure_scenario": "stale consumer",
                 "dismissal_reason": "no callers", "evidence_refs": [{"file_path": "code.py", "revision": "current"}]}
    binding = runner._review_candidate_digest([candidate, {k: row[k] for k in ("target", "policy_hash")}])
    key = "RVC-01234567890123456789"
    ledger["discarded_candidates"] = [{"id": key, "candidate": candidate, "binding": "stale"}]
    path.write_text(json.dumps(ledger))
    with pytest.raises(ValueError, match="candidate"):
        adapter.collect("monitor", "r", prompts, recheck=key, host_factory=lambda: pytest.fail("stale"))
    ledger["discarded_candidates"][0]["binding"] = binding
    path.write_text(json.dumps(ledger))
    retry = adapter.collect("monitor", "r", prompts, host_factory=lambda: pytest.fail("duplicate"))
    assert retry["reused"]
    result = adapter.collect("monitor", "r", prompts, recheck=key, replace_missing=lost, host_factory=lambda: host)
    assert result["status"] == "success" and not result.get("reused")
    expected = [""] + ["01941f29-7c00-7000-8000-000000000001"] * int(interrupt_optional)
    assert host.started == expected + ([""] if lost else ["01941f29-7c00-7000-8000-000000000001"])
    assert len(host.messages) == 3 + int(lost)
    if lost:
        assert json.loads(host.messages[-2])["parts"][0]["offset"] == 0
        assert json.loads(host.messages[-1])["context_receipt"] != json.loads(host.messages[1])["context_receipt"]
    changed = current()["receipts"]["default:monitor"]
    assert changed["sha256"] != original["sha256"]
    revised = runner._read_review_shard(path.parent, changed)
    assert revised["summary"] == "Rechecked the consumer."
    assert revised["issues"] == [issue]
    assert not runner._review_delivery_problem(current(), "monitor", revised, "")
    assert adapter.collect("monitor", "r", prompts, recheck=key,
                           host_factory=lambda: pytest.fail("duplicate recheck"))["reused"]
    if not lost and not interrupt_optional:
        ledger = json.loads(path.read_bytes())
        entry = ledger["discarded_candidates"][0]
        entry["candidate"]["dismissal_reason"] = "new reasoning"
        entry["binding"] = runner._review_candidate_digest(
            [entry["candidate"], {k: row[k] for k in ("target", "policy_hash")}])
        path.write_text(json.dumps(ledger))
        host.drop = True
        with pytest.raises(ValueError, match="preserve"):
            adapter.collect("monitor", "r", prompts, recheck=key, host_factory=lambda: host)
        assert current()["receipts"]["default:monitor"] == changed


def test_recheck_must_keep_evidence_and_predictor_defects():
    adapter = importlib.import_module("map_review_codex")
    ref = {"file_path": "api.py", "revision": "current", "quote": "return 2"}
    issue = {"description": "changed return", "evidence_refs": [ref]}
    for role, key in [("monitor", "issues"), ("blind", "findings"), ("maintainer", "findings")]:
        assert adapter.preserves_findings({key: [issue]}, {key: [issue, {"description": "new"}]}, role)
        assert not adapter.preserves_findings({key: [issue]}, {key: [{**issue, "evidence_refs": []}]}, role)
        previous = {key: [issue], "evidence": [ref]}
        assert adapter.preserves_findings(previous, {**previous, "evidence": [ref, {"quote": "new"}]}, role)
        assert not adapter.preserves_findings(previous, {**previous, "evidence": []}, role)
    audit = {"monitor_severity_audit": [{"issue": "changed return", "severity": "minor"}]}
    assert not adapter.preserves_findings(audit, {}, "monitor")
    predictor = {"bug_class": "API", "cause": "removed argument", "evidence_refs": [ref],
                 "evidence": [ref], "landmine_evidence": "changed return",
                 "additional_defects": [{"cause": "changed return", "evidence_refs": [ref], "evidence": [ref]}],
                 "predicted_state": {"breaking_changes": ["argument removed"]}}
    assert adapter.preserves_findings(predictor, predictor, "predictor")
    missing = {**predictor["additional_defects"][0], "evidence": []}
    assert not adapter.preserves_findings(predictor, {**predictor, "additional_defects": [missing]}, "predictor")
    for key in predictor:
        revised = {k: v for k, v in predictor.items() if k != key}
        assert not adapter.preserves_findings(predictor, revised, "predictor")


def test_aggregate_requires_individual_app_server_capture_even_after_delivery(review):
    adapter = importlib.import_module("map_review_codex")
    prompts = prepare("--adversarial")
    ctx = prompts["prompts"]["blind"]["context_transport"]["context_id"]
    agent = "app-server:01941f29-7c00-7000-8000-000000000001"
    first = runner.bind_review_context("blind", ctx, agent, "r", _app_server=True)
    host = Reader()
    host.interrupt = False
    state = adapter.deliver(host, first["session_id"], agent, "r")
    report = with_paraphrase({
        "reviewer": "blind", "all_clear": True, "all_clear_rationale": "Checked the diff",
        "findings": [], "checks_performed": ["read diff"],
        "context_receipt": {k: state[k] for k in ("session_id", "finalization_token")},
    })
    aggregate = runner.aggregate_adversarial_findings(json.dumps(report))
    assert aggregate["reviewer_status"]["blind"]["status"] == "ok"
    rejected = runner.capture_review_output("adversarial", json.dumps(aggregate), "r")
    assert rejected["status"] == "error" and "capture" in rejected["message"]
    partial = runner.aggregate_adversarial_findings()
    assert runner.capture_review_output("adversarial", json.dumps(partial), "r")["status"] == "success"
    assert runner.capture_review_output("blind", json.dumps(report), "r", _app_server=True)["status"] == "success"
    assert runner.capture_review_output("adversarial", json.dumps(aggregate), "r")["status"] == "success"


def test_request_deadline_bounds_writes_to_an_unresponsive_child(monkeypatch):
    adapter = importlib.import_module("map_review_codex")
    launch = subprocess.Popen

    def blocked(args, **kw):
        return launch([sys.executable, "-c", "import time; time.sleep(2)"], **kw)

    monkeypatch.setattr(adapter.subprocess, "Popen", blocked)
    monkeypatch.setattr(adapter, "REQUEST_TIMEOUT", 0.1, raising=False)
    with adapter.AppServer() as server:
        with pytest.raises(TimeoutError):
            server.call("turn/start", input="x" * 512000)
        assert server.process.poll() is None
    assert server.process.poll() is not None


def test_host_must_confirm_exact_completed_turn():
    adapter = importlib.import_module("map_review_codex")
    item = {"type": "userMessage", "content": [{"type": "text", "text": "source"}]}
    turn = {"id": "turn", "status": "completed", "items": [item, {"type": "agentMessage", "text": "OK"}]}
    history = {"id": "thread", "turns": [turn]}
    assert adapter.verified_reply(history, "thread", "turn", "source") == "OK"
    for tid, turn_id, text in [("other", "turn", "source"), ("thread", "old", "source"),
                               ("thread", "turn", "source\n")]:
        with pytest.raises(ValueError):
            adapter.verified_reply(history, tid, turn_id, text)
    turn["items"].append({"type": "commandExecution"})
    with pytest.raises(ValueError, match="action"):
        adapter.verified_reply(history, "thread", "turn", "source")
    turn["status"] = "failed"
    with pytest.raises(ValueError, match="Unconfirmed"):
        adapter.verified_reply(history, "thread", "turn", "source")


def test_replacement_thread_cannot_acknowledge_interrupted_batch(review):
    class Replacement(Reader):
        def start(self, prior, profile):
            return "01941f29-7c00-7000-8000-000000000002" if prior else super().start(prior, profile)

    adapter = importlib.import_module("map_review_codex")
    host = Replacement()
    with pytest.raises(ValueError, match="switched"):
        adapter.collect("monitor", "r", prepare(), host_factory=lambda: host)
    row = current()
    session, = row["context_sessions"].values()
    assert not row["receipts"] and "finalization_token" not in session
    assert session["pending"]["resource_id"] == "manifest" and not session["offsets"].get("manifest")


def test_escaped_batches_split_at_utf8_boundaries_and_keep_every_byte(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    adapter = importlib.import_module("map_review_codex")
    raw = ('"\t🌊Ж\\\n' * 40000).encode()
    directory = tmp_path / "objects"
    directory.mkdir()
    meta = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    stored = runner._review_context_store(directory, raw.decode())
    assert stored == meta
    session = {"required": {"manifest": meta, "prompt": meta}, "offsets": {"manifest": 1}}
    messages = list(adapter.batches(directory, session, {"type": "review_evidence"}))
    assert len(messages) > 1
    restored = {"manifest": b'"', "prompt": b""}
    for message, parts in messages:
        assert len(json.dumps({"threadId": "a" * 36, "environments": [],
                               "input": [{"type": "text", "text": message}]})) <= 512 * 1024
        assert json.loads(message)["parts"] == parts
        for part in parts:
            name = part["resource_id"]
            assert part["offset"] == len(restored[name])
            restored[name] += part["content"].encode()
            assert part["next_offset"] == len(restored[name])
    assert restored == {"manifest": raw, "prompt": raw}


def test_optional_reads_cannot_submit_an_ack(review):
    class Forged(Reader):
        def turn(self, text):
            if json.loads(text)["type"] == "finalize":
                return json.dumps({"type": "context_request", "ack": {}})
            return super().turn(text)

    adapter = importlib.import_module("map_review_codex")
    host = Forged()
    with pytest.raises(ValueError, match="acknowledge"):
        adapter.collect("monitor", "r", prepare(), host_factory=lambda: host)
    assert not current()["receipts"]


def test_batch_confirmation_checks_content_scope_and_snapshot(review):
    adapter = importlib.import_module("map_review_codex")
    prompts = prepare("--adversarial --compare-orderings")
    ctx = prompts["prompts"]["blind"]["context_transport"]["context_id"]
    agent = "app-server:01941f29-7c00-7000-8000-000000000001"
    first = runner.bind_review_context("blind", ctx, agent, "r", ordering="default", _app_server=True)
    sid = first["session_id"]
    issued = adapter.exchange(sid, agent, "r")
    assert issued["status"] == "batch"
    packet = json.loads(issued["text"])
    assert packet["section_order"] == runner.get_review_section_order("default")
    assert {p["resource_id"] for p in packet["parts"]} <= {"manifest", "prompt", "diff"}
    assert not first["remaining"][0]["offset"]
    assert adapter.exchange(sid, agent, "r", issued["text"][:-1])["status"] == "error"
    assert adapter.exchange(sid, agent+"x", "r", issued["text"])["status"] == "error"
    assert runner.bind_review_context("blind", ctx, agent, "r", ordering="reverse", _app_server=True)["status"] == "error"
    assert not current()["context_sessions"][sid]["offsets"]
    other = agent[:-1] + "2"
    second = runner.bind_review_context("blind", ctx, other, "r", ordering="reverse", _app_server=True)
    reverse = adapter.exchange(second["session_id"], other, "r")
    assert json.loads(reverse["text"])["section_order"] == runner.get_review_section_order("reverse-sections")
    assert adapter.exchange(second["session_id"], other, "r", issued["text"])["status"] == "error"
    assert adapter.exchange(sid, agent, "r", issued["text"])["status"] == "context_ready"
    Path("code.py").write_text("value = 3\n")
    assert adapter.exchange(second["session_id"], other, "r", reverse["text"])["status"] == "error"
    assert not current()["context_sessions"][second["session_id"]]["offsets"]


def test_wrong_final_retries_once_without_granting_coverage(review):
    class NoReceipt(Reader):
        def turn(self, text):
            self.messages.append(text)
            return '{"type":"received"}'

    adapter = importlib.import_module("map_review_codex")
    host = NoReceipt()
    with pytest.raises(ValueError, match="receipt"):
        adapter.collect("monitor", "r", prepare(), host_factory=lambda: host)
    assert [json.loads(msg)["type"] for msg in host.messages] == ["review_evidence", "finalize", "finalize"]
    assert not current()["receipts"]
