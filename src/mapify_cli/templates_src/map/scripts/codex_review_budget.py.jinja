"""Monotonic accounting for one admitted round and its serial reviewer jobs."""
from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    delivery: float = 900
    review: float = 900
    inactivity: float = 120
    host: float = 60
    overall: float = 7200
    timeout: float | None = None

    @property
    def mode(self) -> str:
        return "legacy" if self.timeout is not None else "progress"

    @classmethod
    def parse(cls, *, timeout: float | None = None, delivery_timeout: float | None = None,
              review_timeout: float | None = None, inactivity_timeout: float | None = None,
              host_timeout: float | None = None, overall_timeout: float | None = None) -> Limits:
        options = {"delivery": delivery_timeout, "review": review_timeout,
                   "inactivity": inactivity_timeout, "host": host_timeout, "overall": overall_timeout}
        supplied = {key: value for key, value in options.items() if value is not None}
        if timeout is not None:
            if supplied:
                raise ValueError("--timeout cannot be mixed with progress timeout options")
            supplied["timeout"] = timeout
        for key, value in supplied.items():
            if type(value) not in (int, float) or not 0 < value < math.inf:
                raise ValueError(f"{key} timeout must be a finite positive number")
        try:
            return cls(**{key: float(value) for key, value in supplied.items()})
        except OverflowError as exc:
            raise ValueError("timeout must be representable as finite seconds") from exc


class BudgetExpired(RuntimeError):
    """Separate from retryable disconnects, including when a wait timed out."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = reasons
        self.cleanup = "pending"
        self.reported = False
        super().__init__("Review timeout: " + ", ".join(reasons))


@dataclass
class Job:
    phase: str = "delivery"
    delivery: float = 0
    review: float = 0
    inactivity: float = 0
    host_time: float = 0
    last_progress_utc: float | None = None
    session_id: str = ""
    context_id: str = ""
    agent_id: str = ""
    journal_sha256: str = ""
    credited_ack: str = ""


class Budget:
    """Only elapsed seconds cross process boundaries. Clock origins stay local."""

    def __init__(self, limits: Limits, *, clock: Callable[[], float] | None = None) -> None:
        self.limits = limits
        self.clock = clock or time.monotonic
        self.jobs: dict[str, Job] = {}
        self.key: str | None = None
        self.overall = 0.0
        self.operation: str | None = None
        self._operation_start = 0.0
        self._startup: float | None = None
        self._last = self.clock()
        self.refresh_deadline: Callable[[], None] | None = None
        self.on_transition: Callable[[], None] | None = None

    @property
    def job(self) -> Job | None:
        return self.jobs[self.key] if self.key is not None else None

    def _charge(self) -> None:
        now = self.clock()
        elapsed = now - self._last
        self._last = now
        self.overall += elapsed
        job = self.job
        if job is not None:
            if job.phase == "delivery":
                if self.operation is None:
                    job.delivery += elapsed
            else:
                job.review += elapsed
            if self.operation is None:
                job.inactivity += elapsed
            else:
                job.host_time += elapsed

    def select(self, key: str | None) -> None:
        """None accounts for scheduling and backoff against the round only."""
        self._charge()
        if key is not None:
            self.jobs.setdefault(key, Job())
        self.key = key
        if key is not None:
            self.check()

    def bind(self, session: dict[str, str]) -> None:
        """A new independently probed reader must earn finalization again."""
        self.check()
        job = self.job
        if job is None or job.session_id == session["session_id"]:
            return
        job.session_id = session["session_id"]
        job.context_id = session["context_id"]
        job.agent_id = session["agent_id"]
        job.journal_sha256 = ""
        job.credited_ack = ""
        job.phase = "delivery"
        self.check()
        self._transition()

    def _transition(self) -> None:
        if self.refresh_deadline:
            self.refresh_deadline()
        if self.on_transition:
            self.on_transition()

    def _balances(self) -> dict[str, float]:
        self._charge()
        balances = {"overall": self.limits.overall - self.overall}
        job = self.job
        if job is not None and self.limits.mode == "progress":
            balances.update(delivery=self.limits.delivery - job.delivery,
                            review=self.limits.review - job.review,
                            inactivity=self.limits.inactivity - job.inactivity)
        if self.operation is not None:
            balances["host"] = self.limits.host - (self._last - self._operation_start)
        if self._startup is not None:
            balances["host"] = self.limits.host - (self._last - self._startup)
        return balances

    def remaining(self) -> dict[str, float]:
        return {key: max(0.0, left) for key, left in self._balances().items()}

    def observe(self) -> Budget:
        """Project the running interval without advancing the owner's clock."""
        sample = copy(self)
        if sample.key is not None:
            sample.jobs = {sample.key: copy(sample.jobs[sample.key])}
        sample._charge()
        return sample

    def _next_expiry(self, legacy_deadline: float | None) -> tuple[float, tuple[str, ...]]:
        balances = self._balances()
        job = self.job
        if job is not None and self.limits.mode == "progress":
            del balances["review" if job.phase == "delivery" else "delivery"]
            if self.operation is not None:
                del balances["inactivity"]
                if job.phase == "delivery":
                    del balances["delivery"]
        if legacy_deadline is not None:
            balances["legacy"] = legacy_deadline - self._last
        first = min(balances.values())
        reasons = tuple(name for name, left in balances.items() if left == first)
        if first <= 0:
            raise BudgetExpired(reasons)
        return first, reasons

    def allowance(self, legacy_deadline: float | None = None) -> float:
        """Return seconds until first expiry, retaining all reasons tied at that time."""
        return self._next_expiry(legacy_deadline)[0]

    def deadline(self, legacy_deadline: float | None = None) -> tuple[float, tuple[str, ...]]:
        """Arm an independent timer from exactly the same sample as its cause."""
        left, reasons = self._next_expiry(legacy_deadline)
        return self._last + left, reasons

    def check(self, legacy_deadline: float | None = None) -> float:
        """Return an absolute monotonic deadline from the same clock sample."""
        return self.deadline(legacy_deadline)[0]

    def progress(self, *, finalized: bool = False) -> None:
        """Call only after independently establishing a fresh collection advance."""
        self.check()
        job = self.job
        if job is None:
            raise RuntimeError("Progress requires an active review job")
        if finalized:
            job.phase = "review"
        job.inactivity = 0.0
        job.last_progress_utc = time.time()
        if finalized:
            self._transition()

    @contextmanager
    def startup(self) -> Iterator[None]:
        """Bound the whole handshake without excluding RPC waits from idle."""
        self.check()
        self._startup = self._last
        try:
            yield
            self.check()
        finally:
            self._startup = None

    @contextmanager
    def host_work(self, name: str) -> Iterator[float]:
        """Supply the deadline to the enforcing caller. Nested work shares it."""
        self.check()
        if not name:
            raise ValueError("Host operation must be identified")
        outer = self.operation is None
        if outer:
            self.operation = name
            self._operation_start = self._last
        try:
            yield self.check()
            self.check()
        finally:
            if outer:
                self._charge()
                self.operation = None
