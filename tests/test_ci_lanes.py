"""Checks for the lane map, the pytest lane options and sharding."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tests import ci_lanes

ROOT = ci_lanes.ROOT
BENCHMARK = "tests/test_review_submodule_benchmark.py"
SMALL_REQUIRED = "tests/test_jinja2_dep.py"
SMALL_EXTENDED = ("tests/test_review_shard_docs.py", "tests/test_wayfind_install.py")
SKIPPED_DIRS = {".git", ".venv", "node_modules", "__pycache__", "worktrees"}


def repository_files() -> list[str]:
    files = []
    for folder, subfolders, names in os.walk(ROOT):
        subfolders[:] = [name for name in subfolders if name not in SKIPPED_DIRS]
        files += [(Path(folder) / name).relative_to(ROOT).as_posix() for name in names]
    return files


def map_data() -> dict:
    return tomllib.loads(ci_lanes.LANES_FILE.read_text(encoding="utf-8"))


def collect(*args: str, hash_seed: str = "0") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider", "-o", "addopts=", "-q", *args],
        cwd=ROOT, env={**os.environ, "PYTHONHASHSEED": hash_seed}, capture_output=True, text=True, timeout=120, check=False,
    )


def node_ids(*args: str, hash_seed: str = "0") -> list[str]:
    result = collect(*args, hash_seed=hash_seed)
    assert result.returncode in {0, 5}, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_real_map_has_no_stale_entries():
    assert ci_lanes.stale_entries(ci_lanes.load_lanes(), repository_files()) == []


def test_vc2_real_options_partition_a_small_selection():
    files = [SMALL_REQUIRED, *SMALL_EXTENDED]
    everything = node_ids(*files)
    required = node_ids(*files, "-m", "not extended")
    extended = node_ids(*files, "-m", "extended")
    assert required and extended
    assert {name.partition("::")[0] for name in extended} == set(SMALL_EXTENDED)
    assert sorted(required + extended) == sorted(everything)

    shards = [node_ids(*files, "--shard", f"{number}/2") for number in (1, 2)]
    assert all(shards)
    assert sorted(shards[0] + shards[1]) == sorted(everything)

    wayfind = node_ids(*files, "-m", "extended", "--lane-areas", "wayfind")
    assert {name.partition("::")[0] for name in wayfind} == {"tests/test_wayfind_install.py"}


def test_vc3_shard_is_stable_and_keeps_benchmark_together():
    lanes = ci_lanes.load_lanes()
    # Fixed expectation: a different hash on some machine would drop tests silently.
    assert [ci_lanes.shard_of(lanes, f"tests/test_x.py::test_{n}", 2) for n in range(8)] == [2, 1, 2, 2, 2, 1, 1, 2]
    assert {ci_lanes.shard_of(lanes, f"{BENCHMARK}::test_{n}", 2) for n in range(50)} == {
        ci_lanes.shard_of(lanes, BENCHMARK, 2)
    }
    assert node_ids(SMALL_REQUIRED, *SMALL_EXTENDED, "--shard", "1/2", hash_seed="0") == node_ids(
        SMALL_REQUIRED, *SMALL_EXTENDED, "--shard", "1/2", hash_seed="1"
    )


def test_vc4_stale_entries_are_reported():
    data = map_data()
    data["areas"]["wayfind"]["tests"].append("tests/test_gone.py")
    data["areas"]["wayfind"]["inputs"].append("src/mapify_cli/gone_*.py")
    lanes = ci_lanes.parse_lanes(data)
    assert ci_lanes.stale_entries(lanes, repository_files()) == ["src/mapify_cli/gone_*.py", "tests/test_gone.py"]


def _listed_twice(data: dict) -> None:
    data["areas"]["evals"]["tests"].append(data["areas"]["wayfind"]["tests"][0])


def _unknown_area(data: dict) -> None:
    data["areas"]["wayfynd"] = data["areas"].pop("wayfind")


def _unknown_key(data: dict) -> None:
    data["nome"] = ["docs/*"]


def _empty_inputs(data: dict) -> None:
    data["areas"]["evals"]["inputs"] = []


@pytest.mark.parametrize(
    ("damage", "message"),
    [(_listed_twice, "listed twice"), (_unknown_area, "areas must be exactly"),
     (_unknown_key, "unknown keys"), (_empty_inputs, "non-empty list")],
)
def test_vc4_map_validation_rejects_bad_entries(damage, message):
    data = copy.deepcopy(map_data())
    damage(data)
    with pytest.raises(ci_lanes.LaneError, match=message):
        ci_lanes.parse_lanes(data)


@pytest.mark.parametrize("content", ["areas = [", "\udcff"])
def test_vc4_unreadable_map_is_a_lane_error(tmp_path, content):
    path = tmp_path / "lanes.toml"
    path.write_bytes(content.encode("utf-8", "surrogateescape"))
    with pytest.raises(ci_lanes.LaneError, match="cannot read lane map"):
        ci_lanes.load_lanes(path)
    with pytest.raises(ci_lanes.LaneError, match="cannot read lane map"):
        ci_lanes.load_lanes(tmp_path / "missing.toml")


@pytest.mark.parametrize(
    "option", ["--shard=3/2", "--shard=0/2", "--shard=1", "--shard=", "--shard=-1/2",
               "--lane-areas=", "--lane-areas=review,", "--lane-areas=unknown"],
)
def test_vc4_bad_options_stop_pytest(option):
    result = collect(SMALL_REQUIRED, option)
    assert result.returncode == 4, result.stdout + result.stderr
    assert option.partition("=")[0] in result.stdout + result.stderr


def test_vc5_unlisted_test_is_required():
    assert ci_lanes.load_lanes().area_of("tests/test_brand_new.py") is None
    assert "tests/test_review_brand_new.py" not in ci_lanes.load_lanes().tests


SOURCE = "src/mapify_cli/"
TEMPLATES = SOURCE + "templates_src/"
ALL = set(ci_lanes.AREA_NAMES)


@pytest.mark.parametrize(("path", "expected"), [
    (TEMPLATES + "map/scripts/map_step_runner.py.jinja", {"review", "wayfind", "mutation"}),
    (TEMPLATES + "map/scripts/wayfind_runner.py.jinja", {"wayfind"}),
    (SOURCE + "memory/capture.py", {"memory-sofa"}),
    (SOURCE + "update_state.py", {"evals", "update-install"}),
    (SOURCE + "schemas.py", ALL),
    (TEMPLATES + "map/scripts/map_utils.py.jinja", ALL),
    (SOURCE + "delivery/file_copier.py", ALL),
    (TEMPLATES + "_partials/review-baseline.py.jinja", ALL),
    (TEMPLATES + "skills/map-plan/SKILL.md.jinja", {"review", "evals", "update-install"}),
    (TEMPLATES + "skills/map-efficient/SKILL.md.jinja", set()),
    (SOURCE + "brand_new.py", ALL),
    (TEMPLATES + "skills/map-brand-new/SKILL.md.jinja", ALL),
    (TEMPLATES + "map/scripts/brand_new.py.jinja", ALL),
    ("tests/conftest.py", ALL),
    ("tests/skills_eval/review_quality/corpus.json", {"review", "evals"}),
    ("tests/skills_eval/fixtures/review_ownership.json", {"review", "evals"}),
    ("tests/test_wayfind_runner.py", {"wayfind"}),
    ("tests/test_brand_new.py", set()),
    ("README.md", set()),
    ("docs/USAGE.md", set()),
])
def test_vc1_selector_samples(path, expected):
    assert ci_lanes.load_lanes().areas_for(path) == expected


def git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name in ("tests/ci_lanes.py", "tests/lanes.toml"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, root / name)
    for name in (SOURCE + "memory/capture.py", "README.md"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("original content\n" * 20)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return root


def run_select(root: Path, *, event="pull_request", label="false", base="main~1") -> tuple[str, str]:
    output = root.parent / "output.txt"
    output.write_text("")
    result = subprocess.run(
        [sys.executable, str(root / "tests/ci_lanes.py"), "select"], cwd=root.parent, capture_output=True, text=True,
        env={**os.environ, "EVENT_NAME": event, "EXTENDED_LABEL": label, "BASE_SHA": base, "GITHUB_OUTPUT": str(output)},
        timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    return output.read_text(), result.stdout


def commit(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "change")


EVERYTHING = "areas=" + ",".join(sorted(ALL)) + "\n"


def test_vc2_selector_reports_changed_areas(checkout):
    (checkout / SOURCE / "memory/capture.py").write_text("changed\n")
    commit(checkout)
    assert run_select(checkout)[0] == "areas=memory-sofa\nfull=false\n"
    # A label or any other event ignores the diff.
    assert run_select(checkout, label="true")[0] == EVERYTHING + "full=true\n"
    for event in ("push", "workflow_dispatch", "schedule", ""):
        assert run_select(checkout, event=event, base="")[0] == EVERYTHING + "full=true\n"


def test_vc2_docs_only_change_selects_nothing(checkout):
    (checkout / "README.md").write_text("changed\n")
    commit(checkout)
    assert run_select(checkout)[0] == "areas=none\nfull=false\n"


def _unlisted(root: Path) -> None:
    (root / SOURCE / "brand_new.py").write_text("")


def _renamed(root: Path) -> None:
    git(root, "mv", SOURCE + "memory/capture.py", SOURCE + "elsewhere.py")


def _broken_map(root: Path) -> None:
    (root / "tests/lanes.toml").write_text("areas = [")


def _nothing(root: Path) -> None:
    del root


@pytest.mark.parametrize(("change", "base", "reason"), [
    (_unlisted, "main~1", "inputs changed"),
    (_renamed, "main~1", "inputs changed"),
    (_broken_map, "main~1", "cannot read lane map"),
    (_nothing, "main~1", "diff is empty"),
    (_unlisted, "0" * 40, "git diff failed"),
    (_unlisted, "--output=pwned", "git diff failed"),
    (_unlisted, "", "no base commit"),
])
def test_vc2_selector_fails_open(checkout, change, base, reason):
    change(checkout)
    commit(checkout)
    output, log = run_select(checkout, base=base)
    assert output == EVERYTHING + "full=false\n"
    assert reason in log
    assert not (checkout / "pwned...HEAD").exists()


def test_vc2_rename_out_of_an_area_still_selects_it(checkout):
    # Both ends are listed, so only the old path can select memory-sofa.
    (checkout / "docs").mkdir()
    git(checkout, "mv", SOURCE + "memory/capture.py", "docs/capture.py")
    commit(checkout)
    assert run_select(checkout)[0] == "areas=memory-sofa\nfull=false\n"


def test_vc4_file_names_are_data(checkout):
    folder = checkout / "docs"
    folder.mkdir()
    for name in ("a b", "x\nareas=none", "$(touch pwned)", "quote'\"", "::error::x"):
        (folder / name).write_text("")
    commit(checkout)
    output, log = run_select(checkout)
    assert output == "areas=none\nfull=false\n"
    assert "::error::" not in log
    assert not list(checkout.parent.rglob("pwned"))


JOBS = [*ci_lanes.ALWAYS_JOBS, ci_lanes.SELECTED_JOB, *ci_lanes.FULL_JOBS]


def results(areas: str | None = "review", **changed: str) -> dict:
    needs: dict = {name: {"result": changed.get(name.replace("-", "_"), "success"), "outputs": {}} for name in JOBS}
    if areas is not None:
        needs["select"]["outputs"] = {"areas": areas, "full": "false"}
    return needs


def gate(needs: object, event: str, label: str = "false") -> int:
    env = {**os.environ, "EVENT_NAME": event, "EXTENDED_LABEL": label,
           "NEEDS_JSON": needs if isinstance(needs, str) else json.dumps(needs)}
    result = subprocess.run([sys.executable, str(ROOT / "tests/ci_lanes.py"), "gate"],
                            env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode in {0, 1}, result.stderr
    return result.returncode


SKIP_FULL = {"extended_312": "skipped", "macos": "skipped"}


def test_vc3_gate_accepts_expected_results():
    assert gate(results(**SKIP_FULL), "pull_request") == 0
    assert gate(results("none", extended_311="skipped", **SKIP_FULL), "pull_request") == 0
    assert gate(results(), "pull_request", "true") == 0
    assert gate(results(), "push") == 0
    assert gate(results(), "workflow_dispatch") == 0


@pytest.mark.parametrize("event_label", [("push", "false"), ("workflow_dispatch", "false"), ("pull_request", "true"), ("", "false")])
@pytest.mark.parametrize("job", ["extended_311", "extended_312", "macos"])
def test_vc3_full_runs_may_not_skip_anything(event_label, job):
    assert gate(results("none", **{job: "skipped"}), *event_label) == 1


@pytest.mark.parametrize("areas", ["review", "", None])
def test_vc3_selected_areas_must_run(areas):
    assert gate(results(areas, extended_311="skipped", **SKIP_FULL), "pull_request") == 1


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
@pytest.mark.parametrize("job", [name.replace("-", "_") for name in ci_lanes.ALWAYS_JOBS])
def test_vc3_core_jobs_must_succeed(job, result):
    changed = {**SKIP_FULL, "extended_311": "skipped", job: result}
    assert ci_lanes.unexpected_results(results("none", **changed), "pull_request", False) == [
        f"{job.replace('_', '-')}: {result}"
    ]


@pytest.mark.parametrize("result", ["failure", "cancelled"])
@pytest.mark.parametrize("job", ["extended_311", "extended_312", "macos"])
def test_vc3_optional_jobs_may_not_fail(job, result):
    assert gate(results("none", **{job: result}), "pull_request") == 1


@pytest.mark.parametrize("needs", ["", "[]", "null", "{}", '{"select": null}'])
def test_vc3_unusable_results_fail(needs):
    assert gate(needs, "pull_request") == 1


def test_vc3_missing_and_unknown_jobs_fail():
    missing = results()
    del missing["macos"]
    assert ci_lanes.unexpected_results(missing, "push", False) == ["macos: missing from the job results"]
    extra = {**results(), "windows": {"result": "success"}}
    assert ci_lanes.unexpected_results(extra, "push", False) == ["windows: unknown job, add it to tests/ci_lanes.py"]
