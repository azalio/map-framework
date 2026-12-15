"""Installed imports, process restart, managed refresh and renderer parity proofs."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from mapify_cli.delivery.managed_file_copier import extract_metadata
from mapify_cli.delivery.template_renderer import render_tree
from tests.test_review_submodule_delivery import (
    LARGE_DELIVERY_TIMEOUT,
    ROOT,
    ROUND,
    Computations,
    ack,
    admit,
    assert_all_captured,
    capture,
    deliver_files,
    envelope,
    file_ack,
    install,
    private_environment,
    private_user_home,
    repository,
    serve,
    status,
)

BASELINE = "cdf8eed534e8880b6f69ffec27af32ed3193fb14"
__all__ = ["private_user_home"]


def archive_baseline(root):
    """Export immutable objects only; do not touch the active index, HEAD or worktree."""
    archive = subprocess.run(["git", "archive", BASELINE, "src"], cwd=ROOT, env=private_environment(root),
                             capture_output=True, check=True)
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as source:
        source.extractall(root, filter="data")
    return root


def child(root, operation, *, checkout=ROOT, provider="claude", expected_success=True) -> Any:
    scripts = root / ".map/scripts"
    # Intent: import installed siblings before the proof helpers can import a generated runner.
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import map_step_runner
import codex_review_runner
assert Path(map_step_runner.__file__).resolve() == Path(sys.argv[1], 'map_step_runner.py').resolve()
assert Path(codex_review_runner.__file__).resolve() == Path(sys.argv[1], 'codex_review_runner.py').resolve()
assert codex_review_runner.runner is map_step_runner
sys.path.insert(0, sys.argv[2])
from tests.test_review_submodule_install import worker
worker(map_step_runner, codex_review_runner, sys.argv[3], sys.argv[4])
"""
    env = private_environment(root)
    env.update(PYTHONPATH=str(checkout / "src"))
    result = subprocess.run([sys.executable, "-c", code, str(scripts), str(ROOT), operation, provider],
                            cwd=root, env=env, capture_output=True, text=True, timeout=1800, check=False)
    if expected_success:
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)
    return result


def codex_complete(module, driver, contexts, required):
    """Simulate both genuine host events, without fabricating a reader capability witness."""
    completed = []
    for context in contexts:
        delivery = driver.Delivery("feature", ROUND, context["state"])
        resources = set()
        while delivery.state["status"] == "context_pending":
            call_id = f"model-free-{len(completed)}-{delivery.transfers}"
            response = delivery.respond({"callId": call_id, "arguments": {}})
            assert response["success"] is True
            resources.add(json.loads(response["contentItems"][0]["text"])["resource_id"])
            first = not completed and delivery.transfers == 0
            pending: dict[str, Any] = status(module, context["state"]) if first else {}
            if first:
                assert pending["status"] == "context_pending" and pending["pending_chunk"]
            params = {"threadId": context["state"]["agent_id"]}
            delivery.observe({"method": "item/completed", "params": {**params, "item": {
                "type": "dynamicToolCall", "tool": "review_context", "id": call_id,
                "status": "completed", **response}}})
            if first:
                assert status(module, context["state"])["remaining"] == pending["remaining"]
            delivery.observe({"method": "rawResponseItem/completed", "params": {**params, "item": {
                "type": "custom_tool_call_output", "output": [{"type": "input_text",
                "text": response["contentItems"][0]["text"]}]}}})
            assert delivery.pending is None
        ready = delivery.refresh()
        assert ready["status"] == "context_ready" and delivery.transfers > 0
        assert "source_pack" in resources
        context["ready"] = ready
        result = capture(module, context, envelope(ready, required))
        assert result["status"] == "success", result
        completed.append(result)
    assert_all_captured(contexts, completed)
    return completed


def worker(module, driver, operation, provider):
    """Executed only in the child interpreter; counters wrap its actual installed implementation."""
    root = Path.cwd()
    from tests import test_review_submodule_delivery as helpers

    assert helpers.runner is module and driver.runner is module
    assert Path.home().resolve() == (root.parent / ".review-test-home").resolve()
    assert Path(os.environ["XDG_CONFIG_HOME"]).is_relative_to(Path.home())
    saved = root / ".map/feature/submodule-proof-input.json"
    ledger = root / ".map/feature/review-verdict-ledger.json"
    output: dict[str, Any]
    with Computations(module) as counted:
        if operation in {"prepare", "old_pending"}:
            target = counted.warm()
            admitted, contexts = admit(module, provider=provider,
                                       mode="lightweight" if operation == "prepare" else "normal")
            if operation == "prepare":
                assert admitted["mode"] == "lightweight" and admitted["scheduled_reviewers"] == ["monitor"]
            counted.warm()
            before = counted.calls
            for context in contexts:
                assert status(module, context["state"])["status"] == "context_pending"
            if operation == "old_pending":
                first = contexts[0]["state"]
                served = serve(module, first, first["remaining"][0]["resource_id"])
                advanced = ack(module, first, file_ack(first, served))
                assert advanced["status"] == "context_pending"
                assert advanced["remaining_count"] < first["remaining_count"]
                contexts[0]["state"] = advanced
            saved.write_text(json.dumps({"admitted": admitted, "contexts": contexts, "target": target}))
            assert counted.calls == before
            output = {"sessions": len(contexts), "admitted": admitted, "target": target}
        elif operation in {"resume", "upgrade"}:
            data = json.loads(saved.read_text())
            for context in data["contexts"]:
                state = context["state"]
                restored = status(module, state)
                assert restored["status"] == "context_pending"
                for field in ("remaining", "remaining_count", "pending_chunk"):
                    assert restored[field] == state[field], field
            if operation == "resume":
                assert counted.calls == 0, "fresh installed interpreter recomputed a warmed target"
            else:
                assert counted.calls > 0, "old schema/runtime cache must recover by recomputing"
                counted.warm()
            before = counted.calls
            results = (codex_complete(module, driver, data["contexts"], data["target"]["required_files"])
                       if provider == "codex" else deliver_files(module, data["contexts"], data["target"]["required_files"]))
            assert len(results) == data["admitted"]["reviewer_sessions"]
            assert counted.calls == before, "installed delivery recomputed unchanged inputs"
            assert module._review_target({}) == counted.original({}) == data["target"]
            assert counted.calls == before
            saved.write_text(json.dumps(data))
            output = {"sessions": len(results), "warm_computations": counted.calls - before,
                      "target": data["target"], "results": results}
        elif operation == "upgrade_cross_policy":
            data = json.loads(saved.read_text())
            ledger_before = ledger.read_bytes()
            ledger_row = json.loads(ledger_before)["convergence"]["rounds"][-1]
            assert "evaluator" in ledger_row["binding"]["scheduled_reviewers"]
            assert module._validate_review_run(ledger_row["binding"]) is None
            assert (
                module._review_policy(
                    ledger_row["binding"],
                    trusted_policy=data["target"]["trusted_policy"],
                )
                != ledger_row["policy_hash"]
            )
            for context in data["contexts"]:
                restored = status(module, context["state"])
                assert restored["status"] == "error"
                assert (
                    "Review snapshot, policy or bundle changed during context delivery"
                    in str(restored.get("message", ""))
                )
            assert counted.calls > 0, "old schema/runtime cache must recover by recomputing"
            current_target = module._review_target({})
            assert current_target == counted.original({})
            assert current_target["policy_hash"] != data["target"]["policy_hash"]
            assert {k: v for k, v in current_target.items() if k != "policy_hash"} == {
                k: v for k, v in data["target"].items() if k != "policy_hash"
            }
            assert ledger.read_bytes() == ledger_before
            abandoned = module.abandon_review_round(
                ROUND, "reviewer policy upgraded", branch="feature"
            )
            assert abandoned["status"] == "success", abandoned
            fresh = module.begin_review_run(
                round_id="post-upgrade",
                provider=provider,
                branch="feature",
                mode="normal",
            )
            assert fresh["status"] == "success", fresh
            assert "evaluator" not in fresh["scheduled_reviewers"]
            output = {
                "cross_policy_refused": True,
                "computations": counted.calls,
                "target": current_target,
                "fresh_reviewers": fresh["scheduled_reviewers"],
            }
        elif operation == "stale":
            data = json.loads(saved.read_text())
            before = ledger.read_bytes()
            for context in data["contexts"]:
                state = context["state"]
                assert status(module, state)["status"] == "error"
                assert serve(module, state, "prompt", delivery="chunk")["status"] == "error"
                assert capture(module, context, envelope(context["ready"], data["target"]["required_files"]))["status"] == "error"
                if "proof" in context:
                    assert ack(module, state, context["proof"])["status"] == "error"
            assert ledger.read_bytes() == before
            assert counted.calls > 0
            output = {"stale_refused": True, "computations": counted.calls}
        elif operation == "warm_fault":
            # The pinned product has no submodule hit. This is a real assertion failure, not setup failure.
            counted.warm()
            output = {"warm": True}
        elif operation == "environment":
            output = {key: os.environ[key] for key in ("HOME", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
                                                       "GIT_CONFIG_GLOBAL")}
        else:
            raise AssertionError(f"unknown proof operation: {operation}")
    output["runtime"] = str(Path(module.__file__).resolve())
    output["sha256"] = hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
    output["driver_runtime"] = str(Path(driver.runner.__file__).resolve())
    print(json.dumps(output))


@pytest.mark.timeout(LARGE_DELIVERY_TIMEOUT)
def test_installed_delivery_in_fresh_processes(tmp_path, monkeypatch):
    root, census = repository(tmp_path, monkeypatch, large=True, provider="codex")
    prepared = child(root, "prepare", provider="codex")
    assert len(prepared["target"]["context_files"]) == census["parent_count"] == 10850
    assert len(prepared["target"]["required_files"]) == len(census["changed"]) == 82
    assert len(census["gitlinks"]) == 26 and census["regular_count"] == 10824
    resumed = child(root, "resume", provider="codex")
    runtime = root / ".map/scripts/map_step_runner.py"
    for result in (prepared, resumed):
        assert result["runtime"] == result["driver_runtime"] == str(runtime.resolve())
        assert result["sha256"] == hashlib.sha256(runtime.read_bytes()).hexdigest()
    assert resumed["sessions"] == prepared["sessions"] and resumed["warm_computations"] == 0
    assert resumed["target"] == prepared["target"]
    ledger = root / ".map/feature/review-verdict-ledger.json"
    before = ledger.read_bytes()
    (root / "module00/leaf.txt").write_text("changed after process restart\n")
    assert child(root, "stale", provider="codex")["stale_refused"] is True
    assert ledger.read_bytes() == before


def test_generated_and_installed_cache_parity(tmp_path, monkeypatch):
    rendered = tmp_path / "rendered"
    render_tree("claude", templates_src_root=ROOT / "src/mapify_cli/templates_src", dest_root=rendered)
    for name in ("map_step_runner.py", "map_utils.py", "codex_review_runner.py"):
        assert (rendered / "map/scripts" / name).read_bytes() == (ROOT / "src/mapify_cli/templates/map/scripts" / name).read_bytes()
    old = archive_baseline(tmp_path / "baseline")
    root = tmp_path / "upgrade"
    root.mkdir()
    from tests.review_submodule_fixtures import commit_all, git_at, init_repository

    init_repository(root)
    # Intent: managed provider refresh timestamps are installation controls, not this review's source.
    # The large fixtures above deliberately count tracked provider output; this upgrade control isolates cache recovery.
    (root / ".gitignore").write_text(".map/\n.claude/\n")
    install(root, checkout=old)
    (root / "code.txt").write_text("old = 1\n")
    commit_all(root, "installed base")
    git_at(root, "checkout", "-qb", "feature")
    (root / "code.txt").write_text("old = 2\n")
    commit_all(root, "change")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    initial = child(root, "old_pending", checkout=old)
    assert initial["target"]["required_files"] == ["code.txt"]
    ledger = root / ".map/feature/review-verdict-ledger.json"
    progress = ledger.read_bytes()
    caches = {path: path.read_bytes() for path in (root / ".map/.review-target-cache").glob("*.json")}
    assert caches, "the prior runtime must have published real cache data"
    install(root)
    assert ledger.read_bytes() == progress
    assert all(path.read_bytes() == raw for path, raw in caches.items())
    for name in ("map_step_runner.py", "map_utils.py", "codex_review_runner.py"):
        installed = root / ".map/scripts" / name
        metadata, payload = extract_metadata(installed.read_text(), ".py")
        assert metadata and metadata["generated_by"] == "mapify-cli"
        assert payload == (rendered / "map/scripts" / name).read_text()
        assert installed.stat().st_mode & 0o111
    recovered = child(root, "upgrade_cross_policy")
    assert recovered["cross_policy_refused"] is True
    assert recovered["computations"] > 0
    assert recovered["target"]["policy_hash"] != initial["target"]["policy_hash"]
    assert {k: v for k, v in recovered["target"].items() if k != "policy_hash"} == {
        k: v for k, v in initial["target"].items() if k != "policy_hash"
    }
    assert "evaluator" not in recovered["fresh_reviewers"]


def test_current_runtime_recovers_from_v1_cache_and_warms(tmp_path, monkeypatch):
    from tests.review_submodule_fixtures import commit_all, git_at, init_repository

    old = archive_baseline(tmp_path / "baseline")
    root = tmp_path / "v1-cache-recovery"
    root.mkdir()
    init_repository(root)
    (root / ".gitignore").write_text(".map/\n.claude/\n")
    install(root)
    (root / "code.txt").write_text("old = 1\n")
    commit_all(root, "installed base")
    git_at(root, "checkout", "-qb", "feature")
    (root / "code.txt").write_text("old = 2\n")
    commit_all(root, "change")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    initial = child(root, "old_pending")
    assert initial["target"]["required_files"] == ["code.txt"]
    assert "evaluator" not in initial["admitted"]["scheduled_reviewers"]
    cache_dir = root / ".map/.review-target-cache"
    for cache_file in cache_dir.glob("*.json"):
        cache_file.unlink()
    v1_scripts = old / "src/mapify_cli/templates/map/scripts"
    seed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import map_step_runner; map_step_runner._review_target({})",
            str(v1_scripts),
        ],
        cwd=root,
        env=private_environment(root),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert seed.returncode == 0, seed.stdout + seed.stderr
    v1_files = list(cache_dir.glob("*.json"))
    assert v1_files and all(
        json.loads(path.read_text())["schema"] == "review_target_cache.v1"
        for path in v1_files
    )
    recovered = child(root, "upgrade")
    assert recovered["target"] == initial["target"] and recovered["warm_computations"] == 0
    assert recovered["sessions"] == initial["sessions"]


def test_installer_and_worker_keep_user_settings_private(tmp_path, monkeypatch):
    """Real current/old installs change private settings while fake ambient settings stay untouched."""
    from tests.review_submodule_fixtures import tree_image

    ambient = tmp_path / "fake-ambient-home"
    for name in (".claude", "claude-override", "codex-override", "xdg-override"):
        directory = ambient / name
        directory.mkdir(parents=True)
        (directory / "settings.json").write_text('{"permissions":{"allow":["ambient-only"]},"sentinel":73}\n')
    monkeypatch.setenv("HOME", str(ambient))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(ambient / "xdg-override"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ambient / "claude-override"))
    monkeypatch.setenv("CODEX_HOME", str(ambient / "codex-override"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(ambient / "wrong-project"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(ambient / "wrong-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "invalid inherited Git configuration")
    before = tree_image(ambient)
    old = archive_baseline(tmp_path / "baseline")
    for label, checkout in (("current", ROOT), ("archived", old)):
        root = tmp_path / label / "project"
        root.mkdir(parents=True)
        install(root, checkout=checkout)
        assert tree_image(ambient) == before
        home = root.parent / ".review-test-home"
        settings = json.loads((home / ".claude/settings.json").read_text())
        assert "Bash(git status *)" in settings["permissions"]["allow"]
        assert "ambient-only" not in settings["permissions"]["allow"] and "sentinel" not in settings
        observed = child(root, "environment", checkout=checkout)
        assert observed["HOME"] == str(home)
        assert all(Path(observed[key]).is_relative_to(home) for key in
                   ("XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "GIT_CONFIG_GLOBAL"))
        assert tree_image(ambient) == before
