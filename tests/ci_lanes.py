"""Decide which test lane, area and shard each test belongs to.

``lanes.toml`` is the single source for the split. ``conftest.py`` uses this
module to mark and filter tests. Standard library only, so CI jobs can run it
without installing the project.

CI commands, configured through environment variables:

    python tests/ci_lanes.py select   # EVENT_NAME, EXTENDED_LABEL, BASE_SHA
    python tests/ci_lanes.py gate     # EVENT_NAME, EXTENDED_LABEL, NEEDS_JSON

``select`` writes the extended areas that this run must test. ``gate`` fails
unless every job ended the way this event requires.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LANES_FILE = ROOT / "tests" / "lanes.toml"
NO_AREAS = "none"
AREA_NAMES = ("review", "evals", "memory-sofa", "wayfind", "update-install", "mutation")
# CI jobs that ci-gate checks.
ALWAYS_JOBS = ("validate-version", "select", "static", "required", "build")
SELECTED_JOB = "extended-311"  # may be skipped when no area is selected
FULL_JOBS = ("extended-312", "macos")  # may be skipped on a pull request without the label


class LaneError(ValueError):
    """The lane map or a lane option is invalid."""


@dataclass(frozen=True)
class Lanes:
    all: tuple[str, ...]
    none: tuple[str, ...]
    one_shard: frozenset[str]
    tests: Mapping[str, str]  # test file -> area
    inputs: Mapping[str, tuple[str, ...]]  # area -> patterns

    def area_of(self, test_file: str) -> str | None:
        """Return the extended area of a test file, or None when it is required."""
        return self.tests.get(test_file)

    def areas_for(self, path: str) -> frozenset[str]:
        """Return the areas that a change to ``path`` selects."""
        if _matches(path, self.all):
            return frozenset(self.inputs)
        areas = {area for area, patterns in self.inputs.items() if _matches(path, patterns)}
        if path in self.tests:
            areas.add(self.tests[path])
        if areas or _matches(path, self.none):
            return frozenset(areas)
        return frozenset(self.inputs)


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def _strings(table: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = table.get(key)
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
        raise LaneError(f"lanes.toml: {key!r} must be a non-empty list of strings")
    return tuple(value)


def parse_lanes(data: Mapping[str, Any]) -> Lanes:
    unknown = set(data) - {"all", "none", "one_shard", "areas"}
    if unknown:
        raise LaneError(f"lanes.toml: unknown keys {sorted(unknown)}")
    areas = data.get("areas")
    if not isinstance(areas, dict) or set(areas) != set(AREA_NAMES):
        raise LaneError(f"lanes.toml: areas must be exactly {sorted(AREA_NAMES)}")
    tests: dict[str, str] = {}
    inputs: dict[str, tuple[str, ...]] = {}
    for area, table in areas.items():
        if not isinstance(table, dict) or set(table) != {"tests", "inputs"}:
            raise LaneError(f"lanes.toml: area {area!r} needs exactly 'tests' and 'inputs'")
        inputs[area] = _strings(table, "inputs")
        for test_file in _strings(table, "tests"):
            if test_file in tests:
                raise LaneError(f"lanes.toml: {test_file} is listed twice")
            tests[test_file] = area
    return Lanes(_strings(data, "all"), _strings(data, "none"),
                 frozenset(_strings(data, "one_shard")), tests, inputs)


def load_lanes(path: Path = LANES_FILE) -> Lanes:
    try:
        return parse_lanes(tomllib.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise LaneError(f"cannot read lane map: {error}") from error


def stale_entries(lanes: Lanes, files: Iterable[str]) -> list[str]:
    """Return entries that match no repository file, so renames cannot go unnoticed."""
    known = set(files)
    exact = [*lanes.tests, *lanes.one_shard]
    patterns = [*lanes.all, *lanes.none, *(p for group in lanes.inputs.values() for p in group)]
    stale = {entry for entry in exact if entry not in known}
    stale.update(p for p in patterns if not any(fnmatchcase(name, p) for name in known))
    return sorted(stale)


def parse_shard(value: str) -> tuple[int, int]:
    """Parse ``K/N`` into a 1-based shard number and the shard count."""
    number, separator, count = value.partition("/")
    if not (separator and number.isascii() and number.isdigit() and count.isascii() and count.isdigit()):
        raise LaneError(f"--shard must look like 1/2, got {value!r}")
    shard = int(number), int(count)
    if not 1 <= shard[0] <= shard[1]:
        raise LaneError(f"--shard {value} is out of range")
    return shard


def parse_areas(value: str) -> frozenset[str]:
    names = frozenset(value.split(","))
    if not names <= set(AREA_NAMES):
        raise LaneError(f"--lane-areas must name areas from {', '.join(AREA_NAMES)}; got {value!r}")
    return names


def shard_of(lanes: Lanes, node_id: str, count: int) -> int:
    """Return the 1-based shard of a test. Stable across machines and Python versions."""
    test_file = node_id.partition("::")[0]
    key = test_file if test_file in lanes.one_shard else node_id
    digest = hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()
    return int.from_bytes(digest[:8], "big") % count + 1


def is_full_run(event: str, labelled: bool) -> bool:
    """Everything except a pull request without the ci:extended label runs all tests."""
    return event != "pull_request" or labelled


def changed_paths(root: Path, base: str) -> list[str]:
    """List changed paths. A rename counts as its old and its new path."""
    if not base:
        raise LaneError("no base commit")
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", "--end-of-options", f"{base}...HEAD"],
        cwd=root, capture_output=True, timeout=120, check=False,
    )
    if result.returncode:
        raise LaneError(f"git diff failed: {result.stderr.decode(errors='replace').strip()}")
    paths = [os.fsdecode(name) for name in result.stdout.split(b"\0") if name]
    if not paths:
        raise LaneError("the diff is empty")
    return paths


def select_areas(event: str, labelled: bool, base: str, root: Path = ROOT) -> tuple[frozenset[str], str]:
    """Return the areas to test and why. Any doubt selects every area."""
    if is_full_run(event, labelled):
        return frozenset(AREA_NAMES), "this event runs every area"
    try:
        lanes = load_lanes(root / "tests" / "lanes.toml")
        areas = frozenset[str]().union(*(lanes.areas_for(path) for path in changed_paths(root, base)))
    except (LaneError, OSError, subprocess.SubprocessError) as error:
        return frozenset(AREA_NAMES), f"cannot tell what changed, so running every area: {error}"
    return areas, "areas whose inputs changed"


def unexpected_results(needs: Any, event: str, labelled: bool) -> list[str]:
    """Return every job whose result this event does not allow."""
    if not isinstance(needs, dict):
        return ["the job results are not a JSON object"]
    full = is_full_run(event, labelled)
    jobs = {name: job if isinstance(job, dict) else {} for name, job in needs.items()}
    outputs = jobs.get("select", {}).get("outputs")
    selected = outputs.get("areas") if isinstance(outputs, dict) else None
    may_skip = {
        **dict.fromkeys(ALWAYS_JOBS, False),
        SELECTED_JOB: not full and selected == NO_AREAS,
        **dict.fromkeys(FULL_JOBS, not full),
    }
    found = [f"{name}: missing from the job results" for name in may_skip if name not in jobs]
    for name, job in jobs.items():
        result = job.get("result")
        if name not in may_skip:
            found.append(f"{name}: unknown job, add it to tests/ci_lanes.py")
        elif result != "success" and not (result == "skipped" and may_skip[name]):
            found.append(f"{name}: {result}")
    return sorted(found)


def main(argv: list[str]) -> int:
    event = os.environ.get("EVENT_NAME", "")
    labelled = os.environ.get("EXTENDED_LABEL") == "true"
    if argv == ["select"]:
        areas, reason = select_areas(event, labelled, os.environ.get("BASE_SHA", ""))
        value = ",".join(sorted(areas)) or NO_AREAS
        # Only fixed area names go to the output file; the reason may quote a file name.
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            stream.write(f"areas={value}\nfull={str(is_full_run(event, labelled)).lower()}\n")
        print(f"Extended areas: {value}\nReason: {reason!a}")
        return 0
    if argv == ["gate"]:
        try:
            needs = json.loads(os.environ.get("NEEDS_JSON", ""))
        except ValueError as error:
            needs = None
            print(f"cannot read job results: {error}")
        problems = unexpected_results(needs, event, labelled)
        print("\n".join(["Unexpected job results:", *problems]) if problems else "All required jobs passed.")
        return 1 if problems else 0
    print("usage: ci_lanes.py select|gate", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
