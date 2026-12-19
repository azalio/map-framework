"""Tests for HotScopeReflex directory pitfall history, dead-path hygiene, and cooldown (#793)."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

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

import map_review_hot_scope  # type: ignore[import-not-found]
import map_step_runner  # type: ignore[import-not-found]

from tests.review_paraphrase_helpers import with_paraphrase

runner = cast(Any, map_step_runner)
hot_scope_mod = cast(Any, map_review_hot_scope)


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


@pytest.fixture()
def hot_scope_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    _git("init", "-q", "-b", "main")
    _git("config", "user.email", "test@example.invalid")
    _git("config", "user.name", "Test")
    Path(".gitignore").write_text(".map/\n", encoding="utf-8")

    profile = Path(".claude/agents/review-reader.md")
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("---\nname: review-reader\ntools: Read, Glob, Grep\n---\nRead only.\n", encoding="utf-8")

    for rel, content in (
        ("src/auth/login.py", "def login(user):\n    return bool(user)\n"),
        ("src/auth/session.py", "def issue_session(uid):\n    return {'uid': uid}\n"),
        ("src/billing/invoice.py", "def total(items):\n    return sum(items)\n"),
        ("src/other/helper.py", "def noop():\n    return None\n"),
    ):
        path = Path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    _git("add", ".")
    _git("commit", "-qm", "base")
    _git("checkout", "-qb", "feature")
    return tmp_path


def _read_prompt(branch_dir: Path, entry: dict[str, Any]) -> str:
    transport = entry.get("context_transport")
    if isinstance(transport, dict) and transport.get("context_id"):
        manifest = json.loads(
            (branch_dir / "review-context-objects" / transport["context_id"]).read_text(encoding="utf-8")
        )
        return runner._review_context_read(branch_dir, manifest["resources"]["prompt"]).decode("utf-8")
    return str(entry.get("prompt") or "")


def _monitor_issue(
    description: str,
    *,
    file_path: str = "src/auth/login.py",
    severity: str = "HIGH",
    category: str = "correctness",
    was_before: Any = False,
    reach_evidence: str = "src/auth/login.py:2 called by handler",
    bug_class: str = "auth_bypass",
    cause: str = "missing token check",
) -> dict[str, Any]:
    issue: dict[str, Any] = {
        "severity": severity,
        "category": category,
        "description": description,
        "file_path": file_path,
        "bug_class": bug_class,
        "cause": cause,
        "failure_scenario": f"Failure in {file_path}: {description}",
    }
    if was_before is not None:
        issue["was_present_before_pr"] = was_before
    if reach_evidence:
        issue["reach_evidence"] = reach_evidence
    return issue


def _role_finding(
    problem: str,
    *,
    file_path: str = "src/auth/login.py",
    reviewer: str = "maintainer",
    severity: str = "IMPORTANT",
    use_design_change: bool = False,
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "reviewer": reviewer,
        "severity": severity,
        "category": "correctness",
        "file_path": file_path,
        "problem": problem,
        "current_code": "return bool(user)",
        "why_better": "Rejects unverified user objects",
        "cost": "1 extra lookup",
    }
    if use_design_change:
        finding["design_change"] = {
            "invariant": "Every session issuance validates a signed token first",
            "current_owners": ["src/auth/login.py:login", "src/auth/session.py:issue_session"],
            "proposed_owner": "src/auth/session.py:issue_session owns token verification",
            "affected_sites": [f"{file_path}:issue_session"],
            "migration": "No existing persisted state; stateless check rolls out atomically",
            "validation": "Unsigned token raises AuthError instead of returning a session dict",
        }
    else:
        finding["proposed_code"] = "return verify_user(user)"
    return finding


def _capture_roster(
    admission: dict[str, Any],
    built_prompts: dict[str, dict[str, Any]],
    round_id: str,
    *,
    branch: str = "feature",
    ordering: str = "",
    monitor_payload: dict[str, Any] | None = None,
    role_payloads: dict[str, dict[str, Any]] | None = None,
    adversarial_payloads: dict[str, dict[str, Any]] | None = None,
) -> None:
    receipt = {
        "covered_files": admission["required_files"],
        "skipped_files": [],
        "denied_access": [],
        "check_evidence": [],
    }
    defaults: dict[str, dict[str, Any]] = {
        "monitor": monitor_payload if monitor_payload is not None else with_paraphrase({"verdict": "approved", "issues": []}),
        "predictor": with_paraphrase(
            {"risk_assessment": "low", "evidence": [{"source": "git_diff", "quote": "checked"}], "predicted_state": {"breaking_changes": []}}
        ),
        "user_experience": {
            "reviewer": "user_experience",
            "all_clear": True,
            "all_clear_rationale": "Checked CLI and user surface",
            "findings": [],
            "checks_performed": ["diff inspection"],
        },
        "maintainer": {
            "reviewer": "maintainer",
            "all_clear": True,
            "all_clear_rationale": "Checked module boundaries and invariants",
            "findings": [],
            "checks_performed": ["diff inspection"],
        },
        "security": {
            "reviewer": "security",
            "all_clear": True,
            "all_clear_rationale": "Checked trust boundaries",
            "findings": [],
            "checks_performed": ["trust boundary trace"],
        },
        "blind": {
            "reviewer": "blind",
            "all_clear": True,
            "all_clear_rationale": "Diff is internally consistent",
            "findings": [],
            "checks_performed": ["diff read"],
        },
        "edge_case": {
            "reviewer": "edge_case",
            "all_clear": True,
            "all_clear_rationale": "Null and boundary paths verified",
            "findings": [],
            "checks_performed": ["boundary trace"],
        },
        "acceptance": {
            "reviewer": "acceptance",
            "all_clear": True,
            "all_clear_rationale": "Matches spec criteria",
            "findings": [],
            "checks_performed": ["spec cross-check"],
        },
    }
    if role_payloads:
        defaults.update(role_payloads)
    if adversarial_payloads:
        defaults.update(adversarial_payloads)

    captured_raw: dict[str, str] = {}
    for role in admission["scheduled_reviewers"]:
        extra: dict[str, Any] = {}
        entry = built_prompts.get(role, {})
        if "context_transport" in entry:
            state = runner.bind_review_context(
                role,
                entry["context_transport"]["context_id"],
                f"agent-{round_id}-{role}-{ordering}",
                round_id,
                ordering=ordering,
                branch=branch,
            )
            assert state["status"] == "context_pending", (role, state)
            while state["status"] == "context_pending":
                missing = state["remaining"][0]
                req = {
                    "type": "context_request",
                    "context_id": state["context_id"],
                    "resource_id": missing["resource_id"],
                    "offset": missing["offset"],
                }
                chunk = runner.serve_review_context(
                    role,
                    json.dumps(req),
                    round_id,
                    branch=branch,
                    session_id=state["session_id"],
                    agent_id=state["agent_id"],
                    delivery="chunk",
                )
                assert chunk["status"] == "context_response", (role, chunk)
                state = runner.ack_review_context(
                    state["session_id"], state["agent_id"], json.dumps(chunk), round_id, branch=branch
                )
                assert state["status"] in {"context_pending", "context_ready"}, (role, state)
            extra["context_receipt"] = {
                "session_id": state["session_id"],
                "finalization_token": state["finalization_token"],
            }
        payload = with_paraphrase(
            {
                **defaults[role],
                "receipt": receipt,
                "discarded_candidates": [],
                **extra,
            }
        )
        encoded = json.dumps(payload)
        captured_raw[role] = encoded
        captured = runner.capture_review_output(role, encoded, round_id, branch=branch, ordering=ordering)
        assert captured["status"] == "success", (role, captured)

    if admission.get("review_mode") in {"adversarial", "compare_orderings"}:
        agg = runner.aggregate_adversarial_findings(
            blind_json=captured_raw.get("blind", ""),
            edge_case_json=captured_raw.get("edge_case", ""),
            acceptance_json=captured_raw.get("acceptance", ""),
            role_json={
                role: raw
                for role, raw in captured_raw.items()
                if role in {"user_experience", "maintainer", "security"}
            },
        )
        agg_captured = runner.capture_review_output(
            "adversarial", json.dumps(agg), round_id, branch=branch, ordering=ordering
        )
        assert agg_captured["status"] == "success", agg_captured


def _seed_confirmed_pitfalls(
    directory: str,
    count: int,
    *,
    paths_override: list[str] | None = None,
    branch: str = "feature",
    clean_streak: int = 0,
    cooled_down: bool = False,
) -> None:
    root = Path.cwd().resolve()
    store, err = hot_scope_mod.load_pitfall_store(root)
    assert err is None
    pitfalls = [
        {
            "pitfall_id": f"seed:{directory}:{idx}",
            "directory": directory,
            "source": "ledger",
            "severity": "important",
            "category": "correctness",
            "summary": f"bug_{idx}: Confirmed defect #{idx} in {directory}",
            "paths": list(paths_override) if paths_override is not None else [f"{directory}/login.py"],
            "branch": branch,
            "round_id": f"seed-{idx}",
            "recorded_at": f"2026-12-01T00:0{idx}:00Z",
            "active": not cooled_down,
        }
        for idx in range(count)
    ]
    store["directories"][directory] = {
        "pitfalls": pitfalls,
        "clean_round_streak": clean_streak,
        "cooled_down": cooled_down,
        "cooled_down_at": "2026-12-05T00:00:00Z" if cooled_down else None,
        "processed_rounds": [],
        "cooldown_cleared_rule_ids": [],
    }
    store_path = root / ".map/review-pitfalls.json"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(json.dumps(store, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# AC-1: Confirmed-findings-only directory pitfall accounting
# ---------------------------------------------------------------------------


def test_ac1_confirmed_findings_only_increment_directory_counter(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    Path("src/auth/login.py").write_text("def login(user):\n    return user is not None\n", encoding="utf-8")
    _git("commit", "-qam", "touch auth")

    # 1. Monitor confirmed finding + complete 5-part role findings (proposed_code and design_change)
    # alongside needs_investigation, pre_existing, contract_incomplete, discarded_candidates, and input errors.
    monitor_payload = with_paraphrase(
        {
            "verdict": "rejected",
            "issues": [
                _monitor_issue(
                    "Confirmed missing signature check",
                    file_path="src/auth/login.py",
                    was_before=False,
                    reach_evidence="src/auth/login.py:2 invoked by request handler",
                    bug_class="auth_bypass",
                    cause="skips signature verification",
                ),
                _monitor_issue(
                    "Unverified medium finding missing reach_evidence",
                    file_path="src/auth/login.py",
                    was_before=False,
                    reach_evidence="",
                    bug_class="unverified_bug",
                    cause="missing reachability proof",
                ),
                _monitor_issue(
                    "Pre-existing issue self-attested true",
                    file_path="src/auth/login.py",
                    was_before=True,
                    reach_evidence="legacy code path",
                    bug_class="legacy_bug",
                    cause="already existed",
                ),
                _monitor_issue(
                    "Low severity pre-existing issue",
                    file_path="src/auth/login.py",
                    severity="LOW",
                    was_before=True,
                    reach_evidence="legacy formatting",
                    bug_class="style",
                    cause="already existed",
                ),
            ],
            "discarded_candidates": [
                {"description": "Raw hypothesis not promoted", "file_path": "src/auth/login.py"}
            ],
        }
    )
    role_json = {
        "maintainer": json.dumps(
            with_paraphrase(
                {
                    "reviewer": "maintainer",
                    "all_clear": False,
                    "findings": [
                        _role_finding(
                            "Confirmed role code defect",
                            file_path="src/auth/session.py",
                            reviewer="maintainer",
                            use_design_change=False,
                        ),
                        {
                            "reviewer": "maintainer",
                            "severity": "IMPORTANT",
                            "category": "correctness",
                            "file_path": "src/auth/login.py",
                            "problem": "Incomplete contract finding without proposed_code or cost",
                            "current_code": "return True",
                        },
                    ],
                    "checks_performed": ["diff read"],
                }
            )
        ),
        "user_experience": json.dumps(
            with_paraphrase(
                {
                    "reviewer": "user_experience",
                    "all_clear": False,
                    "findings": [
                        _role_finding(
                            "Confirmed role architecture defect",
                            file_path="src/auth/session.py",
                            reviewer="user_experience",
                            use_design_change=True,
                        ),
                    ],
                    "checks_performed": ["surface check"],
                }
            )
        ),
    }

    result = runner.write_review_verdict_ledger(
        monitor_json=json.dumps(monitor_payload),
        predictor_json="{truncated",
        role_json=role_json,
        branch="feature",
    )
    assert result["status"] == "success", result

    store, err = hot_scope_mod.load_pitfall_store()
    assert err is None
    auth_entry = store["directories"]["src/auth"]
    active = auth_entry["pitfalls"]
    # Exactly 3 confirmed findings: 1 Monitor (was_present_before_pr=False + reach_evidence)
    # + 2 complete 5-part role findings (code + design_change).
    assert len(active) == 3, active
    summaries = "\n".join(item["summary"] for item in active)
    assert "skips signature verification" in summaries
    assert "Confirmed role code defect" in summaries
    assert "Confirmed role architecture defect" in summaries
    assert "Unverified medium finding" not in summaries
    assert "Pre-existing issue" not in summaries
    assert "Incomplete contract" not in summaries
    assert "Raw hypothesis" not in summaries
    assert "predictor" not in summaries.lower()

    # Idempotent re-write of the exact same findings must not duplicate pitfalls.
    result_repeat = runner.write_review_verdict_ledger(
        monitor_json=json.dumps(monitor_payload),
        role_json=role_json,
        branch="feature",
    )
    assert result_repeat["status"] == "success"
    store_repeat, err_repeat = hot_scope_mod.load_pitfall_store()
    assert err_repeat is None
    assert len(store_repeat["directories"]["src/auth"]["pitfalls"]) == 3


def test_ac1_bounded_validation_excludes_pre_existing_refuted_and_unverified(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    Path("src/billing/invoice.py").write_text("def total(items):\n    return sum(items) + 1\n", encoding="utf-8")
    _git("commit", "-qam", "change billing")

    admission = runner.begin_review_run(branch="feature", provider="claude", round_id="ac1-bounded")
    assert admission["status"] == "success", admission
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
    assert built["status"] == "success", built

    current_ref = {"file_path": "src/billing/invoice.py", "revision": "current", "quote": "return sum(items) + 1"}
    baseline_ref = {"file_path": "src/billing/invoice.py", "revision": "baseline", "quote": "return sum(items)"}

    # Capture a monitor payload containing:
    # 1. Validated confirmed introduced defect (MUST increment)
    # 2. Validated pre-existing defect (baseline_attribution=pre_existing -> MUST NOT increment)
    # 3. Unverified defect missing baseline evidence (insufficient_evidence -> MUST NOT increment)
    # 4. Refuted defect (reachability=unreachable -> MUST NOT increment)
    monitor_payload = {
        "verdict": "needs_revision",
        "issues": [
            {
                "severity": "HIGH",
                "category": "correctness",
                "description": "Off by one added in current PR",
                "file_path": "src/billing/invoice.py",
                "was_present_before_pr": False,
                "reach_evidence": "src/billing/invoice.py:2 executed for all invoices",
                "bug_class": "off_by_one",
                "cause": "adds spurious +1",
                "failure_scenario": "invoice total is inflated by 1",
                "evidence_refs": [current_ref],
                "reachability": {"status": "reachable", "reason": "direct return", "evidence_refs": [current_ref]},
                "baseline_attribution": {
                    "status": "introduced",
                    "reason": "baseline returned sum(items)",
                    "evidence_refs": [baseline_ref, current_ref],
                },
                "sibling_search": {
                    "searched_scope": ["src/billing/invoice.py"],
                    "method": "read file",
                    "uncertainty": "",
                    "scope_expansion": [],
                    "occurrences": [],
                },
            },
            {
                "severity": "HIGH",
                "category": "correctness",
                "description": "Baseline checked defect is pre_existing",
                "file_path": "src/billing/invoice.py",
                "was_present_before_pr": True,
                "reach_evidence": "legacy path",
                "bug_class": "legacy_rounding",
                "cause": "pre-existing float sum",
                "failure_scenario": "rounding drift existed on main",
                "evidence_refs": [current_ref],
                "reachability": {"status": "reachable", "reason": "runs on main", "evidence_refs": [current_ref]},
                "baseline_attribution": {
                    "status": "pre_existing",
                    "reason": "same sum(items) on main",
                    "evidence_refs": [baseline_ref, current_ref],
                },
                "sibling_search": {
                    "searched_scope": ["src/billing/invoice.py"],
                    "method": "read file",
                    "uncertainty": "",
                    "scope_expansion": [],
                    "occurrences": [],
                },
            },
            {
                "severity": "HIGH",
                "category": "correctness",
                "description": "Unverified defect missing baseline quote",
                "file_path": "src/billing/invoice.py",
                "was_present_before_pr": False,
                "reach_evidence": "src/billing/invoice.py:2",
                "bug_class": "missing_baseline_check",
                "cause": "unproven claim",
                "failure_scenario": "cannot verify introduction",
                "evidence_refs": [current_ref],
                "reachability": {"status": "reachable", "reason": "called", "evidence_refs": [current_ref]},
                "baseline_attribution": {"status": "unknown", "reason": "not checked", "evidence_refs": []},
            },
            {
                "severity": "HIGH",
                "category": "correctness",
                "description": "Refuted unreachable branch",
                "file_path": "src/billing/invoice.py",
                "was_present_before_pr": False,
                "reach_evidence": "refuted by dead guard",
                "bug_class": "unreachable_guard",
                "cause": "never reached",
                "failure_scenario": "cannot trigger",
                "evidence_refs": [current_ref],
                "reachability": {"status": "unreachable", "reason": "blocked upstream", "evidence_refs": [current_ref]},
                "baseline_attribution": {
                    "status": "introduced",
                    "reason": "added in PR",
                    "evidence_refs": [baseline_ref, current_ref],
                },
            },
        ],
    }

    _capture_roster(admission, built["prompts"], "ac1-bounded", monitor_payload=monitor_payload)
    written = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert written["status"] == "success", written

    store, err = hot_scope_mod.load_pitfall_store()
    assert err is None
    billing_pitfalls = store["directories"]["src/billing"]["pitfalls"]
    assert len(billing_pitfalls) == 1, billing_pitfalls
    assert "adds spurious +1" in billing_pitfalls[0]["summary"]


# ---------------------------------------------------------------------------
# AC-2: HotScopeReflex escalation, prompt budgets, diff-only isolation, & cooldown
# ---------------------------------------------------------------------------


def test_ac2_hot_scope_escalates_lightweight_and_adversarial_quick_with_role_isolation(
    hot_scope_repo: Path,
) -> None:
    del hot_scope_repo
    Path("src/auth/login.py").write_text("def login(user):\n    return user is not None\n", encoding="utf-8")
    _git("commit", "-qam", "modify auth login")

    # Seed 5 active pitfalls so we also verify the <= 3 prompt injection cap.
    _seed_confirmed_pitfalls("src/auth", 5)

    # 1. Lightweight request must upgrade to full NORMAL_REVIEWERS (no evaluator).
    admitted = runner.begin_review_run(mode="lightweight", branch="feature", provider="claude", round_id="hot-norm")
    assert admitted["status"] == "success", admitted
    assert admitted["mode"] == "full"
    assert admitted["scheduled_reviewers"] == list(runner.NORMAL_REVIEWERS)
    assert "evaluator" not in admitted["scheduled_reviewers"]
    assert admitted["hot_scope"]["triggered"] is True
    assert admitted["hot_scope"]["escalated"] is True
    assert admitted["hot_scope"]["from_mode"] == "lightweight"
    assert "src/auth" in admitted["hot_scope"]["hot_directories"]
    assert len(admitted["hot_scope"]["local_pitfalls"]) == 3
    assert "HotScopeReflex disallowed lightweight" in admitted["escalation_reason"]

    # Resuming the admitted round retains escalation_reason and hot_scope.
    resumed = runner.begin_review_run(branch="feature", provider="claude", resume_admitted_mode=True)
    assert resumed["status"] == "success", resumed
    assert resumed["resumed"] is True
    assert resumed["mode"] == "full"
    assert resumed["escalation_reason"] == admitted["escalation_reason"]
    assert resumed["hot_scope"]["hot_directories"] == ["src/auth"]

    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
    assert built["status"] == "success", built
    branch_dir = Path(".map/feature")

    for role in ("monitor", "predictor", "user_experience", "maintainer"):
        prompt = _read_prompt(branch_dir, built["prompts"][role])
        assert "<hot_scope_pitfalls>" in prompt, role
        pitfall_bullets = [line for line in prompt.splitlines() if line.startswith("- [important|ledger]")]
        assert 1 <= len(pitfall_bullets) <= 3, (role, pitfall_bullets)

    assert "complexity_lens" in built["prompts"]
    complexity_prompt = _read_prompt(branch_dir, built["prompts"]["complexity_lens"])
    assert "<hot_scope_pitfalls>" not in complexity_prompt

    role_only = runner.build_role_review_prompts(branch="feature")
    assert role_only["status"] == "success", role_only
    for role in ("user_experience", "maintainer"):
        role_prompt = _read_prompt(branch_dir, role_only["prompts"][role])
        assert "<hot_scope_pitfalls>" in role_prompt, role

    # Overhead model accounts for hot_scope_pitfalls on eligible roles, not on complexity_lens or diff_only.
    target = admitted["target"]
    with_hot = runner._review_fixed_overhead_bytes(
        target, "claude", list(runner.NORMAL_REVIEWERS), "feature", admitted["required_files"], []
    )
    without_hot = runner._review_overhead_model(
        target,
        "claude",
        list(runner.NORMAL_REVIEWERS),
        "feature",
        admitted["required_files"],
        [],
        hot_scope_pitfalls=[],
        hot_scope_pitfalls_by_directory={},
    )([], None)["total"]
    assert with_hot > without_hot

    # Abandon normal round and test --adversarial --quick escalation & blind isolation.
    abandoned = runner.abandon_review_round("hot-norm", "switch to adversarial test", branch="feature")
    assert abandoned["status"] == "success", abandoned

    adv_admitted = runner.begin_review_run(
        arguments="--adversarial --quick", branch="feature", provider="claude", round_id="hot-adv"
    )
    assert adv_admitted["status"] == "success", adv_admitted
    assert adv_admitted["mode"] == "full"
    assert adv_admitted["scheduled_reviewers"] == list(runner.ADVERSARIAL_REVIEWERS)
    assert "edge_case" in adv_admitted["scheduled_reviewers"]
    assert "HotScopeReflex disallowed --adversarial --quick" in adv_admitted["escalation_reason"]

    adv_built = runner.build_adversarial_review_prompts(branch="feature")
    assert adv_built["status"] == "success", adv_built

    # Blind reviewer has diff_only access and must NOT receive pitfall history.
    blind_prompt = _read_prompt(branch_dir, adv_built["prompts"]["blind"])
    assert "<hot_scope_pitfalls>" not in blind_prompt

    for role in ("edge_case", "acceptance", "user_experience", "maintainer"):
        prompt = _read_prompt(branch_dir, adv_built["prompts"][role])
        assert "<hot_scope_pitfalls>" in prompt, role
        pitfall_bullets = [line for line in prompt.splitlines() if line.startswith("- [important|ledger]")]
        assert 1 <= len(pitfall_bullets) <= 3, (role, pitfall_bullets)


def test_ac2_strict_security_gate_preserves_security_with_hot_scope(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    _git("checkout", "-q", "main")
    Path(".map").mkdir(exist_ok=True)
    Path(".map/config.yaml").write_text("review:\n  security_gates: strict\n", encoding="utf-8")
    _git("add", "-f", ".map/config.yaml")
    _git("commit", "-qm", "enable strict security gate")
    _git("checkout", "-q", "feature")
    _git("merge", "--ff-only", "-q", "main")

    Path("src/auth/login.py").write_text("def login(user):\n    return user == 'admin'\n", encoding="utf-8")
    _git("commit", "-qam", "modify sensitive auth path")
    _seed_confirmed_pitfalls("src/auth", 3)

    admitted = runner.begin_review_run(mode="lightweight", branch="feature", provider="claude", round_id="strict-hot")
    assert admitted["status"] == "success", admitted
    assert admitted["mode"] == "full"
    assert admitted["scheduled_reviewers"] == [*runner.NORMAL_REVIEWERS, "security"]
    assert "evaluator" not in admitted["scheduled_reviewers"]
    assert admitted["hot_scope"]["triggered"] is True
    assert admitted["hot_scope"]["to_reviewers"] == [*runner.NORMAL_REVIEWERS, "security"]


def test_ac2_sharded_multi_hot_directories_deliver_per_shard_pitfalls(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    Path("src/auth/login.py").write_text("def login(user):\n    return bool(user)\n# line\n", encoding="utf-8")
    Path("src/billing/invoice.py").write_text("def total(items):\n    return sum(items)\n# line\n", encoding="utf-8")
    _git("commit", "-qam", "touch two hot dirs")

    # Give src/auth CRITICAL pitfalls so they take all 3 slots in global local_pitfalls,
    # while src/billing has IMPORTANT pitfalls that must still reach src/billing shards.
    _seed_confirmed_pitfalls("src/auth", 3)
    store, _ = hot_scope_mod.load_pitfall_store()
    for item in store["directories"]["src/auth"]["pitfalls"]:
        item["severity"] = "critical"
    Path(".map/review-pitfalls.json").write_text(json.dumps(store, indent=2), encoding="utf-8")
    _seed_confirmed_pitfalls("src/billing", 3, paths_override=["src/billing/invoice.py"])

    evaluated = hot_scope_mod.evaluate_hot_scope(["src/auth/login.py", "src/billing/invoice.py"])
    assert evaluated["triggered"] is True
    assert len(evaluated["local_pitfalls"]) == 3
    assert all(p["directory"] == "src/auth" for p in evaluated["local_pitfalls"])
    assert set(evaluated["pitfalls_by_directory"]) == {"src/auth", "src/billing"}

    billing_selected = hot_scope_mod.select_pitfalls_for_shard(
        evaluated["local_pitfalls"],
        shard_files=["src/billing/invoice.py"],
        pitfalls_by_directory=evaluated["pitfalls_by_directory"],
    )
    assert len(billing_selected) == 3
    assert all(p["directory"] == "src/billing" for p in billing_selected)

    billing_block = hot_scope_mod.format_hot_scope_pitfalls_block(
        evaluated["local_pitfalls"],
        shard_files=["src/billing/invoice.py"],
        pitfalls_by_directory=evaluated["pitfalls_by_directory"],
    )
    assert "src/billing/invoice.py" in billing_block
    assert "src/auth/" not in billing_block

    other_selected = hot_scope_mod.select_pitfalls_for_shard(
        evaluated["local_pitfalls"],
        shard_files=["src/other/helper.py"],
        pitfalls_by_directory=evaluated["pitfalls_by_directory"],
    )
    assert other_selected == []


def test_ac2_cooldown_lifts_after_five_clean_rounds_and_resets_on_regression(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    _seed_confirmed_pitfalls("src/auth", 3)

    # Incomplete / abandoned rounds must NOT advance clean_round_streak.
    Path("src/auth/login.py").write_text("def login(user):\n    return user is not None\n", encoding="utf-8")
    _git("commit", "-qam", "incomplete round change")
    incomplete_adm = runner.begin_review_run(branch="feature", provider="claude", round_id="incomplete-1")
    assert incomplete_adm["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    # Capture only monitor -> completeness is INCOMPLETE.
    runner.capture_review_output(
        "monitor",
        json.dumps(
            with_paraphrase(
                {
                    "verdict": "approved",
                    "issues": [],
                    "discarded_candidates": [],
                    "receipt": {
                        "covered_files": incomplete_adm["required_files"],
                        "skipped_files": [],
                        "denied_access": [],
                        "check_evidence": [],
                    },
                }
            )
        ),
        "incomplete-1",
        branch="feature",
    )
    incomplete_res = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert incomplete_res["completeness"]["status"] == "INCOMPLETE"
    store_after_inc, _ = hot_scope_mod.load_pitfall_store()
    assert store_after_inc["directories"]["src/auth"]["clean_round_streak"] == 0
    runner.abandon_review_round("incomplete-1", "reset for clean rounds", branch="feature")

    # Complete 4 clean rounds: streak increments 1..4; escalation must remain active after round 4.
    for round_num in range(1, 5):
        Path("src/auth/login.py").write_text(
            f"def login(user):\n    # clean round {round_num}\n    return user is not None\n",
            encoding="utf-8",
        )
        _git("commit", "-qam", f"clean round {round_num}")
        rid = f"clean-{round_num}"
        adm = runner.begin_review_run(mode="lightweight", branch="feature", provider="claude", round_id=rid)
        assert adm["status"] == "success", adm
        assert adm["mode"] == "full"
        assert adm["hot_scope"]["triggered"] is True
        assert runner.create_review_bundle(branch="feature")["status"] == "success"
        built = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
        assert built["status"] == "success", built
        _capture_roster(adm, built["prompts"], rid, branch="feature")
        written = runner.write_review_verdict_ledger(current_run=True, branch="feature")
        assert written["completeness"]["status"] == "COMPLETE", written

        # Re-writing the exact same completed round must remain idempotent on clean_round_streak.
        runner.write_review_verdict_ledger(current_run=True, branch="feature")
        store_mid, _ = hot_scope_mod.load_pitfall_store()
        assert store_mid["directories"]["src/auth"]["clean_round_streak"] == round_num
        assert store_mid["directories"]["src/auth"]["cooled_down"] is False

    # After 4 clean rounds, both lightweight and --adversarial --quick are still escalated.
    Path("src/auth/login.py").write_text(
        "def login(user):\n    # clean round 5\n    return user is not None\n", encoding="utf-8"
    )
    _git("commit", "-qam", "clean round 5")
    still_hot = runner.begin_review_run(
        arguments="--adversarial --quick", branch="feature", provider="claude", round_id="clean-5"
    )
    assert still_hot["status"] == "success", still_hot
    assert "edge_case" in still_hot["scheduled_reviewers"]
    assert still_hot["hot_scope"]["triggered"] is True

    # Complete the 5th clean round.
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built_5 = runner.build_adversarial_review_prompts(branch="feature")
    assert built_5["status"] == "success", built_5
    _capture_roster(still_hot, built_5["prompts"], "clean-5", branch="feature")
    written_5 = runner.write_review_verdict_ledger(current_run=True, branch="feature")
    assert written_5["completeness"]["status"] == "COMPLETE", written_5

    store_cooled, _ = hot_scope_mod.load_pitfall_store()
    assert store_cooled["directories"]["src/auth"]["clean_round_streak"] == 5
    assert store_cooled["directories"]["src/auth"]["cooled_down"] is True
    assert all(not item["active"] for item in store_cooled["directories"]["src/auth"]["pitfalls"])

    # After cooldown lifts, both lightweight and --adversarial --quick work without escalation or pitfalls.
    Path("src/auth/login.py").write_text(
        "def login(user):\n    # post cooldown\n    return user is not None\n", encoding="utf-8"
    )
    _git("commit", "-qam", "post cooldown")
    light = runner.begin_review_run(mode="lightweight", branch="feature", provider="claude", round_id="light-ok")
    assert light["status"] == "success", light
    assert light["mode"] == "lightweight"
    assert light["scheduled_reviewers"] == ["monitor"]
    assert "hot_scope" not in light
    assert "escalation_reason" not in light
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    light_prompts = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
    assert "<hot_scope_pitfalls>" not in _read_prompt(Path(".map/feature"), light_prompts["prompts"]["monitor"])
    runner.abandon_review_round("light-ok", "check adversarial quick too", branch="feature")

    quick = runner.begin_review_run(
        arguments="--adversarial --quick", branch="feature", provider="claude", round_id="quick-ok"
    )
    assert quick["status"] == "success", quick
    assert "edge_case" not in quick["scheduled_reviewers"]
    assert "hot_scope" not in quick
    assert "escalation_reason" not in quick
    runner.abandon_review_round("quick-ok", "test regression reactivation", branch="feature")

    # Standalone or round regression of a previously cooled-down pitfall reactivates it and resets cooldown.
    cooled_id = store_cooled["directories"]["src/auth"]["pitfalls"][0]
    regressed_ledger = {
        "schema_version": "review_verdict_ledger.v1",
        "branch": "feature",
        "generated_at": "2026-12-10T00:00:00Z",
        "completeness": {"status": "COMPLETE"},
        "findings_registry": [
            {
                "id": "RVF-001",
                "source_agent": "role",
                "originating_reviewer": "maintainer",
                "severity": "important",
                "category": "correctness",
                "status": "active",
                "was_present_before_pr": False,
                "affected_files": ["src/auth/login.py"],
                "claim": "[maintainer] regression",
                "problem": "regression problem",
                "current_code": "old",
                "proposed_code": "new",
                "why_better": "safer",
                "cost": "small",
            }
        ],
    }
    # Force an identical pitfall_id twice to also verify cooled-down reactivation on matching pitfall_id:
    first_reg = hot_scope_mod.record_review_ledger_pitfalls(regressed_ledger, branch_name="feature")
    assert first_reg["recorded_count"] == 1
    assert cooled_id["pitfall_id"]
    store_reg, _ = hot_scope_mod.load_pitfall_store()
    assert store_reg["directories"]["src/auth"]["clean_round_streak"] == 0
    assert store_reg["directories"]["src/auth"]["cooled_down"] is False

    # Now mark one seed entry inactive explicitly and re-record via the same identity_key.
    store_reg["directories"]["src/auth"]["clean_round_streak"] = 2
    store_reg["directories"]["src/auth"]["cooled_down"] = True
    target_pitfall = next(p for p in store_reg["directories"]["src/auth"]["pitfalls"] if p["source"] == "ledger" and not p["pitfall_id"].startswith("seed:"))
    target_pitfall["active"] = False
    Path(".map/review-pitfalls.json").write_text(json.dumps(store_reg, indent=2), encoding="utf-8")
    reactivated = hot_scope_mod.record_review_ledger_pitfalls(regressed_ledger, branch_name="feature")
    assert reactivated["recorded_count"] == 1
    store_reactivated, _ = hot_scope_mod.load_pitfall_store()
    assert store_reactivated["directories"]["src/auth"]["clean_round_streak"] == 0
    assert store_reactivated["directories"]["src/auth"]["cooled_down"] is False


def test_ac2_streak_resets_when_new_confirmed_finding_lands(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    _seed_confirmed_pitfalls("src/auth", 3, clean_streak=3)
    Path("src/auth/login.py").write_text("def login(user):\n    return True\n", encoding="utf-8")
    _git("commit", "-qam", "new defect mid streak")

    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="mid-defect")
    assert admitted["status"] == "success", admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
    assert built["status"] == "success", built

    current_ref = {"file_path": "src/auth/login.py", "revision": "current", "quote": "return True"}
    baseline_ref = {"file_path": "src/auth/login.py", "revision": "baseline", "quote": "return bool(user)"}
    monitor_payload = {
        "verdict": "needs_revision",
        "issues": [
            {
                "severity": "HIGH",
                "category": "security",
                "description": "Always returns True",
                "file_path": "src/auth/login.py",
                "was_present_before_pr": False,
                "reach_evidence": "src/auth/login.py:2",
                "bug_class": "always_allow",
                "cause": "hardcoded True return",
                "failure_scenario": "anyone logs in",
                "evidence_refs": [current_ref],
                "reachability": {"status": "reachable", "reason": "direct", "evidence_refs": [current_ref]},
                "baseline_attribution": {
                    "status": "introduced",
                    "reason": "previously returned bool(user)",
                    "evidence_refs": [baseline_ref, current_ref],
                },
                "sibling_search": {
                    "searched_scope": ["src/auth/login.py"],
                    "method": "read",
                    "uncertainty": "",
                    "scope_expansion": [],
                    "occurrences": [],
                },
            }
        ],
    }
    _capture_roster(admitted, built["prompts"], "mid-defect", branch="feature", monitor_payload=monitor_payload)
    runner.write_review_verdict_ledger(current_run=True, branch="feature")

    store, _ = hot_scope_mod.load_pitfall_store()
    assert store["directories"]["src/auth"]["clean_round_streak"] == 0
    assert len(store["directories"]["src/auth"]["pitfalls"]) == 4


def test_ac2_learned_rules_anchored_cyrillic_and_global_handling(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    rules_dir = Path(".claude/rules/learned")
    rules_dir.mkdir(parents=True, exist_ok=True)
    # Global rule without paths: and repo-wide catch-all must NEVER escalate a directory.
    (rules_dir / "global.md").write_text(
        "# Global\n\n"
        "- **Keep Logs Clean** (2026-12-01): Never log secrets in plain text. [workflow: map-learn]\n",
        encoding="utf-8",
    )
    (rules_dir / "catchall.md").write_text(
        "---\npaths:\n  - \"**/*.py\"\n---\n\n"
        "- **Use Type Hints** (2026-12-01): Annotate public functions. [workflow: map-learn]\n",
        encoding="utf-8",
    )
    # Three Cyrillic anchored rules in one file must yield 3 distinct rule_ids (no slug collision).
    (rules_dir / "auth-cyrillic.md").write_text(
        "---\npaths:\n  - \"src/auth/**\"\n---\n\n"
        "- **Проверяйте подпись токена** (2026-12-01): Всегда валидируйте JWT до разбора claims. [workflow: map-learn]\n"
        "- **Очищайте сессию при выходе** (2026-12-02): Отзывайте refresh token на сервере. [workflow: map-learn]\n"
        "- **Не доверяйте заголовку X-User** (2026-12-03): Берите user_id только из проверенной сессии. [workflow: map-learn]\n",
        encoding="utf-8",
    )

    loaded_rules = hot_scope_mod.load_learned_rules_from_disk()
    cyrillic_ids = {r["rule_id"] for r in loaded_rules if r["file"] == "auth-cyrillic.md"}
    assert len(cyrillic_ids) == 3

    # Non-hot directory with only global + **/*.py rules must NOT trigger HotScopeReflex.
    billing_eval = hot_scope_mod.evaluate_hot_scope(["src/billing/invoice.py"])
    assert billing_eval["triggered"] is False
    assert billing_eval["directory_counts"]["src/billing"] == 0

    # Anchored Cyrillic rules trigger HotScopeReflex on src/auth.
    auth_eval = hot_scope_mod.evaluate_hot_scope(["src/auth/login.py"])
    assert auth_eval["triggered"] is True
    assert auth_eval["directory_counts"]["src/auth"] == 3
    assert len(auth_eval["local_pitfalls"]) == 3

    # Clear out Cyrillic file and verify 2 ledger pitfalls + 1 anchored live rule also escalates and cools down.
    (rules_dir / "auth-cyrillic.md").unlink()
    (rules_dir / "auth-single.md").write_text(
        "---\npaths:\n  - \"src/auth/**\"\n---\n\n"
        "- **Require Nonce** (2026-12-04): Always verify single-use nonce in auth handshakes. [workflow: map-learn]\n",
        encoding="utf-8",
    )
    _seed_confirmed_pitfalls("src/auth", 2)

    mixed_eval = hot_scope_mod.evaluate_hot_scope(["src/auth/login.py"])
    assert mixed_eval["triggered"] is True
    assert mixed_eval["directory_counts"]["src/auth"] == 3

    for idx in range(1, 6):
        Path("src/auth/login.py").write_text(
            f"def login(user):\n    # rule cooldown {idx}\n    return bool(user)\n", encoding="utf-8"
        )
        _git("commit", "-qam", f"rule cooldown {idx}")
        rid = f"rule-clean-{idx}"
        adm = runner.begin_review_run(mode="lightweight", branch="feature", provider="claude", round_id=rid)
        assert adm["mode"] == "full"
        assert runner.create_review_bundle(branch="feature")["status"] == "success"
        built = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
        assert built["status"] == "success"
        _capture_roster(adm, built["prompts"], rid, branch="feature")
        written = runner.write_review_verdict_ledger(current_run=True, branch="feature")
        assert written["completeness"]["status"] == "COMPLETE"

    post_eval = hot_scope_mod.evaluate_hot_scope(["src/auth/login.py"])
    assert post_eval["triggered"] is False
    assert post_eval["directory_counts"]["src/auth"] == 0


# ---------------------------------------------------------------------------
# AC-3: Dead-path hygiene
# ---------------------------------------------------------------------------


def test_ac3_dead_path_hygiene_filters_deleted_pitfalls_and_learned_rules(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    # Create src/auth/legacy_deleted.py on main so it exists in base commit, then delete it on feature.
    Path("src/auth/legacy_deleted.py").write_text("OLD = 1\n", encoding="utf-8")
    _git("add", "src/auth/legacy_deleted.py")
    _git("commit", "-qm", "add legacy_deleted")
    _git("branch", "-f", "main", "HEAD")

    Path("src/auth/legacy_deleted.py").unlink()
    Path("src/auth/login.py").write_text("def login(user):\n    return user is not None\n", encoding="utf-8")
    _git("commit", "-qam", "delete legacy_deleted and modify login")

    # Verify deleted path still appears in target["context_files"] / required_files,
    # proving dead-path hygiene checks actual live snapshot existence on disk.
    target = runner._review_target({"base_ref": "main"})
    assert "src/auth/legacy_deleted.py" in target["context_files"]

    rules_dir = Path(".claude/rules/learned")
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "dead-rule.md").write_text(
        "---\npaths:\n  - \"src/auth/legacy_deleted.py\"\n  - \"src/removed_dir/**\"\n---\n\n"
        "- **Dead Rule Never Appears** (2026-12-01): Deleted path pitfall must be dropped. [workflow: map-learn]\n",
        encoding="utf-8",
    )
    (rules_dir / "live-rule.md").write_text(
        "---\npaths:\n  - \"src/auth/login.py\"\n---\n\n"
        "- **Live Rule Remains** (2026-12-01): Active path pitfall stays visible. [workflow: map-learn]\n",
        encoding="utf-8",
    )

    # _load_learned_rules & _filter_learned_rules_by_files with prune_dead_paths / snapshot_paths.
    pruned_loaded = runner._load_learned_rules(prune_dead_paths=True)
    titles_loaded = {r["title"] for r in pruned_loaded}
    assert "Dead Rule Never Appears" not in titles_loaded
    assert "Live Rule Remains" in titles_loaded

    all_loaded = runner._load_learned_rules(prune_dead_paths=False)
    pruned_filtered = runner._filter_learned_rules_by_files(
        all_loaded,
        ["src/auth/legacy_deleted.py", "src/auth/login.py"],
        snapshot_paths=["src/auth/login.py"],
    )
    titles_filtered = {r["title"] for r in pruned_filtered}
    assert "Dead Rule Never Appears" not in titles_filtered
    assert "Live Rule Remains" in titles_filtered

    # Seed 2 dead pitfalls + 2 live pitfalls = only 2 live entries remain (< 3 threshold).
    store = {
        "schema_version": hot_scope_mod.PITFALL_STORE_SCHEMA,
        "updated_at": "2026-12-10T00:00:00Z",
        "directories": {
            "src/auth": {
                "pitfalls": [
                    {
                        "pitfall_id": "dead-1",
                        "directory": "src/auth",
                        "source": "ledger",
                        "severity": "critical",
                        "category": "correctness",
                        "summary": "Dead pitfall on deleted file",
                        "paths": ["src/auth/legacy_deleted.py"],
                        "recorded_at": "2026-12-01T00:00:00Z",
                        "active": True,
                    },
                    {
                        "pitfall_id": "dead-2",
                        "directory": "src/auth",
                        "source": "ledger",
                        "severity": "critical",
                        "category": "correctness",
                        "summary": "Dead pitfall on nonexistent glob",
                        "paths": ["src/auth/never_existed.py"],
                        "recorded_at": "2026-12-02T00:00:00Z",
                        "active": True,
                    },
                    {
                        "pitfall_id": "live-1",
                        "directory": "src/auth",
                        "source": "ledger",
                        "severity": "important",
                        "category": "correctness",
                        "summary": "Live pitfall #1 on login",
                        "paths": ["src/auth/login.py"],
                        "recorded_at": "2026-12-03T00:00:00Z",
                        "active": True,
                    },
                ],
                "clean_round_streak": 0,
                "cooled_down": False,
                "cooled_down_at": None,
                "processed_rounds": [],
                "cooldown_cleared_rule_ids": [],
            }
        },
    }
    Path(".map").mkdir(exist_ok=True)
    Path(".map/review-pitfalls.json").write_text(json.dumps(store, indent=2), encoding="utf-8")

    # 1 live ledger pitfall + 1 live anchored rule = 2 live (< 3); dead entries are pruned -> no escalation!
    adm_below = runner.begin_review_run(
        mode="lightweight", branch="feature", provider="claude", round_id="dead-below"
    )
    assert adm_below["status"] == "success", adm_below
    assert adm_below["mode"] == "lightweight"
    assert adm_below["scheduled_reviewers"] == ["monitor"]
    assert "hot_scope" not in adm_below
    runner.abandon_review_round("dead-below", "now test hot scope with dead entries present", branch="feature")

    # Add a 2nd live ledger pitfall so total live = 3 (triggering escalation),
    # and assert that neither dead pitfalls nor dead learned rules appear in reviewer prompts.
    store["directories"]["src/auth"]["pitfalls"].append(
        {
            "pitfall_id": "live-2",
            "directory": "src/auth",
            "source": "ledger",
            "severity": "important",
            "category": "correctness",
            "summary": "Live pitfall #2 on session",
            "paths": ["src/auth/session.py"],
            "recorded_at": "2026-12-04T00:00:00Z",
            "active": True,
        }
    )
    Path(".map/review-pitfalls.json").write_text(json.dumps(store, indent=2), encoding="utf-8")

    adm_hot = runner.begin_review_run(
        mode="lightweight", branch="feature", provider="claude", round_id="dead-filtered"
    )
    assert adm_hot["status"] == "success", adm_hot
    assert adm_hot["mode"] == "full"
    assert adm_hot["hot_scope"]["pruned_dead_entries"] == 3  # 2 dead pitfalls + 1 dead learned rule

    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_review_prompts(branch="feature", review_bundle_text="bundle")
    assert built["status"] == "success", built
    monitor_prompt = _read_prompt(Path(".map/feature"), built["prompts"]["monitor"])
    assert "<hot_scope_pitfalls>" in monitor_prompt
    assert "Live pitfall #1 on login" in monitor_prompt
    assert "Live pitfall #2 on session" in monitor_prompt
    assert "Live Rule Remains" in monitor_prompt
    assert "Dead pitfall on deleted file" not in monitor_prompt
    assert "Dead pitfall on nonexistent glob" not in monitor_prompt
    assert "Dead Rule Never Appears" not in monitor_prompt


# ---------------------------------------------------------------------------
# Auxiliary store resilience & recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        '{"schema_version": "review_pitfalls.v1", "schema_version": "review_pitfalls.v1", "directories": {}}',
        json.dumps(
            {
                "schema_version": "review_pitfalls.v1",
                "directories": {
                    "src/auth": {
                        "pitfalls": "wrong-type-string",
                        "clean_round_streak": 0,
                        "cooled_down": False,
                    }
                },
            }
        ),
        json.dumps(
            {
                "schema_version": "review_pitfalls.v1",
                "directories": {
                    "src/auth": {
                        "pitfalls": [],
                        "clean_round_streak": "3",
                        "cooled_down": False,
                    }
                },
            }
        ),
    ],
)
def test_auxiliary_store_rejects_duplicate_keys_and_wrong_types_preserving_bytes(
    hot_scope_repo: Path, corrupt_payload: str
) -> None:
    del hot_scope_repo
    Path("src/auth/login.py").write_text("def login(user):\n    return user is not None\n", encoding="utf-8")
    _git("commit", "-qam", "touch login")

    store_path = Path(".map/review-pitfalls.json")
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text(corrupt_payload, encoding="utf-8")
    raw_before = store_path.read_bytes()

    loaded, error = hot_scope_mod.load_pitfall_store()
    assert error is not None
    assert loaded["directories"] == {}
    assert store_path.read_bytes() == raw_before

    evaluated = hot_scope_mod.evaluate_hot_scope(["src/auth/login.py"])
    assert evaluated["triggered"] is False
    assert "store_error" in evaluated
    assert store_path.read_bytes() == raw_before

    # begin_review_run continues cleanly even when auxiliary store is corrupt.
    adm = runner.begin_review_run(mode="lightweight", branch="feature", provider="claude", round_id="corrupt-read")
    assert adm["status"] == "success", adm


def test_auxiliary_store_recovers_from_corruption_across_two_new_events(hot_scope_repo: Path) -> None:
    del hot_scope_repo
    Path("src/billing/invoice.py").write_text("def total(items):\n    return sum(items) + 2\n", encoding="utf-8")
    _git("commit", "-qam", "prepare other branch ledger")

    # Save a valid ledger on another branch so recovery can reconstruct its confirmed pitfall.
    other_res = runner.write_review_verdict_ledger(
        monitor_json=json.dumps(
            with_paraphrase(
                {
                    "verdict": "needs_revision",
                    "issues": [
                        _monitor_issue(
                            "Recovered billing pitfall",
                            file_path="src/billing/invoice.py",
                            was_before=False,
                            reach_evidence="src/billing/invoice.py:2",
                            bug_class="tax_bug",
                            cause="missing tax check",
                        )
                    ],
                }
            )
        ),
        branch="other-branch",
    )
    assert other_res["status"] == "success"

    # Now corrupt .map/review-pitfalls.json.
    store_path = Path(".map/review-pitfalls.json")
    corrupt_bytes = b'{"schema_version": "review_pitfalls.v1", "directories": "broken"}'
    store_path.write_bytes(corrupt_bytes)

    # Deliver event 1: confirmed finding on feature branch.
    ev1_ledger = runner.write_review_verdict_ledger(
        monitor_json=json.dumps(
            with_paraphrase(
                {
                    "verdict": "needs_revision",
                    "issues": [
                        _monitor_issue(
                            "Event 1 confirmed defect",
                            file_path="src/auth/login.py",
                            was_before=False,
                            reach_evidence="src/auth/login.py:1",
                            bug_class="event1_bug",
                            cause="event 1 cause",
                        )
                    ],
                }
            )
        ),
        branch="feature",
    )
    assert ev1_ledger["status"] == "success"

    backups = list(Path(".map").glob("review-pitfalls.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == corrupt_bytes

    # Deliver event 2: another confirmed finding on feature branch (different cause).
    ev2_ledger = runner.write_review_verdict_ledger(
        role_json={
            "maintainer": json.dumps(
                with_paraphrase(
                    {
                        "reviewer": "maintainer",
                        "all_clear": False,
                        "findings": [
                            _role_finding(
                                "Event 2 confirmed role defect",
                                file_path="src/auth/session.py",
                                reviewer="maintainer",
                            )
                        ],
                        "checks_performed": ["diff read"],
                    }
                )
            ),
            "user_experience": json.dumps(
                with_paraphrase(
                    {
                        "reviewer": "user_experience",
                        "all_clear": True,
                        "all_clear_rationale": "UX verified",
                        "findings": [],
                        "checks_performed": ["surface read"],
                    }
                )
            ),
        },
        branch="feature",
    )
    assert ev2_ledger["status"] == "success"

    recovered_store, err = hot_scope_mod.load_pitfall_store()
    assert err is None
    # Both recovered other-branch pitfall and the 2 newly delivered feature events are present.
    assert len(recovered_store["directories"]["src/billing"]["pitfalls"]) == 1
    assert "missing tax check" in recovered_store["directories"]["src/billing"]["pitfalls"][0]["summary"]
    assert len(recovered_store["directories"]["src/auth"]["pitfalls"]) == 2
    auth_summaries = "\n".join(p["summary"] for p in recovered_store["directories"]["src/auth"]["pitfalls"])
    assert "event 1 cause" in auth_summaries
    assert "Event 2 confirmed role defect" in auth_summaries

    # Primary branch ledger remains valid JSON with its latest findings.
    primary_ledger = json.loads(Path(".map/feature/review-verdict-ledger.json").read_text(encoding="utf-8"))
    assert primary_ledger["branch"] == "feature"
    assert primary_ledger["computed_verdict"] == "BLOCK"
