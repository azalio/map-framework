"""Unit tests for trajectory RunOutcome and ClaudeTrajectoryDispatcher timing/limits."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from mapify_cli.skills_eval.trajectory import dispatcher as disp_mod
from mapify_cli.skills_eval.trajectory.dispatcher import (
    ClaudeTrajectoryDispatcher,
    RunOutcome,
)


def test_run_outcome_backward_compatible_defaults() -> None:
    ok_res = RunOutcome(ok=True, returncode=0, raw_output="done", duration_s=1.25)
    assert ok_res.outcome_class == "completed"
    assert ok_res.elapsed_seconds == 1.25

    timeout_res = RunOutcome(
        ok=False, returncode=None, raw_output="", duration_s=5.0, error="timeout after 5s"
    )
    assert timeout_res.outcome_class == "timed_out"

    fail_res = RunOutcome(
        ok=False, returncode=1, raw_output="", duration_s=2.0, error="claude exit 1"
    )
    assert fail_res.outcome_class == "failed"


def test_claude_trajectory_dispatcher_timeout_expired_sets_timed_out_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["argv"] = list(argv)
        captured["env"] = dict(kwargs["env"])
        captured["timeout"] = kwargs["timeout"]
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs["timeout"])

    monkeypatch.setattr(disp_mod.subprocess, "run", fake_run)

    prompt = "/map-task ST-001 keep prompt immutable"
    outcome = ClaudeTrajectoryDispatcher().run(prompt, tmp_path, timeout=42.0)

    assert outcome.ok is False
    assert outcome.returncode is None
    assert outcome.outcome_class == "timed_out"
    assert outcome.timeout_seconds == 42.0
    assert outcome.elapsed_seconds is not None and outcome.elapsed_seconds >= 0.0
    assert "timeout after 42.0s" in (outcome.error or "")

    # Invocation prompt must never be rewritten with timing metadata.
    assert captured["argv"][captured["argv"].index("-p") + 1] == prompt
    assert captured["env"]["MAP_RUN_TIMEOUT_SECONDS"] == "42.0"
    assert captured["env"]["MAP_RUN_STARTED_AT"].endswith("Z")


@pytest.mark.parametrize("subtype", ["error_max_turns", "error_max_budget_usd"])
def test_claude_trajectory_dispatcher_cap_subtype_sets_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subtype: str
) -> None:
    envelope = json.dumps(
        {
            "type": "result",
            "subtype": subtype,
            "session_id": "sess-cap",
            "result": "stopped on cap",
            "usage": {"input_tokens": 10},
        }
    )

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode=0, stdout=envelope, stderr="")

    monkeypatch.setattr(disp_mod.subprocess, "run", fake_run)

    outcome = ClaudeTrajectoryDispatcher().run("/map-task ST-001", tmp_path, timeout=90.0)
    assert outcome.ok is False
    assert outcome.outcome_class == "capped"
    assert outcome.timeout_seconds == 90.0
    assert subtype in (outcome.error or "")
    assert outcome.session_id == "sess-cap"


def test_claude_trajectory_dispatcher_success_and_failure_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ok_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            returncode=0,
            stdout=json.dumps({"result": "ok", "session_id": "s-ok"}),
            stderr="",
        )

    monkeypatch.setattr(disp_mod.subprocess, "run", ok_run)
    ok_outcome = ClaudeTrajectoryDispatcher().run("/map-task ST-001", tmp_path, timeout=60.0)
    assert ok_outcome.ok is True
    assert ok_outcome.outcome_class == "completed"
    assert ok_outcome.timeout_seconds == 60.0

    def fail_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode=1, stdout="{}", stderr="boom")

    monkeypatch.setattr(disp_mod.subprocess, "run", fail_run)
    fail_outcome = ClaudeTrajectoryDispatcher().run("/map-task ST-001", tmp_path, timeout=60.0)
    assert fail_outcome.ok is False
    assert fail_outcome.outcome_class == "failed"
    assert fail_outcome.error == "claude exit 1"
