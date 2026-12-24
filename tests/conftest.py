"""Shared pytest fixtures for all test files."""

import os
import sys
from pathlib import Path

import pytest

from tests import ci_lanes

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


# Worktree-vs-editable-install guard.
#
# When the test session runs from a git worktree (e.g. .warp/worktrees/<feature>/)
# while an editable `pip install -e .` is still pointing at the main repo
# checkout, `import mapify_cli` resolves against the OTHER tree — silently
# importing stale code. Same trap hits `subprocess.Popen([sys.executable, …])`
# helpers that spawn a fresh interpreter inheriting only PYTHONPATH.
#
# Fix: prepend `<this-repo>/src` to both sys.path (for in-process imports) and
# PYTHONPATH (so test-spawned subprocesses inherit the same priority). Idempotent
# — repeated entries are de-duplicated, so re-importing conftest is a no-op.
_REPO_SRC = Path(__file__).resolve().parent.parent / "src"
if _REPO_SRC.is_dir():
    _src_str = str(_REPO_SRC)
    if _src_str not in sys.path:
        sys.path.insert(0, _src_str)
    _existing_pp = os.environ.get("PYTHONPATH", "")
    _pp_parts = [p for p in _existing_pp.split(os.pathsep) if p and p != _src_str]
    os.environ["PYTHONPATH"] = os.pathsep.join([_src_str, *_pp_parts])


# `mapify init` gates on the `python3` a shebang would resolve (see
# mapify_cli/python_runtime.py). That verdict depends on the developer's PATH, not
# on the code under test: a machine whose first non-venv python3 is macOS 3.9 would
# fail every init test for an environment reason. Default the documented opt-out ON
# for the suite; tests that exercise the gate set it explicitly via monkeypatch.
os.environ.setdefault("MAPIFY_SKIP_PYTHON_CHECK", "1")


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("lanes")
    group.addoption("--shard", metavar="K/N", help="run only shard K of N")
    group.addoption(
        "--lane-areas", metavar="A,B", help="run extended tests only from these lanes.toml areas"
    )


# Runs first so that pytest's own -m filter sees the marker.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard_option = config.getoption("--shard")
    areas_option = config.getoption("--lane-areas")
    try:
        lanes = ci_lanes.load_lanes()
        shard = None if shard_option is None else ci_lanes.parse_shard(shard_option)
        areas = None if areas_option is None else ci_lanes.parse_areas(areas_option)
    except ci_lanes.LaneError as error:
        raise pytest.UsageError(str(error)) from error

    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        area = lanes.area_of(item.nodeid.partition("::")[0])
        if area is not None:
            item.add_marker(pytest.mark.extended)
        outside_areas = areas is not None and area is not None and area not in areas
        outside_shard = shard is not None and ci_lanes.shard_of(lanes, item.nodeid, shard[1]) != shard[0]
        (dropped if outside_areas or outside_shard else kept).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


@pytest.fixture(autouse=True)
def _restore_cwd():
    """Restore working directory after each test.

    Many tests call os.chdir(tmp_path) without cleanup. This fixture
    ensures the CWD is always restored so subsequent tests (especially
    those using relative paths like .claude/hooks/) are not affected.
    """
    original = os.getcwd()
    yield
    os.chdir(original)


# Pytest finds fixtures via module-namespace lookup, which Pylance/Pyright
# can't see — without this sentinel the IDE flags `_restore_cwd` as
# "not accessed". The reference is a no-op at runtime.
_ = _restore_cwd
