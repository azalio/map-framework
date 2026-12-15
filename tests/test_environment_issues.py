"""Tests for map_environment_issues and report_environment_issue integration (#795)."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "mapify_cli"
    / "templates"
    / "map"
    / "scripts"
)
if str(SCRIPTS_PATH) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_PATH))

import map_environment_issues  # type: ignore[import-not-found]
import map_step_runner  # type: ignore[import-not-found]

_SCHEMAS_PATH = Path(__file__).resolve().parents[1] / "src" / "mapify_cli" / "schemas.py"
_SCHEMAS_SPEC = importlib.util.spec_from_file_location(
    "test_env_issues_schemas", _SCHEMAS_PATH
)
assert _SCHEMAS_SPEC is not None and _SCHEMAS_SPEC.loader is not None
schemas_mod = importlib.util.module_from_spec(_SCHEMAS_SPEC)
_SCHEMAS_SPEC.loader.exec_module(schemas_mod)


@pytest.fixture
def branch_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    branch = "test-branch"
    workspace = tmp_path / ".map" / branch
    workspace.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setattr(map_step_runner, "get_branch_name", lambda: branch)
    return workspace


def test_report_environment_issue_creates_and_deduplicates_with_fixed_confirmation(
    branch_workspace: Path,
) -> None:
    first = map_step_runner.report_environment_issue(
        category="missing_tool",
        component="jq",
        summary="jq binary not found on PATH",
        phase="map-efficient",
        subtask_id="ST-001",
    )
    assert first["status"] == "success"
    assert first["confirmation"] == map_environment_issues.FIXED_CONFIRMATION_MESSAGE
    assert first["message"] == map_environment_issues.FIXED_CONFIRMATION_MESSAGE
    assert first["interactive_reply_expected"] is False
    assert first["duplicate"] is False
    assert first["count"] == 1

    artifact_path = branch_workspace / "environment-issues.json"
    assert artifact_path.is_file()
    initial_payload = json.loads(artifact_path.read_text(encoding="utf-8"))
    ok, errors = schemas_mod.validate_artifact(
        initial_payload, schemas_mod.ENVIRONMENT_ISSUES_SCHEMA
    )
    assert ok, errors
    first_seen = initial_payload["issues"][0]["first_seen_at"]

    second = map_step_runner.report_environment_issue(
        category="missing_tool",
        component="jq",
        summary="jq binary not found on PATH",
        phase="map-check",
        subtask_id="ST-002",
    )
    third = map_step_runner.report_environment_issue(
        category="missing_tool",
        component="  JQ ",
        summary="  JQ   binary not found on path ",
        phase="map-check",
        subtask_id="ST-002",
    )
    for res in (second, third):
        assert res["status"] == "success"
        assert res["confirmation"] == map_environment_issues.FIXED_CONFIRMATION_MESSAGE
        assert res["message"] == map_environment_issues.FIXED_CONFIRMATION_MESSAGE
        assert res["interactive_reply_expected"] is False
        assert res["duplicate"] is True

    assert second["count"] == 2
    assert third["count"] == 3

    updated_payload = json.loads(artifact_path.read_text(encoding="utf-8"))
    ok, errors = schemas_mod.validate_artifact(
        updated_payload, schemas_mod.ENVIRONMENT_ISSUES_SCHEMA
    )
    assert ok, errors
    assert len(updated_payload["issues"]) == 1
    issue = updated_payload["issues"][0]
    assert issue["count"] == 3
    assert issue["first_seen_at"] == first_seen
    assert issue["last_seen_at"] >= first_seen
    assert issue["phases"] == ["map-efficient", "map-check"]
    assert issue["subtask_ids"] == ["ST-001", "ST-002"]

    distinct = map_step_runner.report_environment_issue(
        category="harness_tool_defect",
        component="map_step_runner",
        summary="validate_step returned unexpected exit 1",
    )
    assert distinct["duplicate"] is False
    assert distinct["count"] == 1
    final_payload = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert len(final_payload["issues"]) == 2


def test_report_environment_issue_cli_smoke_and_help(tmp_path: Path) -> None:
    help_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_PATH / "map_step_runner.py"),
            "report_environment_issue",
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "usage:" in help_proc.stdout.lower()
    assert "report_environment_issue" in help_proc.stdout
    assert not (tmp_path / ".map").exists()

    cmd = [
        sys.executable,
        str(SCRIPTS_PATH / "map_step_runner.py"),
        "report_environment_issue",
        "--category",
        "missing_tool",
        "--component",
        "jq",
        "--summary",
        "jq missing in PATH",
        "--phase",
        "map-efficient",
        "--subtask-id",
        "ST-001",
        "--branch",
        "feat/test-branch",
    ]
    first = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert first.returncode == 0, first.stderr
    first_json = json.loads(first.stdout)
    assert first_json["count"] == 1
    assert first_json["confirmation"] == map_environment_issues.FIXED_CONFIRMATION_MESSAGE

    second = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert second.returncode == 0, second.stderr
    second_json = json.loads(second.stdout)
    assert second_json["count"] == 2
    assert second_json["duplicate"] is True
    assert second_json["confirmation"] == first_json["confirmation"]

    artifact = tmp_path / ".map" / "feat-test-branch" / "environment-issues.json"
    assert artifact.is_file()

    bad = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_PATH / "map_step_runner.py"),
            "report_environment_issue",
            "--category",
            "broken_credential_or_network",
            "--component",
            "openai",
            "--summary",
            "auth failed with sk-ant-api03-supersecret999999",
            "--branch",
            "feat/test-branch",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1
    assert "supersecret999999" not in bad.stdout
    assert "supersecret999999" not in bad.stderr
    assert "supersecret999999" not in artifact.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("unsafe_value", "secret_marker"),
    [
        ("failed with sk-ant-api03-secretvalue123456", "secretvalue123456"),
        ("failed with sk-proj-secretvalue1234567890", "secretvalue1234567890"),
        ("token ghp_secretvalue1234567890abcdef rejected", "secretvalue1234567890abcdef"),
        ("pat github_pat_1234567890_secretvalue123", "1234567890_secretvalue123"),
        ("aws key AKIAIOSFODNN7EXAMPLE failed", "AKIAIOSFODNN7EXAMPLE"),
        ("Bearer my-secret-bearer-token-123 failed", "my-secret-bearer-token-123"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        (
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signaturepart123456 failed",
            "signaturepart123456",
        ),
        ("-----BEGIN RSA PRIVATE KEY-----", "BEGIN RSA PRIVATE KEY"),
        ("https://alice:supersecretpass@registry.example.com/pkg", "supersecretpass"),
        ("api_key=supersecret123 failed", "supersecret123"),
        ('{"password": "supersecretpass"}', "supersecretpass"),
        ("AWS_SECRET_ACCESS_KEY=supersecretvalue123", "supersecretvalue123"),
        ("export MY_VAR=secretval", "secretval"),
        ("secret wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "bPxRfiCYEXAMPLEKEY"),
        ("line1\nline2\nsecret_file_dump_line3", "secret_file_dump_line3"),
        ("x" * 450, "x" * 100),
    ],
)
def test_report_environment_issue_rejects_secrets_and_raw_dumps_without_disk_write(
    branch_workspace: Path, unsafe_value: str, secret_marker: str
) -> None:
    artifact_path = branch_workspace / "environment-issues.json"

    res_absent = map_step_runner.report_environment_issue(
        category="broken_credential_or_network",
        component="proxy",
        summary=unsafe_value,
    )
    assert res_absent["status"] == "error"
    assert res_absent["error_code"] == "unsafe_payload_rejected"
    assert not artifact_path.exists()
    assert secret_marker not in json.dumps(res_absent)

    # Seed valid file and verify a later unsafe write preserves exact bytes.
    seed = map_step_runner.report_environment_issue(
        category="missing_tool", component="jq", summary="jq missing on PATH"
    )
    assert seed["status"] == "success"
    before_bytes = artifact_path.read_bytes()

    for kwargs in (
        {"category": "missing_tool", "component": unsafe_value, "summary": "safe"},
        {"category": "missing_tool", "component": "tool", "summary": unsafe_value},
        {
            "category": "missing_tool",
            "component": "tool",
            "summary": "safe",
            "phase": unsafe_value,
        },
        {
            "category": "missing_tool",
            "component": "tool",
            "summary": "safe",
            "subtask_id": unsafe_value,
        },
        {"category": unsafe_value, "component": "tool", "summary": "safe"},
    ):
        res = map_step_runner.report_environment_issue(**kwargs)
        assert res["status"] == "error"
        assert secret_marker not in json.dumps(res)
        assert artifact_path.read_bytes() == before_bytes
        assert secret_marker not in artifact_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "safe_summary",
    [
        "git commit f7dc1df96de42435f50a12609b03365cb86bfc26 missing in shallow clone",
        "fixture file missing at /Users/dev/project/src/app.py",
        "proxy returned status=503 with exit=1 during package fetch",
        "missing OPENAI_API_KEY in environment",
        "Token expired while contacting package mirror",
    ],
)
def test_report_environment_issue_allows_legitimate_non_secret_symptoms(
    branch_workspace: Path, safe_summary: str
) -> None:
    res = map_step_runner.report_environment_issue(
        category="missing_or_corrupt_input",
        component="fixture-loader",
        summary=safe_summary,
    )
    assert res["status"] == "success", res
    assert (branch_workspace / "environment-issues.json").is_file()


def test_report_environment_issue_refuses_corrupt_and_duplicate_key_artifact(
    branch_workspace: Path,
) -> None:
    artifact_path = branch_workspace / "environment-issues.json"

    dup_key_bytes = (
        b'{"schema_version": "1.0", "branch": "test-branch", '
        b'"updated_at": "2026-01-01T00:00:00Z", "issues": [], "issues": []}\n'
    )
    artifact_path.write_bytes(dup_key_bytes)
    res_dup = map_step_runner.report_environment_issue(
        category="missing_tool", component="jq", summary="jq missing"
    )
    assert res_dup["status"] == "error"
    assert res_dup["error_code"] == "corrupt_artifact"
    assert artifact_path.read_bytes() == dup_key_bytes

    wrong_type_bytes = json.dumps(
        {
            "schema_version": "1.0",
            "branch": "test-branch",
            "updated_at": "2026-01-01T00:00:00Z",
            "issues": "not-a-list",
        }
    ).encode("utf-8")
    artifact_path.write_bytes(wrong_type_bytes)
    res_type = map_step_runner.report_environment_issue(
        category="missing_tool", component="jq", summary="jq missing"
    )
    assert res_type["status"] == "error"
    assert res_type["error_code"] == "corrupt_artifact"
    assert artifact_path.read_bytes() == wrong_type_bytes

    summary = map_environment_issues.summarize_environment_issues(branch_workspace)
    assert summary["present"] is True
    assert "parse_error" in summary


def test_write_run_health_report_includes_environment_issues_and_validates(
    branch_workspace: Path,
) -> None:
    (branch_workspace / "step_state.json").write_text(
        json.dumps(
            {
                "workflow": "map-efficient",
                "completed_steps": ["1.0"],
                "pending_steps": ["2.0"],
                "retry_count": 0,
                "max_retries": 5,
                "hook_injection": {"status": "injected"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    map_step_runner.report_environment_issue(
        category="missing_tool",
        component="jq",
        summary="jq missing on PATH",
        phase="map-efficient",
        subtask_id="ST-001",
    )
    map_step_runner.report_environment_issue(
        category="missing_tool",
        component="jq",
        summary="jq missing on PATH",
        phase="map-efficient",
        subtask_id="ST-001",
    )
    map_step_runner.report_environment_issue(
        category="broken_credential_or_network",
        component="pypi",
        summary="proxy connection refused",
        phase="map-check",
    )

    write_res = map_step_runner.write_run_health_report("map-efficient", "blocked")
    assert write_res["status"] == "success"

    report = json.loads((branch_workspace / "run_health_report.json").read_text(encoding="utf-8"))
    assert report["artifacts"]["environment_issues"]["present"] is True
    env_sig = report["resiliency_signals"]["environment_issues"]
    assert env_sig["present"] is True
    assert env_sig["unique_issue_count"] == 2
    assert env_sig["total_report_count"] == 3
    assert env_sig["by_category"] == {
        "broken_credential_or_network": 1,
        "missing_tool": 1,
    }

    val_res = map_step_runner.validate_run_health_report()
    assert val_res["status"] == "success", val_res
    assert val_res["valid"] is True


def test_write_run_health_report_minimal_runner_copy_without_helper_module(
    tmp_path: Path,
) -> None:
    scripts_dir = tmp_path / ".map" / "scripts"
    scripts_dir.mkdir(parents=True)
    for name in ("map_step_runner.py", "map_utils.py"):
        shutil.copy(SCRIPTS_PATH / name, scripts_dir / name)

    proc = subprocess.run(
        [
            sys.executable,
            str(scripts_dir / "map_step_runner.py"),
            "write_run_health_report",
            "map-efficient",
            "blocked",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(
        (tmp_path / ".map" / "default" / "run_health_report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["resiliency_signals"]["environment_issues"]["present"] is False
    assert report["resiliency_signals"]["environment_issues"]["unique_issue_count"] == 0


def test_record_auto_phase_links_environment_issues_on_stop_without_secret_leak(
    branch_workspace: Path,
) -> None:
    branch = branch_workspace.name
    route = map_step_runner.route_task("ship feature", branch=branch)
    assert route["status"] == "success"

    reported = map_step_runner.report_environment_issue(
        category="missing_tool",
        component="jq",
        summary="jq missing on PATH",
        phase="map-plan",
        branch=branch,
    )
    assert reported["status"] == "success"

    # Intermediate phase leaves chain in_progress and does not prematurely attach.
    started = map_step_runner.record_auto_phase(
        "map-plan", "in_progress", branch=branch
    )
    assert started["chain_status"] == "in_progress"
    assert "environment_issues" not in started

    # Aborting attaches the compact environment_issues reference.
    aborted = map_step_runner.record_auto_phase(
        "map-plan", "aborted", branch=branch, reason="missing jq binary"
    )
    assert aborted["status"] == "success"
    assert aborted["chain_status"] == "aborted"
    assert aborted["environment_issues"]["unique_issue_count"] == 1
    assert aborted["environment_issues"]["issue_ids"] == [reported["issue_id"]]

    auto_route = json.loads(
        (branch_workspace / "auto-route.json").read_text(encoding="utf-8")
    )
    ok, errors = schemas_mod.validate_artifact(auto_route, schemas_mod.AUTO_ROUTE_SCHEMA)
    assert ok, errors
    assert len(auto_route["phases"]) == 2
    assert set(auto_route["phases"][0]) == {
        "phase",
        "status",
        "attempt",
        "evidence_refs",
        "reason",
        "recorded_at",
    }
    assert auto_route["environment_issues"]["by_category"] == {"missing_tool": 1}

    manifest = json.loads(
        (branch_workspace / "artifact_manifest.json").read_text(encoding="utf-8")
    )
    auto_stage = manifest["stages"]["auto_route"]
    assert auto_stage["metadata"]["environment_issues_count"] == 1
    assert any(ref["kind"] == "environment-issues" for ref in auto_stage["artifacts"])

    # Defense-in-depth: hand-seeded secret in summary on disk must be redacted in health report.
    env_path = branch_workspace / "environment-issues.json"
    disk_data = json.loads(env_path.read_text(encoding="utf-8"))
    disk_data["issues"][0]["summary"] = "auth failed with sk-ant-api03-handseededsecret999"
    env_path.write_text(json.dumps(disk_data), encoding="utf-8")

    map_step_runner.write_run_health_report("map-auto", "blocked", branch=branch)
    health_text = (branch_workspace / "run_health_report.json").read_text(
        encoding="utf-8"
    )
    assert "handseededsecret999" not in health_text
    assert "<redacted>" in health_text


def test_record_auto_phase_links_environment_issues_on_hc2_refusal_and_completion(
    branch_workspace: Path,
) -> None:
    branch = branch_workspace.name
    map_step_runner.route_task("fix build", low_risk_scope=(1, 4), branch=branch)
    reported = map_step_runner.report_environment_issue(
        category="harness_tool_defect",
        component="map_orchestrator",
        summary="unexpected JSON error",
        phase="map-fast",
        branch=branch,
    )
    assert reported["status"] == "success"

    # Terminal completion of single-phase route attaches environment_issues.
    completed = map_step_runner.record_auto_phase(
        "map-fast", "completed", branch=branch
    )
    assert completed["chain_status"] == "completed"
    assert completed["environment_issues"]["issue_ids"] == [reported["issue_id"]]

    # Re-route to test 3rd-attempt HC-2 refusal attaching environment_issues.
    reroute = map_step_runner.route_task("ship complex feature", branch=branch)
    assert reroute["status"] == "success"
    map_step_runner.record_auto_phase("map-plan", "in_progress", branch=branch)
    map_step_runner.record_auto_phase("map-plan", "in_progress", branch=branch)
    refused = map_step_runner.record_auto_phase(
        "map-plan", "in_progress", branch=branch, reason="third attempt"
    )
    assert refused["status"] == "refused"
    assert refused["chain_status"] == "capped"
    assert refused["stop_reason"]
    assert refused["environment_issues"]["unique_issue_count"] == 1
    assert refused["environment_issues"]["issue_ids"] == [reported["issue_id"]]

    auto_route = json.loads(
        (branch_workspace / "auto-route.json").read_text(encoding="utf-8")
    )
    ok, errors = schemas_mod.validate_artifact(auto_route, schemas_mod.AUTO_ROUTE_SCHEMA)
    assert ok, errors
    assert auto_route["environment_issues"]["issue_ids"] == [reported["issue_id"]]
