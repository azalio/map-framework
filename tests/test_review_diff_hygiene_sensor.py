"""End-to-end and unit tests for deterministic diff-hygiene sensor (issue #790)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import map_review_diff_hygiene_sensor  # type: ignore[import-not-found]
import map_step_runner  # type: ignore[import-not-found]

from mapify_cli.schemas import REVIEW_BUNDLE_SCHEMA
from tests.review_paraphrase_helpers import with_paraphrase

runner = cast(Any, map_step_runner)
sensor_mod = cast(Any, map_review_diff_hygiene_sensor)

PROOF_HEADER_RE = re.compile(
    r"^proof: (\d+) fragments, each a standalone lowercase hex token of exactly (\d+) characters"
)


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=True
    ).stdout


def _commit_all(repo: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            message,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()


def _init_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_files: dict[str, str],
    feature_files: dict[str, str] | None = None,
    *,
    deletes: list[str] | None = None,
    commit_feature: bool = True,
    branch: str = "feature",
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    _git(repo, "init", "-q", "-b", "main")
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "fixture@example.com"], cwd=repo, check=True
    )
    (repo / ".gitignore").write_text(
        ".map/\n__pycache__/\n.pytest_cache/\n.claude/\n", encoding="utf-8"
    )
    for rel, content in base_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _commit_all(repo, "base")

    _git(repo, "checkout", "-qb", branch)
    for rel, content in (feature_files or {}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    for rel in deletes or []:
        target = repo / rel
        if target.exists():
            target.unlink()
    if commit_feature and (feature_files or deletes):
        _commit_all(repo, "feature change")

    reader_profile = repo / ".claude/agents/review-reader.md"
    reader_profile.parent.mkdir(parents=True, exist_ok=True)
    reader_profile.write_text(
        "---\nname: review-reader\ntools: Read, Glob, Grep\n---\nRead only.\n",
        encoding="utf-8",
    )
    return repo


def _snapshot_checkout_and_index(
    repo: Path,
) -> tuple[dict[str, tuple[int, str]], bytes, bytes]:
    tree: dict[str, tuple[int, str]] = {}
    for root, dirs, files in os.walk(repo, topdown=True, followlinks=False):
        rel_root = Path(root).relative_to(repo)
        dirs[:] = sorted(
            d for d in dirs if not (rel_root == Path(".") and d in {".git", ".map"})
        )
        for name in sorted(files):
            path = Path(root) / name
            rel = path.relative_to(repo).as_posix()
            st = path.lstat()
            digest = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if path.is_file() and not path.is_symlink()
                else ""
            )
            tree[rel] = (st.st_mode, digest)
    stage = _git(repo, "ls-files", "--stage", "-z")
    porcelain = _git(repo, "status", "--porcelain=v1", "-z")
    return tree, stage, porcelain


def _file_proof_nonce(path: str) -> str:
    lines = Path(path).read_text(encoding="utf-8").split("\n")
    header = PROOF_HEADER_RE.match(lines[1])
    assert header, lines[1]
    token_len = int(header.group(2))
    pattern = re.compile(rf"(?<![0-9A-Za-z])[0-9a-f]{{{token_len}}}(?![0-9A-Za-z])")
    tokens = pattern.findall("\n".join(lines[2:]))
    assert len(tokens) == int(header.group(1))
    return "".join(tokens)


def _deliver_role_resources(
    role: str,
    entry: dict[str, Any],
    round_id: str,
    branch: str,
    *,
    delivery: str = "chunk",
) -> dict[str, Any]:
    state = runner.bind_review_context(
        role,
        entry["context_transport"]["context_id"],
        f"agent-{round_id}-{role}",
        round_id,
        branch=branch,
    )
    assert state["status"] == "context_pending", (role, state)
    delivered: dict[str, bytes] = {}
    while state["status"] == "context_pending":
        missing = state["remaining"][0]
        req = {
            "type": "context_request",
            "context_id": state["context_id"],
            "resource_id": missing["resource_id"],
            "offset": missing["offset"],
        }
        served = runner.serve_review_context(
            role,
            json.dumps(req),
            round_id,
            branch=branch,
            session_id=state["session_id"],
            agent_id=state["agent_id"],
            delivery=delivery,
            chunk_bytes=65536,
        )
        assert served["status"] == "context_response", (role, served)
        if served["type"] == "context_file":
            body_text = Path(served["path"]).read_text(encoding="utf-8")
            delivered[served["resource_id"]] = body_text.encode("utf-8")
            ack_payload: dict[str, Any] = {
                "type": "context_ack",
                "session_id": state["session_id"],
                "context_id": served["context_id"],
                "resource_id": served["resource_id"],
                "sha256": served["sha256"],
                "nonce": _file_proof_nonce(served["path"]),
            }
        else:
            delivered.setdefault(served["resource_id"], b"")
            delivered[served["resource_id"]] += served["content"].encode("utf-8")
            ack_payload = served
        state = runner.ack_review_context(
            state["session_id"],
            state["agent_id"],
            json.dumps(ack_payload),
            round_id,
            branch=branch,
        )
        assert state["status"] in {"context_pending", "context_ready"}, (role, state)
    return {"state": state, "delivered": delivered}


def _clean_role_payloads(
    admission: dict[str, Any],
    context_receipt: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    receipt = {
        "covered_files": admission["required_files"],
        "skipped_files": [],
        "denied_access": [],
        "check_evidence": [],
    }
    raw: dict[str, dict[str, Any]] = {
        "monitor": {"verdict": "approved", "issues": []},
        "predictor": {
            "risk_assessment": "low",
            "evidence": [{"source": "test_coverage", "quote": "Checked changed code"}],
            "predicted_state": {"breaking_changes": []},
        },
        "user_experience": {
            "reviewer": "user_experience",
            "all_clear": True,
            "all_clear_rationale": "No UX regressions in diff",
            "findings": [],
            "checks_performed": ["surface diff"],
        },
        "maintainer": {
            "reviewer": "maintainer",
            "all_clear": True,
            "all_clear_rationale": "Ownership and names stay consistent",
            "findings": [],
            "checks_performed": ["ownership trace"],
        },
    }
    out: dict[str, dict[str, Any]] = {}
    for role, base_payload in raw.items():
        extra = (
            {"context_receipt": context_receipt[role]}
            if context_receipt and role in context_receipt
            else {}
        )
        out[role] = with_paraphrase({**base_payload, "receipt": receipt, **extra})
    return out


def _run_bundle_and_load_sensor(branch: str = "feature") -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    admitted = runner.begin_review_run(branch=branch, provider="claude")
    assert admitted["status"] == "success", admitted
    bundle = runner.create_review_bundle(branch=branch)
    assert bundle["status"] == "success", bundle
    jsonschema.validate(instance=bundle, schema=REVIEW_BUNDLE_SCHEMA)
    directory = Path(f".map/{branch}")
    ledger = runner._read_review_ledger(directory)
    row = ledger["convergence"]["rounds"][-1]
    receipt = row["diff_hygiene_sensor"]
    report = json.loads((directory / receipt["artifact"]).read_text(encoding="utf-8"))
    return admitted, bundle, report


# ---------------------------------------------------------------------------
# AC-1: Deleted tests, assertion ratchet, fatal-to-log downgrade, renames & moves
# ---------------------------------------------------------------------------


def test_ac1_deletions_ratchet_and_fatal_to_log_downgrade_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "pkg/billing.py": "def price(n):\n    return n * 10\n",
            "tests/test_legacy.py": (
                "from pkg.billing import price\n\n"
                "def test_old_rule():\n"
                "    assert price(2) == 20\n"
            ),
            "tests/test_billing.py": (
                "import logging\n"
                "from pkg.billing import price\n\n"
                "def test_stays_deleted():\n"
                "    assert price(1) == 10\n\n"
                "def test_lowered_asserts():\n"
                "    assert price(2) == 20\n"
                "    assert price(3) == 30\n\n"
                "def test_replaced_with_print():\n"
                "    assert price(4) == 40\n"
            ),
            "go_pkg/calc_test.go": (
                "package go_pkg\n"
                'import "testing"\n'
                "func TestRemovedGo(t *testing.T) {\n"
                '\tt.Fatal("boom")\n'
                "}\n"
                "func TestDowngradedGo(t *testing.T) {\n"
                "\tif 1 != 2 {\n"
                '\t\tt.Fatal("mismatch")\n'
                "\t}\n"
                "}\n"
            ),
            "web/app.test.ts": (
                "it('removed ts test', () => {\n"
                "  expect(1).toBe(1);\n"
                "});\n"
                "it('kept ts test', () => {\n"
                "  expect(2).toBe(2);\n"
                "});\n"
            ),
        },
        feature_files={
            "tests/test_billing.py": (
                "import logging\n"
                "from pkg.billing import price\n\n"
                "def test_lowered_asserts():\n"
                "    assert price(2) == 20\n\n"
                "def test_replaced_with_print():\n"
                "    val = price(4)\n"
                "    print(val)\n"
            ),
            "go_pkg/calc_test.go": (
                "package go_pkg\n"
                'import "testing"\n'
                "func TestDowngradedGo(t *testing.T) {\n"
                "\tif 1 != 2 {\n"
                '\t\tt.Log("mismatch")\n'
                "\t}\n"
                "}\n"
            ),
            "web/app.test.ts": (
                "it('kept ts test', () => {\n"
                "  expect(2).toBe(2);\n"
                "});\n"
            ),
        },
        deletes=["tests/test_legacy.py"],
    )

    before_snap = _snapshot_checkout_and_index(repo)
    admitted, bundle, report = _run_bundle_and_load_sensor()
    assert _snapshot_checkout_and_index(repo) == before_snap

    assert report["status"] == "signals_detected"
    assert report["advisory"] is True
    assert report["resource_id"] == "sensor:diff-hygiene"
    signals = report["signals"]

    file_del = [s for s in signals if s["kind"] == "test_file_deleted"]
    assert len(file_del) == 1
    assert file_del[0]["path"] == "tests/test_legacy.py"
    assert file_del[0]["line"] == 1
    assert file_del[0]["base_count"] == 1 and file_del[0]["current_count"] == 0

    deleted = {(s["path"], s["symbol"]): s for s in signals if s["kind"] == "test_deleted"}
    assert ("tests/test_billing.py", "test_stays_deleted") in deleted
    assert deleted[("tests/test_billing.py", "test_stays_deleted")]["line"] == 4
    assert ("go_pkg/calc_test.go", "TestRemovedGo") in deleted
    assert deleted[("go_pkg/calc_test.go", "TestRemovedGo")]["line"] == 3
    assert ("web/app.test.ts", "it('removed ts test')") in deleted
    assert deleted[("web/app.test.ts", "it('removed ts test')")]["line"] == 1

    ratchet = [s for s in signals if s["kind"] == "assertion_ratchet"]
    assert len(ratchet) == 1
    assert ratchet[0]["path"] == "tests/test_billing.py"
    assert ratchet[0]["line"] == 4
    assert ratchet[0]["base_count"] == 2 and ratchet[0]["current_count"] == 1
    assert "base 2 -> current 1" in ratchet[0]["comparison"]

    downgrades = {(s["path"], s["symbol"]): s for s in signals if s["kind"] == "fatal_to_log_downgrade"}
    assert ("tests/test_billing.py", "test_replaced_with_print") in downgrades
    py_down = downgrades[("tests/test_billing.py", "test_replaced_with_print")]
    assert py_down["line"] == 9  # exact print(val) line
    assert py_down["base_count"] == 1 and py_down["current_count"] == 0
    assert py_down["base_log_count"] == 0 and py_down["current_log_count"] == 1

    assert ("go_pkg/calc_test.go", "TestDowngradedGo") in downgrades
    go_down = downgrades[("go_pkg/calc_test.go", "TestDowngradedGo")]
    assert go_down["line"] == 5  # exact t.Log line
    assert go_down["base_count"] == 1 and go_down["current_count"] == 0
    assert go_down["base_log_count"] == 0 and go_down["current_log_count"] == 1

    bundle_md = Path(bundle["bundle_path_md"]).read_text(encoding="utf-8")
    assert "## Deterministic Diff-Hygiene Sensor" in bundle_md
    assert "sensor:diff-hygiene" in bundle_md
    assert py_down["reach_evidence"] in bundle_md

    # Deliver to Monitor & Maintainer via file & chunk; verify Blind cannot read sensor:diff-hygiene.
    built = runner.build_review_prompts(branch="feature")
    assert built["status"] == "success", built
    assert "sensor:diff-hygiene" in built["prompts"]["monitor"]["prompt"]
    assert "sensor:diff-hygiene" in built["prompts"]["maintainer"]["prompt"]

    mon_delivery = _deliver_role_resources(
        "monitor", built["prompts"]["monitor"], admitted["round_id"], "feature", delivery="file"
    )
    assert "sensor:diff-hygiene" in mon_delivery["delivered"]
    assert py_down["reach_evidence"] in mon_delivery["delivered"]["sensor:diff-hygiene"].decode("utf-8")

    maint_delivery = _deliver_role_resources(
        "maintainer", built["prompts"]["maintainer"], admitted["round_id"], "feature", delivery="chunk"
    )
    served_report = json.loads(maint_delivery["delivered"]["sensor:diff-hygiene"].decode("utf-8"))
    assert served_report["signals"] == report["signals"]

    # Blind adversarial role must not receive or fetch sensor:diff-hygiene.
    pred_delivery = _deliver_role_resources(
        "predictor", built["prompts"]["predictor"], admitted["round_id"], "feature", delivery="chunk"
    )
    ux_delivery = _deliver_role_resources(
        "user_experience", built["prompts"]["user_experience"], admitted["round_id"], "feature", delivery="chunk"
    )
    payloads = _clean_role_payloads(
        admitted,
        {
            "monitor": {
                "session_id": mon_delivery["state"]["session_id"],
                "finalization_token": mon_delivery["state"]["finalization_token"],
            },
            "predictor": {
                "session_id": pred_delivery["state"]["session_id"],
                "finalization_token": pred_delivery["state"]["finalization_token"],
            },
            "user_experience": {
                "session_id": ux_delivery["state"]["session_id"],
                "finalization_token": ux_delivery["state"]["finalization_token"],
            },
            "maintainer": {
                "session_id": maint_delivery["state"]["session_id"],
                "finalization_token": maint_delivery["state"]["finalization_token"],
            },
        },
    )
    for role in ("monitor", "predictor", "user_experience", "maintainer"):
        assert (
            runner.capture_review_output(
                role, json.dumps(payloads[role]), admitted["round_id"], branch="feature"
            )["status"]
            == "success"
        )

    ledger_res = runner.write_review_verdict_ledger(
        current_run=True, round_id=admitted["round_id"], branch="feature"
    )
    assert ledger_res["status"] == "success"
    # Advisory evidence never acts as a blind blocker on its own.
    assert ledger_res["computed_verdict"] == "PROCEED"
    assert ledger_res["diff_hygiene_sensor"]["status"] == "signals_detected"
    assert ledger_res["diff_hygiene_sensor"]["signals"] == report["signals"]

    ledger_md = Path(".map/feature/review-verdict-ledger.md").read_text(encoding="utf-8")
    assert "## Diff Hygiene Sensor" in ledger_md
    assert py_down["reach_evidence"] in ledger_md
    assert _snapshot_checkout_and_index(repo) == before_snap


def test_ac1_pure_rename_and_cross_file_test_migration_emit_no_false_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    renamed_body = (
        "def test_alpha():\n"
        "    values = [1, 2, 3]\n"
        "    assert sum(values) == 6\n"
        "    assert len(values) == 3\n\n"
        "def test_beta():\n"
        "    text = 'hello world'\n"
        "    assert text.startswith('hello')\n"
        "    assert text.endswith('world')\n"
    )
    migrated_body = (
        "def test_migrated_one():\n"
        "    items = ['a', 'b']\n"
        "    assert ','.join(items) == 'a,b'\n\n"
        "def test_migrated_two():\n"
        "    total = 10 + 5\n"
        "    assert total == 15\n"
    )
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "tests/test_old_name.py": renamed_body,
            "tests/test_source.py": migrated_body + "\ndef test_stays_here():\n    assert 1 == 1\n",
            "tests/test_target.py": "def test_existing_target():\n    assert 2 == 2\n",
            "tests/test_all_migrated.py": (
                "def test_moves_out():\n"
                "    data = {'k': 1}\n"
                "    assert data['k'] == 1\n"
            ),
        },
    )
    # 1. Pure Git rename (-M50%) with slight comment addition.
    _git(repo, "mv", "tests/test_old_name.py", "tests/test_new_name.py")
    (repo / "tests/test_new_name.py").write_text("# renamed module\n" + renamed_body, encoding="utf-8")
    # 2. Migrate tests out of test_source.py and test_all_migrated.py into test_target.py.
    (repo / "tests/test_source.py").write_text("def test_stays_here():\n    assert 1 == 1\n", encoding="utf-8")
    (repo / "tests/test_all_migrated.py").unlink()
    (repo / "tests/test_target.py").write_text(
        "def test_existing_target():\n    assert 2 == 2\n\n"
        + migrated_body
        + "\ndef test_moves_out():\n    data = {'k': 1}\n    assert data['k'] == 1\n",
        encoding="utf-8",
    )
    _commit_all(repo, "pure rename and migration")

    _, _, report = _run_bundle_and_load_sensor()
    assert report["status"] == "clean", report
    assert report["signal_count"] == 0
    assert report["signals"] == []

    # Clean diff keeps standard manifest resource count (sensor is lazy-only, not required).
    built = runner.build_review_prompts(branch="feature")
    assert built["status"] == "success"
    mon_entry = built["prompts"]["monitor"]
    directory = Path(".map/feature")
    manifest = json.loads(
        (directory / "review-context-objects" / mon_entry["context_transport"]["context_id"]).read_text()
    )
    assert "sensor:diff-hygiene" not in manifest["resources"]
    assert "Deterministic diff-hygiene sensor" not in mon_entry["prompt"]
    assert "Consume sensor:diff-hygiene" not in mon_entry["prompt"]
    # Still lazily fetchable by non-diff_only reviewers when requested explicitly.
    lazy = runner.serve_review_context(
        "monitor",
        json.dumps(
            {
                "type": "context_request",
                "context_id": mon_entry["context_transport"]["context_id"],
                "resource_id": "sensor:diff-hygiene",
                "offset": 0,
            }
        ),
        runner._read_review_ledger(directory)["convergence"]["rounds"][-1]["round_id"],
        branch="feature",
    )
    assert lazy["status"] == "context_response"
    assert json.loads(lazy["content"])["status"] == "clean"


def test_ac1_migration_that_also_drops_assertions_still_flags_ratchet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "tests/test_a.py": (
                "def test_check_order():\n"
                "    assert 1 == 1\n"
                "    assert 2 == 2\n"
                "    assert 3 == 3\n"
            ),
            "tests/test_b.py": "def test_other():\n    assert True\n",
        },
        feature_files={
            "tests/test_a.py": "",
            "tests/test_b.py": (
                "def test_other():\n"
                "    assert True\n\n"
                "def test_check_order():\n"
                "    assert 1 == 1\n"
            ),
        },
    )
    _, _, report = _run_bundle_and_load_sensor()
    assert report["counts"]["test_deleted"] == 0
    assert report["counts"]["assertion_ratchet"] == 1
    sig = report["signals"][0]
    assert sig["path"] == "tests/test_b.py"
    assert sig["line"] == 4
    assert sig["base_count"] == 3 and sig["current_count"] == 1


# ---------------------------------------------------------------------------
# AC-2: Suppression escapes (diff-ratchet, non-test lines, outside strings)
# ---------------------------------------------------------------------------


def test_ac2_suppression_escapes_ignore_untouched_strings_and_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_py = (
        "LEGACY_RULE = 1  # noqa: E501\n"
        "LEGACY_TYPE = 'ok'  # type: ignore[assignment]\n"
        "STRING_ONLY = 'not a directive # noqa # type: ignore'\n\n"
        "def compute(x):\n"
        "    return x + 1\n"
    )
    feat_py = (
        "LEGACY_RULE = 1  # noqa: E501\n"
        "LEGACY_TYPE = 'ok'  # type: ignore[assignment]\n"
        "STRING_ONLY = 'still string # noqa # pylint: disable=all'\n"
        "ADDED_LITERAL = \"\"\"\n"
        "# noqa: F401\n"
        "# type: ignore\n"
        "\"\"\"\n\n"
        "def compute(x):\n"
        "    y = x + 1  # noqa: E501\n"
        "    z: int = 'bad'  # type: ignore[assignment]\n"
        "    w = z  # pylint: disable=invalid-name\n"
        "    return w\n"
    )
    base_go = (
        "package svc\n\n"
        "func legacy() int { return 1 } //nolint:unused\n\n"
        "func run() int {\n"
        "\treturn 1\n"
        "}\n"
    )
    feat_go = (
        "package svc\n\n"
        "func legacy() int { return 1 } //nolint:unused\n\n"
        "func run() int {\n"
        '\tmsg := "//nolint:errcheck"\n'
        "\t_ = msg\n"
        "\treturn 2 //nolint:gomnd\n"
        "}\n"
    )
    base_ts = (
        "export const oldVal: any = 1;\n\n"
        "export function helper(v: number): number {\n"
        "  return v;\n"
        "}\n"
    )
    feat_ts = (
        "export const oldVal: any = 1;\n\n"
        "export function helper(v: any): number {\n"
        "  const literal = '// @ts-ignore eslint-disable : any as any';\n"
        "  // @ts-expect-error temporary\n"
        "  // eslint-disable-next-line no-console\n"
        "  // @ts-ignore legacy\n"
        "  return (v as any) || literal.length;\n"
        "}\n"
    )
    base_rs = (
        "pub fn old() {} #[allow(dead_code)]\n\n"
        "pub fn active() -> i32 {\n"
        "    1\n"
        "}\n"
    )
    feat_rs = (
        "pub fn old() {} #[allow(dead_code)]\n\n"
        "#[allow(clippy::all)]\n"
        "pub fn active() -> i32 {\n"
        '    let _s = "#[allow(unused)]";\n'
        "    2\n"
        "}\n"
    )

    _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "app/mod.py": base_py,
            "svc/run.go": base_go,
            "web/helper.ts": base_ts,
            "crate/lib.rs": base_rs,
            "tests/test_mod.py": "def test_ok():\n    assert 1 == 1\n",
            "tests/fixtures/sample.py": "VAL = 1\n",
        },
        feature_files={
            "app/mod.py": feat_py,
            "svc/run.go": feat_go,
            "web/helper.ts": feat_ts,
            "crate/lib.rs": feat_rs,
            "tests/test_mod.py": "def test_ok():\n    x = 1  # noqa: F401\n    assert x == 1\n",
            "tests/fixtures/sample.py": "VAL = 1  # type: ignore\n",
        },
    )

    _, _, report = _run_bundle_and_load_sensor()
    escapes = [s for s in report["signals"] if s["kind"] == "suppression_escape"]
    observed = {(s["path"], s["line"], s["directive_kind"]) for s in escapes}

    # Exact new directives in non-test code lines MUST be reported.
    assert ("app/mod.py", 10, "noqa") in observed
    assert ("app/mod.py", 11, "type: ignore") in observed
    assert ("app/mod.py", 12, "pylint: disable") in observed
    assert ("svc/run.go", 8, "nolint") in observed
    assert ("web/helper.ts", 3, ": any") in observed
    assert ("web/helper.ts", 5, "@ts-expect-error") in observed
    assert ("web/helper.ts", 6, "eslint-disable") in observed
    assert ("web/helper.ts", 7, "@ts-ignore") in observed
    assert ("web/helper.ts", 8, "as any") in observed
    assert ("crate/lib.rs", 3, "#[allow(...)]") in observed

    # Untouched legacy lines, string literals, tests, and fixtures MUST NOT be reported.
    for sig in escapes:
        assert not sig["path"].startswith("tests/"), sig
        assert (sig["path"], sig["line"]) not in {
            ("app/mod.py", 1),
            ("app/mod.py", 2),
            ("app/mod.py", 5),
            ("app/mod.py", 6),
            ("svc/run.go", 3),
            ("svc/run.go", 6),
            ("web/helper.ts", 1),
            ("web/helper.ts", 4),
            ("crate/lib.rs", 1),
            ("crate/lib.rs", 5),
        }, sig
        assert sig["base_count"] == 0 and sig["current_count"] == 1


# ---------------------------------------------------------------------------
# AC-3: New mock-echo tests (and negative controls for real tests)
# ---------------------------------------------------------------------------


def test_ac3_mock_echo_flags_vacuous_mocks_and_allows_real_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_test = (
        "from unittest.mock import MagicMock\n"
        "from app.service import process_order, save_receipt, validate_order\n\n"
        "def test_preexisting_legacy_mock_echo():\n"
        "    m = MagicMock()\n"
        "    m.get.return_value = 1\n"
        "    assert m.get() == 1\n"
    )
    feature_test = (
        base_test
        + "\nimport pytest\nfrom unittest.mock import patch\n\n"
        + "def test_new_mock_echo_no_prod_call():\n"
        + "    repo = MagicMock()\n"
        + "    repo.fetch.return_value = {'ok': True}\n"
        + "    assert repo.fetch(1) == {'ok': True}\n\n"
        + "def test_new_mock_echo_only_assert_called():\n"
        + "    with patch('app.service.audit') as mock_audit:\n"
        + "        process_order(10)\n"
        + "        mock_audit.assert_called_once()\n\n"
        + "def test_real_return_value_with_mock():\n"
        + "    gw = MagicMock()\n"
        + "    gw.fee.return_value = 5\n"
        + "    total = process_order(10, gateway=gw)\n"
        + "    assert total == 15\n\n"
        + "def test_real_side_effect_file_and_expected_args(tmp_path):\n"
        + "    target = tmp_path / 'out.txt'\n"
        + "    mailer = MagicMock()\n"
        + "    save_receipt(target, 'paid', mailer=mailer)\n"
        + "    assert target.read_text() == 'paid'\n"
        + "    mailer.send.assert_called_once_with('paid')\n\n"
        + "def test_real_expected_exception_with_mock():\n"
        + "    gw = MagicMock()\n"
        + "    gw.ready.return_value = False\n"
        + "    with pytest.raises(ValueError):\n"
        + "        validate_order(gw)\n"
    )
    _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "app/service.py": (
                "def audit(x): pass\n"
                "def process_order(n, gateway=None): return n\n"
                "def save_receipt(path, text, mailer=None): path.write_text(text)\n"
                "def validate_order(gw): raise ValueError('bad')\n"
            ),
            "tests/test_service.py": base_test,
        },
        feature_files={"tests/test_service.py": feature_test},
    )

    _, _, report = _run_bundle_and_load_sensor()
    mock_echoes = {s["symbol"]: s for s in report["signals"] if s["kind"] == "mock_echo"}

    assert set(mock_echoes) == {
        "test_new_mock_echo_no_prod_call",
        "test_new_mock_echo_only_assert_called",
    }, report["signals"]
    assert mock_echoes["test_new_mock_echo_no_prod_call"]["mock_reason"] == "no_production_call"
    assert (
        mock_echoes["test_new_mock_echo_only_assert_called"]["mock_reason"]
        == "asserts_only_mock_call_fact"
    )
    assert "test_preexisting_legacy_mock_echo" not in mock_echoes
    assert "test_real_return_value_with_mock" not in mock_echoes
    assert "test_real_side_effect_file_and_expected_args" not in mock_echoes
    assert "test_real_expected_exception_with_mock" not in mock_echoes


# ---------------------------------------------------------------------------
# AC-4: Working-tree changes, tamper fail-closed, blind isolation, ledger
# ---------------------------------------------------------------------------


def test_ac4_working_tree_uncommitted_changes_and_tamper_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "app/core.py": "def fn(x):\n    return x\n",
            "tests/test_core.py": (
                "from app.core import fn\n\n"
                "def test_fn():\n"
                "    assert fn(1) == 1\n"
                "    assert fn(2) == 2\n"
            ),
        },
        feature_files={
            "app/core.py": "def fn(x):\n    return x + 1  # noqa: E501\n",
            "tests/test_core.py": (
                "from app.core import fn\n\n"
                "def test_fn():\n"
                "    print(fn(1))\n"
            ),
        },
        commit_feature=False,
    )
    # Also add an untracked non-test file with a suppression escape.
    (repo / "app/extra.py").write_text("VAL = 1  # type: ignore\n", encoding="utf-8")

    before_snap = _snapshot_checkout_and_index(repo)
    admitted = runner.begin_review_run(
        branch="feature", provider="claude", arguments="--adversarial"
    )
    assert admitted["status"] == "success", admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    assert _snapshot_checkout_and_index(repo) == before_snap

    directory = Path(".map/feature")
    row = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
    receipt = row["diff_hygiene_sensor"]
    assert receipt["signal_count"] == 3
    report = json.loads((directory / receipt["artifact"]).read_text(encoding="utf-8"))
    kinds = {s["kind"] for s in report["signals"]}
    assert kinds == {"fatal_to_log_downgrade", "suppression_escape"}

    # Blind adversarial role must NOT receive or lazily fetch sensor:diff-hygiene.
    adv = runner.build_adversarial_review_prompts(
        branch="feature", reviewers=admitted["scheduled_reviewers"]
    )
    assert adv["status"] == "success", adv
    blind_entry = adv["prompts"]["blind"]
    blind_manifest = json.loads(
        (
            directory
            / "review-context-objects"
            / blind_entry["context_transport"]["context_id"]
        ).read_text()
    )
    assert "sensor:diff-hygiene" not in blind_manifest["resources"]
    denied = runner.serve_review_context(
        "blind",
        json.dumps(
            {
                "type": "context_request",
                "context_id": blind_entry["context_transport"]["context_id"],
                "resource_id": "sensor:diff-hygiene",
                "offset": 0,
            }
        ),
        admitted["round_id"],
        branch="feature",
    )
    assert denied["status"] == "error"

    # Tampering with frozen sensor artifact fails closed on context prep and marks ledger inconclusive.
    (directory / receipt["artifact"]).write_text('{"tampered": true}\n', encoding="utf-8")
    tampered_build = runner.build_review_prompts(branch="feature")
    assert tampered_build["status"] == "error"

    tampered_ledger = runner.write_review_verdict_ledger(
        current_run=True, round_id=admitted["round_id"], branch="feature"
    )
    assert tampered_ledger["diff_hygiene_sensor"]["status"] == "inconclusive"


def test_unknown_base_degrades_gracefully_without_false_positives() -> None:
    report = sensor_mod.analyze_diff_hygiene(
        Path("."),
        "",
        "abc123",
        "round-1",
        [{"path": "app/mod.py", "base_content": "", "current_content": "x = 1  # noqa\n", "encoding": "utf-8", "status": "unknown"}],
    )
    assert report["status"] == "unavailable"
    assert report["signal_count"] == 0
    assert report["signals"] == []


def test_untracked_move_full_assertion_removal_and_go_require_ratchet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved_body = (
        "def test_stable_one():\n"
        "    items = [1, 2, 3]\n"
        "    assert len(items) == 3\n\n"
        "def test_stable_two():\n"
        "    assert sum([4, 5]) == 9\n"
    )
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "tests/test_before_move.py": moved_body,
            "tests/test_zeroed.py": (
                "def test_all_asserts_gone():\n"
                "    x = 1 + 1\n"
                "    assert x == 2\n"
                "    assert x > 0\n"
            ),
            "pkg/calc_test.go": (
                "package pkg\n"
                'import ("testing"; "github.com/stretchr/testify/require")\n'
                "func TestRequireDrop(t *testing.T) {\n"
                "\trequire.NoError(t, nil)\n"
                "\trequire.Equal(t, 1, 1)\n"
                '\tif false { t.Errorf("nope") }\n'
                "}\n"
            ),
        },
        feature_files={
            "tests/test_zeroed.py": (
                "def test_all_asserts_gone():\n"
                "    x = 1 + 1\n"
                "    _ = x\n"
            ),
            "pkg/calc_test.go": (
                "package pkg\n"
                'import ("testing"; "github.com/stretchr/testify/require")\n'
                "func TestRequireDrop(t *testing.T) {\n"
                "\trequire.NoError(t, nil)\n"
                "}\n"
            ),
        },
        deletes=["tests/test_before_move.py"],
        commit_feature=False,
    )
    # Untracked destination (not git mv) with >=50% similarity pairs cleanly.
    (repo / "tests/test_after_move.py").write_text("# moved\n" + moved_body, encoding="utf-8")

    _, _, report = _run_bundle_and_load_sensor()
    assert report["counts"]["test_file_deleted"] == 0
    assert report["counts"]["test_deleted"] == 0
    assert report["counts"]["assertion_ratchet"] == 2
    by_path = {s["path"]: s for s in report["signals"]}
    assert by_path["tests/test_zeroed.py"]["base_count"] == 2
    assert by_path["tests/test_zeroed.py"]["current_count"] == 0
    assert by_path["tests/test_zeroed.py"]["all_assertions_removed"] is True
    assert by_path["pkg/calc_test.go"]["base_count"] == 3
    assert by_path["pkg/calc_test.go"]["current_count"] == 1


def test_reindented_suppression_hunk_without_count_increase_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "app/legacy.py": (
                "def handler(flag):\n"
                "    val = compute()  # noqa: F401\n"
                "    return val\n"
            ),
        },
        feature_files={
            "app/legacy.py": (
                "def handler(flag):\n"
                "    if flag:\n"
                "        val = compute()  # noqa: F401\n"
                "        return val\n"
                "    return None\n"
            ),
        },
    )
    _, _, report = _run_bundle_and_load_sensor()
    assert report["status"] == "clean", report
    assert report["signal_count"] == 0


def test_monkeypatch_and_jsts_mock_echo_vs_real_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "app/worker.py": "def run_job(cfg): return {'status': cfg()}\n",
            "tests/test_worker.py": "def test_seed():\n    assert True\n",
            "web/widget.ts": "export function formatLabel(s: string): string { return s.trim(); }\n",
            "web/widget.test.ts": "import { formatLabel } from './widget';\nit('seed', () => { expect(formatLabel('a')).toBe('a'); });\n",
        },
        feature_files={
            "tests/test_worker.py": (
                "import os\n"
                "from app.worker import run_job\n\n"
                "def test_seed():\n"
                "    assert True\n\n"
                "def test_monkeypatch_only_stub(monkeypatch):\n"
                "    monkeypatch.setattr(os.path, 'exists', lambda _p: True)\n"
                "    assert os.path.exists('/missing') is True\n\n"
                "def test_monkeypatch_exercises_prod(monkeypatch):\n"
                "    monkeypatch.setattr(os, 'getenv', lambda _k, default=None: 'fast')\n"
                "    res = run_job(lambda: 'ok')\n"
                "    assert res == {'status': 'ok'}\n"
            ),
            "web/widget.test.ts": (
                "import { formatLabel } from './widget';\n"
                "it('seed', () => { expect(formatLabel('a')).toBe('a'); });\n"
                "it('mock echo js', () => {\n"
                "  const stub = jest.fn().mockReturnValue('hi');\n"
                "  expect(stub()).toBe('hi');\n"
                "});\n"
                "it('real prod call with spy', () => {\n"
                "  const spy = jest.fn();\n"
                "  const out = formatLabel(' ok ');\n"
                "  expect(out).toBe('ok');\n"
                "});\n"
            ),
        },
    )
    _, _, report = _run_bundle_and_load_sensor()
    echoes = {(s["path"], s["symbol"]): s for s in report["signals"] if s["kind"] == "mock_echo"}
    assert set(echoes) == {
        ("tests/test_worker.py", "test_monkeypatch_only_stub"),
        ("web/widget.test.ts", "it('mock echo js')"),
    }, report["signals"]


def test_signal_cap_reports_full_counts_and_truncated_flag() -> None:
    base = "def f():\n    return 1\n"
    curr_lines = ["def f():"] + [f"    x{i} = {i}  # noqa: E501" for i in range(10)]
    report = sensor_mod.analyze_diff_hygiene(
        Path("."),
        "base123",
        "head456",
        "round-cap",
        [
            {
                "path": "app/many.py",
                "base_content": base,
                "current_content": "\n".join(curr_lines) + "\n",
                "encoding": "utf-8",
                "line_mapping": [],
                "status": "present",
            }
        ],
        max_signals=4,
    )
    assert report["status"] == "signals_detected"
    assert report["signal_count"] == 10
    assert report["counts"]["total"] == 10
    assert report["counts"]["suppression_escape"] == 10
    assert report["truncated"] is True
    assert len(report["signals"]) == 4
    assert [s["id"] for s in report["signals"]] == ["DH-001", "DH-002", "DH-003", "DH-004"]
