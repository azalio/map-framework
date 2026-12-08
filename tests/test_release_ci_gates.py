"""Execute installed release safety blocks without git/network side effects."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from mapify_cli import app

ROOT = Path(__file__).resolve().parents[1]
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
OLD_SHA = "c" * 40
GOOD_RUN = {"status": "completed", "conclusion": "success", "headSha": BASE_SHA}
HEADINGS = ("### Gate 11:", "### 4.1 Pre-Push")


@pytest.mark.parametrize("doc", ["RELEASING.md", ".github/ISSUE_TEMPLATE/release-checklist.md"])
def test_release_docs_follow_tag_triggered_automation(doc: str) -> None:
    """Maintainers verify the automated release, not race it with a manual create."""
    # BaseLoader preserves the GitHub Actions `on` key (SafeLoader treats it as bool).
    workflow = yaml.load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert workflow["on"]["push"]["tags"] == ["v*.*.*"]
    assert workflow["jobs"]["publish"]["needs"] == "ci"
    steps = workflow["jobs"]["publish"]["steps"]
    publish = next(i for i, step in enumerate(steps)
                   if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@"))
    release = next(i for i, step in enumerate(steps)
                   if step.get("uses", "").startswith("softprops/action-gh-release@"))
    assert publish < release
    assert steps[release]["with"]["body_path"] == "${{ steps.changelog.outputs.excerpt_file }}"

    text = (ROOT / doc).read_text(encoding="utf-8")
    assert not re.search(r"\bgh\s+release\s+create\b", text), (
        f"{doc} must not tell maintainers to manually create the automated GitHub Release"
    )
    assert "automatically creates the GitHub Release" in text
    assert "after PyPI publishing succeeds" in text
    assert "CHANGELOG.md" in text
    assert "gh release view" in text
    assert "gh run watch" in text


def bash_blocks(text: str, heading: str) -> list[str]:
    """Extract only bash fences in the named section, stopping at its next heading."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    blocks: list[str] = []
    current: list[str] | None = None
    for line in lines[start + 1 :]:
        if current is None:
            if re.match(r"^#{1,3} ", line):
                break
            if line == "```bash":
                current = []
        elif line == "```":
            blocks.append("\n".join(current))
            current = None
        else:
            current.append(line)
    assert blocks, f"no bash blocks under {heading}"
    return blocks


@pytest.fixture(scope="module", params=["claude", "codex"])
def installed_reference(request: pytest.FixtureRequest, tmp_path_factory) -> str:
    project = tmp_path_factory.mktemp(f"release_{request.param}")
    previous_cwd = Path.cwd()
    os.chdir(project)
    try:
        result = CliRunner().invoke(
            app,
            ["init", ".", "--provider", request.param, "--no-git", "--mcp", "none"],
        )
    finally:
        os.chdir(previous_cwd)
    assert result.exit_code == 0, result.output
    skill_root = ".claude/skills" if request.param == "claude" else ".agents/skills"
    reference = project / skill_root / "map-release/release-reference.md"
    return reference.read_text(encoding="utf-8")


# These executables refuse every unrecognised command; they never delegate to real git/gh.
FAKE_TOOLS = r'''
import json
import os
import sys
from pathlib import Path

name, args = Path(sys.argv[0]).name, sys.argv[1:]
case = json.loads(Path(os.environ["CASE_FILE"]).read_text())
with Path(os.environ["CALLS_FILE"]).open("a") as log:
    log.write(json.dumps([name, *args]) + "\n")
if name == "git":
    command = args[0]
    if command in ("fetch", "merge-base", "diff"):
        if case.get("git_failure") == command:
            print("simulated git failure", file=sys.stderr)
            sys.exit(9)
        print({"fetch": "", "merge-base": case["base"],
               "diff": case.get("files", "CHANGELOG.md\npyproject.toml\nsrc/mapify_cli/__init__.py")}[command])
    elif command == "branch":
        print("main")
    elif command == "rev-parse":
        print(case.get("tag_sha", case["head"]) if args[-1] != "HEAD" else case["head"])
    elif command == "rev-list":
        print(case.get("tag_sha", case["head"]))
    elif command == "tag":
        print("v1.2.0")
    elif command == "ls-remote":
        pass
    elif command == "push":
        print("fake push")
    else:
        sys.exit("unrecognised git command: " + repr(args))
elif name == "gh":
    if args[:2] == ["run", "list"]:
        if "--commit" in args:
            sha = args[args.index("--commit") + 1]
            if "release.yml" in args or "--workflow=release.yml" in args:
                payload = case.get("release_run", {"databaseId": 77, "status": "completed",
                              "conclusion": "success", "headSha": case["head"]})
            else:
                payload = case["run"] if sha == case["base"] else None
        else:
            if "release.yml" in args or "--workflow=release.yml" in args:
                run = case.get("release_run", {"databaseId": 77, "status": "completed",
                    "conclusion": "success", "headSha": case["head"],
                    "headBranch": "v1.2.0", "event": "push"})
                payload = case.get("release_runs", [] if run is None else [run])
            else:
                payload = {"databaseId": 1, "status": "completed", "conclusion": "success",
                           "headSha": case["old"], "headBranch": "main"}
        if case.get("raw") is not None:
            print(case["raw"])
        else:
            selected = "--jq" in args and args[args.index("--jq") + 1] == ".[0]"
            print(json.dumps(payload if selected or isinstance(payload, list)
                             else ([] if payload is None else [payload])))
        sys.exit(case.get("gh_exit", 0))
    elif args[:2] == ["run", "watch"]:
        sys.exit(case.get("watch_exit", 0))
    elif args[:2] == ["run", "view"]:
        payload = case.get("release_final", {"status": "completed", "conclusion": "success",
                                             "headSha": case["head"]})
        print(case["raw_final"] if "raw_final" in case else json.dumps(payload))
        sys.exit(case.get("view_exit", 0))
    else:
        sys.exit("unrecognised gh command: " + repr(args))
else:
    sys.exit("unrecognised tool")
'''


def run_block(
    tmp_path: Path, block: str, overrides: dict | None = None, values: dict | None = None
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("git", "gh"):
        tool = bin_dir / name
        tool.write_text(f"#!{sys.executable}\n" + FAKE_TOOLS, encoding="utf-8")
        tool.chmod(0o755)
    jq = shutil.which("jq")
    assert jq is not None, "release safety tests require jq"
    if not (bin_dir / "jq").exists():
        (bin_dir / "jq").symlink_to(jq)
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bin_dir / "sleep").chmod(0o755)
    case = {"base": BASE_SHA, "head": HEAD_SHA, "old": OLD_SHA, "run": GOOD_RUN}
    case.update(overrides or {})
    case_file, calls_file = tmp_path / "case.json", tmp_path / "calls.jsonl"
    case_file.write_text(json.dumps(case), encoding="utf-8")
    package = tmp_path / "src/mapify_cli"
    package.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.0"\n', encoding="utf-8"
    )
    (package / "__init__.py").write_text('__version__ = "1.2.0"\n', encoding="utf-8")
    environment = {
        "PATH": f"{bin_dir}:{os.defpath}",
        "CASE_FILE": str(case_file),
        "CALLS_FILE": str(calls_file),
        **(values or {}),
    }
    result = subprocess.run(
        ["/bin/bash", "-c", block], cwd=tmp_path, env=environment,
        text=True, capture_output=True, check=False, timeout=60,
    )
    calls = (
        [json.loads(line) for line in calls_file.read_text().splitlines()]
        if calls_file.exists() else []
    )
    return result, calls


GATE7 = "### Gate 7:"

# Gate 7 must audit the project's exported requirements, so both tools are faked:
# `uv export` emits pinned requirements, `uvx pip-audit -r` records what it audits.
GATE7_TOOLS = r'''
import json
import os
import sys
from pathlib import Path

name, args = Path(sys.argv[0]).name, sys.argv[1:]
case = json.loads(Path(os.environ["CASE_FILE"]).read_text())
with Path(os.environ["CALLS_FILE"]).open("a") as log:
    log.write(json.dumps([name, *args]) + "\n")
if name == "uv":
    if args[:1] != ["export"]:
        sys.exit("unrecognised uv command: " + repr(args))
    if case.get("export_failure"):
        print("simulated export failure", file=sys.stderr)
        sys.exit(3)
    print("# requirements exported by fake uv")
    print("requests==2.32.3")
    print("urllib3==2.2.1")
elif name == "uvx":
    if args[:2] != ["pip-audit", "-r"]:
        sys.exit("unrecognised uvx command: " + repr(args))
    Path(os.environ["AUDITED_FILE"]).write_text(
        Path(args[2]).read_text(encoding="utf-8"), encoding="utf-8"
    )
    if case.get("audit_failure"):
        print("Found 1 known vulnerability", file=sys.stderr)
        sys.exit(1)
else:
    sys.exit("unrecognised tool")
'''


def run_gate7(
    tmp_path: Path, block: str, overrides: dict | None = None
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("uv", "uvx"):
        tool = bin_dir / name
        tool.write_text(f"#!{sys.executable}\n" + GATE7_TOOLS, encoding="utf-8")
        tool.chmod(0o755)
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    case = {"export_failure": False, "audit_failure": False}
    case.update(overrides or {})
    case_file, calls_file = tmp_path / "case.json", tmp_path / "calls.jsonl"
    case_file.write_text(json.dumps(case), encoding="utf-8")
    environment = {
        "PATH": f"{bin_dir}:{os.defpath}",
        "TMPDIR": str(temp_dir),
        "CASE_FILE": str(case_file),
        "CALLS_FILE": str(calls_file),
        "AUDITED_FILE": str(tmp_path / "audited-requirements.txt"),
    }
    result = subprocess.run(
        ["/bin/bash", "-c", block], cwd=tmp_path, env=environment,
        text=True, capture_output=True, check=False, timeout=60,
    )
    calls = (
        [json.loads(line) for line in calls_file.read_text().splitlines()]
        if calls_file.exists() else []
    )
    return result, calls, temp_dir


def test_gate7_audits_exported_project_requirements(
    installed_reference: str, tmp_path: Path
) -> None:
    block = bash_blocks(installed_reference, GATE7)[0]
    result, calls, temp_dir = run_gate7(tmp_path, block)
    assert result.returncode == 0, result.stdout + result.stderr

    export = next(call for call in calls if call[0] == "uv")
    assert export[:2] == ["uv", "export"]
    for flag in ("--all-extras", "--all-groups", "--no-emit-project"):
        assert flag in export
    assert export[export.index("--format") + 1] == "requirements-txt"

    audit = next(call for call in calls if call[0] == "uvx")
    assert audit[:3] == ["uvx", "pip-audit", "-r"]
    requirement = Path(audit[3])
    assert requirement.parent == temp_dir
    assert requirement.name.startswith("mapify-release-reqs")
    assert "--disable-pip" in audit and "--no-deps" in audit

    audited = (tmp_path / "audited-requirements.txt").read_text(encoding="utf-8")
    assert "requests==2.32.3" in audited
    assert "urllib3==2.2.1" in audited
    assert all(call[0] not in ("pip", "pip3") for call in calls)
    assert list(temp_dir.iterdir()) == []


@pytest.mark.parametrize("case", [
    pytest.param({"export_failure": True}, id="export-fails"),
    pytest.param({"audit_failure": True}, id="vulnerability-found"),
])
def test_gate7_fails_closed(installed_reference: str, tmp_path: Path, case: dict) -> None:
    block = bash_blocks(installed_reference, GATE7)[0]
    result, calls, _ = run_gate7(tmp_path, block, case)
    assert result.returncode != 0, result.stdout + result.stderr
    if case.get("export_failure"):
        assert not any(call[0] == "uvx" for call in calls)


def test_gate7_never_mutates_the_runner_environment(installed_reference: str) -> None:
    block = bash_blocks(installed_reference, GATE7)[0]
    assert "uv export" in block
    assert "uvx pip-audit -r" in block
    assert "pip install" not in block
    assert re.search(r"(?m)^\s*pip-audit\b", block) is None


@pytest.mark.parametrize(
    "doc", ["RELEASING.md", ".github/ISSUE_TEMPLATE/release-checklist.md"]
)
def test_release_docs_audit_exported_requirements(doc: str) -> None:
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert "uv export" in text
    assert "uvx pip-audit -r" in text
    assert "pip install pip-audit" not in text


BAD_EVIDENCE = [
    pytest.param({"run": {**GOOD_RUN, "conclusion": "failure"}}, id="failed-target-old-green"),
    pytest.param({"run": None}, id="missing-target-old-green"),
    pytest.param({"run": {**GOOD_RUN, "status": "queued"}}, id="queued"),
    pytest.param({"run": {**GOOD_RUN, "status": "in_progress"}}, id="running"),
    pytest.param({"run": {**GOOD_RUN, "headSha": OLD_SHA}}, id="wrong-head"),
    pytest.param({"run": {"status": "completed", "conclusion": "success"}}, id="missing-head"),
    pytest.param({"run": {**GOOD_RUN, "headSha": None}}, id="null-head"),
    pytest.param({"run": {"headSha": BASE_SHA, "conclusion": "success"}}, id="missing-status"),
    pytest.param({"run": {"headSha": BASE_SHA, "status": "completed"}}, id="missing-conclusion"),
    pytest.param({"run": []}, id="wrong-shape"),
    pytest.param({"raw": "not-json"}, id="malformed"),
    pytest.param({"raw": ""}, id="empty"),
    pytest.param({"raw": json.dumps(GOOD_RUN) + "\nnull"}, id="multiple-json-values"),
    pytest.param({"gh_exit": 9}, id="api-failure-with-good-output"),
    pytest.param({"git_failure": "fetch"}, id="fetch-failure"),
    pytest.param({"git_failure": "merge-base"}, id="merge-base-failure"),
    pytest.param({"git_failure": "diff"}, id="diff-failure"),
    pytest.param({"base": ""}, id="empty-merge-base"),
    pytest.param({"files": "CHANGELOG.md\nsrc/mapify_cli/cli.py"}, id="unverified-code"),
    pytest.param({"files": "README.md"}, id="unverified-docs"),
]


@pytest.mark.parametrize("heading", HEADINGS)
@pytest.mark.parametrize("case", BAD_EVIDENCE)
def test_ci_gate_rejects_unverified_evidence(
    installed_reference: str, tmp_path: Path, heading: str, case: dict
) -> None:
    result, _ = run_block(tmp_path, bash_blocks(installed_reference, heading)[0], case)
    assert result.returncode != 0, result.stdout + result.stderr


@pytest.mark.parametrize("heading", HEADINGS)
@pytest.mark.parametrize("files", ["", "CHANGELOG.md\npyproject.toml\nsrc/mapify_cli/__init__.py"])
def test_ci_gate_accepts_only_exact_good_metadata(
    installed_reference: str, tmp_path: Path, heading: str, files: str
) -> None:
    result, calls = run_block(
        tmp_path, bash_blocks(installed_reference, heading)[0], {"files": files}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    queries = [call for call in calls if call[:3] == ["gh", "run", "list"]]
    assert len(queries) == 1
    assert "--branch" not in queries[0]
    assert queries[0][queries[0].index("--commit") + 1] == BASE_SHA
    assert queries[0][queries[0].index("--workflow") + 1] == "CI"
    assert ["git", "diff", "--name-only", BASE_SHA, "HEAD"] in calls
    assert not any(call[:3] == ["gh", "run", "view"] for call in calls)


@pytest.mark.parametrize("heading", ["### 3.3 Verify", "### 4.1 Pre-Push"])
@pytest.mark.parametrize("matching", [True, False])
def test_fresh_shell_selects_version_tag_and_checks_head(
    installed_reference: str, tmp_path: Path, heading: str, matching: bool
) -> None:
    result, calls = run_block(
        tmp_path, bash_blocks(installed_reference, heading)[0],
        {"tag_sha": HEAD_SHA if matching else OLD_SHA},
        {"LAST_TAG": "v999.0.0", "RUN_ID": "999"},
    )
    assert (result.returncode == 0) == matching, result.stdout + result.stderr
    assert ["git", "rev-parse", "v1.2.0^{commit}"] in calls
    assert not any(call[:2] == ["git", "tag"] for call in calls)


@pytest.mark.parametrize("values", [{}, {"BUMP_TYPE": "patch"}, {"NEW_VERSION": "1.2.0"}])
def test_version_execution_requires_explicit_approved_values(
    installed_reference: str, tmp_path: Path, values: dict
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "bump-version.sh"
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > bump-called\n', encoding="utf-8")
    script.chmod(0o755)
    result, _ = run_block(
        tmp_path, bash_blocks(installed_reference, "### 3.2 Execute")[0], values=values
    )
    assert result.returncode != 0
    assert not (tmp_path / "bump-called").exists()


@pytest.mark.parametrize("case", [
    {},
    {"release_run": None},
    {"release_run": {"databaseId": 77, "headSha": OLD_SHA}},
    {"release_run": {"headSha": HEAD_SHA}},
    {"release_run": {"databaseId": 77, "headSha": HEAD_SHA,
                     "headBranch": "main", "event": "push"}},
    {"release_run": {"databaseId": 77, "headSha": HEAD_SHA,
                     "headBranch": "v1.2.0", "event": "workflow_dispatch"}},
    {"release_run": {"databaseId": 0, "headSha": HEAD_SHA,
                     "headBranch": "v1.2.0", "event": "push"}},
    {"gh_exit": 9},
    {"raw": "not-json"},
    {"view_exit": 9},
    {"release_final": {"status": "completed", "conclusion": "success", "headSha": OLD_SHA}},
    {"release_final": {"status": "in_progress", "conclusion": "success", "headSha": HEAD_SHA}},
])
def test_monitor_selects_exact_release_commit_in_fresh_shell(
    installed_reference: str, tmp_path: Path, case: dict
) -> None:
    result, calls = run_block(
        tmp_path, bash_blocks(installed_reference, "## Phase 5:")[0], case,
        {"RUN_ID": "999", "LAST_TAG": "v999.0.0"},
    )
    assert (result.returncode == 0) == (case == {}), result.stdout + result.stderr
    queries = [call for call in calls if call[:3] == ["gh", "run", "list"]]
    assert queries
    for query in queries:
        assert "--commit" not in query
        assert query[query.index("--workflow") + 1] == "release.yml"
        assert query[query.index("--event") + 1] == "push"
        assert "--limit=100" in query
    if case == {}:
        assert ["gh", "run", "watch", "77", "--exit-status"] in calls
    elif not any(key in case for key in ("watch_exit", "view_exit", "release_final")):
        assert not any(call[:3] == ["gh", "run", "watch"] for call in calls)


@pytest.mark.parametrize("case, accepted", [
    ({}, True),
    ({"view_exit": 9}, False),
    ({"raw_final": "not-json"}, False),
    ({"release_final": {"status": "completed", "conclusion": None,
                        "headSha": HEAD_SHA}}, False),
    ({"release_final": {"status": "completed", "conclusion": "unknown",
                        "headSha": HEAD_SHA}}, False),
    ({"release_final": {"status": "completed", "conclusion": "failure",
                        "headSha": HEAD_SHA}}, False),
    ({"release_final": {"status": "completed", "conclusion": "cancelled",
                        "headSha": HEAD_SHA}}, False),
    ({"release_final": {"status": "in_progress", "conclusion": None,
                        "headSha": HEAD_SHA}}, False),
    ({"release_final": {"status": "completed", "conclusion": "success",
                        "headSha": OLD_SHA}}, False),
])
def test_monitor_validates_final_evidence_after_watch_error(
    installed_reference: str, tmp_path: Path, case: dict, accepted: bool
) -> None:
    result, calls = run_block(
        tmp_path, bash_blocks(installed_reference, "## Phase 5:")[0],
        {**case, "watch_exit": 1},
    )
    assert (result.returncode == 0) == accepted, result.stdout + result.stderr
    assert ["gh", "run", "watch", "77", "--exit-status"] in calls
    assert ["gh", "run", "view", "77", "--json", "status,conclusion,headSha"] in calls
    if not accepted:
        conclusion = case.get("release_final", {}).get("conclusion")
        if conclusion in ("failure", "cancelled"):
            assert "completed unsuccessfully" in result.stdout
        else:
            assert "repeat Phase 5 before any recovery or new release" in result.stdout
            assert "completed unsuccessfully" not in result.stdout


def test_monitor_finds_tag_run_among_unfiltered_runs(installed_reference: str,
                                                     tmp_path: Path) -> None:
    result, calls = run_block(
        tmp_path, bash_blocks(installed_reference, "## Phase 5:")[0],
        {"release_runs": [
            {"databaseId": 66, "headSha": OLD_SHA, "headBranch": "v1.1.0", "event": "push"},
            {"databaseId": 77, "headSha": HEAD_SHA, "headBranch": "v1.2.0", "event": "push"},
        ]},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert ["gh", "run", "watch", "77", "--exit-status"] in calls
    assert not any("--commit" in call for call in calls if call[:3] == ["gh", "run", "list"])


@pytest.mark.parametrize("case", [
    pytest.param(
        {"raw": json.dumps({"databaseId": 77, "headSha": HEAD_SHA}) + "\nnull"},
        id="run-query-good-then-null",
    ),
    pytest.param(
        {"raw_final": json.dumps({"status": "completed", "conclusion": "failure",
                                  "headSha": HEAD_SHA}) + "\n" +
         json.dumps({"status": "completed", "conclusion": "success", "headSha": HEAD_SHA})},
        id="final-failure-then-success",
    ),
])
def test_monitor_rejects_multiple_json_documents(
    installed_reference: str, tmp_path: Path, case: dict
) -> None:
    result, calls = run_block(
        tmp_path, bash_blocks(installed_reference, "## Phase 5:")[0], case
    )
    assert result.returncode != 0, result.stdout + result.stderr
    if "raw" in case:
        assert not any(call[:3] == ["gh", "run", "watch"] for call in calls)


def _changelog(unreleased: str) -> str:
    return f"# Changelog\n\n## [Unreleased]\n\n{unreleased}\n## [1.2.3] - 2026-01-01\n\n### Fixed\n\n- old\n"


@pytest.mark.parametrize(("unreleased", "code", "message"), [
    ("", 1, "section is empty"),
    ("### Fixed\n", 1, "section is empty"),
    ("Release notes introductory text.\n" * 7 + "### Breaking\n\n- first\n- second\n", 0, "CHANGELOG entries: 2"),
    ("### Added\n\n- one\n", 2, "CHANGELOG may be incomplete"),
    ("### Fixed\n- one\n### Documentation\n- two\n", 0, "CHANGELOG entries: 2"),
])
def test_changelog_gate_counts_only_unreleased_entries(
    installed_reference: str, tmp_path: Path, unreleased: str, code: int, message: str,
) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=Tests", "-c", "user.email=tests@example.com",
                        *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("commit", "--allow-empty", "-m", "baseline")
    git("tag", "v1.2.3")
    for number in range(4):
        git("commit", "--allow-empty", "-m", f"feature {number}")
    (tmp_path / "CHANGELOG.md").write_text(_changelog(unreleased), encoding="utf-8")
    block = bash_blocks(installed_reference, "### Gate 12:")[0]
    result = subprocess.run(["bash", "-c", block], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert (result.returncode, result.stderr) == (code, "")
    assert message in result.stdout


@pytest.mark.parametrize(("unreleased", "request_arg", "expected"), [
    ("### Fixed\n\n- a fix\n", "", "patch 1.2.4"),
    ("### Added\n\n- a verb\n\n### Fixed\n\n- a fix\n", "", "minor 1.3.0"),
    ("### Changed\n\n- behaviour\n", "", "minor 1.3.0"),
    ("### Removed\n\n- old flag\n", "", "major 2.0.0"),
    ("### Changed\n\n- BREAKING: new config schema\n", "", "major 2.0.0"),
    ("### Changed\n\n- **BREAKING** config schema v2\n", "", "major 2.0.0"),
    ("### Breaking\n\n- config schema v2\n", "", "major 2.0.0"),
    ("### Changed\n\n- picks major on `BREAKING`/`### Removed` markers\n", "", "minor 1.3.0"),
    ("### Fixed\n\n- no longer BREAKING the build on Windows\n", "", "patch 1.2.4"),
    ("### Fixed\n\n- a fix\n", "minor", "minor 1.3.0"),
    ("### Added\n\n- x\n", "1.2.9", "1.2.9 1.2.9"),
    ("### Fixed\n\n- a fix\n", "ship the scim fixes", "patch 1.2.4"),
])
def test_version_is_chosen_without_asking(
    installed_reference: str, tmp_path: Path, unreleased: str, request_arg: str, expected: str
) -> None:
    """Phase 2 picks the recommended bump deterministically; the operator is never asked."""
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(_changelog(unreleased), encoding="utf-8")
    block = bash_blocks(installed_reference, "## Phase 2")[0]
    result = subprocess.run(["bash", "-c", block], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, "RELEASE_REQUEST": request_arg}, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    found = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    assert f"{found['BUMP_TYPE']} {found['NEW_VERSION']}" == expected


@pytest.mark.parametrize("request_arg", ["1.2.3", "1.0.0"])
def test_version_never_moves_backwards(installed_reference: str, tmp_path: Path, request_arg: str) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(_changelog("### Fixed\n\n- a fix\n"), encoding="utf-8")
    block = bash_blocks(installed_reference, "## Phase 2")[0]
    result = subprocess.run(["bash", "-c", block], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, "RELEASE_REQUEST": request_arg}, check=False)
    assert result.returncode != 0
    assert "ABORT" in result.stdout + result.stderr


def test_release_never_asks_the_operator(installed_reference: str) -> None:
    """Invoking the release is the authorization: no interactive prompts anywhere."""
    assert "AskUserQuestion" not in installed_reference
    assert "read -p" not in installed_reference
    assert "Only YES permits" not in installed_reference
