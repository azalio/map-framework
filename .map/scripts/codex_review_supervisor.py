"""Bound synchronous driver work and supervise native reader groups on POSIX.

The private owner holds a duplicate of the driver lease and the native input.
Its control socket carries only deadlines, identities and cleanup commands.
EOF means the worker disappeared. Never recover a group from a persisted PID.
"""
from __future__ import annotations

import errno
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from codex_review_budget import Job
    from codex_review_progress import Reporter

from codex_review_budget import Budget, BudgetExpired
from review_check_supervisor import _live_group, _write

CLEANUP_SECONDS = 5.0
START_FAILED = 2
START_RETRY = 3
CONTROL_BUFFER = 65536
# Bound the sender queue. Allow for kernel buffer scaling and framing overhead.
EXPIRY_DRAIN_BYTES = 16 * CONTROL_BUFFER


def temporary_process_error(exc: Exception) -> bool:
    return isinstance(exc, OSError) and exc.errno in {errno.EAGAIN, errno.EINTR, errno.ENOMEM, errno.EMFILE, errno.ENFILE}


_ACTIVE: ContextVar[Driver | None] = ContextVar("codex_review_driver", default=None)


class Driver:
    def __init__(self, budget: Budget, directory: Path, lease: int):
        self.budget = budget
        self.checkpoint = directory.resolve() / "codex-review-supervisor.json"
        self.owner_marker = self.checkpoint.with_name("codex-review-owner.json")
        self.owner_id = ""
        self.lease = lease
        self.reader: Reader | None = None
        self.round_id = ""
        self.generation = ""
        self.turn: dict[str, str] = {}
        self.cleanup = "complete"
        self.cleanup_until: float | None = None
        self.timeout: dict[str, Any] | None = None
        self.report: Reporter | None = None
        self.pending_journal: tuple[Path, Job, str] | None = None

    def verify_cleanup(self) -> None:
        """Under the driver lease, fence restart on the last outstanding owner."""
        import map_step_runner as runner

        try:
            expected = runner._review_json(self.owner_marker.read_text())
        except FileNotFoundError:
            return
        try:
            actual = runner._review_json(self.checkpoint.read_text())
        except (OSError, ValueError) as exc:
            raise ValueError("Missing or invalid Codex reader cleanup confirmation") from exc
        if (actual.get("cleanup") != "complete"
                or any(not expected.get(key) or actual.get(key) != expected[key]
                       for key in ("round_id", "generation", "owner_id"))):
            raise ValueError("Previous Codex reader cleanup is not confirmed")
        self.owner_marker.unlink()

    def cleanup_deadline(self) -> float:
        if self.cleanup_until is None:
            self.cleanup_until = time.monotonic() + CLEANUP_SECONDS
        return self.cleanup_until

    def cleanup_wait(self) -> float:
        # Reserve a slice of the same allowance for final accounting and the
        # operator's blocked-cleanup record, even when the owner cannot exit.
        return max(0, self.cleanup_deadline() - time.monotonic() - min(.25, CLEANUP_SECONDS / 10))

    @contextmanager
    def final_accounting(self) -> Iterator[None]:
        """Bound the final write even after an operation clock has expired."""
        with _timer(self.cleanup_deadline(), None, cleanup=True):
            yield

    def snapshot(self) -> dict[str, Any]:
        budget = self.budget
        job = budget.job
        return {**(self.report.frame() if self.report else {}),
                "round_id": self.round_id, "generation": self.generation, "owner_id": self.owner_id,
                "job": budget.key, "operation": budget.operation,
                "phase": job.phase if job else None, "overall": budget.overall,
                "phase_elapsed": getattr(job, job.phase) if job else None}

    def watch(self, legacy: float | None = None, rearm: Callable[[float], None] | None = None) -> float:
        deadline, reasons = self.budget.deadline(legacy)
        if rearm:
            rearm(deadline)
        if self.reader is not None:
            # Publication itself can block on a full control socket. Use the
            # new deadline even when this is the first write of an operation.
            with nullcontext() if rearm else _timer(deadline, legacy):
                self.reader.update({"deadline": deadline, "reasons": reasons, "turn": self.turn,
                                    "snapshot": self.snapshot()})
                self.budget.check(legacy)
        return deadline


def current() -> Driver | None:
    return _ACTIVE.get()


@contextmanager
def supervising(budget: Budget, directory: Path, lease: int) -> Iterator[Driver]:
    if threading.current_thread() is not threading.main_thread():
        raise ValueError("Run the Codex review driver on the main thread for bounded host operations")
    driver = Driver(budget, directory, lease)
    token = _ACTIVE.set(driver)
    try:
        yield driver
    except BudgetExpired as exc:
        if driver.reader is not None or driver.owner_marker.exists():
            driver.cleanup = "blocked"
        elif driver.timeout is None:
            # A local timeout before startup has no native work to reap.
            record = _pending(driver.snapshot(), list(exc.reasons))
            driver.timeout = record
            published = threading.Event()

            def publish(fd: int) -> None:
                try:
                    _persist(driver.checkpoint, {**record, "cleanup": "complete"})
                finally:
                    os.close(fd)
                # A retry may acquire the driver lock as soon as the caller returns.
                published.set()

            # Transfer the lease only once the writer has started. Resource
            # pressure must not replace the original timeout or leak the lock.
            lease_copy = None
            try:
                lease_copy = os.dup(lease)
                threading.Thread(target=publish, args=(lease_copy,), daemon=True).start()
            except (OSError, RuntimeError):
                if lease_copy is not None:
                    with suppress(OSError):
                        os.close(lease_copy)
                driver.cleanup = "blocked"
            else:
                if not published.wait(driver.cleanup_wait()):
                    driver.cleanup = "blocked"
        exc.cleanup = driver.cleanup
        raise
    finally:
        _ACTIVE.reset(token)


@contextmanager
def work(budget: Budget | None, name: str, legacy: float | None = None) -> Iterator[None]:
    """Suspend idle only during a named operation. Nested calls share one timer."""
    if budget is None or budget.operation is not None:
        if budget is not None:
            budget.check(legacy)
        yield
        return
    driver = current()
    with budget.host_work(name):
        if driver is None:
            yield
            return
        finish = driver.watch(legacy)
        with _timer(finish, legacy) as rearm:
            # Finalization can switch phase while the ACK callback still owns
            # this operation. Keep its original host and legacy deadlines.
            def refresh() -> None:
                driver.watch(legacy, rearm)

            budget.refresh_deadline = refresh
            try:
                yield
                budget.check(legacy)
            finally:
                budget.refresh_deadline = None
    driver.watch(legacy)


@contextmanager
def _timer(finish: float, legacy: float | None, *, cleanup: bool = False) -> Iterator[Callable[[float], None]]:
    # A raising signal handler interrupts even a blocking flock or pipe write.
    # Preserve a caller's earlier alarm, including an embedding test deadline.
    prior = signal.getsignal(signal.SIGALRM)
    prior_left, repeat = signal.getitimer(signal.ITIMER_REAL)
    previous = time.monotonic() + prior_left if prior_left else float("inf")

    def arm() -> None:
        delay = min(finish, previous) - time.monotonic()
        signal.setitimer(signal.ITIMER_REAL, max(.000001, min(delay, 1e9)))

    def rearm(deadline: float) -> None:
        nonlocal finish
        finish = deadline
        arm()

    def expire(signum: int, frame: Any) -> None:
        nonlocal previous
        now = time.monotonic()
        if now >= finish:
            if cleanup:
                raise BudgetExpired(("cleanup",))
            driver = current()
            if driver:
                driver.budget.check(legacy)
        if now < previous:
            arm()
            return
        if repeat:
            previous += (1 + int((now - previous) / repeat)) * repeat
        else:
            previous = float("inf")
        # A caller's earlier handler may return, raise, or itself block.
        # Keep the host deadline armed while it runs.
        arm()
        if callable(prior):
            prior(signum, frame)
        elif prior == signal.SIG_DFL:
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    signal.signal(signal.SIGALRM, expire)
    try:
        arm()
        yield rearm
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prior)
        if previous != float("inf"):
            signal.setitimer(signal.ITIMER_REAL, max(.000001, previous - time.monotonic()), repeat)


class Reader:
    """The driver owns these pipe ends. The detached owner alone signals the group."""

    def __init__(self, driver: Driver, argv: list[str], cwd: Path, stderr: Any, *, temporary: bool = False):
        _live_group(-1)  # Check inspection under the startup timer before launching any reader.
        self.driver = driver
        self.stopped = False
        self.control, endpoint = socket.socketpair()
        self.control.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, CONTROL_BUFFER)
        self.control.settimeout(1)
        driver.owner_id = uuid.uuid4().hex
        identity = {"round_id": driver.round_id, "generation": driver.generation, "owner_id": driver.owner_id}
        incoming, outgoing = socket.socketpair()
        # Retain a read end in the owner so an interrupt reply can still be
        # written after driver death, before group quiescence is verified.
        read_fd, write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb")
        with endpoint, incoming, outgoing, os.fdopen(write_fd, "wb") as output:
            self.stdin = outgoing.dup()
            fds = (endpoint.fileno(), outgoing.fileno(), driver.lease)
            # The owner waits for marker publication under the same startup
            # budget as the driver. Only a subsequent watch can launch work.
            deadline, reasons = driver.budget.deadline()
            initial = {"snapshot": identity, "deadline": deadline, "reasons": reasons}
            self.owner = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), str(driver.checkpoint),
                 *map(str, fds), json.dumps(initial), cwd.name if temporary else "", *argv],
                cwd=cwd, pass_fds=(*fds, read_fd), start_new_session=True,
                stdin=incoming.fileno(), stdout=output, stderr=stderr)
        driver.reader = self
        driver.turn = {}
        # The owner cannot launch native work before the first control frame.
        # Publish its identity independently of the asynchronous status writer.
        _write(driver.owner_marker, identity)
        driver.watch()

    def update(self, message: dict[str, Any]) -> None:
        if not self.stopped:
            try:
                self.control.sendall((json.dumps({**message, "sent": time.monotonic()}) + "\n").encode())
            except OSError as exc:
                self.driver.budget.check()
                raise ValueError("Lost the Codex review process owner") from exc

    def kill(self) -> None:
        # Preserve the native disconnect/recovery interface without killing its owner.
        self.update({"stop": True})
        self.stopped = True

    def wait(self, timeout: float) -> int:
        return self.owner.wait(timeout=timeout)

    def close(self, error: BaseException | None) -> None:
        driver = self.driver
        driver.cleanup = "pending"
        reasons = list(error.reasons) if isinstance(error, BudgetExpired) else []
        if reasons:
            driver.timeout = _pending(driver.snapshot(), reasons)
        limit = driver.cleanup_deadline() if reasons else time.monotonic() + CLEANUP_SECONDS
        self.retire_until = limit
        if not self.stopped:
            with suppress(OSError):
                stop = {"stop": True, "reasons": reasons, "sent": time.monotonic()}
                self.control.sendall((json.dumps(stop) + "\n").encode())
        self.stopped = True
        self.control.close()
        try:
            status = self.wait(driver.cleanup_wait() if reasons else max(0, limit - time.monotonic()))
        except subprocess.TimeoutExpired:
            status = -1
        if status in (0, START_FAILED, START_RETRY):
            # Keep the owner registered until marker retirement completes.
            # Its confirmation survives a stalled unlink for the next driver.
            try:
                with _timer(limit, None, cleanup=True):
                    driver.owner_marker.unlink(missing_ok=True)
            except (OSError, BudgetExpired):
                driver.cleanup = "blocked"
                raise
            driver.reader = None
            driver.cleanup = "complete"
            if status == START_RETRY and not reasons:
                raise BlockingIOError(errno.EAGAIN, "Codex reader launch temporarily unavailable")
            if status == START_FAILED and not reasons:
                raise ValueError("Codex reader startup failed. Check process inspection and the native executable")
        else:
            driver.cleanup = "blocked"
            if not reasons:
                driver.timeout = _pending(driver.snapshot(), ["cleanup"])
                raise BudgetExpired(("cleanup",))


def _pending(snapshot: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    return {**snapshot, "reason": reasons[0], "reasons": reasons, "collection_status": "pending",
            "resumable": False, "recovery": "Confirm cleanup and reconcile the saved driver budget before dispatch.",
            "cleanup": "pending", "recorded_utc": time.time()}


def _persist(path: Path, record: dict[str, Any]) -> None:
    while True:
        try:
            _write(path, record)
            return
        except OSError:
            time.sleep(.1)


def _own(path: Path, control: socket.socket, writer: socket.socket, argv: list[str],
         state: dict[str, Any]) -> None:
    # The inherited lease stays open for this entire process. No reader inherits it.
    child = None
    reasons = ["interrupted"]
    try:
        buffer = b""
        deadline = state["deadline"]
        remaining = EXPIRY_DRAIN_BYTES
        while True:
            # Process complete frames before consulting the old timer. At
            # expiry drain the bounded sender backlog without waiting.
            if b"\n" not in buffer:
                left = deadline - time.monotonic()
                if left <= 0 and not remaining:
                    reasons = state.get("reasons", reasons)
                    break
                control.settimeout(max(0, min(left, 1e8)))
                try:
                    data = control.recv(min(CONTROL_BUFFER, remaining))
                    if left <= 0:
                        remaining -= len(data)
                except TimeoutError:
                    continue
                except BlockingIOError:
                    reasons = state.get("reasons", reasons)
                    break
                if not data:
                    break
                buffer += data
                continue
            line, buffer = buffer.split(b"\n", 1)
            update = json.loads(line)
            if update.get("sent", time.monotonic()) > deadline:
                reasons = state["reasons"]
                break
            if update.get("stop"):
                reasons = update.get("reasons", [])
                break
            state = update
            deadline = state["deadline"]
            if deadline > time.monotonic():
                remaining = EXPIRY_DRAIN_BYTES
            if child is None:
                if time.monotonic() >= state["deadline"]:
                    reasons = state["reasons"]
                    break
                child = subprocess.Popen(argv, start_new_session=True)
                os.close(0)
                os.close(1)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if child is None:
            reasons = ["startup"]
            raise SystemExit(START_RETRY if temporary_process_error(exc) else START_FAILED) from None
    finally:
        if child is not None:
            _cleanup(path, child, writer, state, reasons)
        else:
            _persist(path, {**_pending(state["snapshot"], reasons or ["cleanup"]), "cleanup": "complete"})


def _cleanup(path: Path, child: subprocess.Popen, writer: socket.socket,
             state: dict[str, Any], reasons: list[str]) -> None:
    # The writer may stall in fsync. Keep the timer and process owner independent.
    updates: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()

    def publish() -> None:
        while (item := updates.get()) is not None:
            _persist(path, item)

    thread = threading.Thread(target=publish)
    with suppress(RuntimeError):
        thread.start()  # If resources are exhausted, prioritize terminating owned work.
    pending = _pending(state.get("snapshot", {}), reasons or ["cleanup"])
    updates.put(pending)
    if reasons and state.get("turn"):
        message = {"id": -1, "method": "turn/interrupt", "params": state["turn"]}
        with suppress(OSError):
            writer.send((json.dumps(message) + "\n").encode(), socket.MSG_DONTWAIT)
            time.sleep(.1)
    # Keep the group leader unreaped until inspection proves no live members.
    # After the caller's single cleanup allowance expires, continue owning it.
    blocked = False
    limit = time.monotonic() + 1
    while True:
        try:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, signal.SIGKILL)
            if not _live_group(child.pid):
                break
            if not blocked and time.monotonic() >= limit:
                blocked = True
                updates.put({**pending, "cleanup": "blocked"})
        except (OSError, ValueError, subprocess.SubprocessError):
            if not blocked:
                blocked = True
                updates.put({**pending, "cleanup": "blocked"})
        time.sleep(.05)
    child.wait()
    # Even the first inspection can outlast the caller's cleanup allowance.
    updates.put({**pending, "cleanup": "complete"})
    updates.put(None)
    if thread.ident is None:
        publish()
    else:
        thread.join()


def catalog(driver: Driver, argv: list[str], cwd: Path, *, temporary: bool = False) -> bytes:
    # Capture inside the owned group so exit failure cannot pass as a valid
    # catalog, even if a descendant holds the command's stdout open.
    command = [sys.executable, str(Path(__file__).resolve()), "catalog", *argv]
    reader = Reader(driver, command, cwd, subprocess.DEVNULL, temporary=temporary)
    with reader.stdin, reader.stdout:
        try:
            contents = reader.stdout.read()
            driver.budget.check()
            outcome, _, payload = contents.partition(b"\n")
            if outcome == b"retry":
                raise BlockingIOError(errno.EAGAIN, "Codex catalog launch temporarily unavailable")
            if outcome != b"ok":
                raise ValueError("Codex catalog command failed")
            return payload
        finally:
            reader.close(sys.exc_info()[1])


if __name__ == "__main__":
    if sys.argv[1] == "catalog":
        try:
            result = subprocess.run(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True)
        except OSError as exc:
            if temporary_process_error(exc):
                sys.stdout.buffer.write(b"retry\n")
            raise SystemExit(1) from None
        sys.stdout.buffer.write(b"ok\n" + result.stdout)
        raise SystemExit(0)
    root = Path.cwd()
    managed = (root.name == sys.argv[6] and root.name.startswith("map-codex-reader-")
               and root.parent == Path(tempfile.gettempdir()).resolve())
    _own(Path(sys.argv[1]), socket.socket(fileno=int(sys.argv[2])),
         socket.socket(fileno=int(sys.argv[3])), sys.argv[7:], json.loads(sys.argv[5]))
    # Only normal return proves quiescence. The parent may have exited long
    # ago, so retire the private working directory while still holding the lease.
    if managed and root.samefile("."):
        shutil.rmtree(root, ignore_errors=True)
