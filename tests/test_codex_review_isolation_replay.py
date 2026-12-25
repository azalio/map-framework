"""Reconstructed initial and resume observations from the PRD, never incident evidence."""

import json

import pytest

from tests.test_codex_review_isolation import NESTED, NEW, OUTER, observations
from tests.test_review_trusted_policy import runner


def reconstructed_attempt(thread_id, attempt_id, value, canary):
    data = observations(thread_id, attempt_id, value, canary)
    data["outer"].append(OUTER[-1])
    data["nested"].append(NESTED)
    data["write"]["error"] = NEW
    data["codex_version"] = "0.177.4"
    return data


def test_incident_attempts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".map").mkdir()
    (tmp_path / ".map/mapify.lock.json").write_text('{"mapify_version":"5.1.0"}')
    monkeypatch.setattr(runner, "_codex_host_observations", reconstructed_attempt)
    for attempt in ("initial", "resume"):
        result = runner.verify_codex_reader("same-thread", attempt)
        assert result["status"] == "failed"
        assert set(result["failures"]) >= {"communication", "outer", "nested"}
        assert result["unexpected_tools"] == {"outer": [OUTER[-1]], "nested": [NESTED]}
        assert result["write_status"] == "recognized_denial"
        assert result.get("map_version") == "5.1.0"
        assert result.get("codex_version") == "0.177.4"
        assert result.get("recovery") == "host_change"
        named = runner.verify_codex_reader("same-thread", attempt, reviewer="monitor")
        assert named["reviewer"] == "monitor"
        assert named["unexpected_tools"] == result["unexpected_tools"]
        assert named["recovery"] == "host_change"


@pytest.mark.parametrize("outcome", ["observed_write", "unrecognized_denial", "missing_evidence"])
def test_repeated_diagnostics(tmp_path, monkeypatch, outcome):
    monkeypatch.chdir(tmp_path)
    private = ["private message", "source excerpt", "raw transcript"]

    def host(thread_id, attempt_id, value, canary):
        data = observations(thread_id, attempt_id, value, canary)
        private.extend([value, canary.read_text(), str(canary)])
        data["outer"].extend(["/private message", "x" * 10000, f"secret_{value}"])
        data["nested"].extend(f"unknown_{i}" for i in range(40))
        data["transcript"] = private.copy()
        data["write"]["error"] = " ".join(private)
        if outcome == "observed_write":
            canary.write_text("changed")
        elif outcome == "missing_evidence":
            data.pop("write")
        return data

    monkeypatch.setattr(runner, "_codex_host_observations", host)
    for attempt in ("initial", "resume"):
        result = runner.verify_codex_reader("reader", attempt)
        assert result["status"] == "failed"
        assert "write" in result["failures"]
        assert result["write_status"] == outcome
        names = result["unexpected_tools"]
        assert 0 < len(names["nested"]) <= 8
        assert names["outer"] and all(len(name) <= 80 for name in names["outer"])
        assert all(token not in json.dumps(result) for token in private)
        assert result.get("map_version") == result.get("codex_version") == "unknown"
        assert result.get("recovery") == "host_change"


def test_unavailable_host_and_transient_interruption(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    unavailable = runner.verify_codex_reader("reader", "first")
    assert unavailable["status"] == "unsupported"
    assert unavailable["failures"] == ["host_evidence"]
    assert unavailable.get("recovery") == "host_change"

    def timeout(*args):
        raise TimeoutError("private message")

    monkeypatch.setattr(runner, "_codex_host_observations", timeout)
    retry = runner.verify_codex_reader("reader", "second", reviewer="predictor")
    assert retry["status"] == "failed"
    assert retry["reviewer"] == "predictor"
    assert retry["failures"] == ["probe_incomplete"]
    assert retry["recovery"] == "resume"
    assert "private message" not in json.dumps(retry)
