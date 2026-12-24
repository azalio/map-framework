"""Summarize a pytest JUnit file for one CI lane.

Usage: python tests/ci_lane_report.py RESULTS.xml "LANE NAME"

Prints a Markdown report and, in GitHub Actions, adds it to the job summary.
Exits non-zero when there are no results, so a lane that ran nothing is visible.
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SLOWEST = 20


class ReportError(ValueError):
    """The results file cannot be used."""


@dataclass(frozen=True)
class Case:
    name: str
    outcome: str  # passed, failed or skipped
    seconds: float


def read_results(path: Path) -> tuple[list[Case], float]:
    """Return the test cases and pytest's wall time in seconds."""
    try:
        suite = ET.parse(path).getroot().find("testsuite")
        if suite is None:
            raise ReportError(f"{path}: no test suite in results")
        # A test that fails and then errors in teardown has two entries.
        merged: dict[str, Case] = {}
        for element in suite.iter("testcase"):
            name = f"{element.get('classname', '')}::{element.get('name', '')}"
            tags = {child.tag for child in element}
            outcome = "failed" if tags & {"failure", "error"} else "skipped" if "skipped" in tags else "passed"
            seconds = float(element.get("time", "0"))
            if name in merged:
                previous = merged[name]
                outcome = "failed" if "failed" in {outcome, previous.outcome} else outcome
                seconds += previous.seconds
            merged[name] = Case(name, outcome, seconds)
        wall = float(suite.get("time", "0"))
    except (OSError, ET.ParseError, ValueError) as error:
        if isinstance(error, ReportError):
            raise
        raise ReportError(f"{path}: cannot read results: {error}") from error
    if not merged:
        raise ReportError(f"{path}: no tests ran")
    return list(merged.values()), wall


def _cell(text: str) -> str:
    """Keep a test ID on one line and inside one table cell."""
    flat = " ".join(text.split())
    for character, entity in (("&", "&amp;"), ("<", "&lt;"), ("|", "&#124;"), ("`", "&#96;")):
        flat = flat.replace(character, entity)
    return f"<code>{flat}</code>"


def _duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m{rest:02}s"


def render(lane: str, cases: list[Case], wall: float) -> str:
    counts = Counter(case.outcome for case in cases)
    lines = [
        f"### Tests: {lane}",
        "",
        "| Run | Passed | Failed | Skipped | pytest wall time |",
        "| --- | --- | --- | --- | --- |",
        f"| {len(cases)} | {counts['passed']} | {counts['failed']} | {counts['skipped']} | {_duration(wall)} |",
        "",
    ]
    failed = sorted(case.name for case in cases if case.outcome == "failed")
    if failed:
        lines += ["Failed:", "", *(f"- {_cell(name)}" for name in failed), ""]
    slowest = sorted(cases, key=lambda case: (-case.seconds, case.name))[:SLOWEST]
    lines += ["| Slowest tests | Seconds |", "| --- | --- |"]
    lines += [f"| {_cell(case.name)} | {case.seconds:.2f} |" for case in slowest]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: ci_lane_report.py RESULTS.xml LANE", file=sys.stderr)
        return 2
    try:
        report = render(argv[1], *read_results(Path(argv[0])))
    except ReportError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(report + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
