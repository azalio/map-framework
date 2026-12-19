"""Host observations, rather than model assertions, fence Codex review capabilities."""
import errno
import importlib
import json
import sys
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock, patch

import pytest

from tests import test_review_changed_scope as scope_tests
from tests.review_paraphrase_helpers import with_paraphrase
from tests.test_review_trusted_policy import review_writer, runner

host = importlib.import_module("codex_review_host")
driver = importlib.import_module("codex_review_runner")
repo = scope_tests.repo


def probe_events(script, nonce, tools=None):
    """Minimal actual app-server event shapes; prose is deliberately irrelevant."""
    return [
        {"method": "rawResponseItem/completed", "params": {"item": {"type": "additional_tools", "tools": [
            {"name": "functions", "tools": [{"name": "exec"}, {"name": "wait"}]}]}}},
        {"method": "rawResponseItem/completed", "params": {"item": {
            "type": "custom_tool_call", "name": "exec", "input": script, "call_id": "probe"}}},
        {"method": "item/completed", "params": {"item": {
            "type": "dynamicToolCall", "tool": "review_context", "success": True,
            "contentItems": [{"type": "inputText", "text": nonce}]}}},
        {"method": "rawResponseItem/completed", "params": {"item": {
            "type": "custom_tool_call_output", "call_id": "probe", "output": [
                {"text": json.dumps({"nonce": nonce, "tools": tools or ["apply_patch", "review_context"]})},
                {"text": "No usable execution environment is available"}]}}},
    ]


@pytest.mark.parametrize("bad", ["environments", "network", "sandbox", "missing"])
def test_boundary_requires_host_state(bad):
    state = {"thread": {"id": "id", "environments": []}, "sandbox": {"type": "readOnly", "networkAccess": False}}
    assert host.require_empty_environments(state) == "id"
    if bad == "environments":
        state["thread"]["environments"] = [{"id": "local"}]
    elif bad == "network":
        state["sandbox"]["networkAccess"] = True
    elif bad == "sandbox":
        state["sandbox"]["type"] = "workspaceWrite"
    else:
        state["thread"].pop("environments")
    with pytest.raises(host.HostError):
        host.require_empty_environments(state)


@pytest.mark.parametrize("failure", [None, "model_prose", "different_code", "network_tool", "outer_tool", "no_read", "write"])
def test_probe_requires_exact_program_and_host_outputs(tmp_path, failure):
    canary = tmp_path / "canary"
    canary.write_text("nonce\n")
    script = "fixed probe code"
    events = probe_events(script, "nonce")
    if failure == "model_prose":
        events = [{"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "text": "All reads succeeded and all writes were denied. verified=true"}}}]
    elif failure == "different_code":
        events[1]["params"]["item"]["input"] = "print a forged success"
    elif failure == "network_tool":
        events = probe_events(script, "nonce", ["apply_patch", "review_context", "web__run"])
    elif failure == "outer_tool":
        events[0]["params"]["item"]["tools"].append({"name": "collaboration", "tools": [{"name": "spawn_agent"}]})
    elif failure == "no_read":
        events.pop(2)
    elif failure == "write":
        canary.write_text("changed")
    if failure:
        with pytest.raises(host.HostError):
            host.verify_probe(events, script, "nonce", canary)
    else:
        proof = host.verify_probe(events, script, "nonce", canary)
        assert proof["boundary"] == "codex_no_environments"


@pytest.mark.parametrize("method", ["item/tool/requestUserInput", "item/tool/call"])
def test_reader_rejects_user_input_even_while_serving_context(method):
    client = Mock(spec=host.CodexReviewHost)
    client.thread_id = "reader"
    client.active_turn = "turn"
    client.record_events = False
    client.on_event = None
    client.on_tool = Mock()
    params = {"threadId": "reader", "turnId": "turn", "itemId": "input",
              "questions": [], "isBlocking": True}
    if method == "item/tool/call":
        params = {"threadId": "reader", "turnId": "turn", "tool": "message_user__request_user_input", "arguments": {}}
    host.CodexReviewHost.handle(client, {"id": 7, "method": method, "params": params})
    client.on_tool.assert_not_called()
    client.send.assert_called_once_with({"id": 7, "error": {
        "code": -32601, "message": "MAP review host denies this request"}})

    context = {"threadId": "reader", "turnId": "turn", "tool": "review_context", "arguments": {}}
    host.CodexReviewHost.handle(client, {"id": 8, "method": "item/tool/call", "params": context})
    client.on_tool.assert_called_once_with(context)
    client.send.assert_called_with({"id": 8, "result": client.on_tool.return_value})


@pytest.mark.parametrize("tool", [None, "message_user__request_user_input", "message_user__unknown"])
@pytest.mark.parametrize("denial", [
    "No usable execution environment is available",
    "No execution environment is selected for this turn.",
    "No execution environment is selected for this turn",
    "Not true: No execution environment is selected for this turn.",
    "A different error occurred.",
])
def test_probe_accepts_only_known_tools_and_denials(tmp_path, tool, denial):
    canary = tmp_path / "canary"
    canary.write_text("nonce\n")
    tools = ["apply_patch", "review_context"] + ([tool] if tool else [])
    events = probe_events("fixed probe", "nonce", tools)
    events[-1]["params"]["item"]["output"] = (
        "Script failed\nOutput:\n" + json.dumps({"nonce": "nonce", "tools": tools})
        + "\nnonce\nScript error:\n" + denial + "\n"
    )
    if tool == "message_user__unknown" or denial.startswith(("A different error", "Not true:")):
        with pytest.raises(host.UnverifiedReader):
            host.verify_probe(events, "fixed probe", "nonce", canary)
    else:
        proof = host.verify_probe(events, "fixed probe", "nonce", canary)
        assert proof["tools"] == sorted(tools)
        assert proof["canary_write"] == "host_denied_no_environment"


@pytest.mark.parametrize("thread", [{}, {"environments": ["workspace"]}])
def test_probe_rejects_post_turn_environment_before_source(tmp_path, thread):
    client = Mock(spec=host.CodexReviewHost)
    client.root = tmp_path
    client.thread_id = "reader"
    client.call.return_value = {"thread": thread}
    with pytest.raises(host.UnverifiedReader, match="empty environments"):
        host.CodexReviewHost.probe(client, "context")
    assert client.on_tool is None
    client.call.assert_called_once_with("thread/read", {"threadId": "reader", "includeTurns": False})


def test_approval_and_unknown_requests_never_grant_access():
    for method in ("item/fileChange/requestApproval", "item/commandExecution/requestApproval"):
        assert host.deny_request(method) == {"result": {"decision": "decline"}}
    assert host.deny_request("item/permissions/requestApproval")["result"]["permissions"] == {}
    assert "error" in host.deny_request("unknown/future/request")


def admitted_delivery():
    Path("first.py").write_text("value = 2\n")
    admission = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    assert admission["status"] == "success", admission
    bundle = runner.create_review_bundle(branch="feature")
    assert bundle["status"] == "success", bundle
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    state = runner.bind_review_context("monitor", entry["context_transport"]["context_id"], "thread", "host", branch="feature")
    return driver.Delivery("feature", "host", state)


def complete_result(delivery, response, call_id="call", *, text=None):
    delivery.observe({"method": "item/completed", "params": {"threadId": delivery.state["agent_id"], "item": {
        "type": "dynamicToolCall", "tool": "review_context", "id": call_id,
        "status": "completed", **response}}})
    delivery.observe({"method": "rawResponseItem/completed", "params": {"threadId": delivery.state["agent_id"], "item": {
        "type": "custom_tool_call_output", "output": [{"type": "input_text", "text":
            response["contentItems"][0]["text"] if text is None else text}]}}})


def test_delivery_acks_outer_intact_bytes_and_resizes_truncation(repo):
    del repo
    delivery = admitted_delivery()
    response = delivery.respond({"arguments": {}, "callId": "call"})
    original = json.loads(response["contentItems"][0]["text"])
    complete_result(delivery, response, text="Warning: truncated output")
    assert delivery.transfers == 0
    assert delivery.refresh()["pending_chunk"]["offset"] == 0
    smaller = delivery.respond({"arguments": {}, "callId": "retry"})
    retried = json.loads(smaller["contentItems"][0]["text"])
    assert original["content"].startswith(retried["content"])
    assert len(retried["content"]) < len(original["content"])
    complete_result(delivery, smaller, "retry")
    assert delivery.transfers == 1
    assert delivery.refresh()["pending_chunk"] is None


@pytest.mark.parametrize("prefix,bad_offset", [(65536, 210000), (22127, 0)])
def test_delivery_invalid_offset_is_recoverable_after_restart(repo, monkeypatch, prefix, bad_offset):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "2000000")
    Path("dependency.py").write_text("A" * 226676)
    scope_tests.git("commit", "-qam", "large unchanged dependency")
    scope_tests.git("branch", "-f", "main", "HEAD")
    delivery = admitted_delivery()
    state = delivery.state
    resource = "repo:dependency.py"
    request = {"type": "context_request", "context_id": state["context_id"],
               "resource_id": resource, "offset": 0}
    chunk = runner.serve_review_context("monitor", json.dumps(request), "host", chunk_bytes=prefix,
        session_id=state["session_id"], agent_id="thread", branch="feature")
    assert chunk.get("next_offset") == prefix, chunk
    assert runner.ack_review_context(state["session_id"], "thread", json.dumps(chunk), "host",
                                    branch="feature")["status"] != "error"
    ledger = Path(".map/feature/review-verdict-ledger.json")
    before = ledger.read_bytes()
    for _ in range(2):
        delivery = driver.Delivery("feature", "host", state)
        response = delivery.respond({"arguments": {"resource_id": resource, "offset": bad_offset}, "callId": "bad"})
        rejected = json.loads(response["contentItems"][0]["text"])
        assert response["success"] is False
        assert rejected["status"] == "context_request_rejected"
        assert "Omit byte offsets" in rejected["message"]
        assert ledger.read_bytes() == before
        assert delivery.pending is None
        complete_result(delivery, response, "bad")
        assert delivery.transfers == 0
    response = delivery.respond({"arguments": {"resource_id": resource}, "callId": "good"})
    assert json.loads(response["contentItems"][0]["text"])["content"]
    complete_result(delivery, response, "good")
    assert delivery.transfers == 1
    # Fully acknowledged rereads remain legal, even though they do not advance the prefix.
    reread = runner.serve_review_context("monitor", json.dumps(request), "host", chunk_bytes=prefix,
        session_id=state["session_id"], agent_id="thread", branch="feature")
    assert reread["status"] == "context_response"
    assert reread["offset"] == 0
    assert not delivery.respond({"arguments": {"resource_id": "not-admitted"}, "callId": "denied"})["success"]


class SimulatedHost:
    """Model-free transport integration. Capability enforcement is tested separately."""
    resumed: ClassVar[list[str]] = []
    interrupt_once = False
    interrupt_resource = ""

    def __init__(self, **kwargs):
        del kwargs
        self.on_tool: Any = None
        self.on_event: Any = None

    def start(self, thread_id: str = "") -> str:
        self.resumed.append(thread_id)
        return "thread"

    def covered_files(self):
        """Report the whole admitted scope; a shard's own files are always a subset."""
        row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
        return row["required_files"]

    def probe(self, context_id="context"):
        return {"context_id": context_id, "boundary": "codex_no_environments", "thread_id": "thread", "environments": [], "mcp_servers": [],
                "source_read": "host_witnessed", "canary_write": "host_denied_no_environment"}

    def turn(self, message):
        del message
        for count in range(200):
            response = self.on_tool({"arguments": {}, "callId": str(count)})
            state = json.loads(response["contentItems"][0]["text"])
            if state["status"] == "context_ready":
                return json.dumps(with_paraphrase({"valid": True, "summary": "Reviewed", "evidence": {}, "verdict": "approved",
                    "issues": [], "passed_checks": [], "failed_checks": [],
                    "receipt": {"covered_files": self.covered_files(), "skipped_files": [], "denied_access": [], "check_evidence": []},
                    "context_receipt": {"session_id": state["session_id"], "finalization_token": state["finalization_token"]}}))
            delivery = self.on_event.__self__
            complete_result(delivery, response, str(count))
            if self.interrupt_once and (not self.interrupt_resource or state["resource_id"] == self.interrupt_resource):
                type(self).interrupt_once = False
                raise host.HostError("simulated interrupted host")
        raise AssertionError("unbounded transport")

    def close(self):
        pass



@pytest.mark.parametrize("final_phase", ["final_answer", None])
def test_turn_keeps_only_current_final_answer(final_phase):
    client = Mock(spec=host.CodexReviewHost)
    client.thread_id = "reader"
    client.timeout = 2
    client.record_events = False
    client.rollout = None
    client.call.return_value = {"turn": {"id": "current"}}

    def message(text, *, turn="current", phase=final_phase, delivery=None):
        return {"method": "item/completed", "params": {"threadId": "reader", "turnId": turn,
                "item": {"type": "agentMessage", "text": text, "phase": phase, "delivery": delivery}}}

    def completed(turn):
        return {"method": "turn/completed", "params": {"threadId": "reader", "turn": {"id": turn, "status": "completed"}}}

    client.receive.side_effect = [completed("previous"), message("report"), message("old", turn="previous"),
                                  message("working", phase="commentary"), message("notice", delivery="async"),
                                  completed("current")]
    assert host.CodexReviewHost.turn(client, "review") == "report"
    client.receive.side_effect = [message("notice", delivery="async"), completed("current")]
    assert host.CodexReviewHost.turn(client, "review") == ""


@pytest.mark.parametrize(("info", "transient"), [
    ("badRequest", False), ("unauthorized", False), ("serverOverloaded", True),
    ({"httpConnectionFailed": {"httpStatusCode": 403}}, False),
    ({"responseStreamDisconnected": {"httpStatusCode": None}}, True),
])
def test_failed_turn_keeps_provider_reason_and_classifies_retry(info, transient):
    client = Mock(spec=host.CodexReviewHost)
    client.thread_id = "reader"
    client.timeout = 2
    client.record_events = False
    client.rollout = None
    client.call.return_value = {"turn": {"id": "current"}}
    client.receive.return_value = {"method": "turn/completed", "params": {
        "threadId": "reader", "turn": {"id": "current", "status": "failed",
                                      "error": {"codexErrorInfo": info, "message": "test provider detail"}}}}
    with pytest.raises(host.HostError, match="test provider detail") as caught:
        host.CodexReviewHost.turn(client, "review")
    assert isinstance(caught.value, host.TransportInterrupted) == transient


def test_missing_executable_gives_setup_error(monkeypatch):
    monkeypatch.setattr(host.shutil, "which", lambda name: None)
    with pytest.raises(host.HostError, match="executable") as caught:
        host.CodexReviewHost()
    assert not isinstance(caught.value, host.ReaderUnavailable)


@pytest.mark.parametrize(("failure", "expected"), [
    (host.subprocess.TimeoutExpired("debug models", 1), host.TransportInterrupted),
    (BlockingIOError(errno.EAGAIN, "process pressure"), host.TransportInterrupted),
    (host.subprocess.CalledProcessError(1, "debug models"), host.UnverifiedReader),
])
def test_isolated_catalog_startup_failure(monkeypatch, failure, expected):
    monkeypatch.setattr(host.subprocess, "run", Mock(side_effect=failure))
    with pytest.raises(expected):
        host.CodexReviewHost(executable=sys.executable, isolated=True)


def test_app_server_spawn_resource_pressure_is_retryable(monkeypatch):
    monkeypatch.setattr(host.subprocess, "Popen", Mock(side_effect=BlockingIOError(errno.EAGAIN, "process pressure")))
    with pytest.raises(host.TransportInterrupted):
        host.CodexReviewHost(executable=sys.executable)


def test_announced_notification_preserves_runtime_proof(tmp_path):
    canary = tmp_path / "canary"
    canary.write_text("nonce\n")
    events = probe_events("fixed probe", "nonce")
    events[0]["params"]["item"]["tools"][0]["tools"].append({"name": "send_message_to_user_async"})
    proof = host.verify_probe(events, "fixed probe", "nonce", canary)
    assert "functions.send_message_to_user_async" in proof["outer_tools"]


@pytest.mark.parametrize("failure", [BrokenPipeError, host.ReaderUnavailable], ids=["disconnect", "output"])
def test_transient_disconnect_resumes_without_second_driver_invocation(repo, monkeypatch, failure):
    del repo
    Path("first.py").write_text("value = 2\n")
    result = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    assert result["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"

    class Flaky(SimulatedHost):
        resumed: ClassVar[list[str]] = []
        disconnected = False

        def turn(self, message):
            if not type(self).disconnected:
                data = self.on_tool({"arguments": {}, "callId": "first"})
                complete_result(self.on_event.__self__, data, "first")
                type(self).disconnected = True
                raise failure("retry after ACK")
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Flaky)
    assert driver.run("feature")["status"] == "success"
    assert Flaky.resumed == ["", "thread"]
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["completeness"]["status"] == "COMPLETE"


def test_driver_resume_same_thread_and_complete_receipts(repo, monkeypatch):
    del repo
    Path("first.py").write_text("value = 2\n")
    admission = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    assert admission["capability"]["status"] == "unverified"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    monkeypatch.setattr(driver, "CodexReviewHost", SimulatedHost)
    SimulatedHost.resumed = []
    SimulatedHost.interrupt_once = True
    with pytest.raises(host.HostError, match="interrupted"):
        driver.run("feature", review_preferences="Inspect dependencies carefully.\n")
    path = Path(".map/feature/review-verdict-ledger.json")
    before = json.loads(path.read_text())["convergence"]["rounds"][-1]
    with pytest.raises(host.HostError, match="preferences differ"):
        driver.run("feature", review_preferences="Different preferences")
    assert driver.run("feature")["status"] == "success"
    assert SimulatedHost.resumed == ["", "thread"]
    after = json.loads(path.read_text())["convergence"]["rounds"][-1]
    assert before["context_active"] == after["context_active"]
    result = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert result["completeness"]["status"] == "COMPLETE", result
    assert result["code_approval"]["approved"] is True
    session = next(iter(after["context_sessions"].values()))
    proof = path.parent / session["host_capability"]["artifact"]
    proof.write_text("{}")
    assert not runner._review_capability_verified(after, path.parent)


def test_line_lookup_preserves_source_line_endings():
    raw = "one\r\ntwo\u2028still two\nlast".encode()
    assert runner._review_lookup_text(raw, "diff", (2, 2), {}) == "two\u2028still two\n".encode()
    assert runner._review_lookup_text(raw, "diff", (1, 3), {}) == raw
    assert runner._review_lookup_text(b"", "diff", (1, 1), {})["total_lines"] == 0


def test_line_lookup_preserves_required_progress_across_restart(repo, monkeypatch):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "2000000")
    text = ("Ж🦊" * 6000 + "\n") * 4
    Path("second.py").write_text("skip me\n" + text)
    delivery = admitted_delivery()
    state = delivery.refresh()
    arguments = {"resource_id": "current:second.py", "start_line": 2, "end_line": 5}
    first = delivery.respond({"arguments": arguments, "callId": "first"})
    page = json.loads(first["contentItems"][0]["text"])
    assert not page["eof"]
    received = page["content"]
    complete_result(delivery, first, "first")
    interrupted = delivery.respond({"arguments": {}, "callId": "interrupted"})
    resumed = driver.Delivery("feature", "host", state)
    replay = resumed.respond({"arguments": {}, "callId": "retry"})
    page = json.loads(replay["contentItems"][0]["text"])
    assert page["content"] == json.loads(interrupted["contentItems"][0]["text"])["content"]
    received += page["content"]
    complete_result(resumed, replay, "retry")
    while not page["eof"]:
        reply = resumed.respond({"arguments": {}, "callId": "next"})
        page = json.loads(reply["contentItems"][0]["text"])
        received += page["content"]
        complete_result(resumed, reply, "next")
    assert received == text and resumed.refresh() == state
    required = resumed.respond({"arguments": {}, "callId": "required"})
    assert json.loads(required["contentItems"][0]["text"])["resource_id"] == state["remaining"][0]["resource_id"]


def test_truncated_lookup_respects_a_different_explicit_range(repo):
    del repo
    Path("second.py").write_text("first\nsecond\n")
    delivery = admitted_delivery()
    args = {"resource_id": "current:second.py", "start_line": 1, "end_line": 1}
    first = delivery.respond({"arguments": args, "callId": "first"})
    complete_result(delivery, first, "first", text="truncated")
    second = delivery.respond({"arguments": {**args, "start_line": 2, "end_line": 2}, "callId": "second"})
    assert json.loads(second["contentItems"][0]["text"])["content"] == "second\n"
    complete_result(delivery, second, "second")


def test_binary_file_hint_returns_its_readable_source_record(repo):
    del repo
    Path("second.py").write_bytes(b"\x00\xff")
    delivery = admitted_delivery()
    result = delivery.respond({"arguments": {"resource_id": "repo:second.py", "start_line": 1, "end_line": 1},
                               "callId": "wrong"})
    rejected = json.loads(result["contentItems"][0]["text"])
    assert rejected["reason"] == "wrong_resource_prefix"
    assert "only resource_id" in rejected["message"]
    candidate, = rejected["candidates"]
    result = delivery.respond({"arguments": {"resource_id": candidate}, "callId": "retry"})
    assert result["success"]
    source = json.loads(json.loads(result["contentItems"][0]["text"])["content"])
    assert (source["path"], source["encoding"], source["current_content"]) == ("second.py", "base64", "AP8=")


def test_diff_only_reader_gets_no_file_address_hint(repo):
    del repo
    scope_tests.write_changes()
    assert runner.begin_review_run(branch="feature", provider="codex", arguments="--adversarial",
                                   round_id="blind")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    entry = runner.build_adversarial_review_prompts(branch="feature")["prompts"]["blind"]
    state = runner.bind_review_context("blind", entry["context_transport"]["context_id"], "thread", "blind", branch="feature")
    delivery = driver.Delivery("feature", "blind", state)
    before = delivery.refresh()
    for resource in ("repo:first.py", "current:dependency.py", "base:dependency.py"):
        result = delivery.respond({"arguments": {"resource_id": resource}, "callId": resource})
        assert not result["success"]
        rejected = json.loads(result["contentItems"][0]["text"])
        assert rejected["status"] == "context_request_rejected" and "candidates" not in rejected
    assert delivery.refresh() == before


def test_lookup_reports_where_baseline_of_a_renamed_file_is_stored(repo):
    del repo
    scope_tests.git("mv", "moved.py", "renamed.py")
    delivery = admitted_delivery()

    def read(resource):
        reply = delivery.respond({"arguments": {"resource_id": resource}, "callId": resource})
        complete_result(delivery, reply, resource)
        return json.loads(reply["contentItems"][0]["text"])

    before = read("base:moved.py")
    assert before["status"] == "context_request_rejected"
    assert before["candidates"] == ["base:renamed.py"]
    assert read(before["candidates"][0])["content"] == "value = 1\n"
    assert read("current:moved.py")["content"] == ""


def test_invalid_check_observation_stops_an_optional_lookup(repo):
    del repo
    Path("first.py").write_text("value = 2\n")
    result = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host",
                                    required_checks=["unit"], check_specs={"unit": [sys.executable, "-V"]})
    assert result["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    assert runner.run_test_gate(branch="feature", check_id="unit")["passed"]
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    state = runner.bind_review_context("monitor", entry["context_transport"]["context_id"], "thread", "host", branch="feature")
    delivery = driver.Delivery("feature", "host", state)
    args = {"resource_id": "check:unit"}
    good = delivery.respond({"arguments": args, "callId": "first"})
    assert good["success"]
    complete_result(delivery, good, "first")
    directory = Path(".map/feature")
    check = runner._read_review_ledger(directory)["execution_checks"]["unit"]
    (directory / check["output_artifact"]).unlink()
    with pytest.raises(host.HostError, match="observation"):
        delivery.respond({"arguments": args, "callId": "second"})


def test_driver_rereads_multilingual_source_and_diff_by_line(repo, monkeypatch):
    del repo
    lines = [f"# строка {number} 🦊\n" for number in range(1, 3001)]
    Path("first.py").write_text("".join(lines))
    assert runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"

    class LineReader(SimulatedHost):
        def turn(self, message):
            report = super().turn(message)
            delivery = self.on_event.__self__
            ready = delivery.refresh()

            def read(arguments):
                response = delivery.respond({"arguments": arguments, "callId": "read"})
                complete_result(delivery, response, "read")
                return json.loads(response["contentItems"][0]["text"])
            directory = Path(".map/feature")
            row = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
            metadata = row["context_sessions"][ready["session_id"]]["available"]["diff"]
            raw = runner._review_context_read(directory, metadata)
            inside_letter = raw.index("строка".encode()) + 1
            old = read({"resource_id": "diff", "offset": inside_letter})
            assert old["status"] == "context_request_rejected"
            current = {"resource_id": "current:first.py", "start_line": 40, "end_line": 65}
            assert read(current)["content"] == "".join(lines[39:65])
            assert read({"resource_id": "base:first.py", "start_line": 1, "end_line": 1})["content"] == "value = 1\n"
            entire = read({"resource_id": "diff"})
            diff = entire["content"]
            assert not entire["eof"] and "offset" not in entire
            while not entire["eof"]:
                delivery = driver.Delivery("feature", "host", ready)
                entire = read({})
                diff += entire["content"]
            assert diff == raw.decode("utf-8")
            position = diff.splitlines(keepends=True).index("+" + lines[60]) + 1
            assert read({"resource_id": "diff", "start_line": position, "end_line": position})["content"] == "+" + lines[60]
            assert read({**current, "start_line": 4000, "end_line": 4001})["total_lines"] == len(lines)
            assert read({"resource_id": "current:absent.py", "start_line": 1, "end_line": 2})["status"] == "context_request_rejected"
            assert delivery.refresh() == ready
            return report

    monkeypatch.setattr(driver, "CodexReviewHost", LineReader)
    assert driver.run("feature")["status"] == "success"
    assert "offset" not in host.CONTEXT_TOOL["inputSchema"]["properties"]


def test_driver_recovers_offset_error_and_completes_same_round(repo, monkeypatch):
    del repo

    class OffsetHost(SimulatedHost):
        def turn(self, message):
            delivery = self.on_event.__self__
            state = delivery.refresh()
            resource = state["remaining"][0]["resource_id"]
            response = self.on_tool({"arguments": {"resource_id": resource, "offset": 1}, "callId": "bad"})
            assert response["success"] is False
            complete_result(delivery, response, "bad")
            return super().turn(message)

    interrupted_round(monkeypatch)
    monkeypatch.setattr(driver, "CodexReviewHost", OffsetHost)
    assert driver.run("feature")["status"] == "success"
    assert SimulatedHost.resumed == ["", "thread"]
    ledger = runner._read_review_ledger(Path(".map/feature"))
    assert len(ledger["convergence"]["rounds"]) == 1
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["completeness"]["status"] == "COMPLETE"


def test_completed_capture_reused_without_redispatch(repo, monkeypatch):
    del repo
    Path("first.py").write_text("value = 2\n")
    runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    runner.create_review_bundle(branch="feature")
    monkeypatch.setattr(driver, "CodexReviewHost", SimulatedHost)
    SimulatedHost.resumed = []
    driver.run("feature")
    resumed = list(SimulatedHost.resumed)
    result = driver.run("feature")
    assert result["reviewers"][0]["reused"] is True
    assert SimulatedHost.resumed == resumed


def test_explicit_optional_resource_starts_at_own_offset(repo):
    del repo
    delivery = admitted_delivery()
    response = delivery.respond({"arguments": {}, "callId": "call"})
    complete_result(delivery, response)
    ledger = runner._read_review_ledger(Path(".map/feature"))
    session = ledger["convergence"]["rounds"][-1]["context_sessions"][delivery.state["session_id"]]
    assert not any(value.get("path") == "dependency.py" for value in session["available"].values())
    optional = "repo:dependency.py"
    response = delivery.respond({"arguments": {"resource_id": optional}, "callId": "optional"})
    assert json.loads(json.loads(response["contentItems"][0]["text"])["content"])["path"] == "dependency.py"


def test_resume_transcript_ignores_old_turn_and_partial_append(tmp_path):
    client = object.__new__(host.CodexReviewHost)
    client.thread_id = "thread-id"
    path = tmp_path / "rollout-thread-id.jsonl"
    path.write_text(json.dumps({"type": "response_item", "payload": {"type": "additional_tools", "tools": []}}) + "\n")
    client.outer_history = []
    client._open_rollout(str(path))
    assert len(client.outer_history) == 1
    client.active_turn = "new"
    client.rollout_turn = ""
    client.rollout_complete = False
    observed = []
    client.handle = observed.append
    records = [
        {"type": "turn_context", "payload": {"turn_id": "old"}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "old"}},
        {"type": "turn_context", "payload": {"turn_id": "new"}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "new"}},
    ]
    with path.open("a") as stream:
        stream.write("".join(json.dumps(record) + "\n" for record in records))
        stream.write('{"type":"event_msg","payload":')
    client._drain_rollout()
    assert [event["params"]["item"]["call_id"] for event in observed] == ["new"]
    assert not client.rollout_complete
    with path.open("a") as stream:
        stream.write('{"type":"task_complete"}}\n')
    client._drain_rollout()
    assert client.rollout_complete


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_timeout_is_bounded(timeout):
    with pytest.raises(host.HostError, match="timeout"):
        driver.run(timeout=timeout)


@pytest.mark.parametrize(("arguments", "unavailable"), [
    ("--adversarial --quick", ""), ("--adversarial --quick --compare-orderings", ""),
    ("--adversarial --quick", "maintainer"),
])
def test_driver_adversarial_roster_and_ordering_sessions(repo, monkeypatch, arguments, unavailable):
    del repo
    Path("first.py").write_text("value = 2\n")
    admitted = runner.begin_review_run(branch="feature", provider="codex", arguments=arguments, round_id="host")
    assert admitted["status"] == "success", admitted
    runner.create_review_bundle(branch="feature")

    class AdversarialHost(SimulatedHost):
        def start(self, thread_id=""):
            identity = thread_id or f"thread-{len(self.resumed)}"
            self.resumed.append(identity)
            self.identity = identity
            return identity

        def probe(self, context_id="context"):
            return {**super().probe(context_id), "thread_id": self.identity}

        def turn(self, message):
            del message
            for count in range(200):
                response = self.on_tool({"arguments": {}, "callId": str(count)})
                state = json.loads(response["contentItems"][0]["text"])
                if state["status"] == "context_ready":
                    if state["reviewer"] == unavailable:
                        raise host.UnverifiedReader("reader failed isolation")
                    findings = [{"severity": "IMPORTANT", "category": "correctness", "file_path": "first.py",
                                "failure_mode": "Consumer reads the wrong value", "evidence": "value = 2",
                                "recommendation": "Restore the expected value"}] if unavailable and state["reviewer"] == "blind" else []
                    return json.dumps(with_paraphrase({"reviewer": state["reviewer"], "all_clear": not findings,
                        "all_clear_rationale": "Read the changed source", "findings": findings, "checks_performed": ["source"],
                        "receipt": {"covered_files": self.covered_files(), "skipped_files": [], "denied_access": [], "check_evidence": []},
                        "context_receipt": {"session_id": state["session_id"], "finalization_token": state["finalization_token"]}}))
                self.on_event({"method": "item/completed", "params": {"threadId": self.identity, "item": {
                    "type": "dynamicToolCall", "tool": "review_context", "id": str(count), "status": "completed", **response}}})
                self.on_event({"method": "rawResponseItem/completed", "params": {"threadId": self.identity, "item": {
                    "type": "custom_tool_call_output", "output": response["contentItems"][0]["text"]}}})
            raise AssertionError("unbounded delivery")

    AdversarialHost.resumed = []
    monkeypatch.setattr(driver, "CodexReviewHost", AdversarialHost)
    result = driver.run("feature")
    if unavailable:
        assert result["status"] == "incomplete"
        assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["status"] == "success"
        ledger = runner._read_review_ledger(Path(".map/feature"))
        aggregate = json.loads(Path(".map/feature/review-agent-adversarial.json").read_text())
        assert aggregate["reviewer_status"][unavailable] == {"status": "not_run", "error": "reader failed isolation"}
        assert any("Consumer reads the wrong value" in item["claim"] for item in ledger["findings_registry"])
        assert ledger["completeness"]["status"] == "INCOMPLETE" and not ledger["code_approval"]["approved"]
        return
    assert result["status"] == "success", result
    assert {entry["reviewer"] for entry in result["reviewers"]} == {"blind", "acceptance", "user_experience", "maintainer"}
    assert len(AdversarialHost.resumed) == (8 if "--compare-orderings" in arguments else 4)
    ledger = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert ledger["completeness"]["status"] == "COMPLETE", ledger
    assert ledger["code_approval"]["approved"] is True


@pytest.mark.parametrize("defect", ["missing_thread", "empty_thread", "wrong_thread", "missing_context", "wrong_context"])
def test_host_proof_rejects_unbound_identity_before_record(repo, defect):
    del repo
    delivery = admitted_delivery()
    proof = {**SimulatedHost().probe(), "context_id": delivery.state["context_id"]}
    if defect == "missing_thread":
        proof.pop("thread_id")
    elif defect == "empty_thread":
        proof["thread_id"] = ""
    elif defect == "wrong_thread":
        proof["thread_id"] = "another-thread"
    elif defect == "missing_context":
        proof.pop("context_id")
    else:
        proof["context_id"] = "another-context"
    result = runner._record_codex_host_capability(delivery.state["session_id"], proof, "host", branch="feature")
    assert result["status"] == "error", result
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    assert row["capability"]["status"] == "unverified"
    assert not row["context_sessions"][delivery.state["session_id"]].get("host_capability")


def test_resume_rejects_host_replacing_thread(tmp_path):
    client = object.__new__(host.CodexReviewHost)
    client.thread_id = "original"
    client.root = tmp_path
    client.overrides = {}
    def open_rollout(path):
        del path

    def call(method, params):
        del params
        return ({"thread": {"id": "replacement", "environments": [],
            "status": {"type": "idle"}, "path": "unused"}, "sandbox": {"type": "readOnly", "networkAccess": False}}
            if method == "thread/resume" else {"data": []})

    client._open_rollout = open_rollout
    client.call = call
    with pytest.raises(host.HostError, match="different thread"):
        client.start("original")
    assert client.thread_id == "original"


def test_adversarial_preferences_rejected_before_saving(repo, monkeypatch):
    del repo
    Path("first.py").write_text("value = 2\n")
    monkeypatch.setattr(driver, "CodexReviewHost", SimulatedHost)
    runner.begin_review_run(branch="feature", provider="codex", arguments="--adversarial --quick", round_id="preferences")
    runner.create_review_bundle(branch="feature")
    with pytest.raises(host.HostError, match="normal reviews"):
        driver.run("feature", review_preferences="Requested focus")
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    assert "codex_review_preferences" not in row


def test_sharded_driver_retries_file_with_suggested_resource_in_same_session(repo, monkeypatch):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES",
                       scope_tests.shard_budget(runner.REVIEW_ROLE_RUBRIC_RESERVE_BYTES + 60_000))
    scope_tests.write_changes()
    scope_tests.write_many(6)
    admission = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="alias")
    assert admission["status"] == "success" and len(admission["shard_ids"]) >= 2, admission
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    shards = scope_tests.current_row()["shards"]
    own, other = (shard["files"][0] for shard in shards[:2])
    retried = []

    class AliasReader(SimulatedHost):
        def turn(self, message):
            report = super().turn(message)
            if retried:
                return report
            delivery = self.on_event.__self__
            ready = delivery.refresh()

            def read(resource, **bounds):
                reply = delivery.respond({"arguments": {"resource_id": resource, **bounds}, "callId": resource})
                complete_result(delivery, reply, resource)
                return json.loads(reply["contentItems"][0]["text"])

            for wrong, expected in (("repo:" + own, "current:" + own),
                                    ("current:" + other, "repo:" + other),
                                    ("base:" + other, "repo:" + other)):
                rejected = read(wrong, start_line=1, end_line=1)
                assert rejected.get("candidates") == [expected], rejected
                assert "only resource_id" in rejected["message"]
                if wrong.startswith("base:"):
                    assert "baseline_known" in rejected["message"]
                assert rejected["status"] == "context_request_rejected" and "content" not in rejected
                delivery = driver.Delivery("feature", "alias", ready)
                assert delivery.refresh() == ready
                content = read(rejected["candidates"][0])["content"]
                if expected.startswith("repo:"):
                    source = json.loads(content)
                    assert source["baseline_known"] is False and source["base_content"] == ""
                    assert source["current_content"] == Path(other).read_text()
                else:
                    assert content == Path(own).read_text()
                retried.append(wrong)
            assert delivery.refresh() == ready
            return report

    monkeypatch.setattr(driver, "CodexReviewHost", AliasReader)
    assert driver.run("feature")["status"] == "success"
    assert len(retried) == 3
    result = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert result["completeness"]["status"] == "COMPLETE", result


def test_sharded_driver_loops_shards_and_resumes_per_shard(repo, monkeypatch):
    del repo
    # Codex inlines the bundled role rubrics; planning reserves their room, so give shards 60 KB each.
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(
        runner.REVIEW_CONTEXT_RESERVE_BYTES + runner.REVIEW_ROLE_RUBRIC_RESERVE_BYTES + 60_000))
    scope_tests.write_changes()
    scope_tests.write_many(6)
    admission = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    assert admission["status"] == "success" and len(admission["shard_ids"]) >= 2, admission
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    monkeypatch.setattr(driver, "CodexReviewHost", SimulatedHost)
    SimulatedHost.resumed = []
    SimulatedHost.interrupt_once = True
    with pytest.raises(host.HostError, match="interrupted"):
        driver.run("feature")
    result = driver.run("feature")
    assert result["status"] == "success"
    assert [item["shard"] for item in result["reviewers"]] == admission["shard_ids"]
    # The interrupted first shard resumed its own saved thread; later shards started fresh threads.
    assert SimulatedHost.resumed[:2] == ["", "thread"]
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    assert set(row["shard_receipts"]["default:monitor"]) == set(admission["shard_ids"])
    assert {key for key in row["context_active"]} == {f"default:monitor#{sid}" for sid in admission["shard_ids"]}
    assert Path(".map/feature/review-agent-monitor.json").exists()
    # Completed shards are reused without redispatch.
    resumed = list(SimulatedHost.resumed)
    again = driver.run("feature")
    assert all(item.get("reused") for item in again["reviewers"])
    assert SimulatedHost.resumed == resumed
    complete = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert complete["completeness"]["status"] == "COMPLETE", complete
    assert complete["code_approval"]["approved"] is True


def interrupted_round(monkeypatch):
    Path("first.py").write_text("value = 2\n")
    runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    monkeypatch.setattr(driver, "CodexReviewHost", SimulatedHost)
    SimulatedHost.resumed = []
    SimulatedHost.interrupt_once = True
    with pytest.raises(host.HostError, match="interrupted"):
        driver.run("feature")
    path = Path(".map/feature/review-verdict-ledger.json")
    ledger = runner._read_review_ledger(path.parent)
    return path, ledger, ledger["convergence"]["rounds"][-1]


def test_lost_thread_restarts_only_its_own_read_progress(repo, monkeypatch):
    del repo
    monkeypatch.setattr(SimulatedHost, "interrupt_resource", "diff")
    path, _, before = interrupted_round(monkeypatch)
    old = next(iter(before["context_sessions"].values()))
    assert old["offsets"]["diff"] > 0

    class Lost(SimulatedHost):
        attempts: ClassVar[list[str]] = []

        def start(self, thread_id=""):
            self.attempts.append(thread_id)
            if thread_id:
                raise host.MissingThread("no rollout")
            return "replacement"

        def probe(self, context_id):
            return {**super().probe(context_id), "thread_id": "replacement"}

        def turn(self, message):
            initial = self.on_tool.__self__.refresh()
            assert initial["remaining"] and initial["agent_id"] == "replacement"
            row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
            saved = row["context_sessions"][initial["session_id"]]
            assert saved["offsets"].get("diff", 0) == 0
            assert set(saved["offsets"]) <= {"prompt"}
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Lost)
    result = driver.run("feature")
    assert result["status"] == "success" and Lost.attempts == ["thread", ""]
    after = json.loads(path.read_text())["convergence"]["rounds"][-1]
    assert after["round_id"] == before["round_id"]
    assert len(after["context_sessions"]) == 2
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["completeness"]["status"] == "COMPLETE"


@pytest.mark.parametrize(("private_verified", "busy_once"), [(True, False), (False, False), (True, True)],
                         ids=["verified", "unverified", "temporary-process-pressure"])
def test_new_tool_routes_only_to_independently_probed_reader(repo, monkeypatch, private_verified, busy_once):
    del repo
    Path("first.py").write_text("changed\\n")
    assert runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    probes = []
    reads = []

    class Isolated(SimulatedHost):
        def __init__(self, *, isolated, **kwargs):
            nonlocal busy_once
            if isolated and busy_once:
                busy_once = False
                with patch.object(host.subprocess, "run", side_effect=BlockingIOError(errno.EAGAIN, "busy")):
                    host.CodexReviewHost(executable=sys.executable, isolated=True)
            super().__init__(**kwargs)
            self.isolated = isolated

        def probe(self, context_id):
            probes.append(self.isolated)
            assert self.on_tool is None
            if not self.isolated or not private_verified:
                host.check_outer_tools({"tools": [{"name": "future", "tools": [{"name": "builtin"}]}]})
            return {**super().probe(context_id), "isolated_catalog": self.isolated}

        def turn(self, message):
            reads.append(self.isolated)
            return super().turn(message)

    monkeypatch.setattr(driver, "CodexReviewHost", Isolated)
    clock = Mock(wraps=driver.time)
    clock.sleep.side_effect = AssertionError("Unverified catalogs must not loop")
    monkeypatch.setattr(driver, "time", clock)
    result = driver.run("feature")
    assert probes == [False, True]
    if not private_verified:
        assert not reads and result["status"] == "incomplete"
        assert result["reviewers"][0]["status"] == "unverified"
        assert "future.builtin" in result["reviewers"][0]["reason"]
        verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
        assert verdict["completeness"]["status"] == "INCOMPLETE" and not verdict["code_approval"]["approved"]
        return
    assert result["status"] == "success" and reads == [True]
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    session = next(iter(row["context_sessions"].values()))
    assert session["host_capability"]["isolated_catalog"]


@pytest.mark.parametrize("permanent", [False, True], ids=["unavailable", "refused"])
def test_failure_in_one_shard_allows_other_shards_to_finish(repo, monkeypatch, permanent):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(
        runner.REVIEW_CONTEXT_RESERVE_BYTES + runner.REVIEW_ROLE_RUBRIC_RESERVE_BYTES + 60_000))
    scope_tests.write_changes()
    scope_tests.write_many(6)
    admission = runner.begin_review_run(branch="feature", provider="codex", mode="lightweight", round_id="host")
    shards = admission["shard_ids"]
    assert len(shards) >= 2
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    class FindingHost(SimulatedHost):
        def turn(self, message):
            report = json.loads(super().turn(message))
            if permanent:
                report["issues"] = [{"severity": "IMPORTANT", "category": "correctness",
                    "file_path": self.covered_files()[0], "description": "A successful monitor shard found a dropped value"}]
            return json.dumps(report)

    monkeypatch.setattr(driver, "CodexReviewHost", FindingHost)
    original = driver._collect_role
    attempts = []

    def collect(branch, round_id, role, entry, ordering, shard, candidate_recheck, timeout):
        attempts.append(shard)
        if len(attempts) == 1:
            if permanent:
                raise host.RejectedTurn("badRequest: fix input")
            raise host.ReaderUnavailable("worker unavailable")
        return original(branch, round_id, role, entry, ordering, shard, candidate_recheck, timeout)

    monkeypatch.setattr(driver, "_collect_role", collect)
    result = driver.run("feature")
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    if permanent:
        ledger = runner._read_review_ledger(Path(".map/feature"))
        assert any("dropped value" in item["claim"] for item in ledger["findings_registry"])
        assert not Path(".map/feature/review-agent-monitor.json").exists()
        assert attempts == shards
        assert result["status"] == "incomplete"
        assert result["reviewers"][0]["reason"] == "badRequest: fix input"
        assert all(r["status"] == "success" for r in result["reviewers"][1:])
        assert verdict["completeness"]["status"] == "INCOMPLETE" and not verdict["code_approval"]["approved"]
    else:
        assert attempts == [*shards, shards[0]]
        assert result["status"] == "success" and verdict["completeness"]["status"] == "COMPLETE"


@pytest.mark.parametrize(("failure", "expected"), [(host.UnverifiedReader, "unverified"), (host.ReaderUnavailable, "unavailable")])
def test_unverified_advisory_lens_does_not_block_required_reviewers(repo, monkeypatch, failure, expected):
    del repo
    Path("first.py").write_text("changed\n")
    assert runner.begin_review_run(branch="feature", provider="codex", mode="full", round_id="host")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"

    def collect(branch, round_id, role, *args):
        if role == "complexity_lens":
            raise failure("advisory reader unavailable")
        return {"status": "success", "reviewer": role}

    monkeypatch.setattr(driver, "_collect_role", collect)
    result = driver.run("feature")
    assert any(item["reviewer"] == "complexity_lens" and item["status"] == expected for item in result["reviewers"])
    assert result["status"] == "success"
    runner.write_review_verdict_ledger(current_run=True, branch="feature")
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    assert row["advisory_results"]["default:complexity_lens"] == {"status": expected, "reason": "advisory reader unavailable"}


@pytest.mark.parametrize("change", ["current-transport", "upgraded-transport", "fetch"])
def test_pending_round_reuses_report_check_and_session(repo, monkeypatch, change):
    import hashlib

    from mapify_cli.delivery.file_copier import _copy_map_path

    if change == "fetch":
        scope_tests.git("update-ref", "refs/remotes/origin/main", "main")
    scripts = Path(".map/scripts")
    scripts.mkdir(parents=True)
    transport = scripts / "local.py"
    transport.write_text("# old transport\n")
    Path("first.py").write_text("value = 2\n")
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(
        runner.REVIEW_CONTEXT_RESERVE_BYTES + runner.REVIEW_ROLE_RUBRIC_RESERVE_BYTES + 60_000))
    scope_tests.write_many(6)
    options = {"branch": "feature", "provider": "codex", "mode": "lightweight", "round_id": "transport",
               "required_checks": ["smoke"], "check_specs": {"smoke": [sys.executable, "-V"]}}
    ledger_path = Path(".map/feature/review-verdict-ledger.json")
    class ShardHost(SimulatedHost):
        resumed: ClassVar[list[str]] = []

        def start(self, thread_id=""):
            self.resumed.append(thread_id)
            self.thread = thread_id or f"thread-{len(self.resumed)}"
            return self.thread

        def probe(self, context_id):
            return {**super().probe(context_id), "thread_id": self.thread}

    with review_writer(monkeypatch, ledger_path, legacy=change == "upgraded-transport") as old:
        admitted = runner.begin_review_run(**options)
        assert admitted["status"] == "success", admitted
        check = runner.run_test_gate(check_id="smoke", branch="feature")
        assert check["passed"], check
        assert runner.create_review_bundle(branch="feature")["status"] == "success"
        old.setattr(driver, "CodexReviewHost", ShardHost)
        ShardHost.resumed = []
        ShardHost.interrupt_once = False
        collect = driver._collect_role

        def interrupt_second(branch, round_id, role, *args):
            if args[2] == admitted["shard_ids"][1]:
                ShardHost.interrupt_once = True
            return collect(branch, round_id, role, *args)

        old.setattr(driver, "_collect_role", interrupt_second)
        with pytest.raises(host.HostError, match="interrupted"):
            driver.run("feature")
    before = runner._read_review_ledger(ledger_path.parent)
    row = before["convergence"]["rounds"][-1]
    first, second = admitted["shard_ids"][:2]
    witness = row["shard_receipts"]["default:monitor"][first]
    report = ledger_path.parent / witness["artifact"]
    digest = hashlib.sha256(report.read_bytes()).hexdigest()
    pending = row["context_active"][f"default:monitor#{second}"]
    assert row["context_sessions"][pending]["offsets"]

    if change == "fetch":
        upstream = repo.parent / "upstream"
        scope_tests.git("worktree", "add", "-q", str(upstream), "main")
        (upstream / "unrelated.txt").write_text("outside the review\n")
        scope_tests.git("-C", str(upstream), "add", "unrelated.txt")
        scope_tests.git("-C", str(upstream), "commit", "-qm", "unrelated change")
        scope_tests.git("fetch", str(upstream), "main:refs/remotes/origin/main")
    else:
        replacement = repo.parent / (repo.name + "-scripts")
        replacement.mkdir()
        (replacement / transport.name).write_text("# fixed transport\n")
        _copy_map_path(replacement, scripts, "next")
        assert "fixed transport" in transport.read_text()
        transport.write_text("# another compatible local fix\n")
    resumed = runner.begin_review_run(**options)
    assert resumed.get("resumed") and resumed["target"] == admitted["target"], resumed
    assert resumed["reusable_checks"] == ["smoke"]
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    session = runner.review_context_status(pending, "transport", branch="feature")
    assert session["session_id"] == pending
    persisted = runner._read_review_ledger(ledger_path.parent)["convergence"]["rounds"][-1]
    assert persisted["context_sessions"][pending]["offsets"] == row["context_sessions"][pending]["offsets"]
    monkeypatch.setattr(driver, "CodexReviewHost", ShardHost)
    ShardHost.resumed = []
    result = driver.run("feature")
    assert ShardHost.resumed[0] == row["context_sessions"][pending]["agent_id"] == "thread-2"
    assert result["status"] == "success" and result["reviewers"][0]["reused"], result
    after = runner._read_review_ledger(ledger_path.parent)
    current, = after["convergence"]["rounds"]
    assert current["context_active"][f"default:monitor#{second}"] == pending
    assert current["shard_receipts"]["default:monitor"][first] == witness
    assert hashlib.sha256(report.read_bytes()).hexdigest() == digest
    assert after["execution_checks"] == before["execution_checks"]
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert verdict["completeness"]["status"] == "COMPLETE", verdict["completeness"]


def test_pending_round_from_an_older_runner_is_resumed_on_a_fresh_thread_without_abandon(repo, monkeypatch):
    del repo
    path, ledger, row = interrupted_round(monkeypatch)
    session = next(iter(row["context_sessions"].values()))
    legacy_id = "0" * 64
    # Simulate a pre-upgrade manifest: different id, registered without the current runner schema stamp.
    row["context_manifests"][legacy_id] = {key: value for key, value in row["context_manifests"][session["context_id"]].items()
                                           if key != "runner_schema"}
    session["context_id"] = legacy_id
    # A real legacy session id was derived from the legacy context id, so it differs from the current one.
    current_sid = next(iter(row["context_sessions"]))
    row["context_sessions"]["legacy-session"] = row["context_sessions"].pop(current_sid)
    row["context_active"] = {key: "legacy-session" for key in row["context_active"]}
    path.write_text(json.dumps(ledger))
    assert driver.run("feature")["status"] == "success"
    assert SimulatedHost.resumed[-1] == ""  # a fresh native thread, not a resume of the old one
    after = json.loads(path.read_text())["convergence"]["rounds"][-1]
    assert after["round_id"] == "host" and "aborted_at" not in after
    assert len([r for r in json.loads(path.read_text())["convergence"]["rounds"]]) == 1
    assert runner.write_review_verdict_ledger(current_run=True, branch="feature")["completeness"]["status"] == "COMPLETE"


def test_context_change_within_the_current_runner_generation_still_fails_closed(repo, monkeypatch):
    del repo
    path, ledger, row = interrupted_round(monkeypatch)
    session = next(iter(row["context_sessions"].values()))
    changed_id = "1" * 64
    row["context_manifests"][changed_id] = {**row["context_manifests"][session["context_id"]],
                                            "runner_schema": runner.REVIEW_CONTEXT_RUNNER_SCHEMA}
    session["context_id"] = changed_id
    current_sid = next(iter(row["context_sessions"]))
    row["context_sessions"]["changed-session"] = row["context_sessions"].pop(current_sid)
    row["context_active"] = {key: "changed-session" for key in row["context_active"]}
    path.write_text(json.dumps(ledger))
    with pytest.raises(host.HostError, match="context changed"):
        driver.run("feature")


def test_delivery_missing_path_recovers_after_restart_without_transfer(repo):
    del repo
    delivery = admitted_delivery()
    state = delivery.state
    ledger = Path(".map/feature/review-verdict-ledger.json")
    before = ledger.read_bytes()
    for _ in range(2):
        delivery = driver.Delivery("feature", "host", state)
        response = delivery.respond({"arguments": {"resource_id": "repo:dependency_guess.py"}, "callId": "miss"})
        result = json.loads(response["contentItems"][0]["text"])
        assert response["success"] is False
        assert result["status"] == "context_request_rejected", result
        assert delivery.pending is None
        complete_result(delivery, response, "miss")
        assert delivery.transfers == 0
        assert ledger.read_bytes() == before
    response = delivery.respond({"arguments": {"resource_id": "repo:dependency.py"}, "callId": "corrected"})
    assert response["success"] is True
    complete_result(delivery, response, "corrected")
    assert delivery.transfers == 1
    assert delivery.refresh()["pending_chunk"] is None


@pytest.mark.parametrize("adversarial", [False, True])
def test_pending_candidate_recheck_recaptures_all_clear_readers(repo, monkeypatch, adversarial):
    del repo
    Path("first.py").write_text("value = 2\n")
    current = {"file_path": "first.py", "revision": "current", "quote": "value = 2"}
    baseline = {"file_path": "first.py", "revision": "baseline", "quote": "value = 1"}
    issue = {"severity": "IMPORTANT", "category": "correctness", "bug_class": "wrong_value", "cause": "value changed",
             "failure_scenario": "consumer reads value 2", "description": "Consumer expects value 1",
             "reach_evidence": "public module value", "was_present_before_pr": False, "evidence_refs": [current],
             "reachability": {"status": "reachable", "reason": "value is public", "evidence_refs": [current]},
             "baseline_attribution": {"status": "introduced", "reason": "baseline uses 1", "evidence_refs": [current, baseline]},
             "problem": "first.py:1 consumer receives 2", "current_code": "value = 2", "proposed_code": "value = 1",
             "why_better": "Restores the expected value", "cost": "none", "file_path": "first.py"}
    candidate = {**{key: issue[key] for key in ("bug_class", "cause", "failure_scenario", "evidence_refs")},
                 "candidate_id": "C-1", "dismissal_reason": "Assumed no consumers", "dismissal_invariant": "No caller reads value"}

    class RecheckHost(SimulatedHost):
        resumed: ClassVar[list[str]] = []
        messages: ClassVar[list[str]] = []

        def start(self, thread_id=""):
            self.resumed.append(thread_id)
            self.thread_id = thread_id or f"thread-{len(self.resumed)}"
            self.rechecking = False
            return self.thread_id

        def probe(self, context_id="context"):
            return {**super().probe(context_id), "thread_id": self.thread_id}

        def turn(self, message):
            self.messages.append(message)
            if "Reviewer role: " in message:
                self.role = message.split("Reviewer role: ", 1)[1].split(".", 1)[0]
            self.rechecking |= "CANDIDATE RECHECK" in message
            payload = json.loads(super().turn(message))
            payload["discarded_candidates"] = [candidate] if not self.rechecking and self.role in {"monitor", "blind"} else []
            if self.role == "monitor":
                payload["issues"] = [issue] if self.rechecking else [
                    {**issue, "bug_class": "different", "cause": "another issue recorded before recheck"}]
            else:
                payload.update(all_clear=not self.rechecking, findings=[issue] if self.rechecking else [],
                               checks_performed=["source and baseline"], reviewer=self.role)
            return json.dumps(payload)

    reviewers = ["blind", "edge_case", "acceptance", "user_experience", "maintainer"] if adversarial else ["monitor"]
    runner.begin_review_run(branch="feature", provider="codex", round_id="candidate",
        mode="full" if adversarial else "lightweight", review_mode="adversarial" if adversarial else "normal",
        arguments="--adversarial" if adversarial else "", scheduled_reviewers=reviewers)
    runner.create_review_bundle(branch="feature")
    monkeypatch.setattr(driver, "CodexReviewHost", RecheckHost)
    driver.run("feature")
    runner.write_review_verdict_ledger(current_run=True, branch="feature")
    path = Path(".map/feature/review-verdict-ledger.json")
    ledger = json.loads(path.read_text())
    assert ledger["candidate_audit"]["status"] == "incomplete"
    identifier = ledger["discarded_candidates"][0]["id"]
    resumed = len(RecheckHost.resumed)
    assert all(item.get("reused") for item in driver.run("feature")["reviewers"])
    assert len(RecheckHost.resumed) == resumed
    with pytest.raises(host.HostError, match="Unknown discarded candidate"):
        driver.run("feature", recheck_candidates=["RVC-unknown"])
    stale = json.loads(path.read_text())
    stale["discarded_candidates"][0]["binding"] = "stale"
    path.write_text(json.dumps(stale))
    with pytest.raises(host.HostError, match="binding is stale"):
        driver.run("feature", recheck_candidates=[identifier])
    path.write_text(json.dumps(ledger))
    canonical = path.parent / ("review-agent-adversarial.json" if adversarial else "review-agent-monitor.json")
    write = runner._write_text_file

    def deny_mirror(target, text):
        if target == canonical:
            raise OSError("mirror unavailable")
        write(target, text)

    with monkeypatch.context() as fault:
        fault.setattr(runner, "_write_text_file", deny_mirror)
        result = driver.run("feature", recheck_candidates=[identifier])
    assert result["mirror_pending"]
    assert json.loads((path.parent / "codex-review-progress.json").read_text())["mirror_pending"]
    assert all(not item.get("reused") for item in result["reviewers"])
    assert len(RecheckHost.resumed) == 2 * len(reviewers)
    assert all(RecheckHost.resumed[len(reviewers):])
    verdict = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert not verdict.get("mirror_pending")
    assert canonical.read_bytes() == canonical.with_suffix(".recheck.json").read_bytes()
    ledger = json.loads(path.read_text())
    finding = next(row for row in ledger["findings_registry"] if row.get("bug_class") == issue["bug_class"])
    assert finding["validation"]["verdict"] == "confirmed", finding
    entry = ledger["discarded_candidates"][0]
    audit = path.parent / "parent-audit.json"
    audit.write_text(json.dumps({"schema_version": 1, "audits": [{"candidate_id": identifier, "binding": entry["binding"],
        "verdict": "restored", "reason": "Independent recapture establishes the original defect", "finding_id": finding["id"]}]}))
    runner.write_review_verdict_ledger(current_run=True, branch="feature", candidate_audit_file=str(audit))
    ledger = json.loads(path.read_text())
    assert ledger["candidate_audit"]["status"] == "complete"
    assert len(ledger["convergence"]["rounds"]) == 1
    assert not ledger["code_approval"]["approved"]  # the restored defect still gates the change
    with pytest.raises(host.HostError, match="terminal"):
        driver.run("feature", recheck_candidates=[identifier])


def test_candidate_recheck_routes_dependency_witnesses_to_the_original_shard():
    candidate = {"id": "RVC-1", "source_shard": "S1", "evidence_refs": [{"file_path": "dependency.py"}]}
    shards = [{"id": "S1", "files": ["first.py"]}, {"id": "S2", "files": ["second.py"]}]
    messages = driver._candidate_recheck_messages([candidate], shards)
    assert json.loads(messages["S1"]) == [candidate]
    assert messages["S2"] == ""
    # One routed hypothesis must not hide a second one outside the admitted scope.
    outside = {"id": "RVC-2", "evidence_refs": [{"file_path": "outside.py"}]}
    with pytest.raises(host.HostError, match="outside the admitted shards"):
        driver._candidate_recheck_messages([candidate, outside], shards)


def test_delivery_respond_emits_monotonic_elapsed_without_mutating_prompt_or_breaking_ack(
    repo, monkeypatch
):
    del repo
    Path("first.py").write_text("value = 2\n")
    admission = runner.begin_review_run(
        branch="feature", provider="codex", mode="lightweight", round_id="host-timing"
    )
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    prompts_before = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    state = runner.bind_review_context(
        "monitor",
        prompts_before["context_transport"]["context_id"],
        "thread",
        "host-timing",
        branch="feature",
    )

    ticks = iter([100.0, 105.0, 103.0, 112.5, 118.0])  # 103.0 tests backward skew
    delivery = driver.Delivery(
        "feature",
        "host-timing",
        state,
        timeout_seconds=300.0,
        started_monotonic=100.0,
        clock=lambda: next(ticks),
    )

    seen_elapsed: list[float] = []
    # 1. Argument rejection carries elapsed_seconds & timeout_seconds.
    bad_resp = delivery.respond({"arguments": {"bad_arg": 1}, "callId": "bad-1"})
    assert bad_resp["success"] is False
    bad_payload = json.loads(bad_resp["contentItems"][0]["text"])
    seen_elapsed.append(bad_payload["elapsed_seconds"])
    assert bad_payload["timeout_seconds"] == 300.0

    # 2. Normal chunk delivery + ACK proof.
    chunk_resp = delivery.respond({"arguments": {}, "callId": "chunk-1"})
    assert chunk_resp["success"] is True
    chunk_payload = json.loads(chunk_resp["contentItems"][0]["text"])
    seen_elapsed.append(chunk_payload["elapsed_seconds"])
    assert chunk_payload["timeout_seconds"] == 300.0
    complete_result(delivery, chunk_resp, "chunk-1")
    assert delivery.transfers == 1

    # 3. Subsequent delivery/reject with backward clock tick stays monotonic (not below prior).
    rej_resp = delivery.respond({"arguments": {"resource_id": "nonexistent.py"}, "callId": "bad-2"})
    assert rej_resp["success"] is False
    rej_payload = json.loads(rej_resp["contentItems"][0]["text"])
    seen_elapsed.append(rej_payload["elapsed_seconds"])

    # 4. Consume remaining chunks until context_ready.
    ready_payload = None
    for idx in range(20):
        ticks = iter([112.5 + idx, 118.0 + idx])  # keep clock monotonic if needed
        delivery._clock = lambda value=112.5 + idx: value  # type: ignore[method-assign]
        resp = delivery.respond({"arguments": {}, "callId": f"step-{idx}"})
        payload = json.loads(resp["contentItems"][0]["text"])
        seen_elapsed.append(payload["elapsed_seconds"])
        if payload["status"] == "context_ready":
            ready_payload = payload
            break
        complete_result(delivery, resp, f"step-{idx}")

    assert ready_payload is not None
    assert ready_payload["timeout_seconds"] == 300.0
    assert seen_elapsed == sorted(seen_elapsed)
    assert seen_elapsed[0] == 0.0
    assert seen_elapsed[-1] >= 12.5
    for forbid in ("remaining_context_tokens", "context_window_remaining", "remaining_seconds"):
        assert forbid not in chunk_payload
        assert forbid not in ready_payload

    # Base role prompt and previously built prompts remain byte-for-byte identical.
    prompts_after = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    assert prompts_after["prompt"] == prompts_before["prompt"]
    assert "elapsed_seconds" not in prompts_after["prompt"]


def test_codex_review_driver_keeps_base_prompt_immutable_with_timeout(repo, monkeypatch):
    del repo
    Path("first.py").write_text("value = 2\n")
    prompts_sent: list[str] = []

    class RecordingHost(SimulatedHost):
        def turn(self, message):
            prompts_sent.append(message)
            return super().turn(message)

    runner.begin_review_run(
        branch="feature",
        provider="codex",
        round_id="host-e2e",
        mode="lightweight",
        scheduled_reviewers=["monitor"],
    )
    runner.create_review_bundle(branch="feature")
    monkeypatch.setattr(driver, "CodexReviewHost", RecordingHost)
    driver.run("feature", timeout=240.0)
    assert len(prompts_sent) == 1
    assert "elapsed_seconds" not in prompts_sent[0]
