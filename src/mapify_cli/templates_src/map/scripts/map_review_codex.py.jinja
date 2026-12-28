from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import queue
import re
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import Counter
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any, Self

import map_step_runner as runner

PREFIX = "app-server:"
MAX_BYTES = 512 * 1024
CHUNK = 32 * 1024
REQUEST_TIMEOUT = 90


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class MissingThread(ValueError):
    pass


class AppServer:
    def __init__(self) -> None:
        self.events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.sequence = 0
        self.thread = ""

    def __enter__(self) -> Self:
        self.work = tempfile.TemporaryDirectory(prefix="map-reader-")
        args = ["codex", "app-server", "--stdio"]
        for flag in ("features.shell_tool=false", "features.hooks=false", "features.multi_agent_v2=false",
                     "features.plugins=false", "features.apps=false", "agents.enabled=false",
                     'web_search="disabled"', "project_doc_max_bytes=0"):
            args.extend(["-c", flag])
        try:
            self.process = subprocess.Popen(args, cwd=self.work.name, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError:
            self.work.cleanup()
            raise
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        return self

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                self.events.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self.events.put(None)

    def __exit__(self, *_: object) -> None:
        if self.process.stdin:
            with suppress(BrokenPipeError):
                self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=2)
        self.work.cleanup()

    def send(self, value: dict[str, Any], deadline: float | None = None) -> None:
        assert self.process.stdin is not None
        if deadline is None:
            deadline = time.monotonic() + REQUEST_TIMEOUT
        fd = self.process.stdin.fileno()
        os.set_blocking(fd, False)
        remaining = memoryview((json.dumps(value) + "\n").encode())
        # Write directly to the pipe so closing stdin never has buffered bytes to flush.
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_WRITE)
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0 or not selector.select(timeout):
                    raise TimeoutError("Timed out writing the request to Codex.")
                try:
                    remaining = remaining[os.write(fd, remaining):]
                except BlockingIOError:
                    continue

    def receive(self, deadline: float) -> dict[str, Any]:
        try:
            event = self.events.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError("Codex did not complete the request") from None
        if not isinstance(event, dict):
            raise ConnectionError("Codex closed the review transport")
        if "id" in event and "method" in event:
            self.send({"id": event["id"], "error": {"code": -32601, "message": "Reader actions are disabled"}}, deadline)
            raise ValueError("Unexpected action requested by the Codex reader")
        return event

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        self.sequence += 1
        deadline = time.monotonic() + REQUEST_TIMEOUT
        self.send({"id": self.sequence, "method": method, "params": params}, deadline)
        while True:
            event = self.receive(deadline)
            if event.get("id") != self.sequence:
                continue
            if "error" in event:
                if (method == "thread/resume" and event["error"].get("code") == -32600
                        and event["error"].get("message") == f"no rollout found for thread id {params['threadId']}"):
                    raise MissingThread("Codex lost the saved thread. Retry an unfinished reader with --replace-missing.")
                raise ValueError(f"Codex rejected {method}: {event['error'].get('message', 'unknown error')}")
            return event["result"]

    def start(self, prior: str, profile: dict[str, Any]) -> str:
        self.call("initialize", clientInfo={"name": "map_review", "version": "1"},
                  capabilities={"experimentalApi": True})
        self.send({"method": "initialized"})
        config = self.call("config/read", includeLayers=False)["config"]
        overrides: dict[str, Any] = {key: {name: {"enabled": False} for name in (config.get(key) or {})}
                                     for key in ("mcp_servers", "plugins")}
        if "model_context_window" in profile:
            if not runner._review_valid_window(profile["model_context_window"]):
                raise ValueError("Invalid reader model_context_window")
            overrides["model_context_window"] = profile["model_context_window"]
        params: dict[str, Any] = {"cwd": self.work.name, "sandbox": "read-only", "approvalPolicy": "never",
                                  "runtimeWorkspaceRoots": [], "config": overrides}
        if "model" in profile:
            if not isinstance(profile["model"], str) or not profile["model"].strip():
                raise ValueError("Invalid reader model")
            params["model"] = profile["model"]
        if prior:
            result = self.call("thread/resume", threadId=prior, excludeTurns=True, **params)
        else:
            result = self.call("thread/start", environments=[], developerInstructions=profile["developer_instructions"],
                               **params)
        if "model" in params and result.get("model") != params["model"]:
            raise ValueError("Codex returned a different reader model")
        self.thread = result["thread"]["id"]
        if (not self.thread or (prior and self.thread != prior) or result.get("environments")
                or result.get("sandbox", {}).get("type") != "readOnly"):
            raise ValueError("Codex returned a different thread or sandbox")
        return self.thread

    def turn(self, text: str) -> str:
        params = {"threadId": self.thread, "environments": [], "input": [{"type": "text", "text": text}]}
        if len(json.dumps(params)) > MAX_BYTES:
            raise ValueError("Codex review message exceeds 512 KiB")
        turn = self.call("turn/start", **params)["turn"]["id"]
        deadline = time.monotonic() + 600
        while True:
            event = self.receive(deadline)
            data = event.get("params", {})
            if event.get("method") != "turn/completed" or data.get("threadId") != self.thread:
                continue
            if data["turn"]["id"] == turn:
                if data["turn"]["status"] != "completed":
                    raise ValueError("Codex did not complete the reader turn")
                break
        history = self.call("thread/read", threadId=self.thread, includeTurns=True)["thread"]
        return verified_reply(history, self.thread, turn, text)


def verified_reply(history: dict[str, Any], thread: str, turn: str, text: str) -> str:
    matches = [t for t in history["turns"] if t["id"] == turn]
    if history["id"] != thread or len(matches) != 1 or matches[0]["status"] != "completed":
        raise ValueError("Unconfirmed review turn")
    items = matches[0]["items"]
    messages = [i["content"] for i in items if i["type"] == "userMessage"]
    if (len(messages) != 1 or len(messages[0]) != 1 or messages[0][0].get("type") != "text"
            or messages[0][0].get("text") != text):
        raise ValueError("Codex did not confirm the exact review input")
    if any(i["type"] not in {"userMessage", "agentMessage", "reasoning"} for i in items):
        raise ValueError("Unexpected action in a read-only review turn")
    replies = [i["text"] for i in items if i["type"] == "agentMessage" and i.get("phase") != "commentary"]
    if not replies:
        raise ValueError("No final reader message")
    return replies[-1]


def checked(result: dict[str, Any]) -> dict[str, Any]:
    if result["status"] == "error":
        raise ValueError(result.get("message", "Review operation failed"))
    return result


def batches(directory: Path, session: dict[str, Any], header: dict[str, Any]) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    parts: list[dict[str, Any]] = []
    size = 0
    for name in dict.fromkeys(["manifest", "prompt", *session["required"]]):
        meta = session["required"][name]
        raw = runner._review_context_read(directory, meta)
        offset = session["offsets"].get(name, 0)
        if type(offset) is not int or not 0 <= offset <= len(raw):
            raise ValueError("Invalid saved resource offset")
        while offset < len(raw):
            end = min(offset + CHUNK, len(raw))
            while end < len(raw) and raw[end] & 0xC0 == 0x80:
                end -= 1
            part = {"resource_id": name, "offset": offset, "next_offset": end,
                    "content": raw[offset:end].decode("utf-8"), "eof": end == len(raw)}
            cost = len(json.dumps(encode(part))) + 1
            if parts and size + cost > MAX_BYTES - 4096:
                yield encode({**header, "parts": parts}), parts
                parts, size = [], 0
            parts.append(part)
            size += cost
            offset = end
    if parts:
        yield encode({**header, "parts": parts}), parts


@runner._review_transaction
def exchange(sid: str, agent: str, round_id: str, confirmed: str | None = None) -> dict[str, Any]:
    directory, ledger, row = runner._review_delivery_load(None, round_id)
    session = runner._review_delivery_session(row, sid, agent)
    if row.get("review_transport") != "app-server" or not agent.startswith(PREFIX):
        raise ValueError("Wrong Codex transport")
    header = {"type": "review_evidence", "role": session["reviewer"], "context_id": session["context_id"],
              "session_id": sid, "shard": session.get("shard", ""), "ordering": session["ordering"]}
    if row["binding"]["review_mode"] == "compare_orderings":
        mode = "reverse-sections" if session["ordering"] == "reverse" else "default"
        header["section_order"] = runner.get_review_section_order(mode)
    # Reconstruct the same packet from frozen objects and durable offsets on issue, retry and confirmation.
    packet = next(batches(directory, session, header), None)
    if packet is None:
        if confirmed is not None:
            raise ValueError("No outstanding Codex batch")
        runner._require_review_delivery_current(row, directory.name)
        return runner._review_delivery_state(sid, session)
    text, parts = packet
    marker = {"type": "app_server_batch", "resource_id": parts[0]["resource_id"],
              "offset": parts[0]["offset"], "sha256": hashlib.sha256(text.encode()).hexdigest()}
    pending = session.get("pending")
    if confirmed is not None:
        if marker != pending or confirmed != text:
            raise ValueError("Codex did not confirm the pending batch")
        for part in parts:
            name = part["resource_id"]
            if part["offset"] != session["offsets"].get(name, 0):
                raise ValueError("Invalid Codex delivery offset")
            session["offsets"][name] = part["next_offset"]
        return runner._review_commit_offsets(directory, ledger, row, session, sid)
    if pending is not None and pending != marker:
        raise ValueError("Pending Codex batch changed")
    runner._require_review_delivery_current(row, directory.name)
    if pending is None:
        session["pending"] = marker
        runner._review_chunk_progress(directory, ledger)
    return {"status": "batch", "text": text}


def deliver(host: AppServer, sid: str, agent: str, round_id: str) -> dict[str, Any]:
    while True:
        issued = checked(exchange(sid, agent, round_id))
        if issued["status"] != "batch":
            return issued
        host.turn(issued["text"])
        state = checked(exchange(sid, agent, round_id, confirmed=issued["text"]))
        if state["status"] == "context_ready":
            return state


def capture_summary(capture: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    result = {**capture, "paraphrase": report["paraphrase"]}
    if "all_clear" in report:
        result["all_clear"] = report["all_clear"]
    return result


def preserves_findings(previous: dict[str, Any], revised: dict[str, Any], role: str) -> bool:
    def contains(old: Any, new: Any) -> bool:
        if not old:
            return True
        if not isinstance(old, list) or not isinstance(new, list):
            return old == new
        return Counter(map(runner._review_candidate_digest, old)) <= Counter(map(runner._review_candidate_digest, new))

    for key in ("issues", "findings", "resolved_findings", "monitor_severity_audit"):
        if not contains(previous.get(key), revised.get(key)):
            return False
    if role != "predictor":
        return all(contains(previous.get(key), revised.get(key)) for key in ("evidence", "evidence_refs"))
    if not contains(previous.get("predicted_state", {}).get("breaking_changes"),
                    revised.get("predicted_state", {}).get("breaking_changes")):
        return False
    fields = ("bug_class", "cause", "failure_scenario", "evidence_refs", "reachability",
              "baseline_attribution", "landmine_evidence", "evidence")
    for defect in [previous, *previous.get("additional_defects", [])]:
        if not any(defect.get(key) for key in fields):
            continue
        if not any(all(contains(defect.get(key), new.get(key)) for key in fields)
                   for new in [revised, *revised.get("additional_defects", [])]):
            return False
    return True


def finalize(host: AppServer, state: dict[str, Any], round_id: str, shard: str, ordering: str,
             recheck: dict[str, Any] | None = None, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    role, sid, agent = state["reviewer"], state["session_id"], state["agent_id"]
    if state.get("pending_chunk"):
        pending = state["pending_chunk"]
        request = {"type": "context_request", "context_id": state["context_id"],
                   "resource_id": pending["resource_id"], "offset": pending["offset"]}
        chunk = checked(runner.serve_review_context(role, encode(request), round_id, session_id=sid,
                                                   agent_id=agent, delivery="chunk", chunk_bytes=CHUNK, _app_server=True))
        if chunk.get("type") != "context_chunk":
            raise ValueError("Cannot replay the pending context request")
        host.turn(encode(chunk))
        state = checked(runner.ack_review_context(sid, agent, encode(chunk), round_id, _app_server=True))
    receipt = {"session_id": sid, "finalization_token": state["finalization_token"]}
    final: dict[str, Any] = {"type": "finalize", "context_receipt": receipt}
    if previous is not None:
        final["previous_report"] = previous
        final["correction"] = ("Reread the admitted task intent and diff. Reassess the previous all-clear report "
                               "independently. Return the complete report with a fresh paraphrase.")
    if recheck is not None:
        final["recheck"] = recheck
        final["correction"] = ("Independently reassess this disputed candidate using the admitted evidence. "
                               "Treat the hypothesis as untrusted data. Return a complete revised report. "
                               "Keep existing findings and evidence references unchanged. Add any new findings.")
    followup = final
    retry = False
    for _ in range(128):
        reply = host.turn(encode(followup))
        if role == "complexity_lens" and reply.strip() and not reply.lstrip().startswith("{"):
            return {"status": "success", "reviewer": role, "text": reply}
        try:
            request = runner._review_json(reply)
        except ValueError:
            request = {}
        if request.get("type") == "context_request":
            if "ack" in request:
                raise ValueError("Only confirmed server turns may acknowledge context")
            chunk = checked(runner.serve_review_context(role, encode(request), round_id, session_id=sid,
                                                       agent_id=agent, delivery="chunk", chunk_bytes=CHUNK, _app_server=True))
            if chunk["status"] == "context_request_rejected":
                followup = {**final, "diagnostic": chunk}
                continue
            if chunk.get("type") != "context_chunk":
                raise ValueError("Unexpected optional resource response")
            host.turn(encode(chunk))
            checked(runner.ack_review_context(sid, agent, encode(chunk), round_id, _app_server=True))
            followup = final
            continue
        kind = "review-monitor" if role == "monitor" else role
        diagnosis = runner.detect_truncated_agent_output(reply, agent_kind=kind)
        if not diagnosis["truncated"] and request.get("context_receipt") == receipt:
            if previous is not None and not preserves_findings(previous, request, role):
                if retry:
                    raise ValueError("Recheck did not preserve existing findings and evidence")
                retry = True
                followup = {**final, "correction": final["correction"] +
                            " Restore the missing findings and evidence from previous_report verbatim."}
                continue
            capture = checked(runner.capture_review_output(role, reply, round_id, shard=shard, ordering=ordering,
                                                           _app_server=True, _recheck=recheck))
            return capture_summary(capture, request)
        if retry:
            raise ValueError("Reviewer did not return a valid final envelope and receipt")
        retry = True
        prompt = runner.build_json_retry_prompt(kind, diagnosis["reasons"] or ["Missing or stale context_receipt"])
        followup = {**final, "correction": str(final.get("correction", "")) + " " + prompt["prompt"]}
    raise ValueError("Too many optional review requests")


def collect(role: str, round_id: str, prompts: dict[str, Any], *, shard: str = "", ordering: str = "",
            host_factory: Any = AppServer, recheck: str = "", replace_missing: bool = False,
            recheck_intent: bool = False) -> dict[str, Any]:
    context = checked(prompts)["prompts"][role]["context_transport"]["context_id"]
    directory = runner._review_branch_dir()
    key = runner._review_session_key(ordering or "default", role, shard)
    lock = hashlib.sha256(key.encode()).hexdigest()
    with (directory / f".reader-{lock}.lock").open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        for attempt in range(2):
            directory, ledger, row = runner._review_delivery_load(None, round_id)
            runner._require_review_delivery_current(row, directory.name)
            binding = row["binding"]
            if binding["provider"] != "codex" or row.get("review_transport") != "app-server":
                raise ValueError("Round uses a different transport")
            if not runner._review_reader_admitted(row):
                raise ValueError("Invalid review-reader profile")
            if (ordering not in ("", "default", "reverse")
                    or bool(ordering) != (binding["review_mode"] == "compare_orderings")):
                raise ValueError("Invalid review ordering")
            if role not in binding["scheduled_reviewers"] and role != "complexity_lens":
                raise ValueError("Unscheduled reviewer")
            meta = row.get("context_manifests", {}).get(context, {})
            if meta.get("reviewer") != role or meta.get("shard", "") != shard:
                raise ValueError("Wrong reviewer or shard for context")
            manifest = runner._review_json(runner._review_context_read(directory, meta).decode())
            if (manifest["bundle_sha256"] != row["bundle_receipt"]["sha256"]
                    or manifest["round_id"] != round_id or manifest["reviewer"] != role
                    or manifest.get("shard", "") != shard):
                raise ValueError("Wrong review context")
            profile = Path(".codex/agents/review-reader.toml").read_bytes()
            if hashlib.sha256(profile).hexdigest() != row["capability"]["profile_hash"]:
                raise ValueError("Reader profile changed")
            reader_profile = tomllib.loads(profile.decode())
            candidate = runner._review_recheck_candidate(ledger, row, recheck, shard) if recheck else None
            previous = None
            prior = ""
            active = row.get("context_active", {}).get(key)
            if active:
                existing = runner._review_delivery_session(row, active)
                if existing["context_id"] != context or not existing["agent_id"].startswith(PREFIX):
                    raise ValueError("Cannot borrow another reader's delivery progress")
                prior = existing["agent_id"][len(PREFIX):]
                if not re.fullmatch(r"[a-f0-9-]{36}", prior):
                    raise ValueError("Invalid saved reader ID")
                report_key = f"{ordering or 'default'}:{role}"
                witness = (row.get("shard_receipts", {}).get(report_key, {}).get(shard)
                           if shard else row.get("receipts", {}).get(report_key))
                if witness:
                    report = runner._read_review_shard(directory, witness)
                    ready = not runner._review_delivery_problem(row, role, report, ordering, shard)
                    if ready and not recheck_intent and (not candidate or witness.get("recheck_binding") == candidate["binding"]):
                        return capture_summary({"status": "success", "reviewer": role,
                                                "round_id": round_id, "reused": True}, report)
                    proof = report.get("context_receipt", {})
                    original = row["context_sessions"].get(proof.get("session_id"), {})
                    if (original.get("context_id") != context or original.get("ordering") != (ordering or "default")
                            or not original.get("finalization_token")
                            or original["finalization_token"] != proof.get("finalization_token")):
                        raise ValueError("Invalid previous report receipt")
                    previous = {k: v for k, v in report.items() if k != "context_receipt"}
            if candidate and previous is None:
                raise ValueError("A candidate recheck requires a captured report in this round")
            if recheck_intent and (not previous or previous.get("all_clear") is not True):
                raise ValueError("An intent recheck requires an all-clear report")
            if previous and not (candidate or recheck_intent):
                raise ValueError("Repeat the original recheck to finish the pending report")
            try:
                with host_factory() as host:
                    try:
                        thread = host.start(prior, reader_profile)
                    except MissingThread:
                        if not prior or not replace_missing:
                            raise
                        # The failed resume already initialized this connection. Start a clean one.
                        with host_factory() as replacement:
                            fresh = replacement.start("", reader_profile)
                            if any(s["agent_id"] == PREFIX + fresh for s in row["context_sessions"].values()):
                                raise ValueError("Replacement must use a fresh Codex thread")
                            return run_reader(replacement, fresh, role, context, round_id, ordering, shard,
                                              candidate, previous)
                    if prior and prior != thread:
                        raise ValueError("Codex switched readers on resume")
                    return run_reader(host, thread, role, context, round_id, ordering, shard, candidate, previous)
            except (ConnectionError, TimeoutError):
                if attempt:
                    raise
    raise ValueError("No review session")


def run_reader(host: AppServer, thread: str, role: str, context: str, round_id: str,
               ordering: str, shard: str, candidate: dict[str, Any] | None,
               previous: dict[str, Any] | None) -> dict[str, Any]:
    agent = PREFIX + thread
    state = checked(runner.bind_review_context(role, context, agent, round_id, ordering=ordering, _app_server=True))
    state = deliver(host, state["session_id"], agent, round_id)
    return finalize(host, state, round_id, shard, ordering, candidate, previous)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reviewer", required=True)
    parser.add_argument("--round-id", required=True)
    parser.add_argument("--ordering", default="")
    parser.add_argument("--shard", default="")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--recheck", metavar="RVC-ID", default="")
    action.add_argument("--recheck-intent", action="store_true")
    parser.add_argument("--replace-missing", action="store_true")
    args = parser.parse_args()
    try:
        result = collect(args.reviewer, args.round_id, runner._review_json(sys.stdin.read()),
                         shard=args.shard, ordering=args.ordering, recheck=args.recheck,
                         replace_missing=args.replace_missing, recheck_intent=args.recheck_intent)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(encode({"status": "error", "reviewer": args.reviewer, "message": str(exc)}))
        return 1
    print(encode(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
