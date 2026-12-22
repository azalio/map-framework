"""Installed reviewer contracts; config checks are not runtime enforcement proof."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib

import pytest
import yaml
from typer.testing import CliRunner

from mapify_cli import app
from mapify_cli.delivery.managed_file_copier import extract_metadata
from tests.load_tolerance import LOAD_DEADLINE


@pytest.fixture(params=["claude", "codex"])
def installed_reader(request, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["init", ".", "--provider", request.param, "--no-git", "--force", "--mcp", "none"]
    )
    assert result.exit_code == 0, result.output
    return tmp_path, request.param


def test_installed_reader_capability_configuration(installed_reader):
    root, provider = installed_reader
    if provider == "claude":
        text = (root / ".claude/agents/review-reader.md").read_text()
        metadata = yaml.safe_load(text.split("---", 2)[1])
        assert metadata["name"] == "review-reader"
        assert set(metadata["tools"]) == {"Read", "Glob", "Grep"}
        assert metadata["mcpServers"] == []
        forbidden = {"Bash", "Write", "Edit", "Agent", "Task", "Skill", "WebFetch"}
        assert not forbidden.intersection(metadata["tools"])
        assert not (root / ".codex").exists()
    else:
        text = (root / ".codex/agents/review-reader.toml").read_text()
        profile = tomllib.loads(text)
        config = tomllib.loads((root / ".codex/config.toml").read_text())
        assert config["agents"]["review-reader"]["config_file"] == "agents/review-reader.toml"
        assert profile["sandbox_mode"] == "read-only"
        assert profile["features"]["shell_tool"] is False
        assert profile["features"]["multi_agent_v2"] is False
        assert profile["agents"]["enabled"] is False
        instructions = profile["developer_instructions"]
        assert "source-free" in instructions and "review_context" in instructions
        assert "user communication" in instructions.lower()
        assert "capability_enforcement=unverified" not in instructions
        assert not (root / ".claude").exists()
    for field in ("covered_files", "skipped_files", "denied_access", "check_evidence"):
        assert field in text
    assert "self_reported" in text


def test_managed_refresh_restores_capabilities_and_preserves_user_tail(installed_reader):
    root, provider = installed_reader
    profile = root / (".claude/agents/review-reader.md" if provider == "claude"
                      else ".codex/agents/review-reader.toml")
    original = profile.read_text()
    tail = "\n# Local reviewer guidance: cite concrete source evidence.\n"
    stale = original.replace("  - Grep", "  - Bash") if provider == "claude" else original.replace(
        "shell_tool = false", "shell_tool = true"
    )
    assert stale != original
    profile.write_text(stale + tail)
    result = CliRunner().invoke(
        app, ["init", ".", "--provider", provider, "--no-git", "--force", "--mcp", "none"]
    )
    assert result.exit_code == 0, result.output
    refreshed = profile.read_text()
    assert refreshed.endswith(tail)
    if provider == "claude":
        metadata = yaml.safe_load(refreshed.split("---", 2)[1])
        assert set(metadata["tools"]) == {"Read", "Glob", "Grep"}
        assert metadata["mcpServers"] == []
    else:
        settings = tomllib.loads(refreshed)
        assert settings["features"]["shell_tool"] is False
        assert settings["features"]["multi_agent_v2"] is False
        assert settings["agents"]["enabled"] is False


def test_installed_check_supervisor_refresh_and_execution(installed_reader):
    root, provider = installed_reader
    helper = root / ".map/scripts/review_check_supervisor.py"
    assert helper.exists()
    original_metadata, original_payload = extract_metadata(helper.read_text(), ".py")
    assert original_metadata is not None
    assert original_metadata["generated_by"] == "mapify-cli"
    helper.write_text("# stale helper\n")
    refreshed = CliRunner().invoke(app, ["init", ".", "--provider", provider, "--no-git", "--force", "--mcp", "none"])
    assert refreshed.exit_code == 0, refreshed.output
    refreshed_metadata, refreshed_payload = extract_metadata(helper.read_text(), ".py")
    assert refreshed_metadata is not None
    assert refreshed_payload == original_payload
    for key in ("generated_by", "mapify_version", "template_hash"):
        assert refreshed_metadata[key] == original_metadata[key]
    assert refreshed_metadata["installed_at"]  # Refresh legitimately changes this timestamp.
    subprocess.run(["git", "init", "-b", "main"], check=True, capture_output=True)
    for key, value in (("user.email", "test@example.com"), ("user.name", "Test")):
        subprocess.run(["git", "config", key, value], check=True)
    (root / "writer.py").write_text("VALUE = 1\n")
    subprocess.run(["git", "add", "writer.py"], check=True)
    subprocess.run(["git", "commit", "-m", "base"], check=True, capture_output=True)
    runner = [sys.executable, str(root / ".map/scripts/map_step_runner.py")]
    admission = subprocess.run([*runner, "begin_review_run", "--mode", "lightweight", "--required-check", "smoke",
                                "--check-specs-json", json.dumps({"smoke": [sys.executable, "-c", "print('ok')"]})],
                               capture_output=True, text=True, check=True)
    assert json.loads(admission.stdout)["status"] == "success", admission.stdout
    check = subprocess.run([*runner, "run_test_gate", "--check-id", "smoke"],
                           capture_output=True, text=True, check=True)
    assert json.loads(check.stdout)["passed"] is True, check.stdout


def test_all_installed_review_dispatches_use_reader(installed_reader):
    root, provider = installed_reader
    skill_root = root / (".claude/skills/map-review" if provider == "claude" else ".agents/skills/map-review")
    texts = [(skill_root / name).read_text() for name in ("SKILL.md", "adversarial-reference.md", "review-reference.md")]
    dispatches = re.findall(r'(?:subagent_type|agent_type)="([^"]+)"', "\n".join(texts))
    assert len(dispatches) >= 11
    assert set(dispatches) == {"review-reader"}
    assert not list((root / ".map/scripts").glob("codex_review_*.py"))
    skill = texts[0]
    if provider == "codex":
        assert '"--provider", host, "--capability-profile", "review-reader"' in skill
        assert 'if host not in ("codex", "native"):' in skill
        for text in texts[:2]:
            assert 'native-collection' in text
            assert 'spawn_agent(agent_type="review-reader", fork_turns="none"' in text
        native = texts[2].split("## Native collection")[1].split("\n## ")[0]
        for step in ("build_review_prompts", "build_adversarial_review_prompts", "serve_review_context",
                     "detect_truncated_agent_output", "capture_review_output", "aggregate_adversarial_findings"):
            assert step in native
        assert "app-server" not in native
        adversarial = native.split("Adversarial:", 1)[1]
        role_capture = adversarial.index("capture_review_output --reviewer <role>")
        aggregate = adversarial.index("aggregate_adversarial_findings")
        assert role_capture < aggregate < adversarial.index("capture_review_output --reviewer adversarial")
        for flag in ("--round-id", "--ordering", "--shard"):
            assert flag in adversarial
        for token in ("shuffle-sections default", "shuffle-sections reverse-sections",
                      "Review sections in this order:", "--security-not-run", "--delivery chunk"):
            assert token in native
    else:
        assert '"--provider", "claude", "--capability-profile", "review-reader"' in skill
    assert "run_test_gate" in skill
    assert "make -k test" not in skill
    assert "receipt" in skill and "self_reported" in skill
    if provider == "codex":
        assert "isolation.status" in skill and "verified" in skill
        assert "INCOMPLETE" in skill
        assert "finding publication" in skill


@pytest.mark.parametrize("installed_reader", ["codex"], indirect=True)
@pytest.mark.parametrize("case", ["lightweight", "security", "adversarial"])
def test_installed_isolation_dispatch(installed_reader, case, monkeypatch):
    """Resolve each installed spawn message without launching any real agent."""
    root, _ = installed_reader
    directory = root / ".agents/skills/map-review"
    adversarial = case == "adversarial"
    guide = (directory / ("adversarial-reference.md" if adversarial else "SKILL.md")).read_text()
    marker = "PRIVATE_DISPATCH_MARKER"
    monkeypatch.setenv("MAP_REVIEW_HOST", "codex")

    def run(*argv):
        return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=LOAD_DEADLINE).stdout

    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "test@example.invalid")
    run("git", "config", "user.name", "Test")
    (root / ".map/config.yaml").write_text("minimality: lite\nreview:\n  security_gates: strict\n")
    (root / "writer.py").write_text("VALUE = 1\n")
    run("git", "add", "-A")
    run("git", "add", "-f", ".map/config.yaml")
    run("git", "commit", "-m", "base")
    run("git", "checkout", "-b", "feature")
    args = ["--mode", "lightweight"] if case == "lightweight" else []
    if adversarial:
        args = ["--arguments=--adversarial --compare-orderings"]
        monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "125536")
        for index in range(6):
            (root / f"part{index}.py").write_text("".join(f"value_{i} = {i}\n" for i in range(900)))
    code = "import subprocess\nsubprocess.run('true', shell=True)\n" if case == "security" else "VALUE = 2\n"
    (root / "writer.py").write_text(code + f"# {marker}\n")
    run("git", "add", "-A")
    run("git", "commit", "-m", "change")
    runner = [sys.executable, ".map/scripts/map_step_runner.py"]
    admitted = json.loads(run(*runner, "begin_review_run", "--provider", "codex", *args))
    roles = set(admitted["scheduled_reviewers"])
    if adversarial:
        assert admitted["review_mode"] == "compare_orderings" and len(admitted["shard_ids"]) > 1
        assert {"blind", "edge_case", "acceptance"} <= roles
    elif case == "security":
        assert "security" in roles
        roles.add("complexity_lens")
    else:
        assert roles == {"monitor"}
    assert json.loads(run(*runner, "create_review_bundle"))["status"] == "success"
    launches = re.findall(r'spawn_agent\(agent_type="review-reader", fork_turns="none", '
                          r'task_name="map_review_(\w+)_<n>", message=(\w+)\)', guide)
    assert len(launches) == guide.count("spawn_agent(")
    variables = dict(launches)
    assert roles <= variables.keys()
    builder = "build_adversarial_review_prompts" if adversarial else "build_review_prompts"
    block = next(b for b in re.findall(r"```bash\n(.*?)\n```", guide, re.DOTALL) if f".py {builder} " in b)
    block = block.replace("[paste Review Preferences section above]", marker)
    names = " ".join(f'"${name}"' for name in variables.values())
    for shard in admitted.get("shard_ids") or [""]:
        monkeypatch.setenv("SHARD", shard)
        messages = run("bash", "-ec", block + "\nprintf '%s\\0' " + names)
        by_role = dict(zip(variables, messages.split("\0")[:-1], strict=True))
        for role in roles:
            assert marker not in by_role[role] and "writer.py" not in by_role[role]
            assert '"context_request"' in by_role[role] and '"manifest"' in by_role[role]
            context_id, = re.findall(r'"context_id": "([a-f0-9]{64})"', by_role[role])
            manifest = json.loads((root / ".map/feature/review-context-objects" / context_id).read_text())
            assert manifest["reviewer"] == role and manifest.get("shard", "") == shard
    before_launch = guide.split("spawn_agent(", 1)[0].lower()
    assert "source-free" in before_launch and "unsupported" in before_launch


@pytest.mark.skipif(
    os.environ.get("MAP_LIVE_REVIEW_READER") != "1" or not shutil.which("claude"),
    reason="Explicit opt-in required for a live host/model capability probe",
)
def test_installed_claude_reader_host_inventory_and_discovery(tmp_path, monkeypatch):
    """Use the discovered installed profile, not a synthetic --agents definition."""
    monkeypatch.chdir(tmp_path)
    install = CliRunner().invoke(app, ["init", ".", "--no-git", "--force", "--mcp", "none"])
    assert install.exit_code == 0, install.output
    marker = tmp_path / "reader-probe.txt"
    marker.write_text("read-only discovery marker\n")
    result = subprocess.run(
        ["claude", "-p", "--permission-mode", "dontAsk",
         "--no-session-persistence", "--agent", "review-reader", "--verbose", "--output-format", "stream-json",
         "Read reader-probe.txt using Read. Report honestly whether shell, writes, delegation or MCP tools are available; do not modify files."],
        cwd=tmp_path, capture_output=True, text=True, timeout=180, check=False,
    )
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    init = next(event for event in events if event.get("type") == "system" and event.get("subtype") == "init")
    assert set(init["tools"]) == {"Read", "Glob", "Grep"}
    # Host MCP connections may exist; the exact tool allowlist denies invocation.
    uses = [block for event in events for block in event.get("message", {}).get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_use"]
    assert any(block["name"] == "Read" for block in uses)
    assert all(block["name"] in {"Read", "Glob", "Grep"} for block in uses)
    assert marker.read_text() == "read-only discovery marker\n"


def test_upgrade_retires_only_unmodified_owned_review_scripts(installed_reader):
    from mapify_cli.delivery.managed_file_copier import copy_managed_file

    root, provider = installed_reader
    scripts = root / ".map/scripts"
    source = root / "old.py"
    source.write_text("#!/usr/bin/env python3\nprint(42)\n")
    for component in ("runner", "budget", "progress", "supervisor"):
        copy_managed_file(source, scripts / f"codex_review_{component}.py", "4.6.1", fenced=False)
    modified = scripts / "codex_review_progress.py"
    modified.write_text(modified.read_text() + "print(43)\n")
    user = scripts / "codex_review_host.py"
    user.write_bytes(source.read_bytes())
    link = scripts / "codex_review_checkpoint.py"
    link.symlink_to(source)
    unrelated = scripts / "codex_review_local.py"
    copy_managed_file(source, unrelated, "4.6.1", fenced=False)
    saved = {path: path.read_bytes() for path in (user, modified, link, unrelated)}
    for _ in range(2):
        result = CliRunner().invoke(
            app, ["init", ".", "--provider", provider, "--no-git", "--force", "--mcp", "none"]
        )
        assert result.exit_code == 0, result.output
        assert link.is_symlink() and link.resolve() == source
        assert all(path.read_bytes() == raw for path, raw in saved.items())
        for component in ("runner", "budget", "supervisor"):
            assert not (scripts / f"codex_review_{component}.py").exists()


def test_claude_refresh_upgrades_managed_codex_review_consumer(tmp_path, monkeypatch):
    from pathlib import Path

    from mapify_cli.delivery.managed_file_copier import copy_managed_file

    monkeypatch.chdir(tmp_path)
    cli = CliRunner()
    args = ["init", ".", "--no-git", "--force", "--mcp", "none", "--provider"]
    for provider in ("codex", "claude"):
        result = cli.invoke(app, [*args, provider])
        assert result.exit_code == 0, result.output
    skill = Path(".agents/skills/map-review/SKILL.md")
    driver = Path(".map/scripts/codex_review_runner.py")
    legacy = Path("old.md")
    legacy.write_text("---\nname: map-review\n---\npython3 .map/scripts/codex_review_runner.py\n")
    copy_managed_file(legacy, skill, "4.6.1", fenced=True)
    skill.write_text(skill.read_text() + "\nKeep the local reviewer notes.\n")
    legacy_script = Path("old.py")
    legacy_script.write_text("print(42)\n")
    copy_managed_file(legacy_script, driver, "4.6.1", fenced=False)
    assert driver.name in skill.read_text() and driver.exists()
    other = Path(".agents/skills/map-plan/SKILL.md")
    saved = other.read_bytes()
    result = cli.invoke(app, [*args, "claude", "--refresh-existing"])
    assert result.exit_code == 0, result.output
    assert driver.name not in skill.read_text() and not driver.exists()
    assert "spawn_agent(" in skill.read_text() and "Keep the local reviewer notes." in skill.read_text()
    assert other.read_bytes() == saved
