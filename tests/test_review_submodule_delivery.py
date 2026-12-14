"""Model-free public delivery proofs with a real large parent/submodule census."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.review_paraphrase_helpers import with_paraphrase
from tests.review_submodule_fixtures import (
    commit_all,
    git_at,
    inherited_git_settings,
    init_repository,
    make_repository,
)
from tests.test_review_trusted_policy import runner

ROOT = Path(__file__).resolve().parents[1]
ROUND = "submodule-delivery"
# Both providers validate a 10,850-entry repository with 26 live submodules.
# Under xdist this can take longer than CI's five minutes on macOS.
LARGE_DELIVERY_TIMEOUT = 1800


def private_environment(root):
    """Keep installer permissions, locks and observer config outside the Git census."""
    home = root.parent / ".review-test-home"
    home.mkdir(parents=True, exist_ok=True)
    config = home / ".gitconfig"
    if not config.exists():
        config.write_text("")
    env = dict(os.environ)
    for key in inherited_git_settings() | {"CLAUDE_PROJECT_DIR", "MAP_UPDATE_PARENT_LEASE"}:
        env.pop(key, None)
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
               XDG_DATA_HOME=str(home / ".local/share"), XDG_STATE_HOME=str(home / ".local/state"),
               CODEX_HOME=str(home / ".codex"), CLAUDE_CONFIG_DIR=str(home / ".claude"),
               GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
    return env


def isolate_controller(root, monkeypatch):
    env = private_environment(root)
    for key in tuple(os.environ):
        if key not in env:
            monkeypatch.delenv(key)
    for key, value in env.items():
        if os.environ.get(key) != value:
            monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def private_user_home(tmp_path, monkeypatch):
    isolate_controller(tmp_path / "parent", monkeypatch)


def install(root, provider="claude", checkout=ROOT):
    """Use this checkout's installer, including when testing the pinned old bundle."""
    env = private_environment(root)
    env.update(PYTHONPATH=str(checkout / "src"))
    result = subprocess.run(
        [sys.executable, "-m", "mapify_cli", "init", ".", "--provider", provider,
         "--no-git", "--force", "--mcp", "none"], cwd=root, env=env,
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    home = Path(env["HOME"])
    assert not home.is_relative_to(root)
    if provider == "claude":
        permissions = json.loads((home / ".claude/settings.json").read_text())["permissions"]
        assert "Bash(git status *)" in permissions["allow"]


def repository(root, monkeypatch, *, large=False, provider=None):
    """Census after installation: gitlinks are parent entries; child paths are separate."""
    parent = root / "parent"
    isolate_controller(parent, monkeypatch)
    init_repository(parent)
    (parent / ".gitignore").write_text(".map/\n")
    if provider:
        install(parent, provider)
        if provider == "codex":
            assert (parent / ".codex/agents/review-reader.toml").is_file()
            assert (parent / ".agents/skills/map-review/SKILL.md").is_file()
            assert not (parent / ".claude").exists()
        else:
            assert (parent / ".claude/agents/review-reader.md").is_file()
            assert (parent / ".claude/skills/map-review/SKILL.md").is_file()
            assert not (parent / ".codex").exists()
            assert not (parent / ".agents").exists()
    source = root / "child-source"
    init_repository(source)
    (source / "leaf.txt").write_text("child = 1\n")
    commit_all(source, "child base")
    children = []
    for index in range(26 if large else 1):
        name = f"module{index:02}"
        git_at(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), name)
        children.append(name)
    code = parent / "code"
    code.mkdir()
    changed = [f"code/f{index:04}.txt" for index in range(82 if large else 1)]
    for name in changed:
        (parent / name).write_text("value = 1\n")
    git_at(parent, "add", "--all")
    regular = [item for item in git_at(parent, "ls-files", "--stage").splitlines()
               if not item.startswith("160000 ")]
    if large:
        filler = parent / "unchanged"
        filler.mkdir()
        for index in range(10824 - len(regular)):
            (filler / f"p{index:05}.txt").write_text("unchanged\n")
    commit_all(parent, "parent base after installation")
    git_at(parent, "checkout", "-qb", "feature")
    for name in changed:
        (parent / name).write_text("value = 2\n")
    commit_all(parent, "parent changes")
    monkeypatch.chdir(parent)
    stage = git_at(parent, "ls-files", "--stage").splitlines()
    gitlinks = [line.split("\t", 1)[1] for line in stage if line.startswith("160000 ")]
    regular_names = [line.split("\t", 1)[1] for line in stage if not line.startswith("160000 ")]
    census = {"gitlinks": gitlinks, "regular_count": len(regular_names),
              "parent_count": len(stage), "changed": git_at(parent, "diff", "--name-only", "main").splitlines(),
              "children": {name: git_at(parent / name, "ls-files").splitlines() for name in children},
              "nested": {}}
    assert census["changed"] == changed
    assert census["children"] == {name: ["leaf.txt"] for name in children}
    if large:
        assert len(gitlinks) == 26 and census["regular_count"] == 10824 and len(stage) == 10850
    return parent, census


@pytest.mark.parametrize("build", [make_repository, repository])
def test_fixture_owns_git_objects(tmp_path, monkeypatch, build):
    external = tmp_path / "external-objects"
    external.mkdir()
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(external))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgSign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "invalid")
    build(tmp_path, monkeypatch)
    assert not list(external.iterdir())
    assert "GIT_OBJECT_DIRECTORY" not in os.environ
    assert not {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"} & os.environ.keys()
    assert git_at(tmp_path / "parent", "cat-file", "-t", "HEAD") == "commit"


class Computations:
    """Count the actual supplied runtime, never a helper's closed-over generated runner."""

    def __init__(self, module):
        self.module, self.calls = module, 0
        self.original = module._review_target_compute

    def __enter__(self):
        def counted(*args, **kwargs):
            self.calls += 1
            return self.original(*args, **kwargs)
        self.module._review_target_compute = counted
        return self

    def __exit__(self, *exc):
        self.module._review_target_compute = self.original

    def warm(self, binding=None):
        # Two hits inside the racy window still lose their content hashes as inputs age.
        time.sleep(self.module._REVIEW_RACY_NS / 1_000_000_000 + 0.1)
        for _ in range(16):
            target = self.module._review_target(binding or {})
            before = self.calls
            again = self.module._review_target(binding or {})
            if self.calls == before:
                assert target == again
                return target
            time.sleep(1)
        raise AssertionError(f"unchanged initialized submodules never reached zero-computation reuse; full_computations={self.calls}")


def admit(module, *, provider="claude", capability_profile="review-reader", mode="normal"):
    admitted = module.begin_review_run(round_id=ROUND, provider=provider, branch="feature", mode=mode,
                                       capability_profile=capability_profile)
    assert admitted["status"] == "success", admitted
    assert module.create_review_bundle(branch="feature")["status"] == "success"
    contexts = []
    for shard in admitted.get("shard_ids", [""]):
        rubrics = __import__("codex_review_runner").ROLE_RUBRICS if provider == "codex" else None
        built = module.build_review_prompts(branch="feature", shard=shard, pack_sources=True, role_rubrics=rubrics)
        assert built["status"] == "success", built
        for role in admitted["scheduled_reviewers"]:
            entry = built["prompts"][role]
            bound = module.bind_review_context(role, entry["context_transport"]["context_id"],
                                               f"model-free-{role}-{shard}", ROUND, branch="feature")
            assert bound["status"] == "context_pending", bound
            contexts.append({"state": bound, "shard": shard})
    assert len(contexts) == admitted["reviewer_sessions"]
    return admitted, contexts


def status(module, state):
    return module.review_context_status(state["session_id"], ROUND, branch="feature")


def serve(module, state, resource="*required", *, delivery="file"):
    request = {"type": "context_request", "context_id": state["context_id"],
               "resource_id": resource, "offset": 0}
    return module.serve_review_context(state["reviewer"], json.dumps(request), ROUND, branch="feature",
                                       session_id=state["session_id"], agent_id=state["agent_id"], delivery=delivery)


def file_ack(state, served):
    """Read the actual public served file and derive its proof from every visible fragment."""
    raw = Path(served["path"]).read_bytes()
    assert len(raw) == served["bytes"] and hashlib.sha256(raw).hexdigest() == served["sha256"]
    lines = raw.decode().split("\n")
    header = re.match(r"^proof: (\d+) fragments, each a standalone lowercase hex token of exactly (\d+) characters", lines[1])
    assert header, lines[1]
    fragments = re.findall(rf"(?<![0-9A-Za-z])[0-9a-f]{{{header[2]}}}(?![0-9A-Za-z])", "\n".join(lines[2:]))
    assert len(fragments) == int(header[1])
    return {"type": "context_ack", "session_id": state["session_id"], "context_id": served["context_id"],
            "resource_id": served["resource_id"], "sha256": served["sha256"], "nonce": "".join(fragments)}


def ack(module, state, payload):
    return module.ack_review_context(state["session_id"], state["agent_id"], json.dumps(payload), ROUND, branch="feature")


def envelope(state, required):
    return with_paraphrase({"verdict": "approved", "issues": [],
                           "receipt": {"covered_files": required, "skipped_files": [], "denied_access": [], "check_evidence": []},
                           "context_receipt": {"session_id": state["session_id"],
                                               "finalization_token": state["finalization_token"]}})


def capture(module, context, payload):
    return module.capture_review_output(context["state"]["reviewer"], json.dumps(payload), ROUND,
                                        branch="feature", shard=context["shard"])


def deliver_files(module, contexts, required):
    """Complete every admitted shard/role through genuine file ACKs, with replay controls."""
    results = []
    for index, context in enumerate(contexts):
        state = context["state"]
        served = serve(module, state)
        assert served["type"] == "context_file" and "source_pack" in served["resources"], served
        if index == 0:
            assert serve(module, state) == served
            pending = status(module, state)
            assert pending["status"] == "context_pending" and "finalization_token" not in pending
        proof = file_ack(state, served)
        ready = ack(module, state, proof)
        assert ready["status"] == "context_ready", ready
        if index == 0:
            assert ack(module, state, proof) == ready
            assert status(module, state) == ready
        context["ready"], context["proof"] = ready, proof
        payload = envelope(ready, required)
        result = capture(module, context, payload)
        assert result["status"] == "success", result
        if index == 0:
            assert capture(module, context, payload) == result
        results.append(result)
    assert_all_captured(contexts, results)
    return results


def assert_all_captured(contexts, results):
    """The last capture for every role must merge all actual admitted shards."""
    latest = {context["state"]["reviewer"]: result for context, result in zip(contexts, results, strict=True)}
    shards = sorted({context["shard"] for context in contexts if context["shard"]})
    for result in latest.values():
        if shards:
            assert result["merged"] is True and result["shards_missing"] == []
            assert result["shards_captured"] == shards


@pytest.mark.timeout(LARGE_DELIVERY_TIMEOUT)
def test_large_warmed_public_delivery(tmp_path, monkeypatch):
    parent, census = repository(tmp_path, monkeypatch, large=True, provider="claude")
    with Computations(runner) as counted:
        target = counted.warm()
        assert len(target["context_files"]) == census["parent_count"] == 10850
        assert target["required_files"] == census["changed"] and len(census["changed"]) == 82
        assert not any(name.startswith(tuple(child + "/" for child in census["gitlinks"])) for name in target["context_files"])
        admitted, contexts = admit(runner, mode="lightweight")
        assert admitted["mode"] == "lightweight" and admitted["scheduled_reviewers"] == ["monitor"]
        counted.warm()
        before = counted.calls
        results = deliver_files(runner, contexts, target["required_files"])
        assert counted.calls == before, "public status/serve/ACK/capture repeated full target computation"
        assert len(results) == admitted["reviewer_sessions"]
        assert runner._review_target({}) == counted.original({})
        assert counted.calls == before
        (parent / census["gitlinks"][0] / "leaf.txt").write_text("child = 9\n")
        dirty = counted.warm()
        assert dirty == counted.original({}) and dirty["reusable"] is False
        assert census["gitlinks"][0] in dirty["required_files"]


@pytest.mark.parametrize("control", ["complete", "missing_ack", "denied", "wrong_capability", "stale"])
def test_delivery_gate_controls(tmp_path, monkeypatch, control):
    parent, _ = repository(tmp_path, monkeypatch, provider="claude")
    admitted, contexts = admit(runner, mode="lightweight",
                               capability_profile="wrong-profile" if control == "wrong_capability" else "review-reader")
    context = contexts[0]
    state = context["state"]
    ledger = parent / ".map/feature/review-verdict-ledger.json"
    if control == "missing_ack":
        served = serve(runner, state)
        before = ledger.read_bytes()
        early = with_paraphrase({"verdict": "approved", "issues": []})
        assert capture(runner, context, early)["status"] == "error"
        assert status(runner, state)["status"] == "context_pending"
        assert ledger.read_bytes() == before
        ready = ack(runner, state, file_ack(state, served))
        assert ready["status"] == "context_ready"
        assert capture(runner, context, envelope(ready, admitted["target"]["required_files"]))["status"] == "success"
        return
    deliver_files(runner, contexts, admitted["target"]["required_files"])
    if control == "stale":
        before = ledger.read_bytes()
        (parent / "module00/leaf.txt").write_text("child = 7\n")
        assert status(runner, state)["status"] == "error"
        assert serve(runner, state, "prompt")["status"] == "error"
        assert ack(runner, state, context["proof"])["status"] == "error"
        assert capture(runner, context, envelope(context["ready"], admitted["target"]["required_files"]))["status"] == "error"
        assert ledger.read_bytes() == before
        return
    if control == "denied":
        denied = envelope(context["ready"], [])
        denied["receipt"]["denied_access"] = admitted["target"]["required_files"]
        assert capture(runner, context, denied)["status"] == "success"
    result = runner.write_review_verdict_ledger(current_run=True, round_id=ROUND, branch="feature")
    assert result["status"] == "success", result
    published = json.loads(ledger.read_text())
    if control == "complete":
        assert published["completeness"]["status"] == "COMPLETE", published["completeness"]
        assert published["computed_verdict"] == "PROCEED"
        assert published["code_approval"]["approved"] is True
        return
    assert published["completeness"]["status"] != "COMPLETE"
    reasons = " ".join(published["completeness"]["reasons"])
    assert ("required access denied" in reasons if control == "denied" else "capability" in reasons.lower())
    assert published["computed_verdict"] != "PROCEED"
