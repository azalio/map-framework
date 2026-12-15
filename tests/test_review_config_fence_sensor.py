"""Tests for deterministic Chesterton's fence and verification-config weakening sensor (#791)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_review_changed_scope import read_resource, shard_manifest
from tests.test_review_trusted_policy import SCRIPTS, git, runner

sys.path.insert(0, str(SCRIPTS))
import map_review_config_fence_sensor as sensor  # type: ignore[import-not-found]


def _init_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_files: dict[str, str], *, strict_gates: bool = False) -> Path:
    monkeypatch.chdir(tmp_path)
    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    Path(".gitignore").write_text(".map/\n", encoding="utf-8")
    Path("REVIEW.md").write_text("Root policy: keep checks intact.\n", encoding="utf-8")
    if strict_gates:
        cfg = Path(".map/config.yaml")
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("review:\n  security_gates: strict\n", encoding="utf-8")
    for rel, content in initial_files.items():
        path = Path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git("add", "-f", ".gitignore", "REVIEW.md", *initial_files.keys(), *([".map/config.yaml"] if strict_gates else []))
    git("commit", "-m", "initial base")
    git("checkout", "-b", "feature")
    return tmp_path


def _admit_bundle_and_prompts(
    branch: str = "feature",
    *,
    base_ref: str | None = "main",
    review_mode: str = "normal",
    scheduled_reviewers: list[str] | None = None,
    arguments: str = "",
) -> tuple[dict, dict, dict]:
    kwargs: dict = {"branch": branch, "round_id": "r1", "provider": "claude", "review_mode": review_mode}
    if base_ref is not None:
        kwargs["base_ref"] = base_ref
    if scheduled_reviewers is not None:
        kwargs["scheduled_reviewers"] = scheduled_reviewers
    if arguments:
        kwargs["arguments"] = arguments
    admitted = runner.begin_review_run(**kwargs)
    assert admitted["status"] == "success", admitted
    bundle_res = runner.create_review_bundle(branch=branch)
    assert bundle_res["status"] == "success", bundle_res
    bundle = json.loads(Path(bundle_res["bundle_path_json"]).read_text(encoding="utf-8"))
    if review_mode == "adversarial":
        prompts = runner.build_adversarial_review_prompts(branch=branch, reviewers=admitted["scheduled_reviewers"])
    else:
        prompts = runner.build_review_prompts(branch=branch)
    assert prompts["status"] == "success", prompts
    return admitted, bundle, prompts["prompts"]


def _read_signals_resource(branch: str, entry: dict) -> dict | None:
    manifest = shard_manifest(entry)
    meta = manifest["resources"].get("config_fence_signals")
    if meta is None:
        return None
    assert meta.get("required", True) is True
    return json.loads(read_resource(Path(".map") / branch, entry, "config_fence_signals"))


# ---------------------------------------------------------------------------
# 1. Chesterton's fence comment stripping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("marker", ["SAFETY", "WORKAROUND", "INVARIANT", "HACK"])
def test_python_stripped_fence_above_unchanged_function_emits_signal_to_monitor_and_maintainer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    base_code = (
        f"# {marker}: keep lock acquisition ordered before cache read to avoid deadlock.\n"
        "def compute(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        total += item\n"
        "    return total\n"
    )
    _init_repo(tmp_path, monkeypatch, {"pkg/core.py": base_code})
    # Remove warning comment and reformat whitespace inside the function body without changing AST.
    Path("pkg/core.py").write_text(
        "def compute(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        total += item\n\n"
        "    return total\n",
        encoding="utf-8",
    )
    git("commit", "-am", f"strip {marker} comment")

    _, bundle, prompts = _admit_bundle_and_prompts()
    signals = bundle.get("sensor_signals")
    assert signals is not None
    fences = signals["chestertons_fence_stripped"]
    assert len(fences) == 1
    assert fences[0]["signal"] == "chestertons_fence_stripped"
    assert fences[0]["path"] == "pkg/core.py"
    assert fences[0]["line"] == 1
    assert fences[0]["location"] == "pkg/core.py:1"
    assert fences[0]["marker"] == marker
    assert marker in fences[0]["warning_text"]

    for role in ("monitor", "maintainer"):
        delivered = _read_signals_resource("feature", prompts[role])
        assert delivered is not None
        assert delivered["chestertons_fence_stripped"] == fences
        assert "config_fence_signals" in prompts[role]["prompt"]

    for role in ("predictor", "user_experience"):
        assert _read_signals_resource("feature", prompts[role]) is None


def test_python_decorated_function_and_inline_block_and_worktree_uncommitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_code = (
        "@staticmethod\n"
        "# SAFETY: keep explicit timeout so worker does not hang forever.\n"
        "def run_job(flag):\n"
        "    if flag:\n"
        "        # WORKAROUND: skip fast-path on legacy kernels.\n"
        "        return 1\n"
        "    return 0\n"
    )
    _init_repo(tmp_path, monkeypatch, {"pkg/worker.py": base_code})
    # Leave change uncommitted in working tree!
    Path("pkg/worker.py").write_text(
        "@staticmethod\n"
        "def run_job(flag):\n"
        "    if flag:\n"
        "        return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    _, bundle, prompts = _admit_bundle_and_prompts()
    fences = bundle["sensor_signals"]["chestertons_fence_stripped"]
    assert [(f["marker"], f["location"]) for f in fences] == [
        ("SAFETY", "pkg/worker.py:2"),
        ("WORKAROUND", "pkg/worker.py:4"),
    ]
    assert _read_signals_resource("feature", prompts["monitor"]) is not None
    assert _read_signals_resource("feature", prompts["maintainer"]) is not None


def test_python_rewritten_or_deleted_function_emits_no_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_code = (
        "# SAFETY: legacy retry loop depends on zero delay.\n"
        "def legacy_retry(x):\n"
        "    return x + 1\n\n"
        "# WORKAROUND: handle old API quirk.\n"
        "def obsolete_helper():\n"
        "    return 42\n"
    )
    _init_repo(tmp_path, monkeypatch, {"pkg/core.py": base_code})
    Path("pkg/core.py").write_text(
        "def legacy_retry(x):\n"
        "    return x + 2\n",
        encoding="utf-8",
    )
    git("commit", "-am", "rewrite one function and delete the other")

    _, bundle, prompts = _admit_bundle_and_prompts()
    assert "sensor_signals" not in bundle
    for role in prompts:
        assert _read_signals_resource("feature", prompts[role]) is None


def test_python_reworded_comment_keeping_marker_or_test_file_or_strings_emit_no_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        {
            "pkg/core.py": (
                'SAFETY_LIMIT = 10\n'
                'MSG = "# WORKAROUND: string literal only"\n'
                "# SAFETY: original explanation.\n"
                "def guarded():\n"
                "    return SAFETY_LIMIT\n"
            ),
            "tests/test_core.py": (
                "# SAFETY: test fixture comment.\n"
                "def test_ok():\n"
                "    assert True\n"
            ),
        },
    )
    Path("pkg/core.py").write_text(
        'SAFETY_LIMIT = 10\n'
        'MSG = "changed literal"\n'
        "# SAFETY: clarified explanation.\n"
        "def guarded():\n"
        "    return SAFETY_LIMIT\n",
        encoding="utf-8",
    )
    Path("tests/test_core.py").write_text(
        "def test_ok():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    git("commit", "-am", "keep marker in prod and drop marker in test")

    _, bundle, _ = _admit_bundle_and_prompts()
    assert "sensor_signals" not in bundle


def test_go_and_ts_and_shell_stripped_fences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        {
            "internal/store.go": (
                "package internal\n\n"
                "// SAFETY: caller holds mu across ReadValue.\n"
                "func ReadValue(x int) int {\n"
                "\treturn x + 1\n"
                "}\n\n"
                "// HACK: mutated func below should NOT fire.\n"
                "func Mutated(x int) int {\n"
                "\treturn x + 2\n"
                "}\n"
            ),
            "web/client.ts": (
                "// INVARIANT: keep token header normalized.\n"
                "export function header(x: string) {\n"
                "  return x.trim();\n"
                "}\n"
            ),
            "scripts/run.sh": (
                "# WORKAROUND: bash 3 compat.\n"
                "echo hello\n"
            ),
        },
    )
    Path("internal/store.go").write_text(
        "package internal\n\n"
        "func ReadValue(x int) int {\n"
        "\treturn x + 1\n"
        "}\n\n"
        "func Mutated(x int) int {\n"
        "\treturn x + 99\n"
        "}\n",
        encoding="utf-8",
    )
    Path("web/client.ts").write_text(
        "export function header(x: string) {\n"
        "  return x.trim();\n"
        "}\n",
        encoding="utf-8",
    )
    Path("scripts/run.sh").write_text("echo hello\n", encoding="utf-8")
    git("commit", "-am", "strip non-python fences")

    _, bundle, prompts = _admit_bundle_and_prompts()
    fences = bundle["sensor_signals"]["chestertons_fence_stripped"]
    assert {(f["path"], f["marker"], f["line"]) for f in fences} == {
        ("internal/store.go", "SAFETY", 3),
        ("scripts/run.sh", "WORKAROUND", 1),
        ("web/client.ts", "INVARIANT", 1),
    }
    delivered = _read_signals_resource("feature", prompts["maintainer"])
    assert delivered is not None and len(delivered["chestertons_fence_stripped"]) == 3


def test_blind_and_strict_security_do_not_receive_chestertons_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        {
            "pkg/core.py": "# INVARIANT: preserve ordering.\ndef keep():\n    return 1\n",
            "pyproject.toml": "[tool.ruff]\nignore = []\n",
        },
        strict_gates=True,
    )
    Path("pkg/core.py").write_text("def keep():\n    return 1\n", encoding="utf-8")
    Path("pyproject.toml").write_text('[tool.ruff]\nignore = ["E501"]\n', encoding="utf-8")
    git("commit", "-am", "strip invariant and weaken ruff")

    admitted, bundle, prompts = _admit_bundle_and_prompts()
    assert "security" in admitted["scheduled_reviewers"]
    assert bundle["sensor_signals"]["chestertons_fence_stripped"]
    assert bundle["sensor_signals"]["config_weakenings"]

    sec_signals = _read_signals_resource("feature", prompts["security"])
    assert sec_signals is not None
    assert "chestertons_fence_stripped" not in sec_signals
    assert len(sec_signals["config_weakenings"]) == 1

    # Also verify adversarial blind reviewer gets NO config_fence_signals resource
    adv = runner.build_adversarial_review_prompts(
        branch="feature", reviewers=["blind", "acceptance", "user_experience", "maintainer", "security"]
    )
    assert adv["status"] == "success", adv
    assert _read_signals_resource("feature", adv["prompts"]["blind"]) is None
    assert _read_signals_resource("feature", adv["prompts"]["acceptance"]) is None
    assert _read_signals_resource("feature", adv["prompts"]["user_experience"]) is None
    assert _read_signals_resource("feature", adv["prompts"]["maintainer"]) is not None
    adv_sec = _read_signals_resource("feature", adv["prompts"]["security"])
    assert adv_sec is not None and "chestertons_fence_stripped" not in adv_sec


# ---------------------------------------------------------------------------
# 2. Verification config weakening vs tightening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename,base_content,weak_content,expected_setting",
    [
        (
            "pyproject.toml",
            '[tool.ruff]\nignore = ["F401"]\n',
            '[tool.ruff]\nignore = ["F401", "E501"]\n',
            "ruff.ignore",
        ),
        (
            "pyproject.toml",
            "[tool.coverage.report]\nfail_under = 85\n",
            "[tool.coverage.report]\nfail_under = 70\n",
            "coverage.report.fail_under",
        ),
        (
            "pyproject.toml",
            "[tool.mypy]\nstrict = true\n",
            "[tool.mypy]\nstrict = false\n",
            "mypy.strict",
        ),
        (
            "ruff.toml",
            '[lint]\nexclude = ["vendor"]\n',
            '[lint]\nexclude = ["vendor", "src/legacy.py"]\n',
            "ruff.exclude",
        ),
        (
            ".golangci.yml",
            "linters:\n  disable:\n    - dupl\nlinters-settings:\n  gocyclo:\n    min-complexity: 15\n",
            "linters:\n  disable:\n    - dupl\n    - errcheck\nlinters-settings:\n  gocyclo:\n    min-complexity: 25\n",
            "linters.disable",
        ),
        (
            "tsconfig.json",
            '// JSONC comment\n{\n  "compilerOptions": {\n    "strict": true,\n  }\n}\n',
            '{\n  "compilerOptions": {\n    "strict": true,\n    "noImplicitAny": false\n  },\n  "exclude": ["dist"]\n}\n',
            "compilerOptions.noImplicitAny",
        ),
        (
            "mypy.ini",
            "[mypy]\nstrict = True\ndisallow_untyped_defs = True\n",
            "[mypy]\nstrict = True\ndisallow_untyped_defs = False\n",
            "mypy.disallow_untyped_defs",
        ),
        (
            "pyrightconfig.json",
            '{"typeCheckingMode": "strict", "reportMissingImports": "error"}\n',
            '{"typeCheckingMode": "basic", "reportMissingImports": "none"}\n',
            "pyright.typeCheckingMode",
        ),
        (
            "pytest.ini",
            "[pytest]\naddopts = --strict-markers --cov-fail-under=80\n",
            "[pytest]\naddopts = --cov-fail-under=60\n",
            "pytest.addopts.--cov-fail-under",
        ),
        (
            ".eslintrc.json",
            '{"rules": {"no-eval": "error"}, "ignorePatterns": ["build/**"]}\n',
            '{"rules": {"no-eval": "off"}, "ignorePatterns": ["build/**", "src/legacy.js"]}\n',
            "eslint.ignorePatterns",
        ),
        (
            "eslint.config.mjs",
            'export default [{ ignores: ["dist/"], rules: { "no-unused-vars": "error" } }];\n',
            'export default [{ ignores: ["dist/", "src/"], rules: { "no-unused-vars": "off" } }];\n',
            "eslint.ignorePatterns",
        ),
        (
            ".pre-commit-config.yaml",
            "repos:\n  - repo: https://github.com/astral-sh/ruff-pre-commit\n    hooks:\n      - id: ruff\n      - id: ruff-format\n",
            "repos:\n  - repo: https://github.com/astral-sh/ruff-pre-commit\n    hooks:\n      - id: ruff\n",
            "pre-commit.hook.ruff-format",
        ),
        (
            "Makefile",
            "check: lint test check-render\n\t@echo ok\nlint:\n\truff check src/\n",
            "check: lint test\n\t@echo ok\nlint:\n\truff check src/\n",
            "Makefile.check.prereqs",
        ),
        (
            ".github/workflows/ci.yml",
            "name: CI\non:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest --cov-fail-under=80\n",
            "name: CI\non:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n    continue-on-error: true\n    steps:\n      - run: pytest --cov-fail-under=50\n",
            "jobs.test.continue-on-error",
        ),
        (
            "pyproject.toml",
            '[tool.ruff.lint.per-file-ignores]\n"a.py" = ["E501"]\n',
            '[tool.ruff.lint.per-file-ignores]\n"a.py" = ["E501", "F401"]\n',
            "ruff.per-file-ignores[a.py]",
        ),
        (
            ".golangci.yml",
            "version: \"2\"\nlinters:\n  exclusions:\n    paths:\n      - mock\n",
            "version: \"2\"\nlinters:\n  exclusions:\n    paths:\n      - mock\n      - internal/legacy\n",
            "linters.exclusions.paths",
        ),
        (
            "Makefile",
            "lint:\n\truff check src/\n",
            "lint:\n\truff check src/ || true\n",
            "Makefile.lint.ignore_error",
        ),
        (
            ".github/workflows/ci.yml",
            "name: CI\non: [push, pull_request]\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n",
            "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n",
            "workflow.on.pull_request",
        ),
    ],
)
def test_config_weakening_elevates_shadow_risk_to_sensitive_and_delivers_base_to_current(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    base_content: str,
    weak_content: str,
    expected_setting: str,
) -> None:
    _init_repo(tmp_path, monkeypatch, {filename: base_content})
    Path(filename).write_text(weak_content, encoding="utf-8")
    git("commit", "-am", f"weaken {filename}")

    admitted, bundle, prompts = _admit_bundle_and_prompts()
    risk = admitted["target"]["shadow_risk"]
    assert risk["tier"] == "sensitive"
    assert risk["uncertain"] is False
    assert not any("Unknown or binary changed input" in r for r in risk["reasons"])
    assert any(item["setting"] == expected_setting for item in risk["config_weakenings"])
    assert "config_weakenings" in bundle["sensor_signals"]
    assert any(item["setting"] == expected_setting for item in bundle["sensor_signals"]["config_weakenings"])

    for role in ("monitor", "maintainer"):
        delivered = _read_signals_resource("feature", prompts[role])
        assert delivered is not None
        assert any(item["setting"] == expected_setting for item in delivered["config_weakenings"])

    # Cache hit parity must agree with fresh compute.
    assert runner._review_target({}) == runner._review_target_compute({})


@pytest.mark.parametrize(
    "filename,base_content,tight_content",
    [
        (
            "pyproject.toml",
            (
                '[tool.ruff]\nignore = ["E501", "F401"]\nexclude = ["legacy"]\n[tool.ruff.mccabe]\nmax-complexity = 15\n'
                '[tool.mypy]\nstrict = false\n[tool.coverage.report]\nfail_under = 75\n'
            ),
            (
                '[tool.ruff.lint]\nignore = ["F401"]\n[tool.ruff]\nexclude = []\n[tool.ruff.lint.mccabe]\nmax-complexity = 10\n'
                '[tool.mypy]\nstrict = true\n[tool.coverage.report]\nfail_under = 85\n'
            ),
        ),
        (
            "ruff.toml",
            '[lint]\nignore = ["E501", "B008"]\n',
            '[lint]\nignore = ["B008"]\n',
        ),
        (
            ".golangci.yml",
            "linters:\n  disable:\n    - errcheck\n    - dupl\nissues:\n  exclude:\n    - unused\n",
            "linters:\n  disable:\n    - dupl\n  enable:\n    - gosec\nissues:\n  exclude: []\n",
        ),
        (
            "tsconfig.json",
            '{"compilerOptions": {"strict": false, "skipLibCheck": true}, "exclude": ["build", "legacy"]}\n',
            '{"compilerOptions": {"strict": true, "skipLibCheck": false}, "exclude": ["build"]}\n',
        ),
        (
            "Makefile",
            "check: lint test\n\t@echo ok\nlint:\n\truff check src/\n",
            "check: lint test check-render\n\t@echo ok\nlint:\n\truff check src/\n",
        ),
    ],
)
def test_config_tightening_and_neutral_migration_stay_standard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    base_content: str,
    tight_content: str,
) -> None:
    _init_repo(tmp_path, monkeypatch, {filename: base_content})
    Path(filename).write_text(tight_content, encoding="utf-8")
    git("commit", "-am", f"tighten {filename}")

    admitted, bundle, prompts = _admit_bundle_and_prompts()
    risk = admitted["target"]["shadow_risk"]
    assert risk["tier"] == "standard"
    assert risk["uncertain"] is False
    assert "config_weakenings" not in risk
    assert "sensor_signals" not in bundle
    for role in prompts:
        assert _read_signals_resource("feature", prompts[role]) is None


def test_config_weakening_and_fence_stripped_work_with_explicit_base_ref_and_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(
        tmp_path,
        monkeypatch,
        {
            "a.py": "# SAFETY: keep invariant.\ndef fn_a():\n    return 1\n",
            "b.py": "def fn_b():\n    return 2\n",
            "ruff.toml": '[lint]\nignore = ["E501"]\n',
        },
        strict_gates=True,
    )
    Path("a.py").write_text("def fn_a():\n    return 1\n", encoding="utf-8")
    Path("b.py").write_text("def fn_b():\n    return 3\n", encoding="utf-8")
    Path("ruff.toml").write_text('[lint]\nignore = ["E501", "B008"]\n', encoding="utf-8")
    git("commit", "-am", "weaken ruff and strip safety")

    admitted = runner.begin_review_run(branch="feature", round_id="s1", provider="claude", base_ref="main")
    assert admitted["status"] == "success"
    assert admitted["target"]["shadow_risk"]["tier"] == "sensitive"
    assert "security" in admitted["scheduled_reviewers"]
    assert runner.create_review_bundle(branch="feature")["status"] == "success"

    # Also verify standalone helper subprocess CLI parity when installed into .map/scripts
    installed = tmp_path / ".map/scripts"
    installed.mkdir(parents=True, exist_ok=True)
    for src in SCRIPTS.glob("*.py"):
        (installed / src.name).write_bytes(src.read_bytes())
    proc = subprocess.run(
        [
            sys.executable,
            str(installed / "map_step_runner.py"),
            "begin_review_run",
            "--branch",
            "feature",
            "--provider",
            "claude",
            "--base-ref",
            "main",
            "--round-id",
            "s1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["resumed"] is True
    assert sensor.is_verification_config_path(".github/workflows/ci.yml") is True


def test_uncommitted_working_tree_config_weakening_elevates_tier_to_sensitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path, monkeypatch, {"ruff.toml": '[lint]\nignore = ["E501"]\n'})
    Path("ruff.toml").write_text('[lint]\nignore = ["E501", "B008"]\n', encoding="utf-8")

    admitted, bundle, prompts = _admit_bundle_and_prompts()
    risk = admitted["target"]["shadow_risk"]
    assert risk["tier"] == "sensitive"
    assert risk["uncertain"] is False
    assert risk["config_weakenings"][0]["setting"] == "ruff.ignore"
    assert bundle["sensor_signals"]["config_weakenings"] == risk["config_weakenings"]
    assert _read_signals_resource("feature", prompts["monitor"]) is not None
    assert _read_signals_resource("feature", prompts["maintainer"]) is not None
