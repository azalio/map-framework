"""Public timing policy and monotonic accounting for the installed review driver."""
import importlib
import math
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from tests.test_review_trusted_policy import SCRIPTS


def test_driver_exposes_separate_limits():
    help_text = subprocess.check_output(
        [sys.executable, str(SCRIPTS / "codex_review_runner.py"), "--help"], text=True
    )
    for name in ("delivery", "review", "inactivity", "host", "overall"):
        assert f"--{name}-timeout" in help_text
    assert "--timeout " in help_text


def test_progress_defaults_and_explicit_legacy():
    limits = importlib.import_module("codex_review_budget").Limits
    default = limits.parse()
    assert (default.mode, default.delivery, default.review, default.inactivity,
            default.host, default.overall) == ("progress", 900, 900, 120, 60, 7200)
    for seconds in (900, 37.5):
        explicit = limits.parse(timeout=seconds)
        assert (explicit.mode, explicit.timeout) == ("legacy", seconds)
        assert math.isfinite(explicit.overall) and explicit.overall > 0
    changed = limits.parse(delivery_timeout=1200, review_timeout=350, inactivity_timeout=67,
                           host_timeout=31, overall_timeout=2400)
    assert (changed.mode, changed.delivery, changed.review, changed.inactivity,
            changed.host, changed.overall) == ("progress", 1200, 350, 67, 31, 2400)


@pytest.mark.parametrize("option", ["delivery", "review", "inactivity", "host", "overall"])
def test_invalid_bounds_before_work(monkeypatch, option):
    driver = importlib.import_module("codex_review_runner")
    admission = Mock(side_effect=AssertionError("attempted admission"))
    monkeypatch.setattr(driver.runner, "_review_admitted_binding", admission)
    key = option + "_timeout"
    for value in (0, -1, float("inf"), float("nan")):
        with pytest.raises(driver.HostError):
            driver.run("feature", **{key: value})
    with pytest.raises(driver.HostError):
        driver.run("feature", timeout=900, **{key: 30})
    admission.assert_not_called()


@pytest.mark.parametrize("args", [
    ["--delivery-timeout=900", "--delivery-timeout", "901"],
    ["--timeout", "900", "--timeout=899"],
    ["--timeout", "45", "--review-timeout", "900"],
    ["--overall-timeout", "nan"],
])
def test_invalid_cli_rejects_before_work(tmp_path, args):
    result = subprocess.run([sys.executable, str(SCRIPTS / "codex_review_runner.py"),
                             "--branch", "feature", *args], check=False, cwd=tmp_path, text=True, capture_output=True)
    diagnostic = (result.stdout + result.stderr).lower()
    assert result.returncode != 0
    assert "timeout" in diagnostic and "unrecognized arguments" not in diagnostic
    assert "traceback" not in diagnostic
    assert not (tmp_path / ".map").exists()


def test_tied_clocks_expire_before_progress():
    timing = importlib.import_module("codex_review_budget")
    clock = Mock(return_value=4.0)
    budget = timing.Budget(timing.Limits.parse(delivery_timeout=120, overall_timeout=120), clock=clock)
    budget.select("default:monitor")
    clock.return_value += 120
    with pytest.raises(timing.BudgetExpired) as expired:
        budget.progress()
    assert set(expired.value.reasons) == {"delivery", "inactivity", "overall"}


def test_job_isolation_across_clock_jumps(monkeypatch):
    timing = importlib.import_module("codex_review_budget")
    clock = Mock(return_value=50.0)
    budget = timing.Budget(timing.Limits.parse(), clock=clock)
    first = "default:monitor#one"
    budget.select(first)
    clock.return_value += 80
    budget.progress()
    clock.return_value += 65
    monkeypatch.setattr(time, "time", lambda: 5.0)
    for job in ("default:monitor#two", "reverse:monitor#one", "default:predictor#one"):
        budget.select(job)
        assert budget.remaining()["delivery"] == 900
        assert budget.remaining()["inactivity"] == 120
        clock.return_value += 10
    monkeypatch.setattr(time, "time", lambda: 5e9)
    budget.select(first)
    remaining = budget.remaining()
    assert remaining["delivery"] == 755
    assert remaining["review"] == 900
    assert remaining["inactivity"] == 55
    assert remaining["overall"] == 7200 - 175
    clock.return_value += 55
    with pytest.raises(timing.BudgetExpired) as expired:
        budget.check()
    assert set(expired.value.reasons) == {"inactivity"}
