"""Checks for the per-lane CI report."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("ci_lane_report.py")
SAMPLE = '''
import time
import pytest

def test_quick(): pass

def test_slow(): time.sleep(0.3)

def test_bad(): assert False

@pytest.mark.skip
def test_skipped(): pass

@pytest.mark.parametrize("value", ["a|b", "line\\nbreak", "`<b>`"])
def test_odd(value): assert value == "`<b>`"

@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError("teardown")

def test_teardown(broken_teardown): pass
'''


def report(results: Path, summary: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "GITHUB_STEP_SUMMARY"}
    if summary is not None:
        env["GITHUB_STEP_SUMMARY"] = str(summary)
    return subprocess.run([sys.executable, str(SCRIPT), str(results), "required 3.11 (1/2)"],
                          env=env, capture_output=True, text=True, timeout=60, check=False)


@pytest.fixture
def results(tmp_path: Path) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_sample.py").write_text(SAMPLE)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=results.xml"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    assert run.returncode == 1, run.stdout + run.stderr
    return tmp_path / "results.xml"


def test_vc1_report_from_real_pytest_run(results, tmp_path):
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n")
    result = report(results, summary)
    assert result.returncode == 0, result.stderr
    assert "### Tests: required 3.11 (1/2)" in result.stdout
    # quick, slow and one parametrized case pass; bad, two parametrized cases and the teardown error fail.
    assert re.search(r"^\| 8 \| 3 \| 4 \| 1 \| 0m\d\ds \|$", result.stdout, re.MULTILINE), result.stdout
    seconds = [float(value) for value in re.findall(r"</code> \| (\d+\.\d\d) \|", result.stdout)]
    assert len(seconds) == 8
    assert seconds == sorted(seconds, reverse=True)
    assert "test_slow" in result.stdout.split("| Slowest tests |")[1].splitlines()[2]
    assert summary.read_text() == "earlier step\n" + result.stdout


def test_vc3_ids_are_escaped(results):
    output = report(results).stdout
    failed = output.split("Failed:")[1].split("| Slowest")[0]
    assert len(re.findall(r"^- <code>.*</code>$", failed, re.MULTILINE)) == 4
    assert "a&#124;b" in failed
    assert "&#96;&lt;b>&#96;" in output
    rows = output.split("| Slowest tests |")[1].strip().splitlines()[2:]
    assert len(rows) == 8
    assert all(row.count("|") == 3 for row in rows)


@pytest.mark.parametrize("content", [
    None, "", "<testsuites><testsuite", "<testsuites/>",
    '<testsuites><testsuite time="0.1" tests="0"/></testsuites>',
    '<testsuites><testsuite time="x"><testcase name="a" time="1"/></testsuite></testsuites>',
])
def test_vc2_missing_or_empty_results_fail(tmp_path, content):
    path = tmp_path / "results.xml"
    if content is not None:
        path.write_text(content)
    summary = tmp_path / "summary.md"
    result = report(path, summary)
    assert result.returncode == 1
    assert str(path) in result.stderr
    assert not summary.exists()
