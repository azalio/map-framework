import json
from datetime import datetime
from pathlib import Path

import pytest

from tests.test_review_changed_scope import repo as _repo
from tests.test_review_changed_scope import runner

repo = _repo
WINDOW = "MAP_REVIEW_CONTEXT_WINDOW_TOKENS"


@pytest.fixture(autouse=True)
def isolate_window(monkeypatch):
    for key in (WINDOW, "CODEX_THREAD_ID", "MAP_REVIEW_CONTEXT_BUDGET_BYTES"):
        monkeypatch.delenv(key, raising=False)


def admit(number):
    return runner.begin_review_run(provider="codex", branch="feature", round_id=str(number), base_ref="main")


def seed(count=12):
    for i in range(count):
        Path(f"case_{i}.py").write_text("".join(f"value_{j:03} = {i+j}\n" for j in range(1650)))


def test_window_sizes_full_fanout_and_freezes_across_resume(repo, monkeypatch):
    seed()
    initial = admit(1)
    assert initial["status"] == "success"
    assert initial["context_window_tokens"] == 200_000
    assert initial["context_budget_tokens"] == 150_000
    assert initial["shard_count"] > 1
    monkeypatch.setenv(WINDOW, "500000")
    resumed = admit(1)
    assert resumed["resumed"] and resumed["shards"] == initial["shards"]
    assert resumed["context_budget_tokens"] == 150_000
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    for shard in initial["shard_ids"]:
        result = runner.build_review_prompts(branch="feature", shard=shard)
        assert result["status"] == "success", result.get("message")
        for entry in result["prompts"].values():
            assert 0 < entry["context_transport"]["estimated_tokens"] <= 150_000
    assert runner.abandon_review_round("1", reason="window changed", branch="feature")["status"] == "success"
    large = admit(2)
    assert large["context_budget_tokens"] == 375_000
    assert large["reviewer_sessions"] < initial["reviewer_sessions"]
    assert large["required_files"] == initial["required_files"]
    monkeypatch.delenv(WINDOW)
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    assert runner.build_review_prompts(branch="feature")["status"] == "success"


def test_content_changes_weight_at_equal_bytes(repo):
    assert runner._review_text_tokens("a" * 8000) < runner._review_text_tokens("1234" * 2000)
    assert runner._review_text_tokens("🌊" * 2000) > runner._review_text_tokens("1234" * 2000)


def test_window_change_keeps_issued_shard_and_progress(repo, monkeypatch):
    seed(8)
    first = admit(1)
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    shard = first["shard_ids"][0]

    def build():
        return runner.build_review_prompts(branch="feature", shard=shard)["prompts"]["monitor"]

    entry = build()
    context = entry["context_transport"]["context_id"]
    session = runner.bind_review_context("monitor", context, "alice", "1", branch="feature")
    sid = session["session_id"]
    request = json.dumps({"type": "context_request", "context_id": context, "resource_id": "manifest", "offset": 0})

    def serve():
        return runner.serve_review_context("monitor", request, "1", branch="feature", session_id=sid,
                                           agent_id="alice", chunk_bytes=512)

    chunk = serve()
    assert chunk["next_offset"] == 512
    monkeypatch.setenv(WINDOW, "500000")
    assert admit(1)["shards"] == first["shards"]
    assert build()["context_transport"] == entry["context_transport"]
    assert serve() == chunk
    advanced = runner.ack_review_context(sid, "alice", json.dumps(chunk), "1", branch="feature")
    assert advanced["remaining"][0]["offset"] == 512
    monkeypatch.setenv(WINDOW, "100000")
    assert admit(1)["context_budget_tokens"] == 150000
    assert runner.review_context_status(sid, "1", branch="feature") == advanced


def test_escaped_diff_exceeds_default_window_before_build(repo):
    Path("first.py").write_text("# " + '"\t\x01🌊' * 4800 + "\n")
    result = admit(1)
    assert result["stop_reason"] == "review_context_token_budget_exceeded"
    assert result["required_tokens"]["first.py"] > 150000
    assert not (repo / ".map/feature/review-mode.json").exists()


def test_rejects_oversized_prompt_before_publishing_registry(repo, monkeypatch):
    seed(1)
    assert admit(1)["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    original = runner._render_review_prompt
    monkeypatch.setattr(runner, "_render_review_prompt", lambda *a, **kw: original(*a, **kw) + "🌊" * 35000)
    built = runner.build_review_prompts(branch="feature")
    assert built["stop_reason"] == "review_context_token_budget_exceeded"
    assert "prompts" not in built and built["required_tokens"]["monitor"] > 150_000
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    assert not row.get("context_manifests")


def test_explicit_bytes_and_other_providers_keep_their_contract(repo, monkeypatch):
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "1000000")
    seed(1)
    result = admit(1)
    assert "context_budget_tokens" not in result and result["context_budget_bytes"] == 1000000
    assert runner.abandon_review_round("1", reason="change provider", branch="feature")["status"] == "success"
    monkeypatch.delenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES")
    other = runner.begin_review_run(provider="claude", branch="feature", round_id="2", base_ref="main")
    assert other["status"] == "success" and "context_budget_tokens" not in other


def test_read_verified_window_from_current_thread_only(repo, monkeypatch):
    thread = "01941f29-7c00-7000-8000-000000000001"
    home = repo.parent / "host"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setenv("MAP_REVIEW_HOST", "codex")
    profile = Path(".codex/agents/review-reader.toml")
    profile.parent.mkdir(parents=True)
    profile.write_text('name = "review-reader"\n')
    day = home / "sessions" / datetime.fromtimestamp(1735689600).strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    log = day / f"rollout-2025-01-01T00-00-00-{thread}.jsonl"
    event = {"type": "event_msg", "payload": {"type": "token_count", "info": {"model_context_window": 500000}}}
    log.write_text(json.dumps(event) + "\n")
    monkeypatch.delenv("MAP_CODEX_REVIEW_TRANSPORT", raising=False)
    assert runner._review_codex_window({}) == 200000
    monkeypatch.setenv("MAP_CODEX_REVIEW_TRANSPORT", "native")
    assert runner._review_codex_window({}) == 500000
    assert runner._review_codex_window({"context_window_tokens": 250000}) == 250000
    monkeypatch.setenv(WINDOW, "300000")
    assert runner._review_codex_window({"context_window_tokens": 250000}) == 300000
    monkeypatch.delenv(WINDOW)
    monkeypatch.setenv("MAP_REVIEW_HOST", "native")
    assert runner._review_codex_window({}) == 200000
    monkeypatch.setenv("MAP_REVIEW_HOST", "codex")
    profile.write_text('model = "other"\n')
    assert runner._review_codex_window({}) == 200000
    profile.write_text('model = "other"\nmodel_context_window = 100000\n')
    assert runner._review_codex_window({}) == 100000
    profile.write_text('name = "review-reader"\n')
    log.write_text(json.dumps(event) + '\n{"type":"event_msg","payload":{"type":"token_count","info":{}}}\n')
    assert runner._review_codex_window({}) == 200000
    monkeypatch.setenv("CODEX_THREAD_ID", "*")
    assert runner._review_codex_window({}) == 200000


def test_oversized_input_does_not_consume_a_round(repo, monkeypatch):
    seed(1)
    monkeypatch.setenv(WINDOW, "45000")
    result = admit(1)
    assert result["stop_reason"] == "review_context_token_budget_exceeded"
    assert result["context_budget_tokens"] == 33750
    assert not (repo / ".map/feature/review-mode.json").exists()
    monkeypatch.setenv(WINDOW, "200000")
    assert admit(1)["status"] == "success"


def test_broken_admitted_window_cannot_turn_off_guard(repo):
    seed(1)
    assert admit(1)["status"] == "success"
    path = repo / ".map/feature/review-verdict-ledger.json"
    ledger = json.loads(path.read_bytes())
    ledger["convergence"]["rounds"][-1]["context_budget_tokens"] = "0"
    path.write_text(json.dumps(ledger))
    before = path.read_bytes()
    result = admit(1)
    assert result["status"] == "error" and "token budget" in result["message"]
    assert path.read_bytes() == before
