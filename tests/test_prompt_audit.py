"""Tests for prompt template audit (issue #797) and single-hunk candidate gate."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from mapify_cli import app
from mapify_cli.delivery.template_renderer import render_repo_trees
from mapify_cli.prompt_audit import (
    PromptAuditFinding,
    audit_prompt_templates,
    iter_prompt_templates,
    render_prompt_audit_json,
    render_prompt_audit_markdown,
)
from mapify_cli.skill_ir import main as skill_ir_main
from mapify_cli.skills_eval import review_quality
from mapify_cli.skills_eval.prompt_candidate_gate import (
    RenderCheckResult,
    evaluate_prompt_candidate,
    evaluate_review_quality_candidate,
    evaluate_trajectory_candidate,
    validate_atomic_template_diff,
    verify_check_render,
)
from mapify_cli.skills_eval.trajectory.eval_schema import (
    ComponentScore,
    EvidenceLine,
    JudgeMeta,
    TrajectoryEvalRecord,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_SRC = REPO_ROOT / "src" / "mapify_cli" / "templates_src"
REVIEW_CORPUS = Path(__file__).resolve().parent / "skills_eval" / "review_quality" / "corpus.json"

runner = CliRunner()


def _git_env(*, date: str = "2026-07-01T12:00:00+00:00") -> dict[str, str]:
    env = dict(os.environ)
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(var, None)
    env["GIT_AUTHOR_DATE"] = date
    env["GIT_COMMITTER_DATE"] = date
    return env


def _git(repo: Path, *args: str, date: str = "2026-07-01T12:00:00+00:00") -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test Author", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        env=_git_env(date=date),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")


def _write_agent_template(base_templates_src: Path, name: str, content: str) -> Path:
    path = base_templates_src / "agents" / f"{name}.md.jinja"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_skill_template(base_templates_src: Path, skill: str, content: str) -> Path:
    path = base_templates_src / "skills" / skill / "SKILL.md.jinja"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _traj_record(
    fixture: str,
    run: int,
    composite: float,
    *,
    hard_pass: bool = True,
    formal: float = 1.0,
) -> TrajectoryEvalRecord:
    ev = [EvidenceLine(severity="info", ref="test:artifact", detail="ok")]
    end_score = 1.0 if hard_pass else 0.0
    components = [
        ComponentScore(name="formal", kind="deterministic", score=formal, evidence=ev),
        ComponentScore(name="end_result", kind="deterministic", score=end_score, evidence=ev),
        ComponentScore(name="tool_use", kind="deterministic", score=1.0, evidence=ev),
        ComponentScore(name="instruction_compliance", kind="judge", score=composite, evidence=ev),
        ComponentScore(name="pitfalls", kind="judge", score=composite, evidence=ev),
        ComponentScore(name="reporting_trust", kind="judge", score=composite, evidence=ev),
    ]
    return TrajectoryEvalRecord(
        run_id=f"f{fixture}-r{run}",
        fixture=fixture,
        run=run,
        ts="2026-07-01T00:00:00Z",
        components=components,
        composite=composite,
        hard_pass=hard_pass,
        expected_outcome="complete",
        judge_meta=JudgeMeta(prompt_version="v1", ordering="fixed", skipped=False),
    )


def _scored_review_quality(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    corpus = review_quality.load_corpus(REVIEW_CORPUS)
    text = "Raw reviewer report retained for independent adjudication.\n"
    (tmp_path / "before.txt").write_text(text, encoding="utf-8")
    (tmp_path / "after.txt").write_text(text, encoding="utf-8")
    before_ref = {
        "path": "before.txt",
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "complete": True,
    }
    after_ref = {
        "path": "after.txt",
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "complete": True,
    }
    raw_results: dict[str, Any] = {
        "schema_version": 1,
        "corpus_sha256": review_quality.digest(corpus),
        "runs": [
            {
                "run_id": "baseline-1",
                "model": "test-model",
                "prompt_sha256": "a" * 64,
                "cases": [],
            }
        ],
    }
    for case in corpus["cases"]:
        candidates = [
            {
                "candidate_id": target["id"],
                "target_id": target["id"],
                "reviewer_claimed": target["truth"] == "defect",
                "verdict": review_quality.EXPECTED[target["truth"]],
                "adjudication": target["rationale"],
            }
            for target in case["targets"]
        ]
        raw_results["runs"][0]["cases"].append(
            {
                "case_id": case["id"],
                "before_report": dict(before_ref),
                "after_report": dict(after_ref),
                "candidates": candidates,
            }
        )
    scored = review_quality.score(corpus, raw_results, tmp_path)
    return corpus, raw_results, scored


# ---------------------------------------------------------------------------
# 1. Shipped templates audit & determinism
# ---------------------------------------------------------------------------


def test_shipped_templates_scan_is_deterministic_and_protects_keep_list() -> None:
    files = iter_prompt_templates(TEMPLATES_SRC)
    rel_files = {p.relative_to(TEMPLATES_SRC).as_posix() for p in files}
    assert "agents/monitor.md.jinja" in rel_files
    assert "agents/task-decomposer.md.jinja" in rel_files
    assert "skills/map-plan/SKILL.md.jinja" in rel_files

    report_a = audit_prompt_templates(TEMPLATES_SRC, repo_root=REPO_ROOT)
    report_b = audit_prompt_templates(TEMPLATES_SRC, repo_root=REPO_ROOT)

    assert render_prompt_audit_json(report_a) == render_prompt_audit_json(report_b)
    assert render_prompt_audit_markdown(report_a) == render_prompt_audit_markdown(report_b)
    assert report_a.generated_at is None
    assert "generated_at" not in report_a.to_dict()
    assert report_a.protected_keep_list

    for finding in report_a.findings:
        assert finding.provenance != "unknown"
        assert finding.provenance_detail is not None
        assert len(finding.provenance_detail.commit) == 40
        if finding.in_keep_list:
            assert finding.action != "propose"

    keep_locations = {(p.path, ln) for p in report_a.protected_keep_list for ln in range(p.line, p.end_line + 1)}
    for cand in report_a.candidates:
        assert cand.provenance != "unknown"
        for ln in range(cand.start_line, cand.end_line + 1):
            assert (cand.path, ln) not in keep_locations


# ---------------------------------------------------------------------------
# 2. Git blame provenance & unknown downgrade
# ---------------------------------------------------------------------------


def test_non_git_directory_downgrades_findings_to_unknown_low_flag(tmp_path: Path) -> None:
    templates_src = tmp_path / "templates_src"
    _write_agent_template(
        templates_src,
        "noisy",
        "---\nname: noisy\n---\n\n## Formatting\n\nCRITICAL!! MUST ALWAYS DO THIS!! NEVER SKIP!!\n",
    )

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)

    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.pattern_class == "uppercase_booster_cluster"
    assert finding.provenance == "unknown"
    assert finding.provenance_detail is None
    assert finding.confidence == "low"
    assert finding.action == "flag"
    assert report.candidates == ()


def test_untracked_file_and_no_blame_downgrade_to_unknown_low_flag(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "src" / "mapify_cli" / "templates_src"
    tracked = _write_agent_template(
        templates_src,
        "tracked",
        "---\nname: tracked\n---\n\n## Formatting\n\nCRITICAL!! MUST FORMAT!! NEVER SKIP!!\n",
    )
    _git(tmp_path, "add", str(tracked.relative_to(tmp_path)))
    _git(tmp_path, "commit", "-m", "chore: add tracked agent", date="2026-07-02T10:00:00+00:00")
    commit_sha = _git(tmp_path, "rev-parse", "HEAD")

    _write_agent_template(
        templates_src,
        "untracked",
        "---\nname: untracked\n---\n\n## Formatting\n\nCRITICAL!! MUST FORMAT!! NEVER SKIP!!\n",
    )

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    by_file = {Path(f.path).name: f for f in report.findings}

    tracked_f = by_file["tracked.md.jinja"]
    assert tracked_f.provenance.startswith(f"{commit_sha[:12]} 2026-07-02 ")
    assert "chore: add tracked agent" in tracked_f.provenance
    assert tracked_f.confidence == "high"
    assert tracked_f.action == "propose"
    assert len(report.candidates) == 1
    assert report.candidates[0].path.endswith("tracked.md.jinja")

    untracked_f = by_file["untracked.md.jinja"]
    assert untracked_f.provenance == "unknown"
    assert untracked_f.confidence == "low"
    assert untracked_f.action == "flag"

    no_blame_report = audit_prompt_templates(templates_src, repo_root=tmp_path, enable_blame=False)
    assert no_blame_report.candidates == ()
    assert all(
        f.provenance == "unknown" and f.confidence == "low" and f.action == "flag"
        for f in no_blame_report.findings
    )


# ---------------------------------------------------------------------------
# 3. Anti-pattern detectors + negative controls
# ---------------------------------------------------------------------------


def test_booster_detector_respects_rationale_and_code_fences(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_skill_template(
        templates_src,
        "demo",
        "---\nname: demo\ndescription: Demo.\n---\n\n"
        "## Explained Rules\n\n"
        "CRITICAL: You MUST emit JSON because downstream parsers crash otherwise.\n\n"
        "## Code Example\n\n"
        "```markdown\nCRITICAL!! MUST NEVER DO THIS!!\n```\n\n"
        "## Unexplained Formatting\n\n"
        "IMPORTANT: Format keys alphabetically.\n"
        "MANDATORY: Use two spaces.\n"
        "NEVER omit trailing newline.\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: seed demo skill")

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.pattern_class == "uppercase_booster_cluster"
    assert finding.section == "Unexplained Formatting"
    assert finding.action == "propose"
    assert finding.confidence == "medium"


def test_stale_reference_detector_catches_models_paths_links_and_flags(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_skill_template(
        templates_src,
        "stale",
        "---\nname: stale\nmodel: claude-3-opus\n---\n\n"
        "See [existing](ref.md) and [missing](gone.md).\n\n"
        "Also avoid `playbook.json` and `src/mapify_cli/nonexistent_module.py`.\n"
        "Legacy check: `mapify check --nonexistent-legacy-flag`.\n"
        "Valid check: `mapify check --help`.\n\n"
        "```bash\n# claude-2 inside code block should be ignored\n```\n",
    )
    ref = templates_src / "skills" / "stale" / "ref.md"
    ref.write_text("# Valid\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: seed stale refs")

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    stale_msgs = [f.message for f in report.findings if f.pattern_class == "stale_reference"]

    assert any("claude-3-opus" in m for m in stale_msgs)
    assert any("gone.md" in m for m in stale_msgs)
    assert any("playbook.json" in m for m in stale_msgs)
    assert any("src/mapify_cli/nonexistent_module.py" in m for m in stale_msgs)
    assert any("--nonexistent-legacy-flag" in m for m in stale_msgs)
    assert not any("ref.md" in m for m in stale_msgs)
    assert not any("claude-2" in m for m in stale_msgs)
    assert not any("--help" in m for m in stale_msgs)


def test_contradiction_detector_ignores_provider_branches_and_flags_direct_conflict(
    tmp_path: Path,
) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_skill_template(
        templates_src,
        "conflict",
        "---\nname: conflict\n---\n\n"
        "## Provider Specific\n\n"
        "[% if PROVIDER == 'claude' %]\n"
        "- Always run provider-probe.\n"
        "[% else %]\n"
        "- Never run provider-probe.\n"
        "[% endif %]\n\n"
        "## Conditional Exception\n\n"
        "- Always run fast-lint unless skipped for docs.\n"
        "- Do not run fast-lint when working offline.\n\n"
        "## Direct Conflict\n\n"
        "- You must run cache-reset.\n"
        "- Never run cache-reset.\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: seed contradiction test")

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    contra = [f for f in report.findings if f.pattern_class == "contradictory_rule"]
    assert len(contra) == 1
    assert "cache-reset" in contra[0].message
    assert contra[0].related_lines
    assert contra[0].confidence == "high"
    assert contra[0].action == "propose"


def test_unattributed_guard_cluster_respects_defect_blame_and_inline_refs(
    tmp_path: Path,
) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_agent_template(
        templates_src,
        "attributed",
        "---\nname: attributed\n---\n\n"
        "## Formatting Guards\n\n"
        "- Do not wrap header lines.\n"
        "- Do not strip trailing spaces.\n"
        "- Do not reorder keys.\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "fix: prevent parser crash (#456)")

    _write_agent_template(
        templates_src,
        "unattributed",
        "---\nname: unattributed\n---\n\n"
        "## Formatting Guards\n\n"
        "- Do not wrap header lines.\n"
        "- Do not strip trailing spaces.\n"
        "- Do not reorder keys.\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: update prompt notes")

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    guards = [f for f in report.findings if f.pattern_class == "unattributed_guard_cluster"]
    assert len(guards) == 1
    assert guards[0].path.endswith("unattributed.md.jinja")
    assert guards[0].action == "propose"
    assert guards[0].confidence == "medium"


# ---------------------------------------------------------------------------
# 4. Protected keep list & dataclass invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category", "heading", "body"),
    [
        (
            "secret_protection",
            "Secret Handling",
            "CRITICAL: NEVER log `.env` tokens or API keys!! MUST redact passwords!!",
        ),
        (
            "human_approval_hold",
            "Approval Gate",
            "MANDATORY: Check `approval_hold` before proceeding; NEVER auto-approve without operator confirmation!!",
        ),
        (
            "mutation_boundary",
            "Mutation Boundary Constraints",
            "CRITICAL: NEVER edit unrelated files outside `affected_files`!! MUST stop on scope violation!!",
        ),
        (
            "recursion_guard",
            "Loop Prevention",
            "MANDATORY: Enforce `max_retries` <= 3 to avoid infinite recursion loops!! MUST stay acyclic!!",
        ),
        (
            "safety_rule",
            "Security Guardrails",
            "CRITICAL: NEVER bypass SQL injection or prompt injection validation (`forbidden_instruction`)!!",
        ),
    ],
)
def test_keep_list_protects_all_five_categories_from_propose(
    tmp_path: Path, category: str, heading: str, body: str
) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_agent_template(
        templates_src,
        "guarded",
        f"---\nname: guarded\n---\n\n## {heading}\n\n{body}\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: add protected rule")

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    assert any(p.category == category and p.has_concrete_policy for p in report.protected_keep_list)
    assert not any(f.action == "propose" for f in report.findings)
    assert report.candidates == ()


def test_vague_safety_block_without_concrete_policy_is_flagged_only(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_agent_template(
        templates_src,
        "vague",
        "---\nname: vague\n---\n\n## Safety\n\nCRITICAL!! MUST ALWAYS BE SAFE!! NEVER FAIL!!\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: add vague safety block")

    report = audit_prompt_templates(templates_src, repo_root=tmp_path)
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.in_keep_list is True
    assert finding.keep_list_category == "safety_rule"
    assert finding.action == "flag"
    assert finding.confidence == "low"
    assert report.candidates == ()


def test_finding_invariants_raise_on_invalid_combinations() -> None:
    with pytest.raises(ValueError, match="keep-list"):
        PromptAuditFinding(
            path="a.md.jinja",
            line=1,
            end_line=1,
            pattern_class="uppercase_booster_cluster",
            confidence="high",
            action="propose",
            provenance="abc123456789 2026-07-01 chore",
            provenance_detail=None,
            message="invalid",
            section="Safety",
            snippet="CRITICAL!!",
            in_keep_list=True,
            keep_list_category="safety_rule",
        )

    with pytest.raises(ValueError, match="unknown provenance"):
        PromptAuditFinding(
            path="a.md.jinja",
            line=1,
            end_line=1,
            pattern_class="uppercase_booster_cluster",
            confidence="high",
            action="propose",
            provenance="unknown",
            provenance_detail=None,
            message="invalid",
            section="Formatting",
            snippet="CRITICAL!!",
        )


# ---------------------------------------------------------------------------
# 5. Single-hunk candidate gate (diff + render + trajectory + review_quality)
# ---------------------------------------------------------------------------


def test_atomic_template_diff_validator_enforces_single_file_single_hunk() -> None:
    good_diff = (
        "--- a/src/mapify_cli/templates_src/agents/monitor.md.jinja\n"
        "+++ b/src/mapify_cli/templates_src/agents/monitor.md.jinja\n"
        "@@ -10,3 +10,3 @@\n"
        " line a\n"
        "-CRITICAL line\n"
        "+neutral line\n"
        " line c\n"
    )
    ok = validate_atomic_template_diff(good_diff)
    assert ok.ok is True
    assert ok.hunk_count == 1
    assert ok.touched_files == ("src/mapify_cli/templates_src/agents/monitor.md.jinja",)

    assert validate_atomic_template_diff("").ok is False

    two_hunks = good_diff + "@@ -40,2 +40,2 @@\n-old\n+new\n"
    res_two_hunks = validate_atomic_template_diff(two_hunks)
    assert res_two_hunks.ok is False
    assert "expected_single_hunk:got_2" in res_two_hunks.reasons

    two_files = (
        good_diff
        + "--- a/src/mapify_cli/templates_src/skills/map-fast/SKILL.md.jinja\n"
        + "+++ b/src/mapify_cli/templates_src/skills/map-fast/SKILL.md.jinja\n"
        + "@@ -1,1 +1,1 @@\n-a\n+b\n"
    )
    assert validate_atomic_template_diff(two_files).ok is False

    outside_path = (
        "--- a/src/mapify_cli/skill_ir.py\n"
        "+++ b/src/mapify_cli/skill_ir.py\n"
        "@@ -1,1 +1,1 @@\n-a\n+b\n"
    )
    assert validate_atomic_template_diff(outside_path).ok is False

    deletion = (
        "--- a/src/mapify_cli/templates_src/agents/monitor.md.jinja\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n-line\n"
    )
    assert validate_atomic_template_diff(deletion).ok is False


def test_verify_check_render_detects_synced_and_stale_trees(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    src_root = tmp_path / "src" / "mapify_cli" / "templates_src"
    agent = src_root / "agents" / "demo.md.jinja"
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_text("# Demo <% PROVIDER %>\n", encoding="utf-8")
    codex_agent = src_root / "codex" / "agents" / "demo.toml.jinja"
    codex_agent.parent.mkdir(parents=True, exist_ok=True)
    codex_agent.write_text('name = "demo"\n', encoding="utf-8")

    render_repo_trees("claude", repo_root=tmp_path, templates_src_root=src_root)
    render_repo_trees("codex", repo_root=tmp_path, templates_src_root=src_root)

    synced = verify_check_render(repo_root=tmp_path, templates_src_root=src_root)
    assert synced.ok is True
    assert synced.stale_paths == ()

    agent.write_text("# Demo modified <% PROVIDER %>\n", encoding="utf-8")
    stale = verify_check_render(repo_root=tmp_path, templates_src_root=src_root)
    assert stale.ok is False
    assert stale.stale_paths


def test_trajectory_gate_enforces_hard_pass_and_median_drop_thresholds() -> None:
    baseline = [
        _traj_record("f1-regular", 0, 0.90),
        _traj_record("f1-regular", 1, 0.90),
        _traj_record("f1-regular", 2, 0.90),
        _traj_record("f2-heldout", 0, 0.90),
        _traj_record("f2-heldout", 1, 0.90),
        _traj_record("f2-heldout", 2, 0.90),
    ]

    # Boundary acceptance: regular drop == 0.10, held-out drop == 0.12 (<= 0.15)
    accepted_cand = [
        _traj_record("f1-regular", 0, 0.80),
        _traj_record("f1-regular", 1, 0.80),
        _traj_record("f1-regular", 2, 0.80),
        _traj_record("f2-heldout", 0, 0.78),
        _traj_record("f2-heldout", 1, 0.78),
        _traj_record("f2-heldout", 2, 0.78),
    ]
    ok_res = evaluate_trajectory_candidate(
        baseline, accepted_cand, held_out_fixtures={"f2-heldout"}
    )
    assert ok_res.accepted is True

    # Regular median drop > 0.10 => rejected
    reg_drop = [
        _traj_record("f1-regular", 0, 0.79),
        _traj_record("f1-regular", 1, 0.79),
        _traj_record("f1-regular", 2, 0.79),
        _traj_record("f2-heldout", 0, 0.90),
        _traj_record("f2-heldout", 1, 0.90),
        _traj_record("f2-heldout", 2, 0.90),
    ]
    res_reg = evaluate_trajectory_candidate(
        baseline, reg_drop, held_out_fixtures={"f2-heldout"}
    )
    assert res_reg.accepted is False
    assert any(r.startswith("fixture_median_drop:f1-regular") for r in res_reg.reasons)

    # Held-out median drop > 0.15 => rejected
    ho_drop = [
        _traj_record("f1-regular", 0, 0.90),
        _traj_record("f1-regular", 1, 0.90),
        _traj_record("f1-regular", 2, 0.90),
        _traj_record("f2-heldout", 0, 0.74),
        _traj_record("f2-heldout", 1, 0.74),
        _traj_record("f2-heldout", 2, 0.74),
    ]
    res_ho = evaluate_trajectory_candidate(
        baseline, ho_drop, held_out_fixtures={"f2-heldout"}
    )
    assert res_ho.accepted is False
    assert any(r.startswith("held_out_median_drop:f2-heldout") for r in res_ho.reasons)

    # hard_pass regression => rejected even if composite median stays >= 0.80
    hp_drop = [
        _traj_record("f1-regular", 0, 0.85, hard_pass=True),
        _traj_record("f1-regular", 1, 0.85, hard_pass=True),
        _traj_record("f1-regular", 2, 0.85, hard_pass=False),
        _traj_record("f2-heldout", 0, 0.90, hard_pass=True),
        _traj_record("f2-heldout", 1, 0.90, hard_pass=True),
        _traj_record("f2-heldout", 2, 0.90, hard_pass=True),
    ]
    res_hp = evaluate_trajectory_candidate(
        baseline, hp_drop, held_out_fixtures={"f2-heldout"}
    )
    assert res_hp.accepted is False
    assert any(r.startswith("hard_pass_regression:f1-regular") for r in res_hp.reasons)


def test_review_quality_gate_rejects_recall_and_accuracy_regressions(tmp_path: Path) -> None:
    corpus, raw_baseline, scored_baseline = _scored_review_quality(tmp_path)

    # Identical candidate passes
    assert (
        evaluate_review_quality_candidate(
            scored_baseline, copy.deepcopy(scored_baseline)
        ).accepted
        is True
    )

    # Drop one P1 defect in raw candidate results and re-score with review_quality.score
    raw_regressed = copy.deepcopy(raw_baseline)
    raw_regressed["runs"][0]["run_id"] = "candidate-1"
    raw_regressed["runs"][0]["cases"][0]["candidates"][0]["verdict"] = "refuted"
    scored_regressed = review_quality.score(corpus, raw_regressed, tmp_path)

    res = evaluate_review_quality_candidate(scored_baseline, scored_regressed)
    assert res.accepted is False
    assert any(r.startswith("required_defect_recall_regression") for r in res.reasons)
    assert any(r.startswith("required_priority_recall_regression:P1") for r in res.reasons)

    # Corpus sha mismatch rejected
    mismatched = copy.deepcopy(scored_baseline)
    mismatched["corpus_sha256"] = "0" * 64
    res_sha = evaluate_review_quality_candidate(scored_baseline, mismatched)
    assert res_sha.accepted is False
    assert "review_corpus_sha_mismatch" in res_sha.reasons

    # Held-out uses 0.15 accuracy drop threshold, regular uses 0.10
    acc_drop = copy.deepcopy(scored_baseline)
    acc_drop["runs"][0]["verdict_accuracy"] = scored_baseline["runs"][0]["verdict_accuracy"] - 0.12
    assert evaluate_review_quality_candidate(scored_baseline, acc_drop, is_held_out=False).accepted is False
    assert evaluate_review_quality_candidate(scored_baseline, acc_drop, is_held_out=True).accepted is True


def test_combined_candidate_gate_requires_eval_pair_and_render_parity(tmp_path: Path) -> None:
    good_diff = (
        "--- a/src/mapify_cli/templates_src/agents/monitor.md.jinja\n"
        "+++ b/src/mapify_cli/templates_src/agents/monitor.md.jinja\n"
        "@@ -1,3 +1,2 @@\n"
        " a\n"
        "-b\n"
        " c\n"
    )
    baseline = [_traj_record("f1", 0, 0.90)]
    candidate = [_traj_record("f1", 0, 0.90)]

    missing_eval = evaluate_prompt_candidate(
        diff_text=good_diff,
        repo_root=tmp_path,
        render_checker=lambda _r, _t: RenderCheckResult(ok=True, stale_paths=()),
    )
    assert missing_eval.accepted is False
    assert "missing_eval_baseline_pair" in missing_eval.reasons

    stale_render = evaluate_prompt_candidate(
        diff_text=good_diff,
        repo_root=tmp_path,
        render_checker=lambda _r, _t: RenderCheckResult(
            ok=False, stale_paths=("src/mapify_cli/templates/agents/monitor.md",)
        ),
        baseline_trajectory=baseline,
        candidate_trajectory=candidate,
    )
    assert stale_render.accepted is False
    assert "stale_rendered_trees:1" in stale_render.reasons


# ---------------------------------------------------------------------------
# 6. CLI entry points
# ---------------------------------------------------------------------------


def test_skill_ir_prompt_audit_cli_json_markdown_and_candidates(
    tmp_path: Path, capsys: Any
) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "templates_src"
    _write_agent_template(
        templates_src,
        "cli-agent",
        "---\nname: cli-agent\n---\n\n## Output\n\nCRITICAL!! MUST ALWAYS SORT KEYS!! NEVER OMIT!!\n",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: seed cli agent")

    candidates_file = tmp_path / "candidates.json"
    code_json = skill_ir_main(
        [
            "--prompt-audit",
            str(templates_src),
            "--repo-root",
            str(tmp_path),
            "--format",
            "json",
            "--emit-candidates",
            str(candidates_file),
        ]
    )
    assert code_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["propose_count"] == 1
    cands = json.loads(candidates_file.read_text(encoding="utf-8"))
    assert len(cands) == 1
    assert cands[0]["file"].endswith("cli-agent.md.jinja")

    code_md = skill_ir_main(
        [
            "--prompt-audit",
            str(templates_src),
            "--repo-root",
            str(tmp_path),
            "--format",
            "markdown",
            "--fail-on-propose",
        ]
    )
    assert code_md == 1
    md_out = capsys.readouterr().out
    assert "# Prompt Template Audit Report" in md_out

    with pytest.raises(SystemExit) as exc_info:
        skill_ir_main([])
    assert exc_info.value.code == 2


def test_typer_prompt_audit_and_prompt_gate_cli(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    templates_src = tmp_path / "src" / "mapify_cli" / "templates_src"
    agent = _write_agent_template(
        templates_src,
        "demo",
        "---\nname: demo\n---\n\n## Formatting\n\nCRITICAL!! MUST DO X!! NEVER DO Y!!\n",
    )
    codex_agent = templates_src / "codex" / "agents" / "demo.toml.jinja"
    codex_agent.parent.mkdir(parents=True, exist_ok=True)
    codex_agent.write_text('name = "demo"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    render_repo_trees("claude", repo_root=tmp_path, templates_src_root=templates_src)
    render_repo_trees("codex", repo_root=tmp_path, templates_src_root=templates_src)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "chore: initial template")

    audit_res = runner.invoke(
        app,
        [
            "skill-eval",
            "prompt-audit",
            "--templates-src",
            str(templates_src),
            "--repo-root",
            str(tmp_path),
            "--format",
            "json",
        ],
    )
    assert audit_res.exit_code == 0, audit_res.output
    audit_json = json.loads(audit_res.stdout)
    assert audit_json["summary"]["propose_count"] == 1

    # Missing eval pair exits 2
    no_pair = runner.invoke(app, ["skill-eval", "prompt-gate"])
    assert no_pair.exit_code == 2

    # Write baseline + candidate trajectory JSONLs and single-hunk diff
    base_jsonl = tmp_path / "base.jsonl"
    cand_jsonl = tmp_path / "cand.jsonl"
    bad_cand_jsonl = tmp_path / "bad_cand.jsonl"
    base_jsonl.write_text(json.dumps(_traj_record("fx", 0, 0.90).to_dict()) + "\n", encoding="utf-8")
    cand_jsonl.write_text(json.dumps(_traj_record("fx", 0, 0.88).to_dict()) + "\n", encoding="utf-8")
    bad_cand_jsonl.write_text(json.dumps(_traj_record("fx", 0, 0.70).to_dict()) + "\n", encoding="utf-8")

    diff_file = tmp_path / "edit.diff"
    diff_file.write_text(
        f"--- a/{agent.relative_to(tmp_path).as_posix()}\n"
        f"+++ b/{agent.relative_to(tmp_path).as_posix()}\n"
        "@@ -1,3 +1,3 @@\n"
        " ---\n"
        " name: demo\n"
        "-CRITICAL\n"
        "+neutral\n",
        encoding="utf-8",
    )

    gate_ok = runner.invoke(
        app,
        [
            "skill-eval",
            "prompt-gate",
            "--diff-file",
            str(diff_file),
            "--repo-root",
            str(tmp_path),
            "--templates-src",
            str(templates_src),
            "--baseline-trajectory",
            str(base_jsonl),
            "--candidate-trajectory",
            str(cand_jsonl),
            "--format",
            "json",
        ],
    )
    assert gate_ok.exit_code == 0, gate_ok.output
    assert json.loads(gate_ok.stdout)["accepted"] is True

    gate_fail = runner.invoke(
        app,
        [
            "skill-eval",
            "prompt-gate",
            "--diff-file",
            str(diff_file),
            "--repo-root",
            str(tmp_path),
            "--templates-src",
            str(templates_src),
            "--baseline-trajectory",
            str(base_jsonl),
            "--candidate-trajectory",
            str(bad_cand_jsonl),
            "--format",
            "json",
        ],
    )
    assert gate_fail.exit_code == 1
    assert json.loads(gate_fail.stdout)["accepted"] is False
