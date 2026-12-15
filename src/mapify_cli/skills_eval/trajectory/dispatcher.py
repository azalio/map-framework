"""Trajectory run dispatcher.

Runs ONE full interactive MAP skill invocation to completion in a seeded
throwaway cwd and returns the run outcome (raw output, usage, duration,
error).  Sibling to ``skills_eval.dispatcher``: that dispatcher measures
TRIGGER accuracy (skill body never executes); this dispatcher EXECUTES the
whole skill body so the trajectory can be scored end-to-end.

Hard constraints (inherited):
- INV-2: ``MockTrajectoryDispatcher`` performs ZERO subprocess work.
- INV-3: no ``import anthropic`` / no ANTHROPIC_API_KEY.
- INV-5: production ``.claude/`` / ``.map/`` never modified — only the
  throwaway seeded copy (seeding.seed_temp).
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_CAPPED_ENVELOPE_SUBTYPES: frozenset[str] = frozenset(
    {"error_max_turns", "error_max_budget_usd"}
)


def _detect_capped_envelope(stdout: str) -> str | None:
    """Return claude cap subtype if stdout JSON envelope reports a limit stop."""
    if not stdout:
        return None
    candidates: list[Any] = []
    try:
        candidates.append(json.loads(stdout))
    except (json.JSONDecodeError, ValueError):
        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                candidates.append(json.loads(line))
            except (json.JSONDecodeError, ValueError):
                continue
    for item in candidates:
        if not isinstance(item, dict):
            continue
        subtype = item.get("subtype")
        if isinstance(subtype, str) and subtype in _CAPPED_ENVELOPE_SUBTYPES:
            return subtype
    return None


@dataclass
class RunOutcome:
    """Outcome of one full skill invocation.

    Mirrors the ``run_meta`` bucket the spike wrote per run.  ``error`` is
    set on timeout/OSError/non-zero exit; the runner records it (VC4) rather
    than raising.
    """

    ok: bool
    returncode: int | None
    raw_output: str
    session_id: str | None = None
    duration_s: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)
    stderr_tail: str = ""
    error: str | None = None
    outcome_class: str = ""
    elapsed_seconds: float | None = None
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if not self.outcome_class:
            if self.ok:
                self.outcome_class = "completed"
            elif isinstance(self.error, str) and self.error.strip().lower().startswith(
                "timeout"
            ):
                self.outcome_class = "timed_out"
            else:
                self.outcome_class = "failed"
        if self.elapsed_seconds is None:
            self.elapsed_seconds = round(max(0.0, float(self.duration_s)), 3)


class TrajectoryDispatcher(ABC):
    """Abstract: run *invocation* in *cwd* and return a ``RunOutcome``."""

    @abstractmethod
    def run(
        self,
        invocation: str,
        cwd: Path,
        timeout: float,
    ) -> RunOutcome:
        """Execute the skill invocation. MUST NOT raise (VC4)."""


class MockTrajectoryDispatcher(TrajectoryDispatcher):
    """Zero-subprocess dispatcher for CI tests (INV-2).

    Returns a caller-supplied ``RunOutcome`` (or a clean default) regardless
    of the invocation.  The cwd is NOT modified — tests that need a realistic
    bundle feed artifacts directly or via a fixture.
    """

    def __init__(self, *, outcome: RunOutcome | None = None) -> None:
        self._outcome = outcome or RunOutcome(
            ok=True,
            returncode=0,
            raw_output="mock: completed the task",
            session_id="mock-session",
            duration_s=0.1,
        )

    def run(
        self, invocation: str, cwd: Path, timeout: float
    ) -> RunOutcome:
        del invocation, cwd, timeout  # mock ignores all
        return self._outcome


class ClaudeTrajectoryDispatcher(TrajectoryDispatcher):
    """Real ``claude -p`` invocation executing the full skill body.

    ``acceptEdits`` auto-accepts file edits so the run is not blocked by
    interactive permission prompts in headless mode (spike precedent: without
    this, weaker models stall on permission-denial — an agency artifact that
    confounds any trajectory comparison).  Optional ``orchestrator_model``
    becomes the top-level ``--model`` (sub-agents still use their own
    ``model:`` frontmatter set during seeding).
    """

    def __init__(self, *, orchestrator_model: str | None = None) -> None:
        self._orchestrator_model = orchestrator_model

    def run(self, invocation: str, cwd: Path, timeout: float) -> RunOutcome:
        from mapify_cli.skills_eval.dispatcher import (
            _eval_subprocess_env,
            _parse_envelope,
        )

        argv = [
            "claude",
            "-p",
            invocation,
            "--output-format",
            "json",
            "--permission-mode",
            "acceptEdits",
        ]
        if self._orchestrator_model:
            argv += ["--model", self._orchestrator_model]
        env = dict(_eval_subprocess_env(cwd))
        env["MAP_RUN_STARTED_AT"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        timeout_budget = round(float(timeout), 3) if timeout > 0 else None
        if timeout > 0:
            env["MAP_RUN_TIMEOUT_SECONDS"] = str(timeout)

        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            duration = time.monotonic() - t0
            return RunOutcome(
                ok=False,
                returncode=None,
                raw_output="",
                duration_s=duration,
                error=f"timeout after {timeout}s",
                outcome_class="timed_out",
                elapsed_seconds=round(max(0.0, duration), 3),
                timeout_seconds=timeout_budget,
            )
        except OSError as exc:
            duration = time.monotonic() - t0
            return RunOutcome(
                ok=False,
                returncode=None,
                raw_output="",
                duration_s=duration,
                error=f"OSError: {exc}",
                outcome_class="failed",
                elapsed_seconds=round(max(0.0, duration), 3),
                timeout_seconds=timeout_budget,
            )
        duration = time.monotonic() - t0
        raw, usage, session_id = _parse_envelope(proc.stdout)
        capped_subtype = _detect_capped_envelope(proc.stdout)
        usage_dict: dict[str, Any] = {}
        if usage is not None:
            usage_dict = {
                "input_tokens": usage.input_tokens,
                "cache_read_input_tokens": usage.cache_read_input_tokens,
                "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            }
        error: str | None
        if capped_subtype is not None:
            ok = False
            outcome_class = "capped"
            error = f"claude capped ({capped_subtype})"
        else:
            ok = proc.returncode == 0
            outcome_class = "completed" if ok else "failed"
            error = None if ok else f"claude exit {proc.returncode}"
        return RunOutcome(
            ok=ok,
            returncode=proc.returncode,
            raw_output=raw,
            session_id=session_id,
            duration_s=duration,
            usage=usage_dict,
            stderr_tail=(proc.stderr[-1500:] if proc.stderr else ""),
            error=error,
            outcome_class=outcome_class,
            elapsed_seconds=round(max(0.0, duration), 3),
            timeout_seconds=timeout_budget,
        )
