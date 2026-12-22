"""Live Codex install checks for the shared map-review skill.

Installs Codex in-process (no `uv run mapify` subprocess: a second clone's
editable install could otherwise answer instead of this worktree), then drives
the INSTALLED hook and the rendered envelope -> ledger -> gate shell blocks.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mapify_cli import __version__, app
from tests.load_tolerance import LOAD_DEADLINE
from tests.review_paraphrase_helpers import with_paraphrase
from tests.review_process_lifecycle import ReviewProcessLifecycle

REPO_ROOT = Path(__file__).resolve().parents[1]
BRANCH = "feat/x"
BRANCH_DIR_NAME = "feat-x"
REVIEW_FILES = ("SKILL.md", "review-reference.md", "adversarial-reference.md")


@pytest.mark.slow
def test_real_five_reader_collection():
    """Check a controlled live wheel install after its native adversarial review.

    The operator must independently establish native host provenance before
    selecting this target. No fixture, model invocation or fallback is used here.
    """
    live = os.environ.get("MAP_CODEX_LIVE_PROJECT")
    if not live:
        pytest.fail("Set MAP_CODEX_LIVE_PROJECT to the disposable reviewed wheel project")
    project = Path(live).resolve(strict=True)
    assert project != REPO_ROOT and (project / ".git").is_dir()
    version = subprocess.run(["codex", "--version"], cwd=project, check=True,
                             text=True, capture_output=True, timeout=LOAD_DEADLINE)
    assert version.stdout.strip() == "codex-cli 0.177.4"
    from tests.codex_review_acceptance import verify_collection

    summary = verify_collection(project)
    assert summary["reviewer_count"] == 5 and summary["completeness"] == "COMPLETE"
    assert summary["map_version"] == __version__ and summary["codex_version"] == "0.177.4"
    assert summary["computed_verdict"] in {"PROCEED", "REVISE", "BLOCK"}


def test_concurrent_review_admission_counts_once_and_fences_stale_capture(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    script = REPO_ROOT / "src/mapify_cli/templates/map/scripts/map_step_runner.py"
    command = ["python3", str(script), "begin_review_run", "--mode", "lightweight", "--branch", "test"]
    processes = [subprocess.Popen(command, cwd=tmp_path, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) for _ in range(3)]
    outputs = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=LOAD_DEADLINE)
        assert process.returncode == 0, stderr
        outputs.append(json.loads(stdout))
    assert {item["round_id"] for item in outputs} == {"round-1"}
    ledger = json.loads((tmp_path / ".map/test/review-verdict-ledger.json").read_text())
    assert len(ledger["convergence"]["rounds"]) == 1
    rejected = subprocess.run(
        ["python3", str(script), "capture_review_output", "--reviewer", "monitor", "--round-id", "stale", "--branch", "test"],
        input='{"issues":[]}', cwd=tmp_path, text=True, capture_output=True, check=False,
    )
    assert rejected.returncode == 1
    assert not (tmp_path / ".map/test/review-agent-monitor.json").exists()


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_review_round_cli_restart_preserves_history(tmp_path, provider):
    """Count explicit abandonment across CLI restarts without losing captures."""
    project_dir = tmp_path / provider
    project_dir.mkdir()
    previous_cwd = os.getcwd()
    os.chdir(project_dir)
    try:
        installed = CliRunner().invoke(app, ["init", ".", "--provider", provider, "--no-git", "--force"])
    finally:
        os.chdir(previous_cwd)
    assert installed.exit_code == 0, installed.output
    _git(project_dir, "init", "-b", "main")
    script = project_dir / ".map/scripts/map_step_runner.py"

    def call(*args, payload=None):
        result = subprocess.run(
            ["python3", str(script), *args, "--branch", "test"], cwd=project_dir, input=payload,
            text=True, capture_output=True, check=False,
        )
        return result.returncode, json.loads(result.stdout)

    workspace = project_dir / ".map/test"
    capture = workspace / "review-agent-monitor.json"
    for number in range(1, 4):
        code, admitted = call("begin_review_run", "--mode", "lightweight", "--round-id", str(number))
        assert code == 0, admitted
        payload = {**MONITOR_FINDING, "summary": "Loss in reproducer.", "failed_checks": ["reproducer"],
                   "issues": [{"severity": "CRITICAL", "category": "correctness", "description": "loss",
                               "reach_evidence": "reproducer", "was_present_before_pr": False}]}
        _validate_envelope(project_dir, "monitor", payload)
        code, published = call("capture_review_output", "--reviewer", "monitor", "--round-id", str(number),
                               payload=json.dumps(payload))
        assert code == 0, published
        code, retry = call("begin_review_run", "--mode", "lightweight", "--round-id", str(number))
        assert code == 0 and retry["resumed"]
        code, completed = call("write_review_verdict_ledger", "--current-run", "--round-id", str(number))
        assert code == 0, completed
        assert completed["convergence"]["completed_rounds"] == 0
        assert completed["convergence"]["attempted_rounds"] == number - 1
        assert completed["code_approval"]["approved"] is False
        code, abandoned = call("abandon_review_round", str(number), "--reason", "Explicitly cancel incomplete collection")
        assert code == 0 and abandoned["convergence"]["attempted_rounds"] == number
    before = capture.read_bytes()
    code, rejected = call("begin_review_run", "--mode", "lightweight", "--round-id", "3")
    assert code == 1 and "abandoned" in rejected["message"]
    assert capture.read_bytes() == before
    code, admitted = call("begin_review_run", "--mode", "lightweight", "--round-id", "4")
    assert code == 0 and not admitted["resumed"], admitted
    assert (project_dir / admitted["archive_path"] / capture.name).read_bytes() == before
    ledger = json.loads((workspace / "review-verdict-ledger.json").read_text())
    assert ledger["convergence"]["outcome"] == "incomplete"
    assert ledger["convergence"]["attempted_rounds"] == 3
    assert ledger["code_approval"]["approved"] is False


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="module")
def codex_install(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("codex_live")
    previous_cwd = os.getcwd()
    os.chdir(root)
    try:
        result = CliRunner().invoke(
            app, ["init", ".", "--provider", "codex", "--no-git", "--force"]
        )
    finally:
        os.chdir(previous_cwd)
    assert result.exit_code == 0, result.output
    _git(root, "init")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    _git(root, "checkout", "-b", BRANCH)
    return root


@pytest.fixture()
def project(codex_install, tmp_path):
    """Fresh install whose detached check owners must finish before teardown."""
    dest = tmp_path / "proj"
    shutil.copytree(codex_install, dest, symlinks=True)
    with ReviewProcessLifecycle(dest):
        yield dest


def _bash_blocks(text: str, heading: str) -> list[str]:
    """Return the ```bash blocks under the first heading starting with `heading`."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(heading))
    blocks: list[str] = []
    current: list[str] | None = None
    for line in lines[start + 1 :]:
        if current is None:
            if re.match(r"^#{1,3} ", line):
                break
            if line.strip() == "```bash":
                current = []
        elif line.strip() == "```":
            blocks.append("\n".join(current))
            current = None
        else:
            current.append(line)
    return blocks


def _skill_text(root: Path) -> str:
    return (root / ".agents/skills/map-review/SKILL.md").read_text(encoding="utf-8")


def _load_hook(root: Path):
    spec = importlib.util.spec_from_file_location(
        "installed_codex_workflow_gate", root / ".codex/hooks/workflow-gate.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bash_call(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def _run_hook(root: Path, tool_call: dict) -> str:
    env = {k: v for k, v in os.environ.items() if k != "MAP_MONITOR_HOTFIX"}
    env["CLAUDE_PROJECT_DIR"] = str(root)
    proc = subprocess.run(
        ["python3", str(root / ".codex/hooks/workflow-gate.py")],
        input=json.dumps(tool_call),
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0 and proc.stderr == "", (proc.returncode, proc.stderr)
    decision = json.loads(proc.stdout or "{}")
    return decision.get("hookSpecificOutput", {}).get("permissionDecision", "allow")


def _selected_blocks(root: Path, hook) -> list[str]:
    selected: list[str] = []
    for name in REVIEW_FILES:
        text = (root / ".agents/skills/map-review" / name).read_text(encoding="utf-8")
        for block in re.findall(r"```bash\n(.*?)\n```", text, flags=re.DOTALL):
            paths = hook.extract_target_file_paths(_bash_call(block))
            if hook.has_unresolved_shell_target(paths):
                selected.append(block)
    return selected


def test_runner_dispatch_has_no_shell_expanded_capture_targets(project):
    hook = _load_hook(project)
    for name in REVIEW_FILES:
        text = (project / ".agents/skills/map-review" / name).read_text()
        assert all("<<" not in block for block in re.findall(r"```bash\n(.*?)\n```", text, flags=re.DOTALL))
    assert not _selected_blocks(project, hook)
    blocks = _bash_blocks(_skill_text(project), "### Step A.2")
    command = next(block for block in blocks if "build_review_prompts" in block)
    assert _run_hook(project, _bash_call(command)) == "allow"


def _native_capture_block() -> str:
    reference = REPO_ROOT / ".agents/skills/map-review/SKILL.md"
    return _bash_blocks(reference.read_text(), "### Step A.2c")[0]


MONITOR_CLEAN = with_paraphrase({
    "verdict": "approved", "issues": [], "valid": True, "summary": "No findings.",
    "evidence": [], "passed_checks": ["scope"], "failed_checks": [],
})
MONITOR_FINDING = with_paraphrase({
    "valid": False, "summary": "Query count increases per item.", "evidence": [],
    "passed_checks": [], "failed_checks": ["query count"],
    "verdict": "needs_revision",
    "issues": [
        {
            "severity": "HIGH",
            "category": "performance",
            "description": "N+1 query on hot path",
            "was_present_before_pr": False,
            "reach_evidence": "Hits DB on every page load",
        }
    ],
})
PREDICTOR_LOW_RISK = with_paraphrase({
    "confidence": 0.9,
    "risk_assessment": "low",
    "evidence": [{"source": "test_coverage", "quote": "100% coverage"}],
    "predicted_state": {"breaking_changes": []},
})
EVALUATOR_HIGH = with_paraphrase({
    "overall_score": 9,
    "recommendation": "proceed",
    "scores": {"correctness": 9, "clarity": 8},
})


def _role_clear(role: str) -> dict:
    return with_paraphrase({
        "reviewer": role,
        "all_clear": True,
        "all_clear_rationale": "old path unchanged; no new mandatory flag",
        "findings": [],
        "checks_performed": ["old path", "flag names"],
        "receipt": {
            "covered_files": [],
            "skipped_files": [],
            "denied_access": [],
            "check_evidence": [],
        },
    })


# case id -> (role -> envelope, expected ledger verdict, expected gate verdict)
ROSTERS = {
    "PROCEED": ({"monitor": MONITOR_CLEAN}, "REVISE", "needs-revision"),
    "REVISE": ({"monitor": MONITOR_FINDING}, "REVISE", "needs-revision"),
    "full_roster_PROCEED": (
        {
            "monitor": MONITOR_CLEAN,
            "predictor": PREDICTOR_LOW_RISK,
            "user_experience": _role_clear("user_experience"),
            "maintainer": _role_clear("maintainer"),
        },
        "REVISE",
        "needs-revision",
    ),
    "partial_roster_REVISE": (
        {
            "monitor": MONITOR_CLEAN,
            "user_experience": _role_clear("user_experience"),
        },
        "REVISE",
        "needs-revision",
    ),
}


def _validate_envelope(root: Path, role: str, envelope: dict) -> None:
    kind = "review-monitor" if role == "monitor" else role
    result = subprocess.run(
        ["python3", ".map/scripts/map_step_runner.py", "detect_truncated_agent_output", "--agent", kind],
        cwd=root, input=json.dumps(envelope), text=True, capture_output=True, timeout=LOAD_DEADLINE, check=True,
    )
    checked = json.loads(result.stdout)
    assert checked["status"] == "ok" and checked["truncated"] is False and checked["agent_kind"] == kind, checked


@pytest.mark.parametrize("finding", [False, True])
def test_release_evidence_requirements(project, monkeypatch, finding):
    """Simulated host controls exercise the checker and cannot prove a live review."""
    from tests import test_review_hot_scope as scope
    from tests.test_codex_review_isolation import observations

    monkeypatch.chdir(project)
    with (project / ".gitignore").open("a") as ignore:
        ignore.write(f"\n/.map/{BRANCH_DIR_NAME}/\n/.map/.review-target-cache/\n")
    _git(project, "add", ".gitignore")
    _git(project, "commit", "-m", "ignore review runtime files")
    _git(project, "branch", "-f", "main", "HEAD")
    source = project / "writer.py"
    source.write_text("def write():\n    return False\n")
    _git(project, "add", "writer.py")
    _git(project, "commit", "-m", "change")
    script = project / ".map/scripts/map_step_runner.py"
    spec = importlib.util.spec_from_file_location("installed_release_runner", script)
    assert spec and spec.loader
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(scope, "runner", runner)
    monkeypatch.setattr(runner, "_codex_host_observations",
                        lambda *args: {**observations(*args), "codex_version": "0.177.4"})
    capture = runner.capture_review_output

    def checked_capture(role, payload, *args, **kwargs):
        if role != "adversarial":
            _validate_envelope(project, role, json.loads(payload))
        return capture(role, payload, *args, **kwargs)

    monkeypatch.setattr(runner, "capture_review_output", checked_capture)
    admission = runner.begin_review_run(arguments="--adversarial", provider="codex", round_id="release")
    assert admission["status"] == "success" and len(admission["scheduled_reviewers"]) == 5
    assert runner.create_review_bundle()["status"] == "success"
    prompts = runner.build_adversarial_review_prompts()["prompts"]
    blind = _role_clear("blind")
    if finding:
        blind.update(all_clear=False, findings=[{
            "severity": "CRITICAL", "category": "correctness", "file_path": "writer.py",
            "line_range": "1-2", "symbol": "write", "failure_mode": "No write occurs",
            "evidence": "writer.py:2 returns False",
        }])
    scope._capture_roster(admission, prompts, "release", branch=BRANCH_DIR_NAME, adversarial_payloads={"blind": blind})
    result = runner.write_review_verdict_ledger(current_run=True)
    assert result["completeness"]["status"] == "COMPLETE", result
    assert admission["required_files"] == ["writer.py"]
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=project)
    path = project / ".map" / BRANCH_DIR_NAME / "review-verdict-ledger.json"
    original = path.read_bytes()
    verdict = json.loads(original)["findings_verdict"]
    assert verdict in ({"BLOCK", "REVISE"} if finding else {"PROCEED"})
    assert importlib.util.find_spec("tests.codex_review_acceptance"), "Missing release evidence checker"
    from tests.codex_review_acceptance import verify_collection

    assert verify_collection(project) == {
        "reviewer_count": 5, "computed_verdict": verdict, "completeness": "COMPLETE",
        "map_version": __version__, "codex_version": "0.177.4",
    }
    if finding:
        return
    for defect in ("missing", "duplicate", "incomplete", "unverified", "version", "report", "verdict"):
        ledger = json.loads(original)
        row = ledger["convergence"]["rounds"][-1]
        one, two, *_ = row["context_sessions"].values()
        if defect == "missing":
            del one["isolation"]
        elif defect == "duplicate":
            two["agent_id"] = one["agent_id"]
        elif defect == "incomplete":
            ledger["completeness"]["status"] = "INCOMPLETE"
        elif defect == "unverified":
            row["receipts"]["default:blind"]["capability_enforcement"] = "unverified"
        elif defect == "version":
            one["isolation"]["codex_version"] = "0.177.3"
        elif defect == "report":
            del row["receipts"]["default:blind"]
        else:
            ledger["computed_verdict"] = "BLOCK"
        path.write_text(json.dumps(ledger))
        with pytest.raises(ValueError):
            verify_collection(project)
    path.write_bytes(original)
    source.write_text("def write():\n    return True\n")
    with pytest.raises(ValueError):
        verify_collection(project)


def _capture_script(root: Path, capture: str, envelopes: dict[str, dict]) -> str:
    lines = capture.splitlines()
    first_capture = next(i for i, ln in enumerate(lines) if " capture_review_output " in ln)
    header = "\n".join(lines[:first_capture])
    template = "\n".join(lines[first_capture:])
    assert 'printf \'%s\' "$MONITOR_OUTPUT" |' in template
    parts = [header]
    for role, envelope in envelopes.items():
        _validate_envelope(root, role, envelope)
        parts.append(f"{role.upper()}_OUTPUT={shlex.quote(json.dumps(envelope))}")
        parts.append(template.replace("monitor", role).replace("MONITOR_OUTPUT", f"{role.upper()}_OUTPUT"))
    return "\n".join(parts)


def _run_block(root: Path, script: str, *, timeout: float = LOAD_DEADLINE) -> str:
    proc = ReviewProcessLifecycle(root / ".map").run(["bash", "-c", script], cwd=root, timeout=timeout)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert '"status": "error"' not in proc.stdout + proc.stderr, proc.stdout
    return proc.stdout


@pytest.mark.parametrize("case", list(ROSTERS))
def test_envelope_ledger_gate_fresh_shell(project, case):
    envelopes, expected_ledger, expected_gate = ROSTERS[case]
    text = _skill_text(project)

    capture = _native_capture_block()
    ledger = _bash_blocks(text, "## Write Review Verdict Ledger")[0]
    gate = _bash_blocks(text, "## Handoff Artifact Update")[0]

    # Each rendered block runs in its own fresh shell, in order.
    _start_review(project, "", lightweight=case in {"PROCEED", "REVISE"})
    _run_block(project, _capture_script(project, capture, envelopes))
    branch_dir = project / ".map" / BRANCH_DIR_NAME
    for role in envelopes:
        assert (branch_dir / f"review-agent-{role}.json").is_file(), role
    _run_block(project, ledger)
    _run_block(project, gate)

    ledger_doc = json.loads((branch_dir / "review-verdict-ledger.json").read_text())
    computed = ledger_doc["computed_verdict"]
    gate_verdict = json.loads((branch_dir / "review-gate.json").read_text())["verdict"]
    assert computed == expected_ledger
    assert gate_verdict == expected_gate
    # These fixtures omit required coverage receipts.
    assert ledger_doc["completeness"]["status"] == "INCOMPLETE"
    assert ledger_doc["code_approval"]["approved"] is False
    if case in {"PROCEED", "full_roster_PROCEED"}:
        assert ledger_doc["findings_verdict"] == "PROCEED"
    if "evaluator" in envelopes:
        # Only an ingested Evaluator envelope populates evaluator_scores, so this
        # proves the rendered ledger loop passed --evaluator-file through.
        # The ledger projects only the score fields; the paraphrase is not a score.
        expected_scores = {k: v for k, v in envelopes["evaluator"].items() if k not in {"paraphrase", "discarded_candidates"}}
        assert _find_key(ledger_doc, "evaluator_scores") == expected_scores
    else:
        assert _find_key(ledger_doc, "evaluator_scores") is None


def _adversarial_report(root: Path, findings: list[dict]) -> dict:
    branch_dir = root / ".map" / BRANCH_DIR_NAME
    roles = ("blind", "edge_case", "acceptance", "user_experience", "maintainer")
    flags = []
    for role in roles:
        clean = _role_clear(role)
        payload = {**clean, "all_clear": False, "findings": findings} if role == "blind" and findings else clean
        _validate_envelope(root, role, payload)
        path = branch_dir / f"adversarial-{role}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        flags.extend([f"--{role.replace('_', '-')}", str(path)])
    output = _run_block(root, shlex.join([
        "python3", ".map/scripts/map_step_runner.py", "aggregate_adversarial_findings", *flags,
    ]))
    return json.loads(output)


def _publish_aggregate(root, report, ordering=""):
    mode = json.loads((root / ".map" / BRANCH_DIR_NAME / "review-mode.json").read_text())
    command = shlex.join(["python3", ".map/scripts/map_step_runner.py", "capture_review_output",
                          "--reviewer", "adversarial", "--round-id", mode["round_id"], "--ordering", ordering])
    _run_block(root, f"printf '%s' {shlex.quote(json.dumps(report))} | {command}")


def _start_review(root: Path, arguments: str, *, lightweight: bool = False, host: str = "native") -> None:
    """Exercise generic shell closeout on native. Codex requires verified delivery even for clean reports."""
    branch_dir = root / ".map" / BRANCH_DIR_NAME
    branch_dir.mkdir(parents=True, exist_ok=True)
    (branch_dir / "review-bundle.md").write_text(
        "MISSING\n" if lightweight else "## Review bundle\nChanged paths and requirements\n",
        encoding="utf-8",
    )
    text = _skill_text(root)
    blocks = [
        _bash_blocks(text, "## Step 0")[0],
        _bash_blocks(text, "### Step A.0b")[0],
    ]
    for block in re.findall(r"```bash\n(.*?)\n```", text, flags=re.DOTALL):
        if re.search(r"map_step_runner\.py begin_review_run\b", block) and block not in blocks:
            blocks.append(block)
    check_specs = json.dumps({
        "tests": ["python3", "-c", "print('fixture test check')"],
        "lint": ["python3", "-c", "print('fixture lint check')"],
    })
    # Admission and the precheck need time in addition to the two serial check deadlines.
    deadlines = {"tests": LOAD_DEADLINE, "lint": LOAD_DEADLINE}
    check_timeouts = json.dumps(deadlines)
    _run_block(root, f"export MAP_REVIEW_HOST={shlex.quote(host)}\nARGUMENTS={shlex.quote(arguments)}\n"
               f"CHECK_SPECS_JSON={shlex.quote(check_specs)}\n"
               f"CHECK_TIMEOUTS_JSON={shlex.quote(check_timeouts)}\n" + "\n".join(blocks),
               timeout=LOAD_DEADLINE + sum(deadlines.values()))


def _abandon_incomplete_review(root: Path) -> None:
    run = json.loads((root / ".map" / BRANCH_DIR_NAME / "review-mode.json").read_text())
    _run_block(root, shlex.join([
        "python3", ".map/scripts/map_step_runner.py", "abandon_review_round", run["round_id"],
        "--reason", "Continue findings review in a new attempt",
    ]))


@pytest.mark.parametrize("host", ["native", "codex"])
def test_installed_gate_controls(project, monkeypatch, host):
    """Admitted Codex cannot use legacy capture or a fresh shell's ledger opt-out."""
    monkeypatch.delenv("MAP_REVIEW_HOST", raising=False)
    monkeypatch.delenv("MAP_REVIEW_LEDGER_ENFORCE", raising=False)
    _start_review(project, "", lightweight=True, host=host)
    _run_block(project, "python3 .map/scripts/map_step_runner.py create_review_bundle")
    directory = project / ".map" / BRANCH_DIR_NAME
    ledger_path = directory / "review-verdict-ledger.json"
    row = json.loads(ledger_path.read_text())["convergence"]["rounds"][-1]
    assert row["binding"]["provider"] == host
    assert not row.get("context_manifests")
    envelope = {**MONITOR_CLEAN, "receipt": {
        "covered_files": row["required_files"], "skipped_files": [], "denied_access": [],
        "check_evidence": row["binding"]["required_checks"],
    }}
    text = _skill_text(project)
    capture = _capture_script(project, _bash_blocks(text, "### Step A.2c")[0], {"monitor": envelope})
    result = subprocess.run(["bash", "-c", capture], cwd=project, capture_output=True,
                            text=True, timeout=LOAD_DEADLINE, check=False)
    _run_block(project, _bash_blocks(text, "## Write Review Verdict Ledger")[0])
    ledger = json.loads(ledger_path.read_text())
    gate = subprocess.run(
        ["python3", ".map/scripts/map_step_runner.py", "write_stage_gate", "review", "ready", "review.md", "ok"],
        cwd=project, env={**os.environ, "MAP_REVIEW_LEDGER_ENFORCE": "0"},
        text=True, capture_output=True, timeout=LOAD_DEADLINE, check=False,
    )
    report_path = directory / "review-agent-monitor.json"
    ready_path = directory / "review-gate.json"
    if host == "native":
        assert result.returncode == 0 and json.loads(report_path.read_text()) == envelope
        assert gate.returncode == 0 and json.loads(ready_path.read_text())["verdict"] == "ready"
        return
    assert result.returncode == 1 and json.loads(result.stdout)["status"] == "error"
    assert not report_path.exists()
    assert ledger["completeness"]["status"] == "INCOMPLETE"
    assert ledger["code_approval"]["approved"] is False
    assert ledger["computed_verdict"] != "PROCEED"
    assert json.loads(gate.stdout)["status"] == "error", gate.stdout
    assert not ready_path.exists()


def test_rendered_resume_keeps_lightweight_mode_after_bundle_creation(project):
    """A real bundle must not change the inferred mode of a pending admission."""
    _start_review(project, "", lightweight=True)
    directory = project / ".map" / BRANCH_DIR_NAME
    before = json.loads((directory / "review-mode.json").read_text())
    _run_block(project, "python3 .map/scripts/map_step_runner.py create_review_bundle")
    bundle = (directory / "review-bundle.md").read_bytes()
    assert b"##" in bundle
    capture = _native_capture_block()
    _run_block(project, _capture_script(project, capture, {"monitor": MONITOR_CLEAN}))
    captured = (directory / "review-agent-monitor.json").read_bytes()
    _run_block(project, _bash_blocks(_skill_text(project), "## Write Review Verdict Ledger")[0])
    detect = _bash_blocks(_skill_text(project), "### Step A.0b")[0]
    _run_block(project, "export MAP_REVIEW_HOST=native\nARGUMENTS=''\n"
               f"CHECK_SPECS_JSON={shlex.quote(json.dumps(before['check_specs']))}\n"
               f"CHECK_TIMEOUTS_JSON={shlex.quote(json.dumps(before['check_timeouts']))}\n" + detect)
    assert json.loads((directory / "review-mode.json").read_text()) == before
    assert (directory / "review-agent-monitor.json").read_bytes() == captured
    assert (directory / "review-bundle.md").read_bytes() == bundle


@pytest.mark.parametrize(
    ("previous", "mode", "arguments", "current", "expected"),
    [
        ("blocked", "adversarial", "--adversarial", "minor", "BLOCK"),
        ("blocked", "compare_orderings", "--adversarial --compare-orderings", "minor", "BLOCK"),
        ("adversarial", "normal", "", "monitor", "BLOCK"),
        ("blocked", "normal", "", "peers", "BLOCK"),
    ],
    ids=["normal-to-adversarial", "compare-orderings", "adversarial-to-lightweight",
         "same-mode-missing-blocked-monitor"],
)
def test_current_review_closeout_does_not_consume_previous_run(
    project, previous, mode, arguments, current, expected,
):
    """Archive prior inputs while retaining unresolved findings across review modes."""
    branch_dir = project / ".map" / BRANCH_DIR_NAME
    capture = _native_capture_block()
    ledger_block = _bash_blocks(_skill_text(project), "## Write Review Verdict Ledger")[0]
    gate_block = _bash_blocks(_skill_text(project), "## Handoff Artifact Update")[0]
    blocked_monitor = {**MONITOR_FINDING, "issues": [
        {**MONITOR_FINDING["issues"][0], "category": "correctness"},
    ]}
    minor = [{"severity": "minor", "category": "tests", "claim": "Naming nit"}]
    _start_review(project, "", lightweight=True)
    _run_block(project, _capture_script(project, capture, {
        "monitor": blocked_monitor,
    }))
    _run_block(project, ledger_block)
    _run_block(project, gate_block)
    if previous == "adversarial":
        _abandon_incomplete_review(project)
        _start_review(project, "--adversarial")
        _publish_aggregate(project, _adversarial_report(project, [{
            "severity": "critical", "category": "correctness", "claim": "Old bug",
        }]))
        _run_block(project, ledger_block)
        _run_block(project, gate_block)
    prior = json.loads((branch_dir / "review-verdict-ledger.json").read_text())["computed_verdict"]

    _abandon_incomplete_review(project)
    _start_review(project, arguments, lightweight=current == "monitor")
    if current == "minor":
        report = _adversarial_report(project, minor)
        for ordering in (("default", "reverse") if mode == "compare_orderings" else ("",)):
            _publish_aggregate(project, report, ordering)
    else:
        envelopes = {"monitor": MONITOR_CLEAN} if current == "monitor" else {
            "predictor": PREDICTOR_LOW_RISK,
            "user_experience": _role_clear("user_experience"), "maintainer": _role_clear("maintainer"),
        }
        _run_block(project, _capture_script(project, capture, envelopes))
    _run_block(project, ledger_block)
    _run_block(project, gate_block)

    ledger = json.loads((branch_dir / "review-verdict-ledger.json").read_text())
    assert ledger["computed_verdict"] == expected
    assert ledger["input_classification"]["review_mode"] == mode
    assert ledger["journal"]["previous_verdict"] == prior
    gate = json.loads((branch_dir / "review-gate.json").read_text())
    assert gate["verdict"] == {"PROCEED": "ready", "REVISE": "needs-revision", "BLOCK": "blocked"}[expected]


@pytest.mark.parametrize("content", [None, "", "{}", '{"unrelated":true}'],
                         ids=["missing", "empty", "empty-object", "unrelated-object"])
def test_missing_or_empty_scheduled_monitor_cannot_be_masked_by_clean_peers(project, content):
    _start_review(project, "")
    text = _skill_text(project)
    capture = _native_capture_block()
    peers = {role: envelope for role, envelope in ROSTERS["full_roster_PROCEED"][0].items()
             if role != "monitor"}
    _run_block(project, _capture_script(project, capture, peers))
    branch_dir = project / ".map" / BRANCH_DIR_NAME
    if content is not None:
        (branch_dir / "review-agent-monitor.json").write_text(content, encoding="utf-8")
    ledger_output = _run_block(project, _bash_blocks(text, "## Write Review Verdict Ledger")[0])
    ledger = json.loads((branch_dir / "review-verdict-ledger.json").read_text())
    # Diagnostics for a rare load-dependent failure: keep the block output and the
    # registry in the message so the next occurrence names the step that diverged.
    evidence = {"block_output": ledger_output, "computed_verdict": ledger.get("computed_verdict"),
                "findings_registry": ledger.get("findings_registry"),
                "files": sorted(path.name for path in branch_dir.iterdir())}
    assert ledger["computed_verdict"] == "REVISE", evidence
    assert any("monitor" in row["claim"] for row in ledger["findings_registry"]
               if row["transition_reason"] == "input_integrity"), evidence


def test_quick_adversarial_capture_uses_persisted_roster_in_a_fresh_shell(project):
    _start_review(project, "--adversarial --quick")
    _run_block(project, "python3 .map/scripts/map_step_runner.py create_review_bundle")
    branch_dir = project / ".map" / BRANCH_DIR_NAME
    (branch_dir / "adversarial-edge.json").write_text("stale edge", encoding="utf-8")
    reference = (project / ".agents/skills/map-review/adversarial-reference.md").read_text()
    aggregate = _bash_blocks(reference, "## Step B.adversarial.3")[0]
    roles = ("blind", "acceptance", "user_experience", "maintainer")
    envelopes = {role: _role_clear(role) for role in roles}
    literal = ("reader's $HOME | $(printf literal) " + chr(92) + "\n") * 180
    envelopes["blind"]["all_clear_rationale"] = literal
    _run_block(project, _capture_script(project, _native_capture_block(), envelopes))
    assert json.loads((branch_dir / "review-agent-blind.json").read_text())["all_clear_rationale"] == literal
    _run_block(project, aggregate)
    assert (branch_dir / "adversarial-edge.json").read_text() == "stale edge"
    statuses = json.loads((branch_dir / "review-agent-adversarial.json").read_text())["reviewer_status"]
    assert statuses["edge_case"]["status"] == "not_run"
    for role in roles:
        assert statuses[role]["raw"]["all_clear"] is True
        assert statuses[role]["raw"]["findings"] == []
    (branch_dir / "review-agent-blind.json").write_text("{}")
    failed = subprocess.run(["bash", "-c", aggregate], check=False, cwd=project, capture_output=True, text=True)
    assert failed.returncode != 0 and "Changed shard capture" in failed.stderr
    mode = json.loads((branch_dir / "review-mode.json").read_text())
    assert mode["review_mode"] == "adversarial"
    assert mode["scheduled_reviewers"] == ["blind", "acceptance", "user_experience", "maintainer"]


def test_current_run_closeout_without_mode_fails_loudly(project):
    text = _skill_text(project)
    proc = subprocess.run(
        ["bash", "-c", _bash_blocks(text, "## Write Review Verdict Ledger")[0]],
        cwd=project, capture_output=True, text=True, check=False,
    )
    assert proc.returncode != 0
    assert "review-mode.json" in proc.stderr + proc.stdout
    assert not (project / ".map" / BRANCH_DIR_NAME / "review-verdict-ledger.json").exists()


def _find_key(node: object, key: str) -> object:
    """Return the first value stored under ``key`` anywhere in a JSON tree."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None
