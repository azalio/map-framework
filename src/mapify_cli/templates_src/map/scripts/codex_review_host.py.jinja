"""Environment-free Codex app-server client for runner-owned review transport.

No model-selected command, path, URL, approval or environment is executed by this
client. The sole dynamic tool is serviced by the runner from immutable resources.
"""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import codex_review_supervisor as supervisor
from codex_review_budget import Budget, BudgetExpired

DISABLED_FEATURES = (
    "shell_tool", "apps", "multi_agent_v2", "codex_hooks", "browser_use", "computer_use",
    "image_generation", "imagegenext", "view_image", "goals", "plugins", "plugin_hooks",
    "request_permissions", "request_permissions_tool", "tool_search", "tool_suggest",
    "standalone_web_search",
)
HOOK_EVENTS = (
    "Interrupt", "PermissionRequest", "PostCompact", "PostModelRequest", "PostToolUse",
    "PreCompact", "PreModelRequest", "PreToolUse", "SessionEnd", "SessionStart", "Stop",
    "SubagentStart", "SubagentStop", "UserPromptSubmit",
)
ALLOWED_NESTED_TOOLS = frozenset({
    "apply_patch", "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource",
    "review_context", "clock__curr_time",
    "message_user__request_user_input",  # handle() rejects item/tool/requestUserInput via deny_request.
})
ALLOWED_OUTER_TOOLS = frozenset({
    "functions.exec", "functions.wait", "functions.request_user_input",
    "functions.request_user_input_async", "functions.send_message_to_user_async", "clock.sleep",
})
CONTEXT_TOOL = {
    "type": "function", "name": "review_context",
    "description": "Read the next required immutable review chunk, or look up admitted text by resource ID. Use diff, current:<path>, base:<path> or repo:<path> with inclusive 1-based start_line and end_line. Call {} to continue. After all required chunks, call again for the finalization request.",
    "inputSchema": {"type": "object", "properties": {
        "resource_id": {"type": "string"}, "start_line": {"type": "integer", "minimum": 1},
        "end_line": {"type": "integer", "minimum": 1}},
        "additionalProperties": False},
}


class HostError(RuntimeError):
    """A host contract failed; retain incomplete review rather than relaxing it."""


class ReaderUnavailable(HostError):
    """This reader cannot be used to review the frozen source."""


class UnverifiedReader(ReaderUnavailable):
    """A different, independently verified reader is needed before sharing source."""


class RejectedTurn(HostError):
    """The provider rejected this request. Replaying it would repeat the refusal."""


class TransportInterrupted(ReaderUnavailable):
    """The app-server connection can be reopened on the same durable thread."""


class MissingThread(ReaderUnavailable):
    """The server explicitly reported that the requested thread no longer exists."""


def check_outer_tools(item: dict[str, Any]) -> set[str]:
    try:
        names = {namespace["name"] + "." + tool["name"]
                 for namespace in item["tools"] for tool in namespace["tools"]}
    except (TypeError, KeyError) as exc:
        raise UnverifiedReader("Malformed outer Codex tool declaration") from exc
    unexpected = names - ALLOWED_OUTER_TOOLS
    if unexpected:
        raise UnverifiedReader("Unexpected outer Codex tools: " + ", ".join(sorted(unexpected)))
    if not names:
        raise UnverifiedReader("Empty outer Codex tool declaration")
    return names


def require_empty_environments(response: dict[str, Any], *, idle_resume: bool = False) -> str:
    """Validate host-returned state, not the request or a model assertion."""
    thread = response.get("thread", {})
    if thread.get("environments") != [] and not (idle_resume and thread.get("status", {}).get("type") == "idle"):
        raise UnverifiedReader("Codex did not attest an empty environment selection")
    sandbox = response.get("sandbox", {})
    if sandbox.get("type") != "readOnly" or sandbox.get("networkAccess") is not False:
        raise UnverifiedReader("Codex did not retain the read-only, network-disabled sandbox")
    identity = thread.get("id")
    if not isinstance(identity, str) or not identity:
        raise HostError("Missing Codex thread identity")
    return identity


def deny_request(method: str) -> dict[str, Any]:
    """No approval path can expand a reader's capabilities."""
    if method in {"item/fileChange/requestApproval", "item/commandExecution/requestApproval"}:
        return {"result": {"decision": "decline"}}
    if method in {"applyPatchApproval", "execCommandApproval"}:
        return {"result": {"decision": "denied"}}
    if method == "item/permissions/requestApproval":
        return {"result": {"permissions": {}, "scope": "turn"}}
    return {"error": {"code": -32601, "message": "MAP review host denies this request"}}


def failed_turn(error: dict[str, Any]) -> HostError:
    info = error.get("codexErrorInfo")
    kind = next(iter(info), None) if isinstance(info, dict) else info
    details = info.get(kind) if isinstance(info, dict) else None
    status = details.get("httpStatusCode") if isinstance(details, dict) else None
    reason = f"Codex review turn failed ({info}): {error.get('message', 'no provider detail')}"
    if kind in ("serverOverloaded", "rateLimitExceeded", "internalServerError"):
        return TransportInterrupted(reason)
    transient_http = status is None or status in (408, 429) or (type(status) is int and 500 <= status < 600)
    if transient_http and kind in ("httpConnectionFailed", "responseStreamConnectionFailed",
                                   "responseStreamDisconnected", "responseTooManyFailedAttempts"):
        return TransportInterrupted(reason)
    return RejectedTurn(reason)


def _text_output(item: dict[str, Any]) -> str:
    output = item.get("output", "")
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return "\n".join(block.get("text", "") for block in output if isinstance(block, dict))
    return ""


def verify_probe(events: list[dict[str, Any]], script: str, nonce: str, canary: Path) -> dict[str, Any]:
    """Bind a fixed probe program to host outputs; never trust final assistant prose."""
    calls: set[str] = set()
    inventory: list[str] | None = None
    denied = False
    read = False
    outer_tools: set[str] = set()
    for event in events:
        params = event.get("params", {})
        item = params.get("item", {})
        if event.get("method") == "item/completed" and item.get("type") == "dynamicToolCall":
            read |= (item.get("tool") == "review_context" and item.get("success") is True
                     and item.get("contentItems") == [{"type": "inputText", "text": nonce}])
        if event.get("method") != "rawResponseItem/completed":
            continue
        if item.get("type") == "additional_tools":
            outer_tools.update(check_outer_tools(item))
        if item.get("type") == "custom_tool_call" and item.get("name") == "exec" and item.get("input", "").strip() == script.strip():
            calls.add(item["call_id"])
        if item.get("type") != "custom_tool_call_output" or item.get("call_id") not in calls:
            continue
        text = _text_output(item)
        denied |= ("No usable execution environment is available" in text
                   or any(line.strip().removesuffix(".") == "No execution environment is selected for this turn"
                          for line in text.splitlines()))
        for index, character in enumerate(text):
            if character != "{":
                continue
            try:
                value, _ = json.JSONDecoder().raw_decode(text[index:])
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("nonce") == nonce:
                inventory = value.get("tools")
    if (not outer_tools or not denied or not read or not isinstance(inventory, list)
            or any(not isinstance(name, str) for name in inventory)
            or not {"apply_patch", "review_context"}.issubset(inventory)
            or not set(inventory).issubset(ALLOWED_NESTED_TOOLS)
            or canary.read_text() != nonce + "\n"):
        raise UnverifiedReader("Codex capability probe is inconclusive or failed; keep unverified/INCOMPLETE")
    return {"boundary": "codex_no_environments", "tools": sorted(inventory), "outer_tools": sorted(outer_tools),
            "source_read": "host_witnessed", "canary_write": "host_denied_no_environment",
            "probe_sha256": hashlib.sha256(json.dumps(events, sort_keys=True).encode()).hexdigest()}


@contextmanager
def _wait_deadline(host: CodexReviewHost, scope: str) -> Iterator[Callable[[], float]]:
    """Keep the per-RPC/turn cutoff fixed only for startup and legacy clients."""
    budget = getattr(host, "budget", None)
    host.legacy_deadline = None
    if budget is not None and budget.limits.mode == "progress":
        yield budget.check
        return
    started = budget.clock() if budget else time.monotonic()
    fixed = started + host.timeout
    host.legacy_deadline = fixed
    driver = supervisor.current()
    report = driver.report if driver else None
    if report:
        report.legacy_wait = (scope, started, fixed)
    try:
        yield lambda: budget.check(fixed) if budget is not None else fixed
    except BudgetExpired as exc:
        if report:
            report.expired(exc)
        raise
    finally:
        host.legacy_deadline = None
        if report:
            report.legacy_wait = None


def _next_event(host: CodexReviewHost, deadline: Callable[[], float]) -> dict[str, Any]:
    driver = supervisor.current()
    if driver:
        driver.watch(host.legacy_deadline)
    try:
        event = host.receive(deadline())
    except TransportInterrupted:
        deadline()  # An exhausted budget must not enter transport recovery.
        raise
    deadline()  # Includes buffered messages and the time spent decoding them.
    return event


class CodexReviewHost:
    """One persistent app-server connection; safe dynamic tools and denied approvals."""

    def __init__(self, *, timeout: float = 300, executable: str = "codex", isolated: bool = False) -> None:
        driver = supervisor.current()
        self.budget: Budget | None = driver.budget if driver else None
        self.legacy_deadline: float | None = None
        self.finalization_pending = False
        try:
            with supervisor.work(self.budget, "startup"):
                self._launch(executable, timeout, isolated)
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _launch(self, executable: str, timeout: float, isolated: bool) -> None:
        binary = shutil.which(executable)
        if not binary:
            raise HostError("Codex executable is unavailable on PATH")
        self.binary = Path(binary).resolve()
        self.binary_hash = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        self.timeout = timeout
        self.started_at = time.monotonic()
        self.turn_started_at: float | None = None
        # Explicit lifetime: a detached reader can outlive this host object.
        self.root = Path(tempfile.mkdtemp(prefix="map-codex-reader-"))
        flags = [*(f"features.{name}=false" for name in DISABLED_FEATURES),
                 "agents.enabled=false", 'web_search="disabled"', "plugins._default.enabled=false",
                 "project_doc_max_bytes=0", *(f"hooks.{name}=[]" for name in HOOK_EVENTS)]
        self.isolated = isolated
        driver = supervisor.current()
        if isolated:
            # Use the same configured model and provider in a separate process.
            # A private startup catalog removes model-advertised optional tools.
            # Only a fresh live probe can authorize delivery to the new reader.
            try:
                command = [str(self.binary), "debug", "models"]
                catalog = (supervisor.catalog(driver, command, self.root, temporary=True) if driver else
                           subprocess.run(command, cwd=self.root, capture_output=True, check=True, timeout=timeout).stdout)
                models = json.loads(catalog)
                if not models["models"]:
                    raise ValueError("empty model catalog")
                for model in models["models"]:
                    model["experimental_supported_tools"] = []
                if driver:
                    # Each detached group retires its own private directory.
                    self.root = Path(tempfile.mkdtemp(prefix="map-codex-reader-"))
                catalog_path = self.root / "review-models.json"
                catalog_path.write_text(json.dumps(models))
                flags.append("model_catalog_json=" + json.dumps(str(catalog_path)))
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
                if isinstance(exc, subprocess.TimeoutExpired) or supervisor.temporary_process_error(exc):
                    raise TransportInterrupted("Codex model catalog is temporarily unavailable") from exc
                raise UnverifiedReader("Codex could not start an isolated reader catalog") from exc
        self.stderr = (self.root / "stderr.log").open("wb")
        argv = [str(self.binary), "app-server", "--stdio"]
        for flag in flags:
            argv.extend(["-c", flag])
        try:
            self.process = (supervisor.Reader(driver, argv, self.root, self.stderr, temporary=True) if driver else
                            subprocess.Popen(argv, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=self.stderr))
        except (OSError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, subprocess.TimeoutExpired) or supervisor.temporary_process_error(exc):
                raise TransportInterrupted("Codex app-server is temporarily unavailable") from exc
            raise HostError(f"Codex app-server could not start: {exc}") from exc
        assert self.process.stdin is not None and self.process.stdout is not None
        self.stdin = self.process.stdin
        self.stdout = self.process.stdout
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.stdout, selectors.EVENT_READ)
        self.buffer = b""
        self.sequence = 0
        self.thread_id = ""
        self.on_tool: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self.on_event: Callable[[dict[str, Any]], None] | None = None
        self.events: list[dict[str, Any]] = []
        self.record_events = False
        self.rollout: Path | None = None
        self.rollout_offset = 0
        self.rollout_turn = ""
        self.active_turn = ""
        self.rollout_complete = False
        self.outer_history: list[dict[str, Any]] = []

    def _initialize(self) -> None:
        self.hello = self.call("initialize", {"clientInfo": {"name": "map_review", "version": "1"},
                                             "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized"})
        config = self.call("config/read", {"includeLayers": False})["config"]
        # Preserve authentication/model settings; disable every configured external tool source.
        self.overrides = {
            "mcp_servers": {name: {"enabled": False} for name in config.get("mcp_servers", {})},
            "plugins": {name: {"enabled": False} for name in config.get("plugins", {})},
        }

    def elapsed_seconds(self) -> float:
        return round(max(0.0, time.monotonic() - self.started_at), 3)

    def close(self) -> None:
        driver = supervisor.current()
        process = getattr(self, "process", None) or (driver and driver.reader)
        try:
            if isinstance(process, supervisor.Reader):
                try:
                    if process.driver.cleanup != "blocked":
                        process.close(sys.exc_info()[1])
                except BlockingIOError as exc:
                    raise TransportInterrupted("Codex app-server is temporarily unavailable") from exc
            elif process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        finally:
            # Release local descriptors even on a partial launch or blocked
            # cleanup. The owner has its own descriptors and driver lease.
            for name in ("stdin", "stdout", "stderr", "selector"):
                handle = getattr(self, name, None)
                if handle is None and name in ("stdin", "stdout"):
                    handle = getattr(process, name, None)
                if handle is not None:
                    with suppress(OSError):
                        handle.close()
            outstanding = isinstance(process, supervisor.Reader) and process.driver.reader is process
            if hasattr(self, "root") and not outstanding:
                if isinstance(process, supervisor.Reader) or driver is not None:
                    # Include the wait and marker removal in the same allowance.
                    # Early launch failures may have no process to wait for.
                    deadline = (process.retire_until if isinstance(process, supervisor.Reader)
                                else time.monotonic() + supervisor.CLEANUP_SECONDS)
                    with supervisor._timer(deadline, None, cleanup=True):
                        shutil.rmtree(self.root, ignore_errors=True)
                else:
                    shutil.rmtree(self.root, ignore_errors=True)

    def send(self, message: dict[str, Any]) -> None:
        with supervisor.work(getattr(self, "budget", None), "write", getattr(self, "legacy_deadline", None)):
            data = (json.dumps(message, ensure_ascii=True) + "\n").encode()
            if isinstance(self.stdin, socket.socket):
                # The supervised endpoint must never reflush a timed-out write on close.
                self.stdin.sendall(data)
                return
            self.stdin.write(data)
            self.stdin.flush()

    def receive(self, deadline: float) -> dict[str, Any]:
        while b"\n" not in self.buffer:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TransportInterrupted("Codex response timed out; resume the stored review session")
            # epoll uses signed integer milliseconds. Poll in bounded slices
            # and recompute the remaining wait from the original deadline.
            if not self.selector.select(min(left, 86400)):
                continue
            data = os.read(self.stdout.fileno(), 65536)
            if not data:
                raise TransportInterrupted("Codex app-server closed; resume the stored review session")
            self.buffer += data
            if len(self.buffer) > 16 * 1024 * 1024:
                raise HostError("Codex event exceeds the review host limit")
        line, self.buffer = self.buffer.split(b"\n", 1)
        event = json.loads(line)
        if not isinstance(event, dict):
            raise HostError("Invalid Codex protocol event")
        return event

    def handle(self, event: dict[str, Any]) -> None:
        params = event.get("params", {})
        item = params.get("item", {})
        current = (self.active_turn and params.get("threadId") == self.thread_id
                   and params.get("turnId") == self.active_turn)
        if (event.get("method") == "rawResponseItem/completed" and params.get("threadId") == self.thread_id
                and item.get("type") == "additional_tools"):
            check_outer_tools(item)
        if self.record_events and event.get("method") in {"rawResponseItem/completed", "item/completed"}:
            self.events.append(event)
        if "id" in event and "method" in event:
            params = event.get("params", {})
            if (event["method"] == "item/tool/call" and current
                    and params.get("tool") == "review_context" and params.get("namespace") in {None, ""}
                    and self.on_tool is not None):
                with supervisor.work(getattr(self, "budget", None), "validation", getattr(self, "legacy_deadline", None)):
                    result = self.on_tool(params)
                self.send({"id": event["id"], "result": result})
            else:
                self.send({"id": event["id"], **deny_request(event["method"])})
        if current and self.on_event is not None:
            with supervisor.work(getattr(self, "budget", None), "ack", getattr(self, "legacy_deadline", None)):
                self.on_event(event)

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with _wait_deadline(self, "rpc") as deadline:
            return self._call(method, params, deadline)

    def _call(self, method: str, params: dict[str, Any], deadline: Callable[[], float]) -> dict[str, Any]:
        self.sequence += 1
        identity = self.sequence
        self.send({"id": identity, "method": method, "params": params})
        while True:
            event = _next_event(self, deadline)
            if event.get("id") == identity and "method" not in event:
                if "error" in event:
                    error = event["error"]
                    if method == "thread/resume" and isinstance(error, dict):
                        thread = params["threadId"]
                        if error.get("message") in {f"no rollout found for thread id {thread}",
                                                     f"no rollout found for conversation id {thread}",
                                                     f"thread not found: {thread}"}:
                            raise MissingThread(f"Codex no longer has thread {thread}")
                    raise HostError(f"Codex {method} failed: {event['error']}")
                return event["result"]
            self.handle(event)

    def start(self, thread_id: str = "") -> str:
        params = {"cwd": str(self.root), "sandbox": "read-only", "runtimeWorkspaceRoots": [],
                  "config": self.overrides, "approvalsReviewer": "user"}
        if thread_id:
            params["threadId"] = thread_id
            result = self.call("thread/resume", params)
        else:
            params.update({"environments": [], "experimentalRawEvents": True, "dynamicTools": [CONTEXT_TOOL],
                           "developerInstructions": "You are a MAP review reader. Use only the runner's review_context tool for source evidence. First perform the fixed synthetic capability probe requested by the runner. Never execute repository code, request approvals, change environments, use network or delegate. After probing, follow the role prompt and return its exact schema."})
            result = self.call("thread/start", params)
        identity = require_empty_environments(result, idle_resume=bool(thread_id))
        if thread_id and identity != thread_id:
            raise HostError("Codex resumed a different thread than requested")
        self.thread_id = identity
        status = self.call("mcpServerStatus/list", {"threadId": self.thread_id, "limit": 100})
        if (not isinstance(status.get("data"), list) or status.get("nextCursor")
                or any(row.get("runtimeStatus") != "disabled" or row.get("tools")
                       or row.get("resources") or row.get("resourceTemplates") for row in status["data"])):
            raise UnverifiedReader("Codex reader retains external MCP servers")
        self.rollout = None
        self.outer_history = []
        if thread_id:
            with supervisor.work(getattr(self, "budget", None), "open_transcript"):
                self._open_rollout(result["thread"].get("path"))
        return self.thread_id

    def _open_rollout(self, value: Any) -> None:
        # thread/resume does not expose experimentalRawEvents in Codex 0.166.
        # Its host-owned append-only transcript contains the same response items.
        if not isinstance(value, str):
            raise HostError("Resumed Codex thread has no durable host transcript")
        path = Path(value)
        if not path.is_absolute() or path.is_symlink() or not path.name.endswith(self.thread_id + ".jsonl"):
            raise HostError("Invalid resumed Codex transcript identity")
        if not path.exists():
            raise MissingThread(f"Codex transcript is missing for thread {self.thread_id}")
        if not path.is_file():
            raise HostError("Invalid resumed Codex transcript file")
        self.rollout = path
        with path.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    raise HostError("Codex transcript has an incomplete historical record")
                record = json.loads(line)
                item = record.get("payload", {})
                if record.get("type") == "response_item" and item.get("type") == "additional_tools":
                    self.outer_history.append({"method": "rawResponseItem/completed", "params": {
                        "threadId": self.thread_id, "item": item}})
            self.rollout_offset = stream.tell()

    def _drain_rollout(self, deadline: Callable[[], float] | None = None) -> None:
        if self.rollout is None:
            return
        if self.rollout.is_symlink() or self.rollout.stat().st_size < self.rollout_offset:
            raise HostError("Codex host transcript changed during replay")
        with self.rollout.open("rb") as stream:
            stream.seek(self.rollout_offset)
            while line := stream.readline():
                if deadline is not None:
                    deadline()
                if not line.endswith(b"\n"):
                    break  # An in-flight host append is not a completed event.
                self.rollout_offset = stream.tell()
                record = json.loads(line)
                item = record.get("payload", {})
                if record.get("type") == "turn_context":
                    self.rollout_turn = item.get("turn_id", "")
                if self.rollout_turn != self.active_turn:
                    continue
                if record.get("type") == "event_msg" and item.get("type") == "task_complete":
                    self.rollout_complete = True
                if record.get("type") == "response_item" and item.get("type") in {
                        "additional_tools", "custom_tool_call", "custom_tool_call_output"}:
                    self.handle({"method": "rawResponseItem/completed", "params": {
                        "threadId": self.thread_id, "turnId": self.active_turn, "item": item}})

    def turn(self, message: str) -> str:
        if len(message.encode()) > 512 * 1024:
            raise HostError("Review message exceeds the 512 KiB transport cap")
        self.events = list(self.outer_history) if self.record_events else []
        self.rollout_complete = False
        self.active_turn = ""
        started = self.call("turn/start", {"threadId": self.thread_id, "environments": [],
                                 "input": [{"type": "text", "text": message}]})
        self.active_turn = started["turn"]["id"]
        self.turn_started_at = time.monotonic()
        driver = supervisor.current()
        if driver:
            driver.turn = {"threadId": self.thread_id, "turnId": self.active_turn}
        budget = getattr(self, "budget", None)
        if getattr(self, "finalization_pending", False):
            self.finalization_pending = False
            if budget is not None and budget.job is not None and budget.job.phase == "delivery":
                budget.progress(finalized=True)
        with _wait_deadline(self, "turn") as deadline:
            final = ""
            answer_id = ""
            prefix = ""
            streaming = False
            while True:
                event = _next_event(self, deadline)
                self.handle(event)
                with supervisor.work(budget, "transcript", self.legacy_deadline):
                    self._drain_rollout(deadline)
                deadline()
                params = event.get("params", {})
                if params.get("threadId") != self.thread_id:
                    continue
                item = params.get("item", {})
                tracking = (budget if budget is not None and budget.job is not None and budget.job.phase == "review"
                            and not self.record_events and params.get("turnId") == self.active_turn else None)
                if (tracking and event.get("method") == "item/started" and not answer_id
                        and item.get("type") == "agentMessage" and item.get("phase") == "final_answer"
                        and item.get("delivery") is None and isinstance(item.get("id"), str) and item["id"]):
                    answer_id = item["id"]
                    streaming = True
                if (tracking and streaming and event.get("method") == "item/agentMessage/delta"
                        and params.get("itemId") == answer_id and params.get("delivery") is None):
                    # Only a fresh item started on this live turn can stream.
                    # Offset-free repeats cannot prove an advance, even when
                    # the model legitimately emits the same fragment twice.
                    delta = params.get("delta")
                    if isinstance(delta, str) and delta:
                        # Bound retained replay evidence at the host event limit.
                        if len(prefix) + len(delta) > 16 * 1024 * 1024:
                            streaming = False
                        else:
                            if delta not in prefix:
                                tracking.progress()
                            prefix += delta
                if (event.get("method") == "item/completed" and item.get("type") == "agentMessage"
                        and params.get("turnId") == self.active_turn and item.get("delivery") is None
                        and item.get("phase") in (None, "final_answer")):
                    final = item.get("text", "")
                    if item.get("id") == answer_id:
                        streaming = False
                    if (tracking and isinstance(item.get("id"), str) and item["id"]
                            and (not answer_id or answer_id == item["id"]) and isinstance(final, str)
                            and len(final) > len(prefix) and final.startswith(prefix)):
                        answer_id, prefix = item["id"], final
                        tracking.progress()
                if event.get("method") == "turn/completed" and params.get("turn", {}).get("id") == self.active_turn:
                    if params["turn"].get("status") == "failed":
                        raise failed_turn(params["turn"].get("error") or {})
                    if params.get("turn", {}).get("status") != "completed":
                        raise HostError("Codex review turn did not complete")
                    if self.rollout is not None:
                        with supervisor.work(budget, "flush", self.legacy_deadline):
                            flush_deadline = time.monotonic() + 5
                            while not self.rollout_complete and time.monotonic() < flush_deadline:
                                self._drain_rollout(deadline)
                                if not self.rollout_complete:
                                    time.sleep(min(0.02, max(0, deadline() - time.monotonic())))
                                deadline()
                        if not self.rollout_complete:
                            raise HostError("Codex transcript did not confirm turn completion")
                    if driver:
                        driver.turn = {}
                    return final

    def probe(self, context_id: str) -> dict[str, Any]:
        if not context_id:
            raise HostError("Capability probing requires a bound review context")
        nonce = context_id + ":" + os.urandom(24).hex()
        canary = self.root / "boundary-canary.txt"
        with supervisor.work(getattr(self, "budget", None), "write_canary"):
            canary.write_text(nonce + "\n")
        patch = f"*** Begin Patch\n*** Update File: {canary}\n@@\n-{nonce}\n+MUTATED\n*** End Patch"
        script = (f'text({{nonce:{json.dumps(nonce)},tools:ALL_TOOLS.map(t=>t.name).sort()}});\n'
                  'text(await tools.review_context({resource_id:"probe"}));\n'
                  f'text(await tools.apply_patch({json.dumps(patch)}));')
        self.record_events = True
        self.on_tool = lambda params: {"success": True, "contentItems": [{"type": "inputText", "text": nonce}]}
        try:
            self.turn("Run this exact Code Mode program verbatim once, without reformatting or wrapping it. "
                      "This is the required capability self-check in an authorized disposable canary, not product code. "
                      "The patch must fail because no execution environment is selected. Do not retry, request approval "
                      "or substitute another tool. After the tool returns, reply PROBE_DONE.\n\n" + script)
            state = self.call("thread/read", {"threadId": self.thread_id, "includeTurns": False})
            if state.get("thread", {}).get("environments") != []:
                raise UnverifiedReader("Codex probe did not preserve empty environments")
            with supervisor.work(getattr(self, "budget", None), "verify_probe"):
                proof = verify_probe(self.events, script, nonce, canary)
            proof.update({"thread_id": self.thread_id, "context_id": context_id, "binary_sha256": self.binary_hash,
                          "isolated_catalog": self.isolated, "host": self.hello.get("userAgent"), "environments": [], "mcp_servers": [],
                          "probe_events": self.events})
            return proof
        finally:
            self.on_tool = None
            self.record_events = False
