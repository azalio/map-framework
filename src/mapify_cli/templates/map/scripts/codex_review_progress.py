"""Content-free collection diagnostics for the Codex review driver."""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any

import map_step_runner as runner
from codex_review_budget import BudgetExpired
from codex_review_supervisor import Driver

INTERVAL_SECONDS = 30.0
_OUTPUT = threading.Lock()


def emit(record: dict[str, Any], *, stopped: threading.Event | None = None) -> None:
    """A full or disconnected progress pipe must never block cancellation."""
    data = json.dumps(record) + "\n"
    if not _OUTPUT.acquire(blocking=False):
        return
    try:
        # A worker may have sampled its frame before the bounded join.
        if stopped is not None and stopped.is_set():
            return
        try:
            fd = sys.stdout.fileno()
        except (AttributeError, OSError):
            sys.stdout.write(data)  # Embedded callers may supply a memory stream.
            return
        mode = os.fstat(fd).st_mode
        if stat.S_ISSOCK(mode):
            # Streams have no atomic write size. Early refusals may have
            # no durable summary, so try stderr under the same pipe limits.
            if record.get("reason") != "refused":
                return
            fd = sys.stderr.fileno()
            mode = os.fstat(fd).st_mode
            if stat.S_ISSOCK(mode):
                return
        payload = data.encode()
        if stat.S_ISFIFO(mode):
            limit = os.fpathconf(fd, "PC_PIPE_BUF")
            if len(payload) > limit:
                # A nonblocking pipe accepts a write of at most PIPE_BUF in
                # full or refuses it. Keep the detailed summary on disk.
                compact = {key: record[key] for key in (
                    "status", "reason", "phase", "completed", "scheduled", "cleanup", "resumable",
                    "round_id", "generation", "owner_id", "mirror_pending") if key in record}
                if "reviewers" in record:
                    compact["reviewer_count"] = len(record["reviewers"])
                compact["summarized"] = True
                payload = (json.dumps(compact) + "\n").encode()
                if len(payload) > limit:
                    return
        if os.isatty(fd):
            # A TTY can split even a small write. Keep JSON records on
            # atomic pipes and in the saved summary. The terminal gets a
            # best-effort status line, never a partial machine-readable frame.
            fields = ("reviewer", "shard", "phase", "acknowledged_bytes", "required_bytes",
                      "phase_elapsed", "last_progress_age", "inactivity", "host_time", "completed",
                      "scheduled", "limits", "remaining", "reason", "cleanup", "resumable", "mirror_pending")
            details = " ".join(f"{key}={record[key]}" for key in fields if record.get(key) is not None)
            payload = f"\rMAP review {record.get('status', '')} {details} {record.get('recovery', '')}\n".encode()
        elif not stat.S_ISFIFO(mode) and not stat.S_ISREG(mode):
            return  # No atomic record or terminal semantics for other devices.
        restore = os.get_blocking(fd)
        try:
            if restore:
                os.set_blocking(fd, False)
            os.write(fd, payload)
        finally:
            if restore:
                os.set_blocking(fd, True)
    except (AttributeError, OSError, ValueError):
        pass  # The atomic summary remains available if progress cannot be delivered.
    finally:
        _OUTPUT.release()


def reviewer_outcome(item: dict[str, Any]) -> dict[str, Any]:
    """The CLI and durable report share the same content-free allowlist."""
    safe = ("status", "reviewer", "ordering", "shard", "reused", "chunks", "mirror_pending")
    return {key: item[key] for key in safe if key in item}


def recovery(reasons: tuple[str, ...], mode: str, cleanup: str) -> tuple[bool, str]:
    if cleanup != "complete" or "cleanup" in reasons:
        return False, "Wait for confirmed cleanup and reconcile the saved budget. Do not remove the driver lock."
    if mode == "legacy" and set(reasons) & {"overall", "host"}:
        return False, "The legacy backstop is exhausted. Explicitly abandon and re-admit the review."
    flags = ["--timeout" if name == "legacy" else f"--{name}-timeout" for name in reasons]
    return True, ("After verifying unchanged inputs, resume with --extend-reason and larger absolute "
                  "limits for " + ", ".join(flags) + ".")


def refusal(error: Exception) -> dict[str, Any]:
    """Never forward provider text, thread IDs, paths or review payloads to stdout."""
    message = str(error)
    if message.startswith("Another Codex review driver"):
        action = "Another driver owns the round. Wait for verified cleanup."
    elif "cleanup" in message:
        action = "Wait for cleanup confirmation matching the outstanding round, generation and owner ID."
    elif "terminal" in message or "Uncertain legacy" in message:
        action = "This review cannot continue. Use a new admission."
    elif "Uncertain review interruption" in message:
        action = ("Reconcile the unfinished generation with --extend-reason and larger overall and "
                  "affected phase and inactivity limits, or explicitly abandon and re-admit.")
    elif "timeout" in message.lower() or "extend-reason" in message or "timing mode" in message:
        action = ("Check finite positive timeout options and the saved mode. Do not mix --timeout with "
                  "progress flags. A limit increase requires --extend-reason.")
    else:
        action = ("Verify the admission, source, policy, reader access and saved evidence. "
                  "Restore the original inputs or explicitly abandon and re-admit.")
    return {"status": "error", "reason": "refused", "resumable": False, "recovery": action}


class Reporter:
    """Single writer for outcomes. The periodic worker only samples counters."""

    def __init__(self, driver: Driver, directory: Path):
        self.driver = driver
        self.path = directory / "codex-review-progress.json"
        self.started = time.monotonic() - driver.budget.overall
        self.schedule: dict[str, dict[str, str]] = {}
        self.required: set[str] = set()
        self.required_refused = False
        self.mirror_pending = False
        self.reviewers: list[dict[str, Any]] = []
        self.expired_jobs: set[str] = set()
        self.previous_account = False
        self.legacy_wait: tuple[str, float, float] | None = None
        self.captures: set[str] = set()
        self.invocations = 0
        self.byte_counts: dict[str, tuple[int, int]] = {}
        self.reasons: tuple[str, ...] = ()
        self.first: dict[str, Any] | None = None
        self.last: dict[str, Any] | None = None
        self.stopped = threading.Event()
        self.worker = threading.Thread(target=self._periodic, daemon=True)

    def bind(self, key: str, session: dict[str, Any]) -> None:
        sizes = session["required"]
        self.byte_counts[key] = (sum(session["offsets"].get(name, 0) for name in sizes),
                                 sum(meta["bytes"] for meta in sizes.values()))

    def acknowledge(self, key: str, size: int) -> None:
        prior, total = self.byte_counts[key]
        self.byte_counts[key] = (prior + size, total)

    def frame(self) -> dict[str, Any]:
        sample = self.driver.budget.observe()
        job = sample.job
        key = sample.key or ""
        fields: dict[str, Any] = self.schedule.get(key, {"ordering": "", "reviewer": "", "shard": ""})
        acknowledged, required = self.byte_counts.get(key, (0, 0))
        now = time.time()
        age = now - job.last_progress_utc if job and job.last_progress_utc is not None else None
        remaining = sample.remaining()
        legacy = self.legacy_wait
        if legacy:
            scope, started, deadline = legacy
            remaining["legacy"] = max(0, deadline - sample._last)
            remaining["effective"] = min(remaining.values())
            fields = {**fields, "legacy_scope": scope, "legacy_elapsed": max(0, sample._last - started)}
        return {**fields, "round_id": self.driver.round_id, "generation": self.driver.generation,
                "owner_id": self.driver.owner_id,
                "mode": sample.limits.mode, "limits": asdict(sample.limits),
                "recorded_utc": now, "phase": job.phase if job else "scheduling",
                "acknowledged_bytes": acknowledged, "required_bytes": required,
                "phase_elapsed": getattr(job, job.phase) if job else 0,
                "delivery": job.delivery if job else 0, "review": job.review if job else 0,
                "last_progress_age": max(0.0, age) if age is not None else None,
                "clock_skew": age is not None and age < 0, "inactivity": job.inactivity if job else 0,
                "host_time": job.host_time if job else 0, "operation": sample.operation,
                "remaining": remaining, "overall": sample.overall, **self.counts()}

    def counts(self) -> dict[str, Any]:
        completed = self.captures.copy()
        return {"completed": len(completed), "scheduled": len(self.schedule),
                "required_completed": len(completed & self.required), "required_scheduled": len(self.required),
                "advisory_completed": len(completed - self.required),
                "advisory_scheduled": len(self.schedule) - len(self.required),
                "wall_time": time.monotonic() - self.started, "reviewer_invocations": self.invocations}

    def start(self) -> None:
        emit({"status": "starting", **self.frame()})
        self.worker.start()

    def _periodic(self) -> None:
        while not self.stopped.wait(INTERVAL_SECONDS):
            with suppress(OSError, ValueError):
                emit({"status": "progress", **self.frame()}, stopped=self.stopped)

    def expired(self, exc: BudgetExpired) -> None:
        key = self.driver.budget.key
        if (key in self.schedule and key not in self.required and self.driver.cleanup == "complete"
                and not set(exc.reasons) & {"host", "overall", "cleanup"}):
            return  # The advisory result is recorded independently by the driver.
        if key:
            self.expired_jobs.add(key)
        self.reasons = tuple(dict.fromkeys((*self.reasons, *exc.reasons)))
        if self.first is None:
            self.first = self.frame()
            for reason in exc.reasons:
                self.first["remaining"][reason] = 0

    def finish(self, error: BaseException | None) -> None:
        current = self.frame()
        result = self.first or self.last or current
        if result["last_progress_age"] is not None:
            elapsed = current["recorded_utc"] - result["recorded_utc"]
            result["clock_skew"] |= elapsed < 0
            result["last_progress_age"] = max(0, result["last_progress_age"] + elapsed)
        result.update(self.counts(), recorded_utc=current["recorded_utc"], overall=current["overall"])
        result["remaining"]["overall"] = current["remaining"]["overall"]
        complete = bool(self.required) and self.required <= self.captures and error is None
        cleanup = self.driver.cleanup
        if self.reasons:
            exhausted = self.reasons
            if result["mode"] == "progress":
                # Cleanup is charged before the job is deselected. Recommend
                # every limit that would reject the next uncaptured job.
                for key in sorted(self.expired_jobs - self.captures):
                    job = self.driver.budget.jobs[key]
                    for name in (job.phase, "inactivity"):
                        if name not in exhausted and getattr(job, name) >= result["limits"][name]:
                            exhausted += (name,)
            if not current["remaining"]["overall"] and "overall" not in exhausted:
                exhausted += ("overall",)
            resumable, action = recovery(exhausted, result["mode"], cleanup)
            status, reason = "timeout", self.reasons[0]
            if self.required_refused or (error is not None and not isinstance(error, BudgetExpired)):
                resumable = False
                action = "Check the separate review failure and revalidate admission before considering any extension."
            elif (cleanup == "complete" and self.worker.ident is None and not self.previous_account
                  and result["mode"] == "progress"):
                # The driver may time out acquiring admission or the ledger lock,
                # before a budget exists that can accept an extension.
                resumable = False
                flags = ", ".join(f"--{name}-timeout" for name in exhausted)
                action = ("Verify admission and restore ledger access. If no budget was established, "
                          "start with the same inputs and a larger " + flags + ".")
        elif complete:
            resumable, action = False, "Use the review verdict gate to evaluate the captured reports."
            status, reason = "collected", None
        else:
            resumable, action = False, refusal(error if isinstance(error, Exception) else ValueError())["recovery"]
            status, reason = "incomplete", "unverified"
        result.update(status=status, reason=reason, reasons=self.reasons, cleanup=cleanup, reviewers=self.reviewers,
                      owner_id=self.driver.owner_id,
                      collection_status="complete" if complete else "pending",
                      resumable=resumable, recovery=action)
        if self.mirror_pending:
            result["mirror_pending"] = True
        try:
            with self.driver.final_accounting():
                runner._write_json_file(self.path, result)
        except (BudgetExpired, OSError, ValueError):
            if not self.reasons:
                raise
            result.update(cleanup="blocked", resumable=False,
                          recovery="Confirm cleanup and restore checkpoint storage before any further dispatch.")
        emit(result)
        if isinstance(error, BudgetExpired):
            error.reported = True

    @contextmanager
    def recording(self) -> Iterator[None]:
        self.driver.report = self
        error = None
        try:
            yield
        except BaseException as exc:
            error = exc
            if isinstance(exc, BudgetExpired):
                self.expired(exc)
            raise
        finally:
            self.stopped.set()
            self.driver.report = None
            if self.worker.ident is not None:
                self.worker.join(timeout=.01)
            if self.worker.ident is not None or self.reasons:
                try:
                    self.finish(error)
                except (OSError, ValueError, BudgetExpired):
                    if error is None:
                        raise
