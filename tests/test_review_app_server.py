import hashlib
import importlib
import json
from pathlib import Path

import pytest

from tests.review_paraphrase_helpers import PARAPHRASE, with_paraphrase
from tests.test_review_context_delivery import repository as _repository
from tests.test_review_trusted_policy import SCRIPTS, runner

repository = _repository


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


def test_wrong_role_is_rejected_before_launch(review):
    prompts = prepare()
    adapter = importlib.import_module("map_review_codex")
    prompts["prompts"]["monitor"] = prompts["prompts"]["predictor"]
    with pytest.raises(ValueError, match="context"):
        adapter.collect("monitor", "r", prompts, host_factory=lambda: pytest.fail("launched"))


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
    first = runner.bind_review_context("blind", ctx, agent, "r", ordering="default")
    sid = first["session_id"]
    issued = adapter.exchange(sid, agent, "r")
    assert issued["status"] == "batch"
    packet = json.loads(issued["text"])
    assert packet["section_order"] == runner.get_review_section_order("default")
    assert {p["resource_id"] for p in packet["parts"]} <= {"manifest", "prompt", "diff"}
    assert not first["remaining"][0]["offset"]
    assert adapter.exchange(sid, agent, "r", issued["text"][:-1])["status"] == "error"
    assert adapter.exchange(sid, agent+"x", "r", issued["text"])["status"] == "error"
    assert runner.bind_review_context("blind", ctx, agent, "r", ordering="reverse")["status"] == "error"
    assert not current()["context_sessions"][sid]["offsets"]
    other = agent[:-1] + "2"
    second = runner.bind_review_context("blind", ctx, other, "r", ordering="reverse")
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
