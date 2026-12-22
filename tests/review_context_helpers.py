"""Inspect complete reviewer evidence without assuming it is inline in the bootstrap."""

import hashlib
import json
import shutil
import sys
from pathlib import Path


def install_test_codex_host(runner, monkeypatch):
    """Provide the shipped profile and an in-process controlled host in a disposable repository."""
    from tests.test_codex_review_isolation import observations

    profile = Path(".codex/agents/review-reader.toml")
    profile.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).resolve().parents[1] / profile, profile)
    monkeypatch.setattr(runner, "_codex_host_observations", observations)


def bound_reader(runner, entry, reviewer, *, branch="feature"):
    """Bind or recover a test reader when a Codex resource needs a verified session."""
    transport = entry["context_transport"]
    row = runner._read_review_ledger(runner._review_branch_dir(branch))["convergence"]["rounds"][-1]
    if row["binding"]["provider"] != "codex":
        return {}
    context = transport["context_id"]
    for sid in row.get("context_active", {}).values():
        session = row["context_sessions"][sid]
        if session["context_id"] == context and session["reviewer"] == reviewer:
            state = runner.review_context_status(sid, transport["round_id"], branch=branch)
            break
    else:
        state = runner.bind_review_context(reviewer, context, f"test-{context}", transport["round_id"], branch=branch)
        assert state["isolation"]["status"] == "verified", state
    assert state["status"] in {"context_pending", "context_ready"}, state
    return {"session_id": state["session_id"], "agent_id": state["agent_id"]}


def codex_cli(script):
    """Run the actual installed CLI with a controlled host only in this test child."""
    # Its command dispatcher lives in __main__. Install the double after the module
    # loads, when the CLI parses arguments, without rewriting installed scripts.
    code = """
import argparse, runpy, sys
from pathlib import Path
from unittest.mock import patch
root = sys.argv.pop(1)
sys.argv.pop(0)
sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
parse = argparse.ArgumentParser.parse_args
def request(*args, **kwargs):
    result = parse(*args, **kwargs)
    sys.path.insert(0, root)
    from tests.test_codex_review_isolation import observations
    sys.modules["__main__"]._codex_host_observations = observations
    return result
with patch.object(argparse.ArgumentParser, 'parse_args', request):
    runpy.run_path(sys.argv[0], run_name="__main__")
"""
    return [sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]), str(script)]


def fetch_review_resource(runner, entry, reviewer, resource, *, branch):
    """Read a frozen resource and acknowledge each bound chunk after checking its bytes."""
    transport = entry["context_transport"]
    bound = bound_reader(runner, entry, reviewer, branch=branch)
    chunks = []
    offset = 0
    while True:
        request = {"type": "context_request", "context_id": transport["context_id"],
                   "resource_id": resource, "offset": offset}
        result = runner.serve_review_context(reviewer, json.dumps(request), transport["round_id"], branch=branch, **bound)
        assert result["status"] == "context_response", result
        assert result["offset"] == offset
        raw = result["content"].encode("utf-8")
        assert hashlib.sha256(raw).hexdigest() == result["chunk_sha256"]
        chunks.append(raw)
        if bound:
            state = runner.ack_review_context(bound["session_id"], bound["agent_id"], json.dumps(result),
                                              transport["round_id"], branch=branch)
            assert state["status"] in {"context_pending", "context_ready"}, state
            assert state["pending_chunk"] is None
        if result["eof"]:
            combined = b"".join(chunks)
            assert len(combined) == result["total_bytes"]
            assert hashlib.sha256(combined).hexdigest() == result["sha256"]
            return combined.decode("utf-8")
        assert result["next_offset"] > offset
        offset = result["next_offset"]


def original_review_prompt(runner, entry, reviewer, *, branch):
    """Read the complete original prompt resource."""
    transport = entry.get("context_transport")
    if not transport:
        return entry["prompt"]
    prompt = fetch_review_resource(runner, entry, reviewer, "prompt", branch=branch)
    assert len(prompt.encode("utf-8")) == transport["original_prompt_bytes"]
    return prompt


def review_evidence_text(runner, entry, reviewer, *, branch):
    """Original prompt plus the required diff resource: everything the reviewer is told to read as the change."""
    text = original_review_prompt(runner, entry, reviewer, branch=branch)
    if entry.get("context_transport"):
        text += "\n" + fetch_review_resource(runner, entry, reviewer, "diff", branch=branch)
    return text
