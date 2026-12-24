"""Checks for the lane map, the pytest lane options and sharding."""

from __future__ import annotations

import copy
import os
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
