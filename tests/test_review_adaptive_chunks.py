"""Native Codex context sizing preserves the frozen bytes and host ACK boundary."""

import hashlib
import json
import subprocess
import sys

from typer.testing import CliRunner

from mapify_cli import app
from tests.test_review_changed_scope import read_resource
from tests.test_review_context_delivery import acknowledge, bind, prepare, runner, serve
from tests.test_review_context_delivery import repository as _repository
from tests.test_review_trusted_policy import git

repository = _repository
FLAG = "MAP_CODEX_REVIEW_ADAPTIVE_CHUNKS"


def request(state, offset=0):
    return json.dumps({"type": "context_request", "context_id": state["context_id"],
                       "resource_id": "diff", "offset": offset})


def adaptive(state, offset=0, **kwargs):
    result = runner.serve_review_context(
        "monitor", request(state, offset), "delivery-round", branch="feature",
        session_id=state["session_id"], agent_id=state["agent_id"], delivery="chunk",
        adaptive_chunks=True, **kwargs,
    )
    assert result["status"] == "context_response", result
    return result


def diff_fixture(repository, text):
    (repository / "code.py").write_text("# " + text + "\n", encoding="utf-8")
    git("commit", "-qam", "large diff")
    entry = prepare()["monitor"]
    expected = read_resource(repository / ".map/feature", entry, "diff").encode()
    assert text.encode() in expected
    return entry, expected


def test_opt_in_limits_and_pending_recovery(repository, monkeypatch):
    entry, raw = diff_fixture(repository, "a" * 41000)
    state = bind(entry)
    monkeypatch.setenv(FLAG, "1")
    legacy = serve(state, "diff", offset=0)
    assert legacy["content"].encode() == raw
    large = adaptive(state)
    assert large["content"].encode() == raw[:32768]
    assert acknowledge(state, legacy)["status"] == "error"
    for value in (None, "true", "0", ""):
        if value is None:
            monkeypatch.delenv(FLAG)
        else:
            monkeypatch.setenv(FLAG, value)
        small = adaptive(state)
        assert small["content"].encode() == raw[:8192]
    assert acknowledge(state, large)["status"] == "error"
    monkeypatch.setenv(FLAG, "1")
    smaller = adaptive(state, chunk_bytes=1024)
    assert smaller["content"].encode() == raw[:1024]
    assert acknowledge(state, small)["status"] == "error"
    recovered = runner.review_context_status(state["session_id"], "delivery-round", branch="feature")
    assert recovered["remaining"] == state["remaining"]
    assert recovered["pending_chunk"]["next_offset"] == 1024
    assert "finalization_token" not in recovered
    assert adaptive(recovered) == smaller
    advanced = acknowledge(state, smaller)
    assert advanced["pending_chunk"] is None
    assert acknowledge(state, smaller) == advanced
    assert adaptive(advanced, 1024)["content"].encode() == raw[1024:1024 + 32768]


def test_adaptive_reread_stops_at_acknowledged_prefix(repository, monkeypatch):
    entry, raw = diff_fixture(repository, "a" * 41000)
    state = bind(entry)
    monkeypatch.delenv(FLAG, raising=False)
    first = serve(state, "diff", offset=0, chunk_bytes=8192)
    state = acknowledge(state, first)
    monkeypatch.setenv(FLAG, "1")
    assert adaptive(state) == first

    state = acknowledge(state, adaptive(state, 8192, chunk_bytes=24576))
    pending = adaptive(state, 32768)
    reread = adaptive(state, 8192)
    assert reread["content"].encode() == raw[8192:32768]
    assert reread["next_offset"] == 32768 and not reread["eof"]
    assert acknowledge(state, reread)["pending_chunk"]["next_offset"] == pending["next_offset"]
    assert adaptive(state, 32768) == pending
    assert acknowledge(state, pending)["pending_chunk"] is None


def test_serialized_budget_on_installed_cli(repository, monkeypatch):
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_WINDOW_TOKENS", "500000")
    install = repository / ".map" / "installation"
    result = CliRunner().invoke(app, ["init", str(install), "--provider", "codex", "--no-git", "--mcp", "none"])
    assert result.exit_code == 0, result.output
    entry, raw = diff_fixture(repository, '"\t\x01🌊' * 4800)
    state = bind(entry)
    monkeypatch.setenv(FLAG, "1")
    response = subprocess.run(
        [sys.executable, str(install / ".map/scripts/map_step_runner.py"), "serve_review_context",
         "--reviewer", "monitor", "--round-id", "delivery-round", "--session-id", state["session_id"],
         "--agent-id", state["agent_id"], "--delivery", "chunk", "--adaptive-chunks"],
        check=False, input=request(state).encode(), capture_output=True, timeout=60,
    )
    assert response.returncode == 0, response.stderr
    assert response.stdout.isascii() and response.stdout.endswith(b"\n")
    assert len(response.stdout) <= 51200
    chunk = json.loads(response.stdout)
    assert 8192 < chunk["next_offset"] < 32768
    offset = 0
    while True:
        end = chunk["next_offset"]
        assert chunk["offset"] == offset < end <= offset + 32768
        assert len(json.dumps(chunk, ensure_ascii=True)) + 1 <= 51200
        assert chunk["content"].encode() == raw[offset:end]
        assert chunk["chunk_sha256"] == hashlib.sha256(raw[offset:end]).hexdigest()
        state = acknowledge(state, chunk)
        assert state["status"] == "context_pending" and state["pending_chunk"] is None
        if chunk["eof"]:
            assert end == len(raw)
            break
        offset = end
        chunk = adaptive(state, offset)


def test_fewer_handoffs_for_same_frozen_diff(repository, monkeypatch):
    entry, raw = diff_fixture(repository, "b" * 40000)
    counts = []
    for value in ("0", "1"):
        monkeypatch.setenv(FLAG, value)
        state = bind(entry, agent="reader-" + value)
        received = bytearray()
        count = 0
        while len(received) < len(raw):
            chunk = adaptive(state, len(received))
            assert chunk["offset"] == len(received) < chunk["next_offset"]
            received.extend(chunk["content"].encode())
            assert len(received) == chunk["next_offset"]
            state = acknowledge(state, chunk)
            assert state["status"] == "context_pending" and state["pending_chunk"] is None
            count += 1
        assert received == raw and chunk["sha256"] == hashlib.sha256(raw).hexdigest()
        counts.append(count)
    assert counts == [5, 2]
