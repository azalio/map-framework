"""Atomic round accounting under the Codex driver lease.

Only the ledger owns accepted bytes and review receipts. A checkpoint binds
time to that admission. A journal can require a replay but never grant an ACK.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import codex_review_supervisor as supervisor
import map_step_runner as runner
from codex_review_budget import BudgetExpired, Job, Limits
from codex_review_host import HostError

SCHEMA = "codex_review_budget.v1"


def _digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _number(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value < math.inf


def _require(condition: Any) -> None:
    if not condition:
        raise ValueError("Invalid or mismatched Codex review checkpoint. Restore the original round state.")


def _read(path: Path) -> dict[str, Any]:
    data = runner._review_json(path.read_text(encoding="utf-8"))
    _require(data.pop("checksum", None) == _digest(data))
    return data


def _limits(value: Any) -> Limits:
    _require(isinstance(value, dict) and value.keys() == asdict(Limits()).keys())
    for name, seconds in value.items():
        if name != "timeout" or seconds is not None:
            _require(_number(seconds) and seconds > 0)
    return Limits(**value)


def _validate_job(value: Any) -> Job:
    # Earlier v1 checkpoints predate the one-shot ACK credit marker.
    _require(isinstance(value, dict) and (value.keys() | {"credited_ack"}) == asdict(Job()).keys())
    job = Job(**value)
    _require(isinstance(job.credited_ack, str) and len(job.credited_ack) in (0, 64))
    _require(job.phase in ("delivery", "review"))
    _require(all(_number(getattr(job, key)) for key in ("delivery", "review", "host_time", "inactivity")))
    _require(job.last_progress_utc is None or _number(job.last_progress_utc))
    identity = job.session_id, job.context_id, job.agent_id
    _require(all(isinstance(field, str) for field in identity) and (all(identity) or not any(identity)))
    _require(job.phase == "delivery" or job.session_id)
    _require(isinstance(job.journal_sha256, str) and len(job.journal_sha256) in (0, 64))
    return job


def _binding(row: dict[str, Any]) -> str:
    return _digest([row[name] for name in ("round_id", "binding", "target", "policy_hash")])


def _account_directory(directory: Path, account: str) -> Path:
    _require(isinstance(account, str) and uuid.UUID(hex=account).hex == account)
    root = directory / "review-context-delivery"
    target = root / account
    _require(not root.is_symlink() and not target.is_symlink())
    return target


class LookupRanges:
    """Apply the same range accounting during delivery and journal recovery."""

    def __init__(self, root: Path, row: dict[str, Any], session: dict[str, Any],
                 ranges: dict[str, list[list[list[int]]]]):
        self.root, self.row, self.session = root, row, session
        self.read_ranges = ranges

    def _seed_lookup(self, resource: str) -> None:
        """Map acknowledged source records to the coordinates used by optional reads."""
        side, _, path = resource.partition(":")
        root, row, session = self.root, self.row, self.session
        if side not in ("base", "current"):
            offset = session["offsets"].get(resource, 0)
            metadata = session["required"].get(resource)
            pack = session["required"].get("source_pack")
            if (pack and resource.startswith("source_") and resource != "source_pack"
                    and session["offsets"].get("source_pack") == pack["bytes"]):
                # The acknowledged pack contains every standalone source record.
                metadata = session["available"][resource]
                offset = metadata["bytes"]
            if offset and metadata:
                raw = runner._review_context_read(root, metadata)
                end = self._end_position([1, 0], raw[:offset].decode("utf-8"))
                self._merge_range(resource, [1, 0], end)
            return
        for name, metadata in session["available"].items():
            if not name.startswith("source_") or metadata.get("path") != path:
                continue
            required = "source_pack" if "source_pack" in session["required"] else name
            if (required not in session["required"]
                    or session["offsets"].get(required) != session["required"][required]["bytes"]):
                return
            source = json.loads(runner._review_context_read(root, metadata))
            if source.get("windowed"):
                # Hunk numbers count splitlines() separators. The lookup API
                # counts only LF, so translate through the frozen full side.
                full = json.loads(runner._review_context_read(root, row["context_lazy"][resource]))
                lines = full["content"].splitlines(keepends=True)
                previous, position = 0, [1, 0]
                for hunk in source["hunks"]:
                    first = hunk[side + "_start"] - 1
                    last = first + len(hunk[side].splitlines())
                    start = self._end_position(position, "".join(lines[previous:first]))
                    position = self._end_position(start, "".join(lines[first:last]))
                    previous = last
                    self._merge_range(resource, start, position)
            else:
                self._merge_range(resource, [1, 0], self._end_position([1, 0], source[side + "_content"]))
            return

    @staticmethod
    def _end_position(start: list[int], text: str) -> list[int]:
        content = text.encode("utf-8")
        lines = content.count(b"\n")
        return [start[0] + lines, len(content.rsplit(b"\n", 1)[-1]) if lines else start[1] + len(content)]

    def record(self, read: dict[str, Any], chunk: dict[str, Any]) -> bool:
        """Merge intact pages in source coordinates, independent of the requested window."""
        arguments = read["arguments"]
        resource = chunk["resource_id"]
        # An unbounded repo lookup returns its JSON record, not a source slice.
        if resource.startswith("repo:") and "start_line" not in arguments:
            resource = "record:" + resource
        # Positions are [LF line, UTF-8 byte column]. A pre-upgrade cursor
        # midway through a page sequence cannot establish its source line.
        if read["offset"] and "position" not in read:
            return False
        start = read.get("position", [arguments.get("start_line", 1), 0])
        end = self._end_position(start, chunk["content"])
        read["position"] = end
        if not read["offset"]:
            self._seed_lookup(resource)
        return self._merge_range(resource, start, end)

    def _merge_range(self, resource: str, start: list[int], end: list[int]) -> bool:
        ranges = self.read_ranges.setdefault(resource, [])
        if start == end or any(left <= start and end <= right for left, right in ranges):
            return False
        # Coalesce touching ranges so replaying a union of earlier windows
        # cannot earn another reset, even after a reconnect.
        merged = []
        for left, right in sorted([*ranges, [start, end]]):
            if merged and left <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], right)
            else:
                merged.append([left, right])
        self.read_ranges[resource] = merged
        return True

def _reconcile(job: Job, saved: dict[str, Any], directory: Path, row: dict[str, Any],
               session: dict[str, Any], updated: float) -> None:
    """Credit each verified echo once, before selection and reader startup."""
    if not (saved.get("schema") == "codex_delivery.v1" and saved.get("delivered") and saved.get("host_completed")):
        return
    chunk = saved.get("chunk")
    marker = job.journal_sha256
    if saved.get("finalization_token"):
        if job.phase == "review":
            return
        job.phase = "review"
    elif chunk and saved.get("read"):
        ranges = LookupRanges(directory, row, session, saved.get("read_ranges", {}))
        if not ranges.record(saved["read"], chunk):
            return
    elif chunk and session["offsets"].get(chunk["resource_id"]) == chunk["next_offset"]:
        marker = _digest(runner._review_chunk_key(chunk))
    else:
        return
    if marker != job.credited_ack:
        job.inactivity = 0.0
        job.last_progress_utc = saved.get("delivered_utc", updated)
        job.credited_ack = marker


def _validate(record: dict[str, Any], row: dict[str, Any], directory: Path) -> dict[str, Job]:
    jobs = {}
    _require(record.get("schema") == SCHEMA and record.get("round_id") == row["round_id"])
    _require(record.get("binding") == _binding(row))
    _require(record["account"] == row["codex_budget_id"])
    _require(isinstance(record["generation"], str) and uuid.UUID(hex=record["generation"]).hex == record["generation"])
    _require(_limits(record["limits"]).mode == record["mode"])
    _require(_number(record["overall"]) and _number(record["updated_utc"]))
    _require(record["status"] in ("paused", "running"))
    _require(isinstance(record["reasons"], list) and all(isinstance(item, str) for item in record["reasons"]))
    _require(isinstance(record["jobs"], dict) and isinstance(record["extensions"], list))
    _require(record["active"] is None or record["active"] in record["jobs"])
    if record["status"] == "running":
        _require(type(record["owner"]) is int and record["owner"] > 0)
    else:
        _require(record["owner"] is None and record["active"] is None)
    for entry in record["extensions"]:
        _require(isinstance(entry, dict) and _number(entry["utc"]))
        _require(isinstance(entry["reason"], str) and entry["reason"].strip())
        _require(_limits(entry["old"]).mode == _limits(entry["new"]).mode == record["mode"])
    seal = _account_directory(directory, record["account"]) / "generation.json"
    _require(not seal.is_symlink() and seal.is_file() and runner._review_json(seal.read_text()) == {
        "generation": record["generation"], "checksum": _digest(record)})
    for key, value in record["jobs"].items():
        job = jobs[key] = _validate_job(value)
        if not job.session_id:
            continue
        sid = row.get("context_active", {}).get(key)
        session = runner._review_delivery_session(row, sid)
        if (job.session_id, job.context_id, job.agent_id) != (sid, session["context_id"], session["agent_id"]):
            # bind_review_context can commit before the driver records its new
            # identity. Only accept an actual replacement within this same job.
            old = row["context_sessions"].get(job.session_id)
            if sid != job.session_id and session["context_id"] == job.context_id and old:
                _require(old["agent_id"] == job.agent_id and old["context_id"] == job.context_id)
                for identity, member in ((job.session_id, old), (sid, session)):
                    _require(runner._review_session_key(member["ordering"], member["reviewer"],
                                                        member.get("shard", "")) == key)
                    _require(identity == runner._review_session_id(row["round_id"], member["context_id"],
                                                                  member["reviewer"], member["ordering"],
                                                                  member["agent_id"]))
                _require(session["agent_id"] != job.agent_id and not session.get("pending")
                         and set(session["offsets"]) <= {"prompt"})
                job.session_id, job.agent_id = sid, session["agent_id"]
                job.phase, job.journal_sha256, job.credited_ack = "delivery", "", ""
                continue
            # A pre-upgrade manifest will go through the existing fresh-reader path.
            manifest = row["context_manifests"][session["context_id"]]
            if manifest.get("runner_schema") == runner.REVIEW_CONTEXT_RUNNER_SCHEMA:
                raise HostError("Reviewer context changed; cannot transfer review accounting")
            continue
        journal = directory / "review-context-delivery" / sid / "codex-pending.json"
        if journal.exists():
            saved = read_journal(journal, session, sid)
            digest = _digest(saved)
            if record["status"] == "paused" and (job.journal_sha256 or saved.get("schema")):
                _require(digest == job.journal_sha256)
            job.journal_sha256 = digest
            _reconcile(job, saved, directory, row, session, record["updated_utc"])
        elif record["status"] == "paused":
            _require(not job.journal_sha256)
        else:
            # An older running generation could retire its journal before
            # persisting the cleared digest. Offsets still come from the ledger.
            job.journal_sha256 = ""
    return jobs


class Account:
    def __init__(self, control: supervisor.Driver, branch: str):
        self.control = control
        self.budget = control.budget
        self.directory = runner._review_branch_dir(branch)
        self.path = self.directory / "codex-review-budget.json"
        self.extensions: list[dict[str, Any]] = []
        self.binding = ""
        self.account = ""
        self.checksum = ""
        self.running_digest = ""
        self.restore_validated = False
        self.control.generation = uuid.uuid4().hex

    def _restore(self, record: dict[str, Any], requested: dict[str, float], reason: str | None) -> None:
        budget = self.budget
        old = record["limits"]
        new = {**old, **requested}
        if _limits(new).mode != record["mode"] or (record["mode"] == "legacy" and requested.keys() - {"timeout"}):
            raise ValueError("Cannot change the timing mode of an admitted round")
        self.extensions = record["extensions"]
        uncertain = record["status"] == "running"
        spent = record["overall"]
        if uncertain:
            # Holding this lease proves the old generation has stopped. Its
            # unknown elapsed time cannot become new credit on restart.
            active = budget.jobs.get(record["active"])
            if record["mode"] == "legacy":
                raise ValueError("Uncertain legacy review interruption. The aggregate cap cannot be extended "
                                 "with --timeout. Abandon and re-admit the review.")
            spent = max(spent, old["overall"])
            required = ["overall"]
            if active and record["mode"] == "progress":
                # Validation may have rebound the active job to a replacement
                # reader. Charge the phase that was running at the interruption.
                required += [record["jobs"][record["active"]]["phase"], "inactivity"]
                for key in required[1:]:
                    setattr(active, key, max(getattr(active, key), old[key]))
            if not reason or any(new[key] <= old[key] for key in required):
                raise ValueError("Uncertain review interruption. Reconcile with --extend-reason and larger limits for "
                                 + ", ".join(required) + ", or abandon and re-admit.")
        for name in record["reasons"]:
            key = "timeout" if name == "legacy" else name
            if key in ("host", "timeout") and new[key] == old[key]:
                raise ValueError(f"Exhausted {name} limit. Specify --extend-reason and a larger {name} limit.")
        if new != old:
            if not reason or any(old[name] is None or seconds < old[name] for name, seconds in requested.items()):
                raise ValueError("Only a recorded increase with --extend-reason can change admitted limits")
            self.extensions.append({"old": old, "new": new, "reason": reason, "utc": time.time(),
                                    "reconciles": record["generation"] if uncertain else None})
        elif reason and not any(entry["reason"] == reason and entry["new"] == new for entry in self.extensions):
            raise ValueError("An extension requires an increased absolute limit")
        budget.limits = _limits(new)
        budget.overall += spent
        # The saved limits, identity and spend are now trusted. Setup may
        # have consumed the last balance before we can seal a running record.
        self.restore_validated = True
        budget.check()
        if budget.refresh_deadline:
            budget.refresh_deadline()

    def _sealed_budget(self, row: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
        """Select the committed generation, even before its final rename."""
        directory = _account_directory(self.directory, row["codex_budget_id"])
        seal = directory / "generation.json"
        staged = directory / "pending-budget.json"
        _require(not staged.is_symlink() and not seal.is_symlink())
        if not staged.is_file() and not self.path.is_file():
            raise ValueError("Missing review budget. Restore the original checkpoint or abandon and re-admit.")
        expected = runner._review_json(seal.read_text())
        for path in (staged, self.path):
            if not path.is_file():
                continue
            try:
                record = _read(path)
            except ValueError:
                # A damaged uncommitted stage cannot supersede a sealed live file.
                if path == staged:
                    continue
                raise
            if (record.get("account") == row["codex_budget_id"] and record.get("round_id") == row["round_id"]
                    and expected == {"generation": record.get("generation"), "checksum": _digest(record)}):
                return path, record
        raise ValueError("Invalid or mismatched Codex review checkpoint. Restore the original round state.")

    def _archive_previous(self, previous: list[dict[str, Any]]) -> None:
        """Only the ledger can identify the former owner of the branch checkpoint."""
        prior = next((row for row in reversed(previous) if "codex_budget_id" in row), None)
        if prior is None and not self.path.exists():
            return
        if prior is None or not runner._review_round_terminal(prior):
            raise ValueError("Review budget belongs to a different admission")
        archive = _account_directory(self.directory, prior["codex_budget_id"])
        if not self.path.exists() and not (archive / "pending-budget.json").exists():
            return
        target = archive / self.path.name
        try:
            source, _ = self._sealed_budget(prior)
        except (ValueError, FileNotFoundError):
            # An explicitly retired round may have damaged storage. Preserve
            # unmatched bytes separately without attributing them to this round.
            if not self.path.is_file():
                return
            source = self.path
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            target = archive.parent / f"unverified-budget-{digest}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(source, target, follow_symlinks=False)
        except FileExistsError:
            if target.is_symlink() or not target.samefile(source):
                raise ValueError("Refusing to overwrite an existing archived review budget") from None

    @runner._review_transaction
    def begin(self, requested: dict[str, float], reason: str | None, *, branch: str) -> dict[str, Any]:
        ledger = runner._read_review_ledger(self.directory)
        rounds = ledger["convergence"]["rounds"]
        row = rounds[-1]
        if row["round_id"] != self.control.round_id or runner._review_round_terminal(row):
            raise ValueError("Review round is terminal or no longer active")
        self.binding = _binding(row)
        _require(not self.path.is_symlink())
        if "codex_budget_id" in row:
            self.account = row["codex_budget_id"]
            source, record = self._sealed_budget(row)
            self.budget.jobs = _validate(record, row, self.directory)
            runner._require_review_delivery_current(row, branch)
            if source != self.path:
                source.replace(self.path)
            self.checksum = _digest(record)
            self._restore(record, requested, reason)
        else:
            if reason:
                raise ValueError("No previous budget to extend for this review")
            runner._require_review_delivery_current(row, branch)
            _require(not self.path.exists() or self.path.is_file())
            self._archive_previous(rounds[:-1])
            self.account = uuid.uuid4().hex
            row["codex_budget_id"] = self.account
            # No reader may start before both the initial sealed checkpoint
            # and the ledger reference exist. An unreferenced stage is inert.
            self.save(paused=True, admission=ledger)
        self.save()
        return {"status": "success"}

    def fence(self, ledger: dict[str, Any]) -> None:
        """Called inside the ledger write transaction, before publication."""
        row = ledger["convergence"]["rounds"][-1]
        if (row["round_id"] != self.control.round_id or row.get("codex_budget_id") != self.account
                or runner._review_round_terminal(row)):
            raise ValueError("Review generation is no longer active")
        self.check_current()
        self.budget.check()

    def check_current(self) -> None:
        if self.checksum:
            seal = runner._review_json(self.seal.read_text())
            if (seal["checksum"] != self.checksum or _digest(_read(self.path)) != self.checksum):
                raise ValueError("Review checkpoint changed during collection")

    @property
    def seal(self) -> Path:
        return _account_directory(self.directory, self.account) / "generation.json"

    def save(self, *, paused: bool = False, reasons: tuple[str, ...] = (),
             admission: dict[str, Any] | None = None) -> None:
        self.check_current()
        budget = self.budget
        budget.remaining()
        record = {"schema": SCHEMA, "round_id": self.control.round_id, "account": self.account,
                  "binding": self.binding, "generation": self.control.generation,
                  "owner": None if paused else os.getpid(), "status": "paused" if paused else "running",
                  "active": None if paused else budget.key, "mode": budget.limits.mode,
                  "limits": asdict(budget.limits), "overall": budget.overall, "updated_utc": time.time(),
                  "jobs": {key: asdict(job) for key, job in budget.jobs.items()},
                  "extensions": self.extensions, "reasons": list(reasons)}
        digest = _digest(record)
        staged = self.seal.with_name("pending-budget.json")
        runner._write_json_file(staged, {**record, "checksum": digest})
        if not paused:
            self.running_digest = digest
        runner._write_json_file(self.seal, {"generation": self.control.generation, "checksum": digest})
        if admission is not None:
            runner._write_json_file(self.directory / "review-verdict-ledger.json", admission)
        staged.replace(self.path)
        self.checksum = digest

    def transition(self) -> None:
        with supervisor.work(self.budget, "checkpoint"):
            self.save()

    def _running_committed(self) -> bool:
        """Finish a sealed rename interrupted by our own timer, under the lease."""
        if not self.running_digest:
            return False
        if self.checksum == self.running_digest:
            return True
        seal = runner._review_json(self.seal.read_text())
        if seal != {"generation": self.control.generation, "checksum": self.running_digest}:
            return False
        staged = self.seal.with_name("pending-budget.json")
        if staged.exists():
            _require(_digest(_read(self.path)) == self.checksum)
            _require(not staged.is_symlink() and _digest(_read(staged)) == self.running_digest)
            staged.replace(self.path)
        self.checksum = self.running_digest
        return True

    def _finish_journal(self) -> None:
        """A timer can interrupt the atomic rename before the in-memory digest changes."""
        if self.control.pending_journal is None:
            return
        path, job, proposed = self.control.pending_journal
        current = _digest(_journal_record(path)) if path.exists() else ""
        _require(current in (job.journal_sha256, proposed))
        job.journal_sha256 = current
        self.control.pending_journal = None

    @contextmanager
    def active(self, branch: str, requested: dict[str, float], reason: str | None) -> Iterator[None]:
        restored = False
        timeout = None
        try:
            with supervisor.work(self.budget, "restore"):
                result = self.begin(requested, reason, branch=branch)
                if result["status"] != "success":
                    raise HostError(result["message"])
            restored = True
            self.budget.on_transition = self.transition
            token = runner._review_publish_guard.set(self.fence)
            try:
                yield
            finally:
                runner._review_publish_guard.reset(token)
                self.budget.on_transition = None
        except BudgetExpired as exc:
            timeout = exc
            raise
        finally:
            if self.control.cleanup == "complete" and (restored or timeout is not None):
                try:
                    with self.control.final_accounting():
                        if self._running_committed() or restored or self.restore_validated:
                            self._finish_journal()
                            reported = self.control.report.reasons if self.control.report else ()
                            reasons = timeout.reasons if timeout else ()
                            self.save(paused=True, reasons=tuple(dict.fromkeys((*reported, *reasons))))
                except (BudgetExpired, OSError, ValueError):
                    self.control.cleanup = "blocked"
                    if timeout is None:
                        raise
                    timeout.cleanup = "blocked"


def save_journal(path: Path, state: dict[str, Any], fields: dict[str, Any], job: Job | None = None) -> str:
    record = {**fields, "schema": "codex_delivery.v1",
              **{name: state[name] for name in ("session_id", "context_id", "agent_id")}}
    digest = _digest(record)
    control = supervisor.current()
    if control and job:
        control.pending_journal = path, job, digest
    runner._write_json_file(path, {**record, "checksum": digest})
    if job:
        job.journal_sha256 = digest
        if control:
            control.pending_journal = None
    return digest


def _position(value: Any) -> bool:
    return (isinstance(value, list) and len(value) == 2 and type(value[0]) is int and value[0] > 0
            and type(value[1]) is int and value[1] >= 0)


def _journal_record(path: Path) -> dict[str, Any]:
    """Recognize the same cursor formats during resume and interrupted journal replacement."""
    data = runner._review_json(path.read_text(encoding="utf-8"))
    if "schema" in data or "checksum" in data:
        _require(data.pop("checksum", None) == _digest(data) and data.get("schema") == "codex_delivery.v1")
    else:
        # Legacy cursors are replayable. Unconfirmed bytes confer no credit.
        _require("read" in data or "chunk" in data)
    return data


def read_journal(path: Path, session: dict[str, Any], sid: str) -> dict[str, Any]:
    """Recover optional cursors. Required progress always comes from the ledger."""
    data = _journal_record(path)
    if "schema" in data:
        _require(data.get("session_id") == sid and data.get("agent_id") == session["agent_id"]
                 and data.get("context_id") == session["context_id"])
    _require("delivered_utc" not in data or _number(data["delivered_utc"]))
    cursor = data.get("read")
    if cursor is not None:
        _require(isinstance(cursor, dict) and isinstance(cursor.get("arguments"), dict))
        args = cursor["arguments"]
        _require(isinstance(args.get("resource_id"), str) and args["resource_id"])
        _require(set(args) in ({"resource_id"}, {"resource_id", "start_line", "end_line"}))
        if "start_line" in args:
            _require(type(args["start_line"]) is int and type(args["end_line"]) is int
                     and 1 <= args["start_line"] <= args["end_line"])
        _require(type(cursor.get("offset")) is int and cursor["offset"] >= 0)
        _require(type(cursor.get("limit")) is int and 4 <= cursor["limit"] <= 65536)
        _require("position" not in cursor or _position(cursor["position"]))
    ranges = data.get("read_ranges", {})
    _require(isinstance(ranges, dict))
    for intervals in ranges.values():
        _require(isinstance(intervals, list))
        previous = None
        for interval in intervals:
            _require(isinstance(interval, list) and len(interval) == 2 and all(map(_position, interval)))
            start, end = interval
            _require(start < end and (previous is None or previous < start))
            previous = end
    chunk = data.get("chunk")
    if "finalization_token" in data and data.get("schema"):
        state = runner._review_delivery_state(sid, session)
        _require(cursor is None and chunk is None and state["status"] == "context_ready"
                 and data["finalization_token"] == state["finalization_token"]
                 and type(data.get("host_completed")) is bool and type(data.get("delivered", False)) is bool)
        if data.get("delivered"):
            _require(data["host_completed"] and "delivered_utc" in data)
            echo = runner._review_json(data["text"])
            _require(all(echo.get(key) == state[key] for key in
                         ("session_id", "agent_id", "context_id", "status", "finalization_token")))
    if chunk is not None:
        _require(isinstance(chunk, dict) and isinstance(chunk.get("content"), str))
        _require(type(data.get("host_completed")) is bool and type(data.get("delivered", False)) is bool)
        if cursor is not None:
            length = len(chunk["content"].encode("utf-8"))
            _require(chunk.get("resource_id") == cursor["arguments"]["resource_id"]
                     and type(chunk.get("eof")) is bool and type(chunk.get("next_offset")) is int
                     and chunk["next_offset"] == cursor["offset"] + length
                     and length <= cursor["limit"] and (length or chunk["eof"]))
            if data.get("schema") and data.get("delivered"):
                _require(data["host_completed"] and "delivered_utc" in data)
                echo = runner._review_json(data["text"])
                _require(echo.get("delivery_id") == data["call_id"] and all(
                    echo.get(name) == chunk[name] for name in ("status", "resource_id", "content", "eof")))
        else:
            _require(chunk["session_id"] == sid and chunk["context_id"] == session["context_id"])
            resource = chunk["resource_id"]
            content = chunk["content"].encode("utf-8")
            metadata = session["required"][resource]
            _require(type(chunk["offset"]) is int and type(chunk["next_offset"]) is int
                     and 0 <= chunk["offset"] < chunk["next_offset"] <= metadata["bytes"]
                     and chunk["next_offset"] - chunk["offset"] == len(content)
                     and chunk["sha256"] == metadata["sha256"]
                     and chunk["chunk_sha256"] == hashlib.sha256(content).hexdigest())
            pending = session.get("pending")
            offset = session["offsets"].get(resource, 0)
            expected = runner._review_chunk_key(chunk)
            if (data.get("schema") == "codex_delivery.v1" and isinstance(pending, dict)
                    and type(pending.get("next_offset")) is int
                    and offset == chunk["offset"] < pending["next_offset"] < chunk["next_offset"]):
                # The ledger may already have published a shorter UTF-8 retry.
                # Verify the exact prefix. Delivery will replay the ledger range.
                end = pending["next_offset"]
                prefix = content[:end - offset]
                prefix.decode("utf-8")
                expected.update(next_offset=end, chunk_sha256=hashlib.sha256(prefix).hexdigest(), eof=False)
            _require((offset == chunk["offset"] and pending == expected)
                     or offset >= chunk["next_offset"])
    return data
