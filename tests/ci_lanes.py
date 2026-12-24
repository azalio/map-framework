"""Decide which test lane, area and shard each test belongs to.

``lanes.toml`` is the single source for the split. ``conftest.py`` uses this
module to mark and filter tests. Standard library only, so CI jobs can run it
without installing the project.
"""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LANES_FILE = ROOT / "tests" / "lanes.toml"
AREA_NAMES = ("review", "evals", "memory-sofa", "wayfind", "update-install", "mutation")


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
