"""The CI workflow runs every lane it promises and hides no failure."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

from tests import ci_lanes

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")
CI = yaml.load(TEXT, Loader=yaml.BaseLoader)
JOBS = CI["jobs"]
TEST_JOBS = {"required", "extended-311", "extended-312", "macos"}
FULL_ONLY = "needs.select.outputs.full == 'true'"


def scripts(job: str) -> str:
    return "\n".join(step.get("run", "") for step in JOBS[job]["steps"])


def pytest_args(job: str) -> list[str]:
    commands = [line for line in scripts(job).splitlines() if "-m pytest" in line]
    assert len(commands) == 1, f"{job} must run pytest exactly once"
    return shlex.split(commands[0])


def option(args: list[str], name: str) -> str | None:
    # The first -m belongs to "python -m pytest".
    args = args[3:]
    return args[args.index(name) + 1] if name in args else None


def test_only_the_lane_jobs_run_pytest():
    assert {job for job in JOBS if "pytest" in scripts(job)} == TEST_JOBS


def test_vc1_no_codex_prestep():
    assert "TestRenderRepoTreesCodex" not in TEXT
    assert "TestCodexProvider" not in TEXT
    lanes = ci_lanes.load_lanes()
    assert lanes.area_of("tests/test_template_render.py") is None
    assert lanes.area_of("tests/test_mapify_cli.py") is None


@pytest.mark.parametrize("linter", ["ruff check src/ tests/", "mypy src/", "pyright src/", "make check-render"])
def test_vc2_static_checks_run_once(linter):
    assert [job for job in JOBS if linter in scripts(job)] == ["static"]
    assert scripts("static").count(linter) == 1


def test_vc2_failures_are_not_ignored():
    for job in JOBS.values():
        assert "continue-on-error" not in job
        assert all("continue-on-error" not in step for step in job["steps"])
    assert "||" not in "\n".join(scripts(job) for job in JOBS)


def test_vc2_gate_needs_every_job():
    gate = JOBS["ci-gate"]
    assert gate["if"] == "always()"
    others = set(JOBS) - {"ci-gate"}
    assert set(gate["needs"]) == others
    assert others == {*ci_lanes.ALWAYS_JOBS, ci_lanes.SELECTED_JOB, *ci_lanes.FULL_JOBS}
    assert gate["steps"][-1]["run"] == "python tests/ci_lanes.py gate"
    assert gate["steps"][-1]["env"]["NEEDS_JSON"] == "${{ toJSON(needs) }}"


def test_vc3_release_contract():
    assert CI["name"] == "CI"
    assert "workflow_call" in CI["on"]
    assert CI["on"]["push"]["branches"] == ["main", "develop"]
    uploads = [step for step in JOBS["build"]["steps"] if "upload-artifact" in step.get("uses", "")]
    assert [step["with"]["name"] for step in uploads] == ["dist-${{ github.run_id }}"]


@pytest.mark.parametrize("job", sorted(TEST_JOBS | {"select"}))
def test_vc3_full_git_history(job):
    checkout = JOBS[job]["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == "0"


def test_vc4_coverage_jobs():
    covered = {job for job in JOBS if "--cov=mapify_cli" in str(JOBS[job])}
    uploads = {
        job: step.get("if") for job in JOBS for step in JOBS[job]["steps"] if "codecov" in step.get("uses", "")
    }
    only_311 = "matrix.python-version == '3.11'"
    assert covered == {"required", "extended-311"}
    assert uploads == {"required": only_311, "extended-311": None}
    environment = next(step["env"] for step in JOBS["required"]["steps"] if "COV_ARGS" in step.get("env", {}))
    assert environment["COV_ARGS"].startswith("${{ " + only_311 + " && ")
    assert pytest_args("required")[-1] == "$COV_ARGS"


def test_vc5_full_events_cover_every_lane():
    expected = {
        "required": ("not extended and not slow", None),
        "extended-311": ("extended and not slow", "needs.select.outputs.areas != 'none'"),
        "extended-312": ("extended and not slow", FULL_ONLY),
        "macos": ("not slow", FULL_ONLY),
    }
    for job, (markers, condition) in expected.items():
        args = pytest_args(job)
        assert args[:4] == ["python", "-m", "pytest", "tests/"]
        assert option(args, "-m") == markers
        assert JOBS[job].get("if") == condition
        assert not {"-k", "--ignore", "--deselect", "--maxfail", "-x"} & set(args)
        assert option(args, "--lane-areas") == ("$AREAS" if job == "extended-311" else None)
        assert (option(args, "--shard") == "$PYTEST_SHARD") is (job in {"required", "macos"})


@pytest.mark.parametrize("job", sorted(TEST_JOBS))
def test_pytest_environment_does_not_reach_shipped_commands(job):
    """Tests run shipped shell commands, which inherit the variables of the pytest step."""
    step = next(step for step in JOBS[job]["steps"] if "-m pytest" in step.get("run", ""))
    names = {*CI.get("env", {}), *JOBS[job].get("env", {}), *step.get("env", {})}
    templates = WORKFLOW.parents[2] / "src/mapify_cli/templates_src"
    shipped = "\n".join(path.read_text(encoding="utf-8") for path in templates.rglob("*.jinja") if path.is_file())
    read = set(re.findall(r"\$\{?([A-Z_][A-Z0-9_]*)", shipped))
    assert "SHARD" in read, "the scan no longer finds the variable that map-review reads"
    assert not names & read


@pytest.mark.parametrize("job", ["required", "macos"])
def test_vc5_shard_matrix_is_complete(job):
    matrix = JOBS[job]["strategy"]["matrix"]
    shards = [ci_lanes.parse_shard(value) for value in matrix["shard"]]
    assert sorted(shards) == [(number, len(shards)) for number in range(1, len(shards) + 1)]
    assert not {"include", "exclude"} & set(matrix)
    assert JOBS[job]["strategy"]["fail-fast"] == "false"


def test_vc5_python_versions():
    assert JOBS["required"]["strategy"]["matrix"]["python-version"] == ["3.11", "3.12"]
    versions = {job: next(step["with"]["python-version"] for step in JOBS[job]["steps"]
                          if "setup-python" in step.get("uses", "")) for job in TEST_JOBS}
    assert versions == {"required": "${{ matrix.python-version }}", "extended-311": "3.11",
                        "extended-312": "3.12", "macos": "3.12"}


@pytest.mark.parametrize("job", sorted(TEST_JOBS))
def test_every_lane_reports_its_results(job):
    assert "--junitxml=results.xml" in pytest_args(job)
    report = next(step for step in JOBS[job]["steps"] if "ci_lane_report.py results.xml" in step.get("run", ""))
    assert report["if"] == "${{ !cancelled() }}"


def test_vc6_permissions_and_triggers():
    assert set(CI["on"]) == {"push", "pull_request", "workflow_call"}
    assert set(CI["on"]["pull_request"]["types"]) == {"opened", "synchronize", "reopened", "labeled", "unlabeled"}
    assert CI["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in JOBS.values())
    assert "secrets." not in TEXT
    # GitHub values reach the shell through env, never by pasting them into a script.
    assert all("${{" not in scripts(job) for job in JOBS)


def test_vc6_only_pull_request_runs_are_cancelled():
    concurrency = CI["concurrency"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert re.fullmatch(
        r"ci-\$\{\{ github\.event_name == 'pull_request' && github\.event\.pull_request\.number \|\| github\.run_id \}\}",
        concurrency["group"],
    )


def test_adding_and_removing_the_label_start_equivalent_runs():
    """Both events replace the running checks and read the labels that remain."""
    assert {"labeled", "unlabeled"} <= set(CI["on"]["pull_request"]["types"])
    # Nothing may depend on which event started the run or which label changed.
    assert "github.event.action" not in TEXT
    assert "github.event.label" not in TEXT
    assert TEXT.count("contains(github.event.pull_request.labels.*.name, 'ci:extended')") == 2
    assert ci_lanes.is_full_run("pull_request", True)
    assert not ci_lanes.is_full_run("pull_request", False)


def test_select_and_gate_agree_on_the_label():
    environments = [step["env"] for job in ("select", "ci-gate") for step in JOBS[job]["steps"] if "env" in step]
    assert len(environments) == 2
    for key in ("EVENT_NAME", "EXTENDED_LABEL"):
        assert environments[0][key] == environments[1][key]
    assert "'ci:extended'" in environments[0]["EXTENDED_LABEL"]
