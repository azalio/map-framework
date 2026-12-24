"""End-to-end tests for automatic diff-driven mutation precheck in map-review (issue #789)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import map_review_mutation_precheck  # type: ignore[import-not-found]
import map_step_runner  # type: ignore[import-not-found]

from mapify_cli.schemas import REVIEW_BUNDLE_SCHEMA
from tests.load_tolerance import LOAD_DEADLINE
from tests.review_paraphrase_helpers import with_paraphrase

runner = cast(Any, map_step_runner)
precheck_mod = cast(Any, map_review_mutation_precheck)

GO_AVAILABLE = shutil.which("go") is not None
PYTEST_AVAILABLE = shutil.which("pytest") is not None
PROOF_HEADER_RE = re.compile(
    r"^proof: (\d+) fragments, each a standalone lowercase hex token of exactly (\d+) characters"
)


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=True
    ).stdout


def _commit_all(repo: Path, message: str) -> str:
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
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
    feature_files: dict[str, str],
    *,
    branch: str = "feature",
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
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
    for rel, content in feature_files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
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
            d
            for d in dirs
            if not (rel_root == Path(".") and d in {".git", ".map"})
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
        extra = {"context_receipt": context_receipt[role]} if context_receipt and role in context_receipt else {}
        out[role] = with_paraphrase({**base_payload, "receipt": receipt, **extra})
    return out


def _complete_normal_review(
    admission: dict[str, Any],
    *,
    branch: str = "feature",
    delivery: str = "chunk",
) -> dict[str, Any]:
    round_id = admission["round_id"]
    assert runner.create_review_bundle(branch=branch)["status"] == "success"
    built = runner.build_review_prompts(branch=branch)
    assert built["status"] == "success", built
    receipts: dict[str, Any] = {}
    for role in admission["scheduled_reviewers"]:
        entry = built["prompts"][role]
        if "context_transport" in entry:
            res = _deliver_role_resources(
                role, entry, round_id, branch, delivery=delivery
            )
            receipts[role] = {
                "session_id": res["state"]["session_id"],
                "finalization_token": res["state"]["finalization_token"],
            }
    payloads = _clean_role_payloads(admission, receipts)
    for role in admission["scheduled_reviewers"]:
        cap = runner.capture_review_output(
            role, json.dumps(payloads[role]), round_id, branch=branch
        )
        assert cap["status"] == "success", (role, cap)
    return runner.write_review_verdict_ledger(
        current_run=True, round_id=round_id, branch=branch
    )


def _bin_dir_without(tmp_path: Path, excluded: set[str]) -> str:
    bin_dir = tmp_path / "isolated-bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("git", "go", "pytest", "python3", "python"):
        if tool in excluded:
            continue
        found = shutil.which(tool)
        if found:
            link = bin_dir / tool
            if not link.exists():
                link.symlink_to(found)
    return str(bin_dir)


@pytest.mark.skipif(pytest.version_tuple < (9,), reason="native pytest subtests require pytest 9")
def test_subtest_skip_cannot_be_overwritten_by_parent(tmp_path: Path) -> None:
    target = tmp_path / "test_nested.py"
    target.write_text(
        "import pytest, unittest\n"
        "def test_nested(subtests):\n"
        "    with subtests.test(part=1): pytest.skip('partial')\n"
        "class Nested(unittest.TestCase):\n"
        "    def test_nested(self):\n"
        "        with self.subTest(part=1): self.skipTest('partial')\n"
    )
    output = tmp_path / "result.json"
    subprocess.run(
        [sys.executable, str(SCRIPTS / "mutation_pytest_probe.py"), str(output),
         str(tmp_path / "original"), target.name],
        cwd=tmp_path, check=True, timeout=LOAD_DEADLINE,
    )
    run = json.loads(output.read_text())
    assert {problem[0] for problem in run["problems"]} == {
        "test_nested.py::test_nested", "test_nested.py::Nested::test_nested"
    }


@pytest.mark.parametrize("skip_at", ["trial", "clean_replay", "mutant_replay"])
def test_new_skip_invalidates_python_trial_or_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skip_at: str
) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "limit.py").write_text("LIMIT = 5\n")
    (seed / "test_limit.py").write_text(
        "import os, pytest\n"
        "from limit import LIMIT\n"
        "def test_smoke(): assert LIMIT > 0\n"
        "def test_optional(): pytest.skip('offline')\n"
        "def test_boundary():\n"
        "    if LIMIT == 6 and os.environ['SKIP_AT'] == 'trial': pytest.skip('mutated')\n"
        "    assert LIMIT == 5\n"
        "def test_extra():\n"
        "    if os.environ['PHASE'] == os.environ['SKIP_AT'] and os.environ['PHASE'] != 'trial':\n"
        "        pytest.skip('replay')\n"
    )
    runtime = precheck_mod.mutation_check
    trial = runtime.trial
    phases = iter(["baseline", "trial", "clean_replay", "mutant_replay"])
    observed = {}
    monkeypatch.setenv("SKIP_AT", skip_at)

    def record_trial(*args, **kwargs):
        phase = next(phases)
        monkeypatch.setenv("PHASE", phase)
        run = trial(*args, **kwargs)
        observed[phase] = run
        return run

    monkeypatch.setattr(runtime, "trial", record_trial)
    (rows,) = precheck_mod._execute_group_trials(
        seed=seed, root=tmp_path / "original",
        group={"runner": "pytest", "package": ".", "tests": ["test_limit.py"]},
        candidates=[{"path": "limit.py", "line": 1, "before": "LIMIT = 5",
                     "after": "LIMIT = 6", "effect": "raise limit"}],
        go_locations=None, py_exe=sys.executable, trial_timeout=LOAD_DEADLINE,
        deadline=time.monotonic() + LOAD_DEADLINE, next_id_fn=lambda: "m1",
        trunc_stats={"by_time_budget": 0},
    )
    assert rows[0]["outcome"] == "inconclusive", rows
    assert len(observed) == (2 if skip_at == "trial" else 4)
    baseline = observed["baseline"]["items"]
    baseline_skips = {node for node, state in baseline.items() if state == "skipped"}
    for phase, run in observed.items():
        skips = {n for n, state in run["items"].items() if state == "skipped"}
        expected = {"test_limit.py::test_optional"}
        if phase == skip_at:
            expected.add("test_limit.py::test_boundary" if phase == "trial" else "test_limit.py::test_extra")
        assert skips == expected
        detected = phase in ("trial", "mutant_replay") and skip_at != "trial"
        otherwise = "detected" if detected else "passed"
        verdict = precheck_mod._review_verdict(run, set(baseline), baseline_skips)
        assert verdict == ("inconclusive" if phase == skip_at else otherwise)
        if phase == skip_at:
            # Negative control: accepting the new skips would falsely survive or confirm.
            assert precheck_mod._review_verdict(run, set(baseline), skips) == otherwise


def test_module_skip_is_not_passing_survivor_evidence(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "limit.py").write_text("LIMIT = 5\n")
    (seed / "test_limit.py").write_text("from limit import LIMIT\ndef test_positive(): assert LIMIT > 0\n")
    (seed / "test_db.py").write_text("import pytest\npytest.skip('offline', allow_module_level=True)\n")
    (rows,) = precheck_mod._execute_group_trials(
        seed=seed, root=tmp_path / "original",
        group={"runner": "pytest", "package": ".", "tests": ["test_limit.py", "test_db.py"]},
        candidates=[{"path": "limit.py", "line": 1, "before": "LIMIT = 5",
                     "after": "LIMIT = 6", "effect": "raise limit"}],
        go_locations=None, py_exe=sys.executable, trial_timeout=LOAD_DEADLINE,
        deadline=time.monotonic() + LOAD_DEADLINE, next_id_fn=lambda: "m1",
        trunc_stats={"by_time_budget": 0},
    )
    assert rows[0]["outcome"] == "survived", rows
    assert "tests passed: test_limit.py)" in rows[0]["reach_evidence"]


def test_review_verdict_requires_stable_skips_and_passing_evidence():
    verdict = map_review_mutation_precheck._review_verdict
    run = {"execution": "success", "items": {"a": "passed", "b": "skipped"},
           "exit_code": 0, "problems": [], "assertions": []}
    assert verdict(run, {"a", "b"}, {"b"}) == "passed"
    assert verdict(run, {"a", "b"}, set()) == "inconclusive"
    assert verdict(run, {"a", "b", "c"}, {"b"}) == "inconclusive"
    assert verdict(run, {"a", "b"}, {"a"}) == "inconclusive"
    run["items"] = {"b": "skipped"}
    assert verdict(run, {"b"}, {"b"}) == "inconclusive"


@pytest.mark.skipif(not PYTEST_AVAILABLE, reason="pytest executable unavailable")
def test_python_standard_review_precheck_detects_and_surfaces_survivor_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "pytest.ini": "[pytest]\npythonpath = .\n",
            "billing.py": (
                "def has_free_shipping(total):\n"
                "    return False\n\n"
                "def check_promo_code(code):\n"
                "    return False\n"
            ),
            "tests/test_billing.py": (
                "from billing import check_promo_code, has_free_shipping\n\n"
                "def test_free_shipping_threshold():\n"
                "    assert has_free_shipping(50) is False\n\n"
                "def test_promo_smoke():\n"
                "    assert check_promo_code('NONE') is False\n"
            ),
        },
        feature_files={
            "billing.py": (
                "def has_free_shipping(total):\n"
                "    if total >= 50:\n"
                "        return True\n"
                "    return False\n\n"
                "def check_promo_code(code):\n"
                "    if code == 'SAVE10':\n"
                "        return True\n"
                "    return False\n"
            ),
            "tests/test_billing_db.py": (
                "import pytest\n"
                "def test_offline(): pytest.skip('offline')\n"
            ),
            "tests/test_billing.py": (
                "from billing import check_promo_code, has_free_shipping\n\n"
                "def test_free_shipping_threshold():\n"
                "    assert has_free_shipping(50) is True\n"
                "    assert has_free_shipping(49) is False\n\n"
                "def test_promo_smoke():\n"
                "    result = check_promo_code('NONE')\n"
                "    assert result is not None\n\n"
                "import pytest, unittest\n"
                "@pytest.mark.skipif(True, reason='optional')\n"
                "def test_optional(): pass\n"
                "class Extra(unittest.TestCase):\n"
                "    @unittest.skipUnless(False, 'optional')\n"
                "    def test_db(self): pass\n"
            ),
        },
    )
    assert "evaluator" not in runner.NORMAL_REVIEWERS

    before_snap = _snapshot_checkout_and_index(repo)
    admitted = runner.begin_review_run(branch="feature", provider="claude")
    assert admitted["status"] == "success", admitted

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "map_step_runner.py"),
            "run_review_mutation_precheck",
            "--branch",
            "feature",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=LOAD_DEADLINE,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    precheck = json.loads(proc.stdout)
    assert _snapshot_checkout_and_index(repo) == before_snap

    assert precheck["status"] == "survived", precheck
    assert precheck["resource_id"] == "mutation_report"
    assert precheck["reused"] is False

    artifact_path = repo / ".map/feature" / precheck["artifact"]
    assert artifact_path.is_file()
    report = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert report["base"] == admitted["target"]["base"]
    assert report["counts"]["detected"] >= 2
    assert report["counts"]["survived"] >= 1

    # Boundary and bool return caught by test_free_shipping_threshold record catching test & line.
    boundary_det = [
        m
        for m in report["detections"]
        if m["path"] == "billing.py" and m["kind"] == "boundary" and ">= -> >" in m["replacement"]
    ]
    assert boundary_det, report["detections"]
    assert any(
        "test_free_shipping_threshold" in obs["test"] and obs["line"] == 4
        for obs in boundary_det[0]["detected_by"]
    ), boundary_det[0]

    bool_det = [
        m
        for m in report["detections"]
        if m["path"] == "billing.py" and m["kind"] == "bool_return"
    ]
    assert bool_det, report["detections"]

    # Untested branch survives with exact line, replacement, and concrete reach_evidence.
    promo_surv = [
        m
        for m in report["survivors"]
        if m["path"] == "billing.py" and "check_promo_code" in m["function"]
    ]
    assert promo_surv, report["survivors"]
    for item in promo_surv:
        assert isinstance(item["line"], int) and item["line"] >= 6
        assert "->" in item["replacement"]
        assert f"mutation_survived:billing.py:{item['line']}" in item["reach_evidence"]
        assert item["replacement"] in item["reach_evidence"]
        assert "tests/test_billing.py" in item["reach_evidence"]
        assert "test_billing_db.py" not in item["reach_evidence"]

    # Bundle schema stays valid and markdown surfaces mutation summary.
    bundle = runner.create_review_bundle(branch="feature")
    assert bundle["status"] == "success", bundle
    jsonschema.validate(instance=bundle, schema=REVIEW_BUNDLE_SCHEMA)
    bundle_md = Path(bundle["bundle_path_md"]).read_text(encoding="utf-8")
    assert "## Automatic Mutation Precheck" in bundle_md
    assert "mutation_report" in bundle_md

    # Prompts and served frozen mutation_report deliver the exact resource to reviewers.
    built = runner.build_review_prompts(branch="feature")
    assert built["status"] == "success", built
    monitor_prompt = built["prompts"]["monitor"]["prompt"]
    assert "mutation_report" in monitor_prompt
    assert promo_surv[0]["replacement"] in monitor_prompt
    assert promo_surv[0]["reach_evidence"] in monitor_prompt
    assert "tests/test_billing_db.py::test_offline" in monitor_prompt
    assert "tests/test_billing.py::Extra::test_db" in monitor_prompt

    mon_delivery = _deliver_role_resources(
        "monitor", built["prompts"]["monitor"], admitted["round_id"], "feature", delivery="file"
    )
    assert "mutation_report" in mon_delivery["delivered"]
    assert promo_surv[0]["reach_evidence"] in mon_delivery["delivered"]["mutation_report"].decode(
        "utf-8"
    )

    pred_delivery = _deliver_role_resources(
        "predictor", built["prompts"]["predictor"], admitted["round_id"], "feature", delivery="chunk"
    )
    served_chunk_report = json.loads(pred_delivery["delivered"]["mutation_report"].decode("utf-8"))
    assert hashlib.sha256(artifact_path.read_bytes()).hexdigest() == precheck["sha256"]
    assert served_chunk_report["survivors"] == report["survivors"]

    # Step A.3 ledger records frozen mutation precheck for both JSON and Markdown.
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
        },
    )
    for role in ("monitor", "predictor"):
        assert (
            runner.capture_review_output(
                role, json.dumps(payloads[role]), admitted["round_id"], branch="feature"
            )["status"]
            == "success"
        )
    for role in ("user_experience", "maintainer"):
        res = _deliver_role_resources(
            role, built["prompts"][role], admitted["round_id"], "feature", delivery="chunk"
        )
        payloads[role] = _clean_role_payloads(
            admitted,
            {
                role: {
                    "session_id": res["state"]["session_id"],
                    "finalization_token": res["state"]["finalization_token"],
                }
            },
        )[role]
        assert (
            runner.capture_review_output(
                role, json.dumps(payloads[role]), admitted["round_id"], branch="feature"
            )["status"]
            == "success"
        )

    ledger_res = runner.write_review_verdict_ledger(
        current_run=True, round_id=admitted["round_id"], branch="feature"
    )
    assert ledger_res["status"] == "success", ledger_res
    assert ledger_res["mutation_precheck"]["status"] == "survived"
    ledger_json = json.loads(Path(".map/feature/review-verdict-ledger.json").read_text())
    assert ledger_json["mutation_precheck"]["survivors"] == report["survivors"]
    assert ledger_json["mutation_precheck"]["detections"] == report["detections"]
    ledger_md = Path(".map/feature/review-verdict-ledger.md").read_text(encoding="utf-8")
    assert "## Mutation Precheck" in ledger_md
    assert f"SURVIVED [{promo_surv[0]['id']}]" in ledger_md
    assert promo_surv[0]["reach_evidence"] in ledger_md
    assert f"DETECTED [{boundary_det[0]['id']}]" in ledger_md
    assert _snapshot_checkout_and_index(repo) == before_snap


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_standard_review_precheck_excludes_err_nil_and_surfaces_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "go.mod": "module example.test/billing\n\ngo 1.20\n",
            "billing.go": (
                "package billing\n\n"
                "func Qualifies(qty int) bool {\n"
                "\treturn false\n"
                "}\n"
            ),
            "billing_test.go": (
                'package billing\n\nimport "testing"\n\n'
                "func TestQualifies(t *testing.T) {\n"
                "\tif Qualifies(5) { t.Fatal(\"base unexpected\") }\n"
                "}\n"
            ),
        },
        feature_files={
            "billing.go": (
                "package billing\n\n"
                "func Qualifies(qty int) bool {\n"
                "\tif qty >= 5 {\n"
                "\t\treturn true\n"
                "\t}\n"
                "\treturn false\n"
                "}\n\n"
                "func ParseStatus(code int, err error) bool {\n"
                "\tif err != nil {\n"
                "\t\treturn false\n"
                "\t}\n"
                "\tif err == nil {\n"
                "\t\t_ = code\n"
                "\t}\n"
                "\tif nil != err {\n"
                "\t\treturn false\n"
                "\t}\n"
                "\tif nil == err {\n"
                "\t\t_ = code\n"
                "\t}\n"
                "\tif code == 200 {\n"
                "\t\treturn true\n"
                "\t}\n"
                "\treturn false\n"
                "}\n"
            ),
            "billing_test.go": (
                'package billing\n\nimport "testing"\n\n'
                "func TestQualifies(t *testing.T) {\n"
                '\tt.Run("boundary", func(t *testing.T) {\n'
                "\t\tif !Qualifies(5) {\n"
                '\t\t\tt.Fatal("expected qty=5 to qualify")\n'
                "\t\t}\n"
                "\t})\n"
                "\tif Qualifies(4) {\n"
                '\t\tt.Fatal("expected qty=4 not to qualify")\n'
                "\t}\n"
                "}\n"
            ),
            # External test file also defines TestQualifies to verify duplicate name deduplication.
            "billing_ext_test.go": (
                "package billing_test\n\n"
                'import (\n\t"testing"\n\t"example.test/billing"\n)\n\n'
                "func TestQualifies(t *testing.T) {\n"
                "\tif !billing.Qualifies(5) {\n"
                '\t\tt.Fatal("ext check")\n'
                "\t}\n"
                "}\n\n"
                "func TestParseStatusSmoke(t *testing.T) {\n"
                "\t_ = billing.ParseStatus(999, nil)\n"
                "}\n"
            ),
        },
    )

    before_snap = _snapshot_checkout_and_index(repo)
    admitted = runner.begin_review_run(branch="feature", provider="claude")
    assert admitted["status"] == "success", admitted

    precheck = runner.run_review_mutation_precheck(
        branch="feature", per_function_limit=8, max_mutations=12
    )
    assert _snapshot_checkout_and_index(repo) == before_snap
    assert precheck["status"] == "survived", precheck

    report = json.loads((repo / ".map/feature" / precheck["artifact"]).read_text())
    # All four err/nil comparisons (lines 11, 14, 17, 20) MUST be excluded.
    mut_lines = {m["line"]: m for m in report["mutations"]}
    for forbidden_line in (11, 14, 17, 20):
        assert forbidden_line not in mut_lines or mut_lines[forbidden_line]["kind"] != "equality", mut_lines

    # Non-err equality on line 23 (`code == 200`) MUST be included and survives because TestParseStatusSmoke ignores return value.
    assert any(
        m["line"] == 23 and m["kind"] == "equality" and "== -> !=" in m["replacement"]
        for m in report["survivors"]
    ), report["mutations"]

    qual_det = [
        m
        for m in report["detections"]
        if m["path"] == "billing.go" and "Qualifies" in m["function"]
    ]
    assert qual_det, report["detections"]
    assert any("TestQualifies" in obs["test"] for obs in qual_det[0]["detected_by"])

    # Verify frozen resource delivery and Step A.3 ledger.
    ledger = _complete_normal_review(admitted, branch="feature", delivery="file")
    assert ledger["mutation_precheck"]["status"] == "survived"
    assert ledger["mutation_precheck"]["survivors"] == report["survivors"]
    ledger_md = Path(".map/feature/review-verdict-ledger.md").read_text(encoding="utf-8")
    assert "SURVIVED" in ledger_md
    assert "DETECTED" in ledger_md


@pytest.mark.skipif(not PYTEST_AVAILABLE, reason="pytest executable unavailable")
def test_bounds_per_function_per_round_and_time_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "pytest.ini": "[pytest]\npythonpath = .\n",
            "rules.py": "def f1(a):\n    return False\n\ndef f2(b):\n    return False\n",
            "tests/test_rules.py": "from rules import f1, f2\n\ndef test_rules():\n    assert f1(0) is False and f2(0) is False\n",
        },
        feature_files={
            "rules.py": (
                "def f1(a, b, c, d):\n"
                "    if a >= 1 and b <= 2 and c == 3 and d != 4:\n"
                "        return True\n"
                "    return False\n\n"
                "def f2(x, y, z):\n"
                "    if x >= 10 and y == 20 and z != 30:\n"
                "        return True\n"
                "    return False\n"
            ),
            "tests/test_rules.py": (
                "from rules import f1, f2\n\n"
                "def test_rules():\n"
                "    assert f1(1, 2, 3, 5) is True\n"
                "    assert f1(0, 2, 3, 5) is False\n"
                "    assert f2(10, 20, 31) is True\n"
                "    assert f2(9, 20, 31) is False\n"
            ),
        },
    )

    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="fn-bound")
    assert admitted["status"] == "success"
    fn_res = runner.run_review_mutation_precheck(
        branch="feature", per_function_limit=2, max_mutations=10
    )
    fn_report = json.loads((repo / ".map/feature" / fn_res["artifact"]).read_text())
    by_fn: dict[str, int] = {}
    for mut in fn_report["mutations"]:
        by_fn[mut["function"]] = by_fn.get(mut["function"], 0) + 1
    assert all(count <= 2 for count in by_fn.values()), by_fn
    assert fn_report["truncated"]["by_function_limit"] > 0

    assert runner.abandon_review_round("fn-bound", reason="Next bound check", branch="feature")["status"] == "success"
    admitted2 = runner.begin_review_run(branch="feature", provider="claude", round_id="round-bound")
    assert admitted2["status"] == "success"
    round_res = runner.run_review_mutation_precheck(
        branch="feature", per_function_limit=4, max_mutations=2
    )
    round_report = json.loads((repo / ".map/feature" / round_res["artifact"]).read_text())
    assert len(round_report["mutations"]) == 2
    assert round_report["truncated"]["by_round_limit"] >= 1


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_per_function_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "go.mod": "module example.test/bounds\n\ngo 1.20\n",
            "bounds.go": "package bounds\n\nfunc Many(a int) bool {\n\treturn false\n}\n",
            "bounds_test.go": 'package bounds\nimport "testing"\nfunc TestMany(t *testing.T) { if Many(0) { t.Fail() } }\n',
        },
        feature_files={
            "bounds.go": (
                "package bounds\n\n"
                "func Many(a, b, c, d int) bool {\n"
                "\tif a >= 1 && b <= 2 && c == 3 && d != 4 {\n"
                "\t\treturn true\n"
                "\t}\n"
                "\treturn false\n"
                "}\n"
            ),
            "bounds_test.go": (
                'package bounds\n\nimport "testing"\n\n'
                "func TestMany(t *testing.T) {\n"
                '\tif !Many(1, 2, 3, 5) { t.Fatal("want true") }\n'
                "}\n"
            ),
        },
    )
    admitted = runner.begin_review_run(branch="feature", provider="claude")
    assert admitted["status"] == "success"
    res = runner.run_review_mutation_precheck(
        branch="feature", per_function_limit=2, max_mutations=10
    )
    report = json.loads((repo / ".map/feature" / res["artifact"]).read_text())
    assert len(report["mutations"]) == 2
    assert report["truncated"]["by_function_limit"] > 0


@pytest.mark.parametrize("expire_after", [None, 1, 3])
def test_baseline_copy_failure_before_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expire_after: int | None
) -> None:
    from types import SimpleNamespace

    seed = tmp_path / "seed"
    seed.mkdir()
    for i in range(3):
        (seed / f"mod{i}.py").touch()
    attempts = 0

    def fail_copy(source: str, dest: str) -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError(13, "access denied", source)

    runtime = map_review_mutation_precheck.mutation_check
    # After the final file only copytree's aggregate error can reveal expiry.
    clock = SimpleNamespace(monotonic=lambda: 10.0 if attempts == expire_after else 0.0)
    monkeypatch.setattr(runtime, "time", clock)
    monkeypatch.setattr(runtime.shutil, "copy2", fail_copy)
    group: dict[str, Any] = {"runner": "python", "package": ".", "tests": ["test_mod.py::test_guard"]}
    stats = {"by_time_budget": 0}
    (rows,) = map_review_mutation_precheck._execute_group_trials(
        seed=seed, root=tmp_path, group=group,
        candidates=[{"path": "mod0.py", "line": 1, "before": ">", "after": ">=", "effect": "boundary"}],
        go_locations=None, py_exe=None, trial_timeout=5, deadline=10,
        next_id_fn=lambda: "MUT-001", trunc_stats=stats,
    )
    assert group["status"] == "inconclusive"
    assert rows[0]["outcome"] == "not_run"
    assert rows[0]["reason"] == group["reason"]
    assert list(tmp_path.iterdir()) == [seed]
    if expire_after is not None:
        assert attempts == expire_after
        assert stats["by_time_budget"] == 1
        assert group["reason"] == (
            "Round mutation precheck time budget exhausted during baseline"
            "; earlier copy failure: PermissionError (errno 13)"
        )
    else:
        assert attempts == 3
        assert stats["by_time_budget"] == 0
        assert group["reason"].startswith("Baseline execution failed:")
        assert "access denied" in group["reason"]


def test_baseline_copy_stops_at_first_expired_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    seed = tmp_path / "seed"
    nested = seed / "pkg"
    nested.mkdir(parents=True)
    for i in range(6):
        (nested / f"mod{i}.py").touch()
    expired_checks = 0

    def monotonic() -> float:
        nonlocal expired_checks
        if any(tmp_path.glob("*/repo/pkg/*.py")):
            expired_checks += 1
            return 10.0
        return 0.0

    precheck = map_review_mutation_precheck
    monkeypatch.setattr(precheck.mutation_check, "time", SimpleNamespace(monotonic=monotonic))
    group: dict[str, Any] = {"runner": "python", "package": ".", "tests": ["test_mod.py::test_guard"]}
    stats = {"by_time_budget": 0}
    trials = precheck._execute_group_trials(
        seed=seed, root=tmp_path, group=group,
        candidates=[
            {"path": "pkg/mod0.py", "line": line, "before": ">", "after": ">=", "effect": "boundary"}
            for line in (1, 2)
        ],
        go_locations=None, py_exe=None, trial_timeout=5, deadline=10,
        next_id_fn=iter(("MUT-001", "MUT-002")).__next__, trunc_stats=stats,
    )
    (rows,) = trials
    assert stats["by_time_budget"] == 1
    assert expired_checks == 1
    assert group["status"] == "inconclusive"
    assert group["reason"] == "Round mutation precheck time budget exhausted during baseline"
    assert [row["outcome"] for row in rows] == ["not_run", "not_run"]
    assert all(row["reason"] == group["reason"] for row in rows)
    assert list(tmp_path.iterdir()) == [seed]


@pytest.mark.skipif(not PYTEST_AVAILABLE, reason="pytest executable unavailable")
def test_round_time_budget_and_trial_timeout_are_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "pytest.ini": "[pytest]\npythonpath = .\n",
            "slowmod.py": "def guard(x, y, z):\n    return False\n",
            "tests/test_slowmod.py": (
                "from slowmod import guard\n\n"
                "def test_guard():\n"
                "    assert guard(10, 10, 10) is False\n"
            ),
        },
        feature_files={
            "slowmod.py": (
                "def guard(x, y, z):\n"
                "    return x >= 10 and y >= 10 and z >= 10\n"
            ),
            "tests/test_slowmod.py": (
                "import time\n"
                "from slowmod import guard\n\n"
                "def test_guard():\n"
                "    if not guard(10, 10, 10):\n"
                "        time.sleep(120)\n"
                "        assert False\n"
            ),
        },
    )
    before_snap = _snapshot_checkout_and_index(repo)
    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="trial-timeout")
    assert admitted["status"] == "success"
    res = runner.run_review_mutation_precheck(
        branch="feature", max_mutations=1, trial_timeout=6.0, round_budget=45.0
    )
    assert _snapshot_checkout_and_index(repo) == before_snap
    assert res["status"] == "inconclusive", res
    report = json.loads((repo / ".map/feature" / res["artifact"]).read_text())
    assert all(m["outcome"] != "detected" for m in report["mutations"])
    assert any(m["outcome"] == "inconclusive" for m in report["mutations"])

    # Tight round_budget expires during trial 2 -> by_time_budget >= 1 & remaining mutant not_run.
    assert runner.abandon_review_round("trial-timeout", reason="Test round budget", branch="feature")["status"] == "success"
    admitted2 = runner.begin_review_run(branch="feature", provider="claude", round_id="round-budget")
    assert admitted2["status"] == "success"
    budget_res = runner.run_review_mutation_precheck(
        branch="feature", max_mutations=3, trial_timeout=5.0, round_budget=7.0
    )
    assert budget_res["status"] == "inconclusive", budget_res
    budget_report = json.loads((repo / ".map/feature" / budget_res["artifact"]).read_text())
    assert budget_report["truncated"]["by_time_budget"] >= 1, budget_report
    assert any(m["outcome"] == "not_run" for m in budget_report["mutations"]), budget_report
    assert all(m["outcome"] != "detected" for m in budget_report["mutations"])


@pytest.mark.parametrize(
    "case",
    [
        "python_syntax_error",
        "missing_pytest",
        "no_matching_tests",
        "no_eligible_mutations",
        pytest.param("go_compile_error", marks=pytest.mark.skipif(not GO_AVAILABLE, reason="Go unavailable")),
        "missing_go",
    ],
)
def test_non_blocking_failures_preserve_checkout_and_allow_proceed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "python_syntax_error":
        base = {"app.py": "def check(x):\n    return x >= 1\n", "tests/test_app.py": "from app import check\ndef test_ok(): assert check(1)\n"}
        feat = {"app.py": "def check(x):\n    if x >= 1:\n        return (:\n"}
        expected_status = "inconclusive"
    elif case == "missing_pytest":
        base = {"app.py": "def check(x):\n    return False\n", "tests/test_app.py": "from app import check\ndef test_ok(): assert check(1) is False\n"}
        feat = {"app.py": "def check(x):\n    return x >= 1\n"}
        expected_status = "inconclusive"
        monkeypatch.setenv("PATH", _bin_dir_without(tmp_path, {"pytest"}))
    elif case == "no_matching_tests":
        base = {"lonely.py": "def check(x):\n    return False\n"}
        feat = {"lonely.py": "def check(x):\n    return x >= 1\n"}
        expected_status = "not_applicable"
    elif case == "no_eligible_mutations":
        base = {"notes.py": "LABEL = 'a'\n", "tests/test_notes.py": "from notes import LABEL\ndef test_label(): assert LABEL\n"}
        feat = {"notes.py": "# clarified comment only\nLABEL = 'b'\n"}
        expected_status = "not_applicable"
    elif case == "go_compile_error":
        base = {
            "go.mod": "module example.test/broken\n\ngo 1.20\n",
            "broken.go": "package broken\n\nfunc Ok(x int) bool { return false }\n",
            "broken_test.go": 'package broken\nimport "testing"\nfunc TestOk(t *testing.T) {}\n',
        }
        feat = {
            "broken.go": 'package broken\n\nfunc Ok(x int) bool {\n\tif x >= 1 {\n\t\treturn 123\n\t}\n\treturn false\n}\n'
        }
        expected_status = "inconclusive"
    else:  # missing_go
        base = {
            "go.mod": "module example.test/nogo\n\ngo 1.20\n",
            "svc.go": "package svc\n\nfunc Ok(x int) bool { return false }\n",
            "svc_test.go": 'package svc\nimport "testing"\nfunc TestOk(t *testing.T) {}\n',
        }
        feat = {"svc.go": "package svc\n\nfunc Ok(x int) bool { return x >= 1 }\n"}
        expected_status = "inconclusive"
        monkeypatch.setenv("PATH", _bin_dir_without(tmp_path, {"go"}))

    base["README.md"] = "base readme\n"
    repo = _init_repo(tmp_path, monkeypatch, base, feat)
    # Keep dirty tracked edit and untracked file outside prod files to verify zero mutation.
    (repo / "README.md").write_text("dirty note\n", encoding="utf-8")
    (repo / "untracked_notes.txt").write_text("untracked\n", encoding="utf-8")

    before_snap = _snapshot_checkout_and_index(repo)
    admitted = runner.begin_review_run(branch="feature", provider="claude")
    assert admitted["status"] == "success", admitted

    precheck = runner.run_review_mutation_precheck(branch="feature")
    assert _snapshot_checkout_and_index(repo) == before_snap
    assert precheck["status"] == expected_status, precheck

    report = json.loads((repo / ".map/feature" / precheck["artifact"]).read_text())
    assert all(m.get("outcome") != "detected" for m in report.get("mutations", []))

    # Normal review continues cleanly and computes PROCEED despite non_applicable / inconclusive.
    ledger = _complete_normal_review(admitted, branch="feature", delivery="chunk")
    assert ledger["status"] == "success", ledger
    assert ledger["computed_verdict"] == "PROCEED", ledger
    assert ledger["mutation_precheck"]["status"] == expected_status
    assert _snapshot_checkout_and_index(repo) == before_snap


@pytest.mark.skipif(not PYTEST_AVAILABLE, reason="pytest executable unavailable")
def test_idempotent_reuse_tamper_detection_and_blind_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(
        tmp_path,
        monkeypatch,
        base_files={
            "pytest.ini": "[pytest]\npythonpath = .\n",
            "calc.py": "def positive(n):\n    return False\n",
            "tests/test_calc.py": "from calc import positive\ndef test_pos(): assert positive(0) is False\n",
        },
        feature_files={
            "calc.py": "def positive(n):\n    return n >= 1\n",
            "tests/test_calc.py": "from calc import positive\ndef test_pos(): assert positive(1) is True\n",
        },
    )

    admitted = runner.begin_review_run(
        branch="feature", provider="claude", review_mode="adversarial", round_id="adv-round"
    )
    assert admitted["status"] == "success", admitted
    first = runner.run_review_mutation_precheck(branch="feature")
    second = runner.run_review_mutation_precheck(branch="feature")
    assert first["reused"] is False
    assert second["reused"] is True
    assert second["sha256"] == first["sha256"]

    # Blind adversarial reviewer (diff_only) MUST NOT receive or lazily fetch mutation_report.
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_adversarial_review_prompts(branch="feature")
    assert built["status"] == "success", built
    blind_entry = built["prompts"]["blind"]
    blind_state = runner.bind_review_context(
        "blind",
        blind_entry["context_transport"]["context_id"],
        "agent-blind",
        "adv-round",
        branch="feature",
    )
    remaining_ids = {item["resource_id"] for item in blind_state["remaining"]}
    assert "mutation_report" not in remaining_ids
    denied = runner.serve_review_context(
        "blind",
        json.dumps(
            {
                "type": "context_request",
                "context_id": blind_state["context_id"],
                "resource_id": "mutation_report",
                "offset": 0,
            }
        ),
        "adv-round",
        branch="feature",
        session_id=blind_state["session_id"],
        agent_id=blind_state["agent_id"],
    )
    assert denied["status"] == "error", denied
    assert denied.get("reason") == "not_permitted", denied

    # Tampering with frozen artifact fails integrity verification and downgrades ledger entry.
    artifact = repo / ".map/feature" / first["artifact"]
    artifact.write_text('{"status": "detected", "mutations": []}\n', encoding="utf-8")
    tampered = runner.run_review_mutation_precheck(branch="feature")
    assert tampered["status"] == "error"
    tampered_ledger = runner.write_review_verdict_ledger(
        current_run=True, round_id="adv-round", branch="feature"
    )
    assert tampered_ledger["mutation_precheck"]["status"] == "inconclusive"


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_skipped_baseline_reports_test_name_and_skipped_status(tmp_path: Path) -> None:
    from time import monotonic

    seed = tmp_path.resolve() / "seed"
    pkg = seed / "p"
    pkg.mkdir(parents=True)
    (pkg / "go.mod").write_text("module example.org/p\n\ngo 1.22\n")
    (pkg / "p.go").write_text("package p\nfunc ok(i int) bool { return i > 0 }\n")
    (pkg / "p_test.go").write_text(
        "package p\n"
        'import "testing"\n'
        'func TestOK(t *testing.T) { if !ok(1) { t.Fatal("expected true") } }\n'
        'func TestSkip(t *testing.T) { t.Skip("optional") }\n'
    )
    tests = ["p/p_test.go::TestOK", "p/p_test.go::TestSkip"]
    locations = {test: {} for test in tests}
    group: dict[str, Any] = {"runner": "go", "package": "p", "tests": tests}
    cases = [{
        "path": "p/p.go",
        "line": 2,
        "before": "func ok(i int) bool { return i > 0 }",
        "after": "func ok(i int) bool { return i >= 0 }",
        "effect": "include zero",
    }]
    (rows,) = map_review_mutation_precheck._execute_group_trials(
        seed=seed,
        root=seed,
        group=group,
        candidates=cases,
        go_locations=locations,
        py_exe=None,
        trial_timeout=60,
        deadline=monotonic() + 90,
        next_id_fn=lambda: "MUT-001",
        trunc_stats={"by_time_budget": 0},
    )
    assert group["status"] == "inconclusive"
    assert rows[0]["outcome"] == "not_run"
    assert group["reason"] == "Baseline tests did not pass cleanly: p/p_test.go::TestSkip: skipped"
    assert rows[0]["reason"] == group["reason"]
    assert "failed or timed out" not in group["reason"]


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_skipped_mutant_trial_reports_test_name_and_skipped_status(tmp_path: Path) -> None:
    from time import monotonic

    seed = tmp_path.resolve() / "seed"
    pkg = seed / "p"
    pkg.mkdir(parents=True)
    (pkg / "go.mod").write_text("module example.org/p\n\ngo 1.22\n")
    (pkg / "p.go").write_text("package p\nfunc ok(i int) bool { return i > 0 }\n")
    (pkg / "p_test.go").write_text(
        "package p\n"
        'import "testing"\n'
        'func TestGuard(t *testing.T) { if ok(0) { t.Skip("skipped on mutant") } }\n'
    )
    tests = ["p/p_test.go::TestGuard"]
    locations = {test: {} for test in tests}
    group: dict[str, Any] = {"runner": "go", "package": "p", "tests": tests}
    cases = [{
        "path": "p/p.go",
        "line": 2,
        "before": "func ok(i int) bool { return i > 0 }",
        "after": "func ok(i int) bool { return i >= 0 }",
        "effect": "include zero",
    }]
    (rows,) = map_review_mutation_precheck._execute_group_trials(
        seed=seed,
        root=seed,
        group=group,
        candidates=cases,
        go_locations=locations,
        py_exe=None,
        trial_timeout=60,
        deadline=monotonic() + 90,
        next_id_fn=lambda: "MUT-001",
        trunc_stats={"by_time_budget": 0},
    )
    assert rows[0]["outcome"] == "inconclusive"
    assert rows[0]["reason"] == "p/p_test.go::TestGuard: skipped"


def test_short_diagnostic_item_status_precedence_and_truncation() -> None:
    diag = map_review_mutation_precheck._short_diagnostic

    # Exit 0 success prefers non-passed items (sorted) over raw stdout.
    run_ok_skip = {
        "execution": "success",
        "exit_code": 0,
        "items": {
            "p/b_test.go::TestB": "skipped",
            "p/a_test.go::TestA": "skipped",
            "p/c_test.go::TestC": "passed",
        },
        "stdout": '{"Action":"pass"}\n',
    }
    assert diag(run_ok_skip, "default") == "p/a_test.go::TestA: skipped, p/b_test.go::TestB: skipped"

    # Many long skipped test names truncate cleanly at <= 240 chars with (+N more).
    many = {f"pkg/sub/test_module_{i:02d}_long_name_test.go::TestSkip{i:02d}": "skipped" for i in range(12)}
    truncated = diag({"execution": "success", "exit_code": 0, "items": many}, "default")
    assert len(truncated) <= 240
    assert re.search(r"\(\+\d+ more\)$", truncated)
    assert "TestSkip00: skipped" in truncated

    # Timeout without message/stderr keeps default instead of items.
    assert diag(
        {"execution": "timeout", "exit_code": None, "items": {"p/t_test.go::TestX": "skipped"}},
        "default",
    ) == "default"

    # Non-zero exit prefers stderr when present, otherwise falls back to non-passed items.
    assert diag(
        {
            "execution": "success",
            "exit_code": 1,
            "items": {"p/t_test.go::TestX": "failed"},
            "stderr": "first line\nboom detail\n",
        },
        "default",
    ) == "boom detail"
    assert diag(
        {"execution": "success", "exit_code": 1, "items": {"p/t_test.go::TestX": "failed"}},
        "default",
    ) == "p/t_test.go::TestX: failed"

    # message, problems, and assertions still win over items.
    assert diag(
        {
            "execution": "success",
            "exit_code": 0,
            "message": "explicit message",
            "problems": [["p/t_test.go::TestX", "selection", "incomplete"]],
            "assertions": [["p/t_test.go::TestX", 10, "assertion failed"]],
            "items": {"p/t_test.go::TestX": "skipped"},
        },
        "default",
    ) == "explicit message"
    assert diag(
        {
            "execution": "success",
            "exit_code": 0,
            "problems": [["p/t_test.go::TestX", "selection", "incomplete"]],
            "assertions": [["p/t_test.go::TestX", 10, "assertion failed"]],
            "items": {"p/t_test.go::TestX": "skipped"},
        },
        "default",
    ) == "p/t_test.go::TestX: selection: incomplete"
    assert diag(
        {
            "execution": "success",
            "exit_code": 0,
            "assertions": [["p/t_test.go::TestX", 10, "assertion failed"]],
            "items": {"p/t_test.go::TestX": "skipped"},
        },
        "default",
    ) == "p/t_test.go::TestX: 10: assertion failed"
