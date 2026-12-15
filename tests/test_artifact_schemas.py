"""Focused tests for new artifact schemas without importing package extras."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

SCHEMAS_PATH = Path(__file__).resolve().parents[1] / "src" / "mapify_cli" / "schemas.py"
SPEC = importlib.util.spec_from_file_location("artifact_schemas", SCHEMAS_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

# map_step_runner.py is generated (stdlib-only), so importing it here does not
# pull in package extras — it is the single authority for ARTIFACT_STAGE_NAMES
# (see architecture-patterns: Contract-First Inter-Component JSON Schemas).
_RUNNER_SCRIPTS_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "mapify_cli" / "templates" / "map" / "scripts"
)
sys.path.insert(0, str(_RUNNER_SCRIPTS_PATH))
import map_step_runner  # type: ignore[import-not-found]


def _minimal_prior_stage_consumption() -> dict:
    return {
        "status": "blocked",
        "valid": False,
        "stage": "review",
        "branch": "test-branch",
        "required_artifacts": [
            {
                "key": "code_diff",
                "label": "code diff",
                "kind": "git-diff",
                "path": "git diff --stat HEAD",
                "required": True,
                "present": False,
                "consumed": False,
                "count": 0,
                "reason": "missing code diff snapshot",
            }
        ],
        "summary": {"required": 1, "consumed": 0, "missing": 1},
        "errors": ["missing code diff snapshot"],
    }


def test_validate_workflow_fit_decision_schema():
    artifact = {
        "version": "1.0",
        "recommended_workflow": "map-plan",
        "needs_map": True,
        "decision_summary": "New invariants require planning.",
        "signals": {
            "expected_diff_size": "large",
            "has_new_invariants": True,
            "needs_independent_review": True,
            "has_clear_acceptance_criteria": False,
            "test_first_required": True,
            "depends_on_runtime_state": True,
        },
        "updated_at": "2026-04-12T13:30:00",
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.WORKFLOW_FIT_DECISION_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_workflow_fit_decision_schema_accepts_legacy_without_runtime_state():
    """workflow-fit.json written before depends_on_runtime_state must still validate."""
    artifact = {
        "version": "1.0",
        "recommended_workflow": "map-plan",
        "needs_map": True,
        "decision_summary": "Legacy decision predating the runtime-state signal.",
        "signals": {
            "expected_diff_size": "large",
            "has_new_invariants": True,
            "needs_independent_review": True,
            "has_clear_acceptance_criteria": False,
            "test_first_required": True,
        },
        "updated_at": "2026-04-12T13:30:00",
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.WORKFLOW_FIT_DECISION_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_artifact_manifest_schema():
    stage = {
        "status": "ready",
        "updated_at": "2026-04-12T13:30:00",
        "artifacts": [{"path": ".map/test/spec_test.md", "kind": "spec"}],
        "metadata": {},
    }
    artifact = {
        "schema_version": "1.0",
        "branch": "test-branch",
        "updated_at": "2026-04-12T13:30:00",
        "stages": {
            "workflow_fit": stage,
            "spec": stage,
            "plan": stage,
            "test_contract": stage,
            "implementation": stage,
            "review": stage,
            "verification": stage,
            "retry_quarantine": stage,
            "flaky_test_triage": stage,
            "token_budget": stage,
            "run_health": stage,
            "learn_handoff": stage,
        },
    }

    artifact["stages"]["implementer_readiness"] = stage

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.ARTIFACT_MANIFEST_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_artifact_manifest_schema_accepts_legacy_without_run_health():
    stage = {
        "status": "ready",
        "updated_at": "2026-04-12T13:30:00",
        "artifacts": [],
        "metadata": {},
    }
    artifact = {
        "schema_version": "1.0",
        "branch": "test-branch",
        "updated_at": "2026-04-12T13:30:00",
        "stages": {
            "workflow_fit": stage,
            "spec": stage,
            "plan": stage,
            "test_contract": stage,
            "implementation": stage,
            "review": stage,
            "verification": stage,
            "learn_handoff": stage,
        },
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.ARTIFACT_MANIFEST_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def _minimal_prd_review() -> dict:
    return {
        "schema_version": "2.0",
        "branch": "test-branch",
        "generated_at": "2026-08-27T10:00:00Z",
        "prd_source": "docs/checkout-prd.md",
        "verdict": "needs_prd_revision",
        "ready_for_plan": False,
        "readiness_score": 6.5,
        "dimension_scores": {
            dimension: 6.5 for dimension in map_step_runner.PRD_REVIEW_DIMENSIONS
        },
        "strengths": [
            {
                "dimension": "scope_priorities_non_goals",
                "description": "The release boundary is explicit.",
                "evidence": "Scope > Out of scope",
            }
        ],
        "findings": [],
        "uncovered_edge_cases": [
            {
                "category": "concurrency",
                "scenario": "Two approvals race.",
                "impact": "Conflicting decisions could be applied.",
                "priority": "high",
                "suggested_handling": "Define single-winner semantics.",
            }
        ],
        "blocking_questions": [],
        "suggested_revisions": [],
        "summary": "The PRD needs bounded revisions.",
        "planning_decision": {
            "decision": "proceed_anyway",
            "recorded_at": "2026-08-27T10:05:00Z",
            "rationale": "User accepted the documented uncertainty for planning.",
        },
    }


def test_prd_review_schema_accepts_scored_review_and_planning_decision():
    artifact = _minimal_prd_review()

    is_valid, errors = MODULE.validate_artifact(artifact, MODULE.PRD_REVIEW_SCHEMA)

    assert is_valid, f"Errors: {errors}"


def test_prd_review_schema_requires_every_dimension_score():
    artifact = _minimal_prd_review()
    del artifact["dimension_scores"]["security_trust_compliance"]

    is_valid = MODULE.validate_artifact(artifact, MODULE.PRD_REVIEW_SCHEMA)[0]

    assert not is_valid


@pytest.mark.parametrize(
    "mutation",
    [
        lambda artifact: artifact.update(schema_version="1.0"),
        lambda artifact: artifact.update(ready_for_plan=True),
        lambda artifact: artifact.update(verdict="ready_for_plan"),
    ],
)
def test_prd_review_schema_rejects_contradictory_v2_semantics(mutation):
    artifact = _minimal_prd_review()
    mutation(artifact)

    is_valid = MODULE.validate_artifact(artifact, MODULE.PRD_REVIEW_SCHEMA)[0]

    assert not is_valid


def test_prd_review_schema_rejects_planning_decision_on_ready_review():
    artifact = _minimal_prd_review()
    artifact.update(
        verdict="ready_for_plan",
        ready_for_plan=True,
        readiness_score=8.0,
        blocking_questions=[],
        findings=[],
    )

    is_valid = MODULE.validate_artifact(artifact, MODULE.PRD_REVIEW_SCHEMA)[0]

    assert not is_valid


# ---------------------------------------------------------------------------
# The 13 PRD dimension keys exist in three places: schemas.py, the runner, and
# the map-prd-review SKILL.md table the agent actually reads. The first two are
# coupled by _minimal_prd_review() above (it builds dimension_scores from the
# runner and validates against the schema, which is `required` +
# additionalProperties:false). The table was coupled to NOTHING -- so renaming a
# dimension in both Python copies kept the suite green while the prompt went
# stale, and the drift surfaced only as a runtime rejection in front of a user.
# See architecture-patterns: Single-Source Schema Dict with Derived Consumer Lists.
# ---------------------------------------------------------------------------

_PRD_REVIEW_SKILL_PATHS = (
    Path(".claude/skills/map-prd-review/SKILL.md"),
    Path(".agents/skills/map-prd-review/SKILL.md"),
    Path("src/mapify_cli/templates/skills/map-prd-review/SKILL.md"),
    Path("src/mapify_cli/templates/codex/skills/map-prd-review/SKILL.md"),
)


def test_prd_review_schema_dimensions_match_runner_dimension_enum():
    """Make the schemas.py <-> runner coupling explicit, not a fixture accident."""
    schema_dimensions = MODULE.PRD_REVIEW_SCHEMA["properties"]["dimension_scores"][
        "required"
    ]

    assert tuple(schema_dimensions) == map_step_runner.PRD_REVIEW_DIMENSIONS
    assert tuple(MODULE._PRD_REVIEW_DIMENSIONS) == map_step_runner.PRD_REVIEW_DIMENSIONS


@pytest.mark.parametrize("skill_path", _PRD_REVIEW_SKILL_PATHS)
def test_prd_review_skill_table_matches_runner_dimension_enum(skill_path):
    """The SKILL.md rubric is the agent's only dimension reference -- pin it."""
    repo_root = Path(__file__).resolve().parents[1]
    content = (repo_root / skill_path).read_text(encoding="utf-8")
    table = content.split("## 13 Dimensions", 1)[1].split("\n##", 1)[0]
    documented = tuple(re.findall(r"^\| `([a-z_]+)` \|", table, re.MULTILINE))

    assert documented == map_step_runner.PRD_REVIEW_DIMENSIONS, (
        f"{skill_path}: the 13 Dimensions table drifted from "
        f"PRD_REVIEW_DIMENSIONS: "
        f"{sorted(set(documented) ^ set(map_step_runner.PRD_REVIEW_DIMENSIONS))}"
    )


def _minimal_blueprint_with_requiredness() -> dict:
    return {
        "subtasks": [
            {
                "id": "ST-001",
                "title": "Fix checkout timeout message",
                "description": "Make checkout timeout errors retryable.",
                "dependencies": [],
                "affected_files": ["src/checkout.py"],
                "aag_contract": "CheckoutService -> handle_timeout() -> retryable error",
                "expected_diff_size": "small",
                "concern_type": "runtime",
                "one_logical_step": True,
                "requiredness": "explicit",
                "pruneable": False,
                "prune_rationale": "User explicitly requested this behavior.",
                "validation_criteria": ["VC1 [AC-1]: timeout shows retryable message"],
            }
        ],
        "coverage_map": {"AC-1": "ST-001"},
        "hard_constraints": [
            {"id": "AC-1", "description": "Timeouts must show a retryable message"},
        ],
        "soft_constraints": [],
        "deferred_yagni": [
            {
                "id": "YG-001",
                "title": "Add themed retry illustrations",
                "rationale": "Not explicit or acceptance-critical.",
                "restore_hint": "Restore as a new optional UI subtask if the user asks.",
            }
        ],
    }


def test_blueprint_schema_accepts_requiredness_and_deferred_yagni():
    artifact = _minimal_blueprint_with_requiredness()

    is_valid, errors = MODULE.validate_artifact(artifact, MODULE.BLUEPRINT_SCHEMA)

    assert is_valid, f"Errors: {errors}"


def test_blueprint_schema_rejects_invalid_requiredness():
    artifact = _minimal_blueprint_with_requiredness()
    artifact["subtasks"][0]["requiredness"] = "nice_to_have"

    is_valid = MODULE.validate_artifact(artifact, MODULE.BLUEPRINT_SCHEMA)[0]

    assert not is_valid


def test_blueprint_schema_rejects_invalid_deferred_yagni_id():
    artifact = _minimal_blueprint_with_requiredness()
    artifact["deferred_yagni"][0]["id"] = "ST-999"

    is_valid = MODULE.validate_artifact(artifact, MODULE.BLUEPRINT_SCHEMA)[0]

    assert not is_valid


def test_validate_run_health_report_schema():
    artifact_entry = {
        "kind": "state",
        "path": ".map/test-branch/step_state.json",
        "present": True,
        "size_bytes": 123,
    }
    artifact = {
        "schema_version": "1.0",
        "generated_at": "2026-05-15T10:00:00Z",
        "workflow": "map-efficient",
        "branch": "test-branch",
        "minimality": "lite",
        "terminal_status": "blocked",
        "current_step_id": "2.4",
        "current_step_phase": "MONITOR",
        "current_subtask_id": "ST-001",
        "completed_step_count": 3,
        "pending_step_count": 1,
        "artifacts": {
            "step_state": artifact_entry,
            "artifact_manifest": artifact_entry,
            "verification_summary": artifact_entry,
            "qa": artifact_entry,
            "pr_draft": artifact_entry,
            "review_bundle": artifact_entry,
            "learning_handoff": artifact_entry,
            "task_plan": artifact_entry,
            "blueprint": artifact_entry,
            "active_issues": artifact_entry,
            "known_issues": artifact_entry,
            "retry_quarantine": artifact_entry,
            "flaky_test_triage": artifact_entry,
        },
        "research": {
            "schema_version": "1.0",
            "artifact_count": 1,
            "valid_artifact_count": 1,
            "invalid_artifact_count": 0,
            "low_confidence_artifact_count": 0,
            "location_count": 2,
            "research_tokens": 100,
            "research_est_cost_usd": 0.01,
            "actor_monitor_tokens": 400,
            "actor_monitor_est_cost_usd": 0.03,
            "research_token_share": 0.2,
            "by_subtask": {"ST-001": {"artifact_count": 1}},
            "warnings": [],
        },
        "resiliency_signals": {
            "hook_injection": {"status": "injected"},
            "hook_injection_counts": {"injected": 1},
            "retry_count": 2,
            "max_retries": 5,
            "subtask_retry_counts": {"ST-001": 1},
            "max_subtask_retry_count": 1,
            "clean_retry_count": 1,
            "contaminated_retry_count": 1,
            "retry_isolation_status": {"ST-001": "clean_retry_required"},
            "guard_rework_counts": {},
            "predictor_called": False,
            "predictor_skipped": True,
            "final_verifier_executed": False,
            "environment_issues": {
                "present": True,
                "path": ".map/test-branch/environment-issues.json",
                "unique_issue_count": 1,
                "total_report_count": 2,
                "by_category": {"missing_tool": 1},
                "issues": [
                    {
                        "issue_id": "env-0123456789ab",
                        "category": "missing_tool",
                        "component": "jq",
                        "summary": "jq missing on PATH",
                        "count": 2,
                    }
                ],
            },
        },
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.RUN_HEALTH_REPORT_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_token_budget_report_schema():
    artifact = {
        "schema_version": "1.0",
        "branch": "test-branch",
        "updated_at": "2026-05-20T10:00:00Z",
        "decisions": [
            {
                "recorded_at": "2026-05-20T10:00:00Z",
                "path_name": "map-review.monitor_prompt",
                "configured_budget_tokens": 1500,
                "estimated_tokens_before": 5000,
                "estimated_tokens_after": 1490,
                "budget_action": "truncated",
                "clipped_sections": ["git diff"],
                "artifact_references": [
                    {
                        "path": ".map/test-branch/review-bundle.md",
                        "kind": "review-bundle",
                    }
                ],
                "metadata": {"role": "monitor"},
            }
        ],
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.TOKEN_BUDGET_REPORT_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_retry_quarantine_schema():
    artifact = {
        "schema_version": "1.0",
        "branch": "test-branch",
        "updated_at": "2026-05-20T10:00:00Z",
        "quarantines": [
            {
                "subtask_id": "ST-001",
                "retry_count": 2,
                "isolation_mode": "clean_retry",
                "failed_attempt": "retry_2",
                "monitor_rejection_summary": "Actor repeated a rejected cache strategy.",
                "rejected_assumptions": [],
                "do_not_repeat": ["Do not reuse the cache strategy."],
                "preserved_constraints": ["Preserve [AC-1] and hard constraints."],
                "required_evidence": ["Run focused retry tests."],
                "source_artifacts": [
                    {"path": ".map/test-branch/step_state.json", "kind": "step-state"},
                    {"path": ".map/test-branch/blueprint.json", "kind": "blueprint"},
                ],
            }
        ],
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.RETRY_QUARANTINE_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_flaky_test_triage_schema():
    artifact = {
        "schema_version": "1.0",
        "branch": "test-branch",
        "updated_at": "2026-06-21T10:00:00Z",
        "triages": [
            {
                "check_id": "pytest::test_checkout",
                "command": "pytest tests/test_checkout.py::test_checkout",
                "reason": "Inconsistent outcomes across repeated runs.",
                "run_count": 3,
                "pass_count": 1,
                "fail_count": 2,
                "outcome_sequence": ["failed", "passed", "failed"],
                "disposition": "deferred_nondeterministic",
                "recommended_next_action": "record_deferred_nondeterministic",
                "monitor_verdict_policy": "not_valid_without_explicit_triage",
                "operator_requirements": [
                    "Do not weaken, skip, or delete the check.",
                    "Do not treat this artifact as a passing gate.",
                    "Record the deferred nondeterministic evidence in Monitor output or issue tracking.",
                ],
                "evidence": [
                    {
                        "run": 1,
                        "status": "failed",
                        "exit_code": 1,
                        "summary": "AssertionError",
                        "timed_out": False,
                        "duration_seconds": 0.123,
                        "stdout_tail": "",
                        "stderr_tail": "AssertionError",
                    },
                    {
                        "run": 2,
                        "status": "passed",
                        "exit_code": 0,
                        "summary": "passed",
                    },
                    {
                        "run": 3,
                        "status": "failed",
                        "exit_code": 1,
                        "summary": "timeout",
                    },
                ],
            }
        ],
    }

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.FLAKY_TEST_TRIAGE_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_run_health_report_schema_rejects_missing_inventory_and_hook_status():
    artifact = {
        "schema_version": "1.0",
        "generated_at": "2026-05-15T10:00:00Z",
        "workflow": "map-efficient",
        "branch": "test-branch",
        "terminal_status": "pending",
        "completed_step_count": 0,
        "pending_step_count": 0,
        "artifacts": {},
        "resiliency_signals": {
            "hook_injection": {},
            "hook_injection_counts": {},
            "retry_count": 0,
            "max_retries": 0,
            "subtask_retry_counts": {},
            "max_subtask_retry_count": 0,
            "clean_retry_count": 0,
            "contaminated_retry_count": 0,
            "retry_isolation_status": {},
            "guard_rework_counts": {},
            "predictor_called": False,
            "predictor_skipped": False,
            "final_verifier_executed": False,
        },
    }

    is_valid = MODULE.validate_artifact(artifact, MODULE.RUN_HEALTH_REPORT_SCHEMA)[0]
    assert not is_valid


def test_run_health_report_schema_rejects_invalid_terminal_status():
    artifact = {
        "schema_version": "1.0",
        "generated_at": "2026-05-15T10:00:00Z",
        "workflow": "map-efficient",
        "branch": "test-branch",
        "terminal_status": "done",
        "completed_step_count": 0,
        "pending_step_count": 0,
        "artifacts": {},
        "resiliency_signals": {
            "hook_injection": {},
            "hook_injection_counts": {},
            "retry_count": 0,
            "max_retries": 0,
            "subtask_retry_counts": {},
            "max_subtask_retry_count": 0,
            "guard_rework_counts": {},
            "predictor_called": False,
            "predictor_skipped": False,
            "final_verifier_executed": False,
        },
    }

    is_valid = MODULE.validate_artifact(artifact, MODULE.RUN_HEALTH_REPORT_SCHEMA)[0]
    assert not is_valid


def test_validate_test_handoff_schema():
    artifact = {
        "subtask_id": "ST-001",
        "status": "contract_ready",
        "contract_path": ".map/test-branch/test_contract_ST-001.md",
        "failing_test_command": "pytest tests/test_auth.py -q",
        "test_files": ["tests/test_auth.py"],
        "contract_summary": "Lock auth behavior before code generation.",
        "notes": "",
        "updated_at": "2026-04-12T13:30:00",
    }

    is_valid, errors = MODULE.validate_artifact(artifact, MODULE.TEST_HANDOFF_SCHEMA)
    assert is_valid, f"Errors: {errors}"


def test_validate_review_bundle_schema():
    """Minimal-conformant review bundle validates against REVIEW_BUNDLE_SCHEMA."""
    artifact_entry = {
        "present": True,
        "path": ".map/test-branch/spec_test-branch.md",
        "sanitized_text": "# Spec content",
        "truncated": False,
        "reason": None,
        "kind": "spec",
    }
    missing_entry = {
        "present": False,
        "path": None,
        "sanitized_text": None,
        "reason": "not found",
        "kind": "blueprint",
    }
    numbered_entry = {
        "present": True,
        "path": ".map/test-branch/plan-review-001.md",
        "sanitized_text": "Review notes",
        "truncated": False,
        "index": 1,
        "reason": None,
    }
    missing_numbered = {
        "present": False,
        "path": None,
        "sanitized_text": None,
        "index": None,
        "reason": "none recorded",
    }
    multi_entry = {
        "path": ".map/test-branch/test_handoff_ST001.json",
        "sanitized_text": '{"subtask_id": "ST-001"}',
        "truncated": False,
    }

    bundle = {
        "status": "success",
        "branch": "test-branch",
        "bundle_path_json": ".map/test-branch/review-bundle.json",
        "bundle_path_md": ".map/test-branch/review-bundle.md",
        "generated_at": "2026-05-11T12:00:00Z",
        "artifacts": {
            "spec": artifact_entry,
            "task_plan": {**artifact_entry, "kind": "task_plan", "path": ".map/test-branch/task_plan_test-branch.md"},
            "blueprint": missing_entry,
            "verification_summary": {**artifact_entry, "kind": "verification_summary", "path": ".map/test-branch/verification-summary.md"},
            "qa": {**artifact_entry, "kind": "qa", "path": ".map/test-branch/qa-001.md"},
            "pr_draft": {**artifact_entry, "kind": "pr_draft", "path": ".map/test-branch/pr-draft.md"},
            "active_issues": {**artifact_entry, "kind": "active_issues", "path": ".map/test-branch/active-issues.json"},
            "artifact_manifest": {**artifact_entry, "kind": "artifact_manifest", "path": ".map/test-branch/artifact_manifest.json"},
            "run_health_report": {**artifact_entry, "kind": "run_health_report", "path": ".map/test-branch/run_health_report.json"},
            "latest_plan_review": numbered_entry,
            "latest_code_review": missing_numbered,
            "test_handoffs": [multi_entry],
            "test_contracts": [],
        },
        "code_state": {
            "status": "success",
            "git_ref": "abc123def456",
            "files_changed": ["src/foo.py"],
            "diff_stat": "1 file changed",
            "branch": "test-branch",
        },
        "review_handoff": {
            "plan_review": "Plan looks good.",
            "code_review": None,
            "verification_summary": "All checks passed.",
            "qa": None,
            "pr_draft": None,
            "active_issues": None,
        },
        "pr_handoff": {
            "summary": "- Verification summary available",
            "validation": "All checks passed.",
            "risks_follow_up": "- [not recorded]",
        },
        "acceptance_coverage": {
            "status": "success",
            "branch": "test-branch",
            "requirements": [],
            "summary": {"total": 0, "covered": 0, "missing": 0},
        },
        "prior_stage_consumption": _minimal_prior_stage_consumption(),
    }

    is_valid, errors = MODULE.validate_artifact(bundle, MODULE.REVIEW_BUNDLE_SCHEMA)
    assert is_valid, f"Errors: {errors}"


def test_validate_review_bundle_schema_with_manifest_status_ready():
    """manifest_status.status=ready with path field validates."""
    minimal = {
        "status": "success",
        "branch": "test-branch",
        "bundle_path_json": ".map/test-branch/review-bundle.json",
        "bundle_path_md": ".map/test-branch/review-bundle.md",
        "generated_at": "2026-05-11T12:00:00Z",
        "artifacts": {
            "spec": {"present": False, "path": None, "sanitized_text": None},
            "task_plan": {"present": False, "path": None, "sanitized_text": None},
            "blueprint": {"present": False, "path": None, "sanitized_text": None},
            "verification_summary": {"present": False, "path": None, "sanitized_text": None},
            "qa": {"present": False, "path": None, "sanitized_text": None},
            "pr_draft": {"present": False, "path": None, "sanitized_text": None},
            "active_issues": {"present": False, "path": None, "sanitized_text": None},
            "artifact_manifest": {"present": False, "path": None, "sanitized_text": None},
            "latest_plan_review": {"present": False, "path": None, "sanitized_text": None},
            "latest_code_review": {"present": False, "path": None, "sanitized_text": None},
            "test_handoffs": [],
            "test_contracts": [],
        },
        "code_state": {"status": "unavailable"},
        "review_handoff": {
            "plan_review": None,
            "code_review": None,
            "verification_summary": None,
            "qa": None,
            "pr_draft": None,
            "active_issues": None,
        },
        "pr_handoff": {
            "summary": "- [not recorded]",
            "validation": "- [not recorded]",
            "risks_follow_up": "- [not recorded]",
        },
        "acceptance_coverage": {
            "status": "missing_blueprint",
            "branch": "test-branch",
            "requirements": [],
            "summary": {"total": 0, "covered": 0, "missing": 0},
        },
        "prior_stage_consumption": _minimal_prior_stage_consumption(),
        "manifest_status": {"status": "ready", "path": ".map/test-branch/artifact_manifest.json"},
    }
    is_valid, errors = MODULE.validate_artifact(minimal, MODULE.REVIEW_BUNDLE_SCHEMA)
    assert is_valid, f"Errors: {errors}"


def test_validate_review_bundle_schema_with_manifest_status_error():
    """manifest_status.status=error with reason field validates."""
    minimal = {
        "status": "success",
        "branch": "test-branch",
        "bundle_path_json": ".map/test-branch/review-bundle.json",
        "bundle_path_md": ".map/test-branch/review-bundle.md",
        "generated_at": "2026-05-11T12:00:00Z",
        "artifacts": {
            "spec": {"present": False, "path": None, "sanitized_text": None},
            "task_plan": {"present": False, "path": None, "sanitized_text": None},
            "blueprint": {"present": False, "path": None, "sanitized_text": None},
            "verification_summary": {"present": False, "path": None, "sanitized_text": None},
            "qa": {"present": False, "path": None, "sanitized_text": None},
            "pr_draft": {"present": False, "path": None, "sanitized_text": None},
            "active_issues": {"present": False, "path": None, "sanitized_text": None},
            "artifact_manifest": {"present": False, "path": None, "sanitized_text": None},
            "latest_plan_review": {"present": False, "path": None, "sanitized_text": None},
            "latest_code_review": {"present": False, "path": None, "sanitized_text": None},
            "test_handoffs": [],
            "test_contracts": [],
        },
        "code_state": {"status": "unavailable"},
        "review_handoff": {
            "plan_review": None,
            "code_review": None,
            "verification_summary": None,
            "qa": None,
            "pr_draft": None,
            "active_issues": None,
        },
        "pr_handoff": {
            "summary": "- [not recorded]",
            "validation": "- [not recorded]",
            "risks_follow_up": "- [not recorded]",
        },
        "acceptance_coverage": {
            "status": "missing_blueprint",
            "branch": "test-branch",
            "requirements": [],
            "summary": {"total": 0, "covered": 0, "missing": 0},
        },
        "prior_stage_consumption": _minimal_prior_stage_consumption(),
        "manifest_status": {"status": "error", "reason": "disk full"},
    }
    is_valid, errors = MODULE.validate_artifact(minimal, MODULE.REVIEW_BUNDLE_SCHEMA)
    assert is_valid, f"Errors: {errors}"


def _minimal_implementer_readiness() -> dict:
    return {
        "schema_version": "1.0",
        "branch": "test-branch",
        "generated_at": "2026-07-13T10:00:00Z",
        "verdict": "ready",
        "blocking_questions": [],
        "non_blocking_risks": [],
        "summary": "All acceptance criteria are fully specified.",
    }


def test_validate_implementer_readiness_schema_ready():
    artifact = _minimal_implementer_readiness()

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.IMPLEMENTER_READINESS_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_implementer_readiness_schema_needs_clarification_with_blocking_questions():
    artifact = _minimal_implementer_readiness()
    artifact["verdict"] = "needs_clarification"
    artifact["blocking_questions"] = [
        {
            "question": "What timeout value should be used for the retry loop?",
            "spec_reference": "AC-3",
            "category": "nfr",
        }
    ]

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.IMPLEMENTER_READINESS_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_implementer_readiness_schema_accepted_with_risk():
    artifact = _minimal_implementer_readiness()
    artifact["verdict"] = "accepted_with_risk"
    artifact["acceptance_rationale"] = "Risk is acceptable given the short release window."

    is_valid, errors = MODULE.validate_artifact(
        artifact, MODULE.IMPLEMENTER_READINESS_SCHEMA
    )
    assert is_valid, f"Errors: {errors}"


def test_validate_implementer_readiness_schema_missing_required_fields():
    artifact = {"schema_version": "1.0", "branch": "test-branch"}

    is_valid = MODULE.validate_artifact(artifact, MODULE.IMPLEMENTER_READINESS_SCHEMA)[0]

    assert not is_valid


def test_validate_implementer_readiness_schema_rejects_unknown_verdict():
    artifact = _minimal_implementer_readiness()
    artifact["verdict"] = "maybe"

    is_valid = MODULE.validate_artifact(artifact, MODULE.IMPLEMENTER_READINESS_SCHEMA)[0]

    assert not is_valid


def test_validate_implementer_readiness_schema_rejects_additional_properties():
    artifact = _minimal_implementer_readiness()
    artifact["unexpected_field"] = "should_fail"

    is_valid = MODULE.validate_artifact(
        artifact, MODULE.IMPLEMENTER_READINESS_SCHEMA
    )[0]

    assert not is_valid


def _minimal_auto_route() -> dict:
    return {
        "schema_version": "1.0",
        "task_summary": "Add AUTO_ROUTE_SCHEMA to schemas.py",
        "selected_route": "map-efficient",
        "evidence": [
            {
                "signal": "step_state",
                "value": "pending",
                "source": ".map/feat-map-auto/step_state.json",
            }
        ],
        "blocked_by": [],
        "next_command": "/map-efficient",
        "executed": True,
        "chain_status": "in_progress",
        "phases": [
            {
                "phase": "plan",
                "status": "completed",
                "attempt": 1,
                "evidence_refs": [],
                "reason": "",
                "recorded_at": "2026-08-13T12:00:00Z",
            }
        ],
        "route_history": [],
    }


def test_validate_auto_route_schema_golden():
    artifact = _minimal_auto_route()

    is_valid, errors = MODULE.validate_artifact(artifact, MODULE.AUTO_ROUTE_SCHEMA)
    assert is_valid, f"Errors: {errors}"


def test_validate_auto_route_schema_rejects_unknown_chain_status():
    artifact = _minimal_auto_route()
    artifact["chain_status"] = "not-a-status"

    is_valid = MODULE.validate_artifact(artifact, MODULE.AUTO_ROUTE_SCHEMA)[0]

    assert not is_valid


def test_validate_auto_route_schema_rejects_unknown_selected_route():
    artifact = _minimal_auto_route()
    artifact["selected_route"] = "map-tdd"

    is_valid = MODULE.validate_artifact(artifact, MODULE.AUTO_ROUTE_SCHEMA)[0]

    assert not is_valid


def test_validate_auto_route_schema_evidence_missing_source_fails():
    artifact = _minimal_auto_route()
    artifact["evidence"] = [{"signal": "step_state", "value": "pending"}]

    is_valid = MODULE.validate_artifact(artifact, MODULE.AUTO_ROUTE_SCHEMA)[0]

    assert not is_valid


def test_validate_auto_route_schema_phases_missing_attempt_fails():
    artifact = _minimal_auto_route()
    artifact["phases"] = [
        {
            "phase": "plan",
            "status": "completed",
            "evidence_refs": [],
            "reason": "",
            "recorded_at": "2026-08-13T12:00:00Z",
        }
    ]

    is_valid = MODULE.validate_artifact(artifact, MODULE.AUTO_ROUTE_SCHEMA)[0]

    assert not is_valid


def test_artifact_manifest_schema_stages_cover_every_runner_stage_name():
    """Every stage in map_step_runner's ARTIFACT_STAGE_NAMES authority must be
    declared in ARTIFACT_MANIFEST_SCHEMA's stages.properties, or a manifest
    carrying that stage fails schema validation (stages.additionalProperties
    is False). Prevents this drift class from recurring silently.
    """
    schema_stage_names = set(
        MODULE.ARTIFACT_MANIFEST_SCHEMA["properties"]["stages"]["properties"]
    )
    runner_stage_names = set(map_step_runner.ARTIFACT_STAGE_NAMES)

    missing_from_schema = runner_stage_names - schema_stage_names
    assert not missing_from_schema, (
        f"Stages present in ARTIFACT_STAGE_NAMES but missing from "
        f"ARTIFACT_MANIFEST_SCHEMA stages.properties: {sorted(missing_from_schema)}"
    )


def test_validate_environment_issues_schema_golden_and_negative():
    valid_payload = {
        "schema_version": "1.0",
        "branch": "test-branch",
        "updated_at": "2026-08-13T12:00:00Z",
        "issues": [
            {
                "issue_id": "env-1234567890ab",
                "category": "missing_tool",
                "component": "jq",
                "summary": "jq binary missing on PATH",
                "normalized_summary": "jq binary missing on path",
                "count": 2,
                "first_seen_at": "2026-08-13T11:55:00Z",
                "last_seen_at": "2026-08-13T12:00:00Z",
                "phase": "map-efficient",
                "subtask_id": "ST-001",
                "phases": ["map-efficient"],
                "subtask_ids": ["ST-001"],
            }
        ],
    }
    ok, errors = MODULE.validate_artifact(valid_payload, MODULE.ENVIRONMENT_ISSUES_SCHEMA)
    assert ok, f"Errors: {errors}"

    bad_category = json.loads(json.dumps(valid_payload))
    bad_category["issues"][0]["category"] = "unknown_kind"
    assert not MODULE.validate_artifact(bad_category, MODULE.ENVIRONMENT_ISSUES_SCHEMA)[0]

    bad_count = json.loads(json.dumps(valid_payload))
    bad_count["issues"][0]["count"] = 0
    assert not MODULE.validate_artifact(bad_count, MODULE.ENVIRONMENT_ISSUES_SCHEMA)[0]


def test_validate_auto_route_schema_with_environment_issues():
    artifact = _minimal_auto_route()
    artifact["chain_status"] = "aborted"
    artifact["environment_issues"] = {
        "path": ".map/test-branch/environment-issues.json",
        "unique_issue_count": 1,
        "total_report_count": 2,
        "by_category": {"missing_tool": 1},
        "issue_ids": ["env-1234567890ab"],
    }
    ok, errors = MODULE.validate_artifact(artifact, MODULE.AUTO_ROUTE_SCHEMA)
    assert ok, f"Errors: {errors}"

    bad = json.loads(json.dumps(artifact))
    bad["environment_issues"]["extra"] = True
    assert not MODULE.validate_artifact(bad, MODULE.AUTO_ROUTE_SCHEMA)[0]


@pytest.mark.parametrize("limit_status", ["timed_out", "capped"])
def test_validate_schemas_accept_timed_out_and_capped_with_timing(limit_status):
    auto_artifact = _minimal_auto_route()
    auto_artifact["chain_status"] = limit_status
    auto_artifact["started_at"] = "2026-12-15T10:00:00Z"
    auto_artifact["elapsed_seconds"] = 42.5
    auto_artifact["timeout_seconds"] = 300.0
    auto_artifact["stop_reason"] = f"stopped due to {limit_status}"
    ok, errors = MODULE.validate_artifact(auto_artifact, MODULE.AUTO_ROUTE_SCHEMA)
    assert ok, f"AUTO_ROUTE_SCHEMA errors: {errors}"

    state_artifact = {
        "workflow": "map-efficient",
        "terminal_status": limit_status,
        "subtasks": [{"id": "ST-001", "title": "Task", "status": "in_progress"}],
    }
    ok, errors = MODULE.validate_artifact(state_artifact, MODULE.STATE_ARTIFACT_SCHEMA)
    assert ok, f"STATE_ARTIFACT_SCHEMA errors: {errors}"

    artifact_entry = {
        "kind": "state",
        "path": ".map/test-branch/step_state.json",
        "present": True,
        "size_bytes": 123,
    }
    health_artifact = {
        "schema_version": "1.0",
        "generated_at": "2026-12-15T10:00:00Z",
        "workflow": "map-efficient",
        "branch": "test-branch",
        "terminal_status": limit_status,
        "elapsed_seconds": 42.5,
        "timeout_seconds": 300.0,
        "completed_step_count": 3,
        "pending_step_count": 1,
        "artifacts": {
            key: artifact_entry
            for key in (
                "step_state",
                "artifact_manifest",
                "verification_summary",
                "qa",
                "pr_draft",
                "review_bundle",
                "learning_handoff",
                "task_plan",
                "blueprint",
                "active_issues",
                "known_issues",
                "retry_quarantine",
                "flaky_test_triage",
            )
        },
        "resiliency_signals": {
            "hook_injection": {"status": "injected"},
            "hook_injection_counts": {"injected": 1},
            "retry_count": 1,
            "max_retries": 5,
            "subtask_retry_counts": {"ST-001": 1},
            "max_subtask_retry_count": 1,
            "guard_rework_counts": {},
            "predictor_called": False,
            "predictor_skipped": False,
            "final_verifier_executed": False,
        },
    }
    ok, errors = MODULE.validate_artifact(health_artifact, MODULE.RUN_HEALTH_REPORT_SCHEMA)
    assert ok, f"RUN_HEALTH_REPORT_SCHEMA errors: {errors}"

    bad_health = json.loads(json.dumps(health_artifact))
    bad_health["elapsed_seconds"] = -1.0
    assert not MODULE.validate_artifact(bad_health, MODULE.RUN_HEALTH_REPORT_SCHEMA)[0]
