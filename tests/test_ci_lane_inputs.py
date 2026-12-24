"""Extended tests may only reach source files that their area lists as inputs.

A pull request skips an area when none of its inputs changed, so a missing input
would let a regression through until the change is merged. This check follows
``import`` statements from each extended test, through test helpers, package
modules and runner scripts, plus runner script filenames in test strings. It does
not follow imports made by the package root, whose change selects every area, or
dynamic loads inside product code.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path

import pytest

from tests import ci_lanes

ROOT = ci_lanes.ROOT
PACKAGE = ROOT / "src" / "mapify_cli"
SCRIPTS = PACKAGE / "templates" / "map" / "scripts"
SCRIPT_PREFIX = "mapify_cli.templates.map.scripts."
# Script filenames that a test mentions without using the script: test file -> {script: reason}.
EXCEPTIONS = {
    "tests/test_install_manifest.py": {
        "map_step_runner": "writes its own stub under this name to test manifest entries",
    },
}


def _package_modules() -> dict[str, Path]:
    modules = {}
    for path in PACKAGE.rglob("*.py"):
        relative = path.relative_to(PACKAGE.parent)
        if relative.parts[1] not in {"templates", "templates_src"}:
            modules[".".join(relative.with_suffix("").parts).removesuffix(".__init__")] = path
    return modules


MODULES = _package_modules()
SCRIPT_NAMES = frozenset(path.stem for path in SCRIPTS.glob("*.py"))


def _imported_names(tree: ast.AST, package: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parents = package.split(".")
                parents = parents[: len(parents) - node.level + 1]
                base = ".".join([*parents, base] if base else parents)
            names.add(base)
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def _sources(names: Iterable[str]) -> set[str]:
    """Keep names of runner scripts and package modules, with the packages they run."""
    found: set[str] = set()
    for name in names:
        script = name.removeprefix(SCRIPT_PREFIX)
        if script in SCRIPT_NAMES:
            found.add(f"script:{script}")
        parts = name.split(".")
        found.update(prefix for end in range(2, len(parts) + 1) if (prefix := ".".join(parts[:end])) in MODULES)
    return found


@cache
def _source_imports(source: str) -> frozenset[str]:
    if source.startswith("script:"):
        path, package = SCRIPTS / f"{source.removeprefix('script:')}.py", ""
    else:
        path = MODULES[source]
        package = source if path.name == "__init__.py" else source.rpartition(".")[0]
    return frozenset(_sources(_imported_names(ast.parse(path.read_text(encoding="utf-8")), package)))


@cache
def _test_imports(path: Path) -> tuple[frozenset[str], frozenset[str], frozenset[Path]]:
    """Return imported sources, script names in strings and imported test modules."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = _imported_names(tree, "tests")
    named = {
        match[1]
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and (match := re.search(r"(?:^|/)(\w+)\.py$", node.value)) and match[1] in SCRIPT_NAMES
    }
    helpers = {ROOT / (name.replace(".", "/") + ".py") for name in names if name.startswith("tests.")}
    return frozenset(_sources(names)), frozenset(named), frozenset(helper for helper in helpers if helper.is_file())


def _repository_path(source: str) -> str:
    if source.startswith("script:"):
        return f"src/mapify_cli/templates_src/map/scripts/{source.removeprefix('script:')}.py.jinja"
    return MODULES[source].relative_to(ROOT).as_posix()


def _reach(test: Path, excused: Iterable[str]) -> set[str]:
    """Return the repository paths that a test reaches."""
    files, pending = {test}, [test]
    sources: set[str] = set()
    while pending:
        imported, named, helpers = _test_imports(pending.pop())
        sources |= imported | {f"script:{name}" for name in named - set(excused)}
        pending += helpers - files
        files |= helpers
    todo = list(sources)
    while todo:
        new = _source_imports(todo.pop()) - sources
        sources |= new
        todo += new
    return {_repository_path(source) for source in sources} | {
        path.relative_to(ROOT).as_posix() for path in files - {test}
    }


def problems(
    lanes: ci_lanes.Lanes, tests: Mapping[Path, str], exceptions: Mapping[str, Mapping[str, str]]
) -> list[str]:
    found = []
    names = {path: path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name for path in tests}
    for path, area in tests.items():
        excused = exceptions.get(names[path], {})
        found += [
            f"{area}: {names[path]} reaches {reached}, which is not an input of this area"
            for reached in _reach(path, excused)
            if area not in lanes.areas_for(reached)
        ]
        found += [
            f"{area}: {names[path]} no longer mentions {script}.py; remove its exception"
            for script in excused if script not in _test_imports(path)[1]
        ]
    found += [f"{name} has an exception but is not an extended test" for name in exceptions.keys() - set(names.values())]
    return sorted(found)


def real_tests(lanes: ci_lanes.Lanes) -> dict[Path, str]:
    return {ROOT / name: area for name, area in lanes.tests.items()}


def without_inputs(lanes: ci_lanes.Lanes, area: str, fragment: str) -> ci_lanes.Lanes:
    kept = tuple(pattern for pattern in lanes.inputs[area] if fragment not in pattern)
    assert kept != lanes.inputs[area]
    return ci_lanes.Lanes(lanes.all, lanes.none, lanes.one_shard, lanes.tests, {**lanes.inputs, area: kept})


def test_vc1_real_map_lists_every_reached_input():
    lanes = ci_lanes.load_lanes()
    assert problems(lanes, real_tests(lanes), EXCEPTIONS) == []


@pytest.mark.parametrize(("area", "fragment", "source", "test"), [
    ("memory-sofa", "mapify_cli/memory/", "src/mapify_cli/memory/capture.py", "tests/test_memory_capture.py"),
    # Reached only through wayfind_runner's own import.
    ("wayfind", "map_step_runner", "map/scripts/map_step_runner.py.jinja", "tests/test_wayfind_runner.py"),
    ("review", "tests/review_", "tests/review_paraphrase_helpers.py", "tests/test_codex_map_review_live.py"),
])
def test_vc2_missing_input_is_reported(area, fragment, source, test):
    lanes = ci_lanes.load_lanes()
    # Without `none`, an unlisted path would select every area and hide the gap.
    lanes = without_inputs(lanes, area, fragment)
    lanes = ci_lanes.Lanes(lanes.all, (*lanes.none, "*"), lanes.one_shard, lanes.tests, lanes.inputs)
    found = problems(lanes, real_tests(lanes), EXCEPTIONS)
    assert any(line.startswith(f"{area}: {test} reaches") and source in line for line in found), found


@pytest.mark.parametrize(("body", "reached"), [
    ("from mapify_cli.workflow_state import WorkflowState\n", "src/mapify_cli/workflow_state.py"),
    ("def test_x():\n    import mapify_cli.workflow_state\n", "src/mapify_cli/workflow_state.py"),
    ('RUNNER = "map/scripts/docs_drift.py"\n', "map/scripts/docs_drift.py.jinja"),
    ("from tests.test_workflow_gate import REPO_ROOT\n", "tests/test_workflow_gate.py"),
    ("from tests import test_workflow_gate\n", "tests/test_workflow_gate.py"),
])
def test_vc2_synthetic_test_with_unlisted_input_is_reported(tmp_path, body, reached):
    test = tmp_path / "test_synthetic.py"
    test.write_text(body)
    found = problems(ci_lanes.load_lanes(), {test: "wayfind"}, {})
    assert any(reached in line for line in found), found


def test_vc2_stale_exception_is_reported():
    lanes = ci_lanes.load_lanes()
    stale = {
        **EXCEPTIONS,
        "tests/test_wayfind_install.py": {"docs_drift": "no longer true"},
        "tests/test_skills.py": {"map_utils": "not extended"},
    }
    assert problems(lanes, real_tests(lanes), stale) == [
        "tests/test_skills.py has an exception but is not an extended test",
        "wayfind: tests/test_wayfind_install.py no longer mentions docs_drift.py; remove its exception",
    ]
    assert any("map_step_runner" in line for line in problems(lanes, real_tests(lanes), {}))
