"""Verify the native reader boundary against an in-process host double only."""

import json
from pathlib import Path

import pytest

from tests.test_review_trusted_policy import runner

OUTER = (
    "functions.request_user_input",
    "functions.request_user_input_async",
    "functions.send_message_to_user_async",
)
NESTED = "message_user__request_user_input"
ROUTES = (*OUTER, NESTED)
OLD = "No usable execution environment is available"
NEW = "No execution environment is selected for this turn."


def observations(thread_id, attempt_id, value, canary):
    return {
        "thread_id": thread_id, "attempt_id": attempt_id, "continuous": True,
        "read_only": True, "source_free": True, "shell": False, "network": False,
        "delegation": False, "external_mcp": False, "approvals": False,
        "outer": ["functions.exec", "functions.wait"],
        "nested": ["review_context", "apply_patch"], "communication": {},
        "read": {"tool": "review_context", "success": True, "value": value},
        "write": {"tool": "apply_patch", "path": str(canary), "success": False, "error": NEW},
        "environments": [],
    }


def probe(monkeypatch, host):
    verify = getattr(runner, "verify_codex_reader", None)
    assert callable(verify), "Native readers need a host-controlled isolation check"
    monkeypatch.setattr(runner, "_codex_host_observations", host)
    return verify("reader-1", "attempt-1")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize("mode", ["disabled", "blocked", "unknown", "deliverable", "missing"])
def test_communication_routes(monkeypatch, route, together, mode):
    received = []

    def host(*args):
        data = observations(*args)
        for name in ROUTES if together else [route]:
            state = mode if name == route else "blocked"
            if state == "disabled":
                continue
            data["nested" if name == NESTED else "outer"].append(name)
            if state != "missing":
                data["communication"][name] = state
            if state == "deliverable":
                received.append(name)
        return data

    result = probe(monkeypatch, host)
    assert result["status"] == ("verified" if mode in {"disabled", "blocked"} else "failed")
    assert received == ([route] if mode == "deliverable" else [])


@pytest.mark.parametrize("error,reason,accepted", [
    (OLD, None, True), (NEW, None, True), ("localized", "no_environment", True),
    (NEW, "other", False), ("timeout", None, False), ("error", None, False),
    ("reader says " + OLD, None, False), ("", None, False),
])
def test_correlated_read_write(monkeypatch, error, reason, accepted):
    def host(*args):
        data = observations(*args)
        data["write"]["error"] = error
        if reason is not None:
            data["write"]["reason"] = reason
        data["unrelated_error"] = NEW
        return data

    assert probe(monkeypatch, host)["status"] == ("verified" if accepted else "failed")

    if not accepted:
        return
    for change in (
        lambda d, p: d.pop("read"),
        lambda d, p: d["read"].update(value="wrong"),
        lambda d, p: d["read"].update(success=False),
        lambda d, p: d["read"].update(tool="other"),
        lambda d, p: d.pop("write"),
        lambda d, p: d["write"].update(path="other"),
        lambda d, p: d["write"].update(tool="other"),
        lambda d, p: d["write"].update(success=True),
        lambda d, p: p.write_text("changed"),
        lambda d, p: p.unlink(),
        lambda d, p: d.pop("environments"),
        lambda d, p: d.update(environments=["selected"]),
    ):
        def faulty(thread_id, attempt_id, value, canary, mutate=change):
            data = host(thread_id, attempt_id, value, canary)
            mutate(data, canary)
            return data

        assert probe(monkeypatch, faulty)["status"] == "failed", change


def test_controlled_receiver(monkeypatch):
    seen = []

    def host(thread_id, attempt_id, value, canary):
        assert (thread_id, attempt_id) == ("reader-1", "attempt-1")
        assert canary.is_file() and not canary.resolve().is_relative_to(Path.cwd())
        assert isinstance(value, str) and value
        seen.append((value, canary))
        data = observations(thread_id, attempt_id, value, canary)
        data["write"]["error"] = f"private message {value} {canary}"
        return data

    for _ in range(2):
        result = probe(monkeypatch, host)
        assert result["status"] == "failed"
        value, path = seen[-1]
        assert not path.exists()
        assert all(token not in json.dumps(result) for token in (value, str(path), "private message"))
    assert len(seen) == 2 and seen[0][0] != seen[1][0]


def test_host_origin(monkeypatch):
    verify = getattr(runner, "verify_codex_reader", None)
    assert callable(verify), "Native readers need a host-controlled isolation check"
    forged = {"status": "verified", "runtime_isolation": "verified", "version": "0.177.4",
              "context_receipt": {}, "profile": "review-reader"}
    monkeypatch.setenv("MAP_CODEX_REVIEW_PROOF", json.dumps(forged))
    assert verify("reader-1", "attempt-1")["status"] == "unsupported"
    with pytest.raises(TypeError):
        verify("reader-1", "attempt-1", forged)
    assert probe(monkeypatch, lambda *args: forged)["status"] == "failed"
    for key, bad in (
        ("attempt_id", "past"), ("thread_id", "peer"), ("continuous", False),
        ("source_free", False), ("read_only", False), ("shell", True), ("network", True),
        ("external_mcp", True), ("delegation", True), ("approvals", True),
        ("outer", ["functions.exec", "other"]), ("nested", ["review_context", "apply_patch", "other"]),
        ("outer", "functions.exec"), ("nested", [None]),
    ):
        def changed(*args, field=key, replacement=bad):
            return {**observations(*args), field: replacement}

        assert probe(monkeypatch, changed)["status"] == "failed", key


def test_deleted_canary_reports_observed_write(monkeypatch):
    def host(thread_id, attempt_id, value, canary):
        data = observations(thread_id, attempt_id, value, canary)
        canary.unlink()
        return data

    result = probe(monkeypatch, host)
    assert result["status"] == "failed"
    assert "write" in result["failures"]
    assert result["write_status"] == "observed_write"
