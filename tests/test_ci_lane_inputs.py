"""Extended tests may only reach source files that their area lists as inputs.

A pull request skips an area when none of its inputs changed, so a missing input
would let a regression through until the change is merged. This check follows
``import`` statements from each extended test, through test helpers, package
modules and runner scripts, plus runner script filenames in test strings. In tests
and helpers it also follows ``pytest_plugins``, dynamic loads and repository paths;
see ``ci_lane_paths.py``. What it finds but cannot resolve fails until it has an
entry in ``DYNAMIC_EXCEPTIONS``.

Not covered: imports made by the package root, whose change selects every area;
dynamic loads and file reads inside product code; imports made by hooks and skill
scripts; and what ``ci_lane_paths.py`` says it cannot see. List such an input in ``lanes.toml`` by hand.
"""

from __future__ import annotations

import ast
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from functools import cache
from pathlib import Path

import pytest

from tests import ci_lane_paths, ci_lanes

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

OWN_COPY = "loads a copy in the test's temporary folder; the original is an input"
INPUT_CODE = "runs code taken from a file that is an input"
MAP_INSTALL = "copies the whole folder, then runs only scripts that are inputs"
SEARCH_PATH = "import path of a child process that imports only inputs"
WORKING_FOLDER = "working folder of a child process that runs only inputs"
CHECKOUT = "checkout whose installer runs; the test then uses only the review files, which are inputs"
CORPUS = "names the repository; the corpus code reads pinned Git objects from it, not the checkout"
SAME_FILE = "every value of the computed part names a file that is an input"
TEMPLATE_ROOT = "template search folder; the test renders one template that is an input"
# Dynamic loads and folder reads that were checked by hand:
# test or helper file -> {expression: why the lane map is still complete}.
DYNAMIC_EXCEPTIONS: dict[str, dict[str, str]] = {
    "tests/review_submodule_benchmark.py": {
        "ROOT": WORKING_FOLDER,
        "old if v == 'baseline' else ROOT": CHECKOUT,
        "str(ROOT / 'src')": SEARCH_PATH,
        "str(v2_scripts)": SEARCH_PATH,
    },
    "tests/test_auto_update.py": {
        "REPO_ROOT": "is recognized as the source repository from pyproject.toml and one folder's existence",
    },
    "tests/test_codex_map_review_live.py": {
        "importlib.util.spec_from_file_location('installed_codex_workflow_gate', root / '.codex/hooks/workflow-gate.py')":
            OWN_COPY,
    },
    "tests/test_go_mutation_witness.py": {
        "runpy.run_path(str(repo / '.map/scripts/mutation_discovery.py'))": OWN_COPY,
    },
    "tests/test_memory_integration.py": {
        "str(REPO_ROOT / 'src')": SEARCH_PATH,
        "str(hook_path)": SAME_FILE,
    },
    "tests/test_mutation_check.py": {"SCRIPTS": MAP_INSTALL},
    "tests/test_mutation_path_normalization.py": {
        "SOURCES": TEMPLATE_ROOT,
        "importlib.util.spec_from_file_location('mutation_paths_runner', output)": OWN_COPY,
    },
    "tests/test_review_baseline_replay.py": {
        "exec(compile(source.read_text(), str(source), 'exec'), namespace)": INPUT_CODE,
    },
    "tests/test_review_changed_scope.py": {"root / tree / 'skills/map-review/SKILL.md'": SAME_FILE},
    "tests/test_review_config_fence_sensor.py": {"SCRIPTS": MAP_INSTALL},
    "tests/test_review_corpus.py": {"repo": CORPUS},
    "tests/test_review_explicit_base.py": {
        "exec(compile(blocks[0], f'{provider}-admission', 'exec'), {})": INPUT_CODE,
        "skill": SAME_FILE,
        "str(SCRIPTS)": SEARCH_PATH,
    },
    "tests/test_review_explicit_base_stale_readers.py": {"str(SCRIPTS)": SEARCH_PATH},
    "tests/test_review_pilot.py": {"REPO": CORPUS, "str(REPO)": CORPUS},
    "tests/test_review_pilot_git_cache.py": {"REPO": CORPUS, "REPO / 'tests/..'": CORPUS},
    "tests/test_review_precheck_workflow.py": {
        "SKILL.parents[2]": TEMPLATE_ROOT,
        "exec(compile(wrapper, str(SKILL), 'exec'), {})": INPUT_CODE,
    },
    "tests/test_review_process_lifecycle.py": {"parent_code": "a command that names only the supervisor script"},
    "tests/test_review_quality.py": {
        "exec(compile(case['input'][revision], 'paired-review-fixture', 'exec'), namespace)": INPUT_CODE,
        "runpy.run_path(str(tmp_path / 'checkout.py'))": OWN_COPY,
        "runpy.run_path(str(tmp_path / 'worker.py'))": OWN_COPY,
    },
    "tests/test_review_submodule_benchmark.py": {"ROOT": WORKING_FOLDER},
    "tests/test_review_submodule_delivery.py": {"ROOT": CHECKOUT},
    "tests/test_review_submodule_install.py": {
        "ROOT": CHECKOUT,
        "ROOT / 'src/mapify_cli/templates_src'": "renders every template, then compares two scripts that are inputs",
        "str(ROOT)": SEARCH_PATH,
    },
    "tests/test_review_trusted_policy.py": {
        "Path('.gitignore')": "appends to a file in the test's temporary repository",
        "SCRIPTS": MAP_INSTALL,
        "SCRIPTS / name": SAME_FILE,
        "SCRIPTS / script": SAME_FILE,
        "str(SCRIPTS)": SEARCH_PATH,
    },
    "tests/test_sofa_client.py": {
        "_REPO_ROOT": WORKING_FOLDER,
        "module.importlib.import_module": "saved so that a fake for ctypes can call it",
    },
    "tests/test_sofa_search.py": {"_SEARCH_PATH.parent / '__pycache__'": "deletes the folder if it exists"},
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
TEMPLATES = "src/mapify_cli/templates_src/"
# Generated folder -> its folder under templates_src/.
GENERATED = {
    "src/mapify_cli/templates/": "", ".claude/": "", ".map/": "map/",
    ".codex/": "codex/", ".agents/skills/": "codex/skills/",
}


@cache
def _repository_files() -> frozenset[str]:
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)
    return frozenset(listed.stdout.split("\0")) - {""}


def _editable(path: str) -> str:
    """Return the template that a generated file comes from, or the path itself."""
    for folder, source in GENERATED.items():
        if path.startswith(folder):
            template = TEMPLATES + source + path.removeprefix(folder)
            return next((name for name in (f"{template}.jinja", template) if name in _repository_files()), path)
    return path


def _name(path: Path) -> str:
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name


@cache
def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _module_file(module: str) -> str | None:
    script = module.removeprefix(SCRIPT_PREFIX)
    if script in SCRIPT_NAMES:
        return _name(SCRIPTS / f"{script}.py")
    if module in MODULES:
        return _name(MODULES[module])
    helper = module.replace(".", "/") + ".py"
    return helper if module.startswith("tests.") and (ROOT / helper).is_file() else None


@cache
def _constant(module: str, name: str) -> ci_lane_paths.Value:
    file = _module_file(module)
    if file is None or not module.startswith("tests."):
        return ci_lane_paths.NOTHING
    return _source(ROOT / file).constant_value(name)


@cache
def _source(path: Path) -> ci_lane_paths.Source:
    # A test outside the repository is a synthetic one; treat it as tests/<name>.
    name = _name(path) if path.is_relative_to(ROOT) else f"tests/{path.name}"
    return ci_lane_paths.Source(name, _tree(path), _module_file, _constant)


@cache
def _scan(path: Path) -> ci_lane_paths.Scan:
    return _source(path).scan()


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
    tree = _tree(path)
    scan = _scan(path)
    names = _imported_names(tree, "tests") | scan.imports
    # A Python file that is reached by its path runs its own imports too.
    files = {place.path for place, _ in scan.places if place.exact and place.path.endswith(".py")}
    names |= {
        path.removesuffix(".py").removeprefix("src/").replace("/", ".").removesuffix(".__init__")
        for path in files if path.startswith(("src/mapify_cli/", "tests/"))
    } | {SCRIPT_PREFIX + Path(path).stem for path in files if path.startswith(".map/scripts/")}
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


def _reach(test: Path, excused: Iterable[str]) -> tuple[set[str], set[Path]]:
    """Return the repository paths that a test imports, and the test files it runs."""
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
    }, files


def _areas(lanes: ci_lanes.Lanes) -> Callable[[str], frozenset[str]]:
    """Return a cached lookup of the areas that a change to a file selects."""
    return cache(lambda path: lanes.areas_for(_editable(path)))


def _dynamic(areas: Callable[[str], frozenset[str]], path: Path, area: str) -> dict[str, str]:
    """Return each expression that reaches something outside the area's inputs, and what."""
    scan = _scan(path)
    found = {load.expression: "a dynamic load that cannot be resolved" for load in scan.unknown}
    for place, expression in sorted(scan.places, key=lambda item: (item[0].path, item[0].exact, item[1])):
        if place.exact and place.path in _repository_files():
            if area not in areas(place.path):
                found[expression] = f"{place.path}, which is not an input of this area"
            continue
        if place.from_cwd and (place.path == "." or place.path.startswith(".map")):
            continue  # Tests build their own workspace here, in a temporary folder.
        inside = [name for name in _repository_files() if place.path == "." or name.startswith(f"{place.path}/")]
        missing = sorted(name for name in inside if area not in areas(name))
        if missing:
            found[expression] = f"the folder {place.path}, where {missing[0]} is not an input of this area"
        elif not inside and not place.from_cwd:
            found[expression] = f"{place.path}, which is not in the repository"
    return found


def problems(
    lanes: ci_lanes.Lanes, tests: Mapping[Path, str], exceptions: Mapping[str, Mapping[str, str]],
    dynamic_exceptions: Mapping[str, Mapping[str, str]] = DYNAMIC_EXCEPTIONS,
) -> list[str]:
    found = []
    names = {path: _name(path) for path in tests}
    areas = _areas(lanes)
    for path, area in tests.items():
        excused = exceptions.get(names[path], {})
        imported, files = _reach(path, excused)
        found += [
            f"{area}: {names[path]} reaches {reached}, which is not an input of this area"
            for reached in imported
            if area not in lanes.areas_for(reached)
        ]
        for file in files:
            for expression, reached in _dynamic(areas, file, area).items():
                if expression not in dynamic_exceptions.get(_name(file), {}):
                    found.append(f"{area}: {_name(file)} uses `{expression}`: {reached}")
        found += [
            f"{area}: {names[path]} no longer mentions {script}.py; remove its exception"
            for script in excused if script not in _test_imports(path)[1]
        ]
    found += [f"{name} has an exception but is not an extended test" for name in exceptions.keys() - set(names.values())]
    return sorted(set(found))


def unused_dynamic_exceptions(lanes: ci_lanes.Lanes) -> list[str]:
    areas = _areas(lanes)
    needed = {
        (_name(file), expression)
        for path, area in real_tests(lanes).items()
        for file in _reach(path, ())[1]
        for expression in _dynamic(areas, file, area)
    }
    listed = {(name, expression) for name, entries in DYNAMIC_EXCEPTIONS.items() for expression in entries}
    return sorted(f"{name}: `{expression}` needs no exception" for name, expression in listed - needed)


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


def test_every_dynamic_exception_is_needed():
    assert unused_dynamic_exceptions(ci_lanes.load_lanes()) == []


def _synthetic(tmp_path: Path, body: str) -> list[str]:
    test = tmp_path / "test_synthetic.py"
    test.write_text(body)
    return problems(ci_lanes.load_lanes(), {test: "wayfind"}, {})


UNLISTED = "src/mapify_cli/workflow_state.py"
HERE = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"


@pytest.mark.parametrize(("body", "reached"), [
    ('pytest_plugins = ("tests.test_workflow_gate",)\n', "tests/test_workflow_gate.py"),
    ('pytest_plugins = "tests.test_workflow_gate"\n', "tests/test_workflow_gate.py"),
    ('pytest_plugins: list[str] = ["mapify_cli.workflow_state"]\n', UNLISTED),
    ('import importlib\nM = importlib.import_module("mapify_cli.workflow_state")\n', UNLISTED),
    ('from importlib import import_module as load\nM = load("mapify_cli.workflow_state")\n', UNLISTED),
    ('NAME = "mapify_cli.workflow_state"\nM = __import__(NAME)\n', UNLISTED),
    ('import pytest\nM = pytest.importorskip("mapify_cli.workflow_state")\n', UNLISTED),
    (HERE + 'T = (ROOT / "src/mapify_cli/workflow_state.py").read_text()\n', UNLISTED),
    (HERE + 'T = ROOT.joinpath("src", "mapify_cli", "workflow_state.py").read_bytes()\n', UNLISTED),
    (HERE + 'T = open(f"{ROOT}/src/mapify_cli/workflow_state.py").read()\n', UNLISTED),
    ('import os\nT = open(os.path.join(os.path.dirname(__file__), "../docs/USAGE.md"))\n', "docs/USAGE.md"),
    ('T = open("docs/USAGE.md").read()\n', "docs/USAGE.md"),
    ('from pathlib import Path\ndef test_x():\n    p = Path("docs") / "USAGE.md"\n    p.read_text()\n', "docs/USAGE.md"),
    ("from tests.ci_lanes import ROOT\nT = (ROOT / 'docs/USAGE.md').read_text()\n", "docs/USAGE.md"),
    ("from tests import ci_lanes\nT = (ci_lanes.ROOT / 'docs/USAGE.md').read_text()\n", "docs/USAGE.md"),
    ("from pathlib import Path\nimport mapify_cli\nT = Path(mapify_cli.__file__).with_name('workflow_state.py').read_text()\n",
     UNLISTED),
    # A generated file counts as the template it comes from.
    (HERE + 'T = (ROOT / ".claude/hooks/end-of-turn.sh").read_text()\n', ".claude/hooks/end-of-turn.sh"),
    # A script that is loaded by its path brings its own imports.
    (HERE + 'import runpy\nM = runpy.run_path(str(ROOT / "tests/test_workflow_gate.py"))\n', "tests/test_workflow_gate.py"),
])
def test_runtime_input_is_followed(tmp_path, body, reached):
    found = _synthetic(tmp_path, body)
    assert any(reached in line for line in found), found


@pytest.mark.parametrize("body", [
    "import helpers\npytest_plugins = helpers.PLUGINS\n",
    "import importlib\ndef test_x(name):\n    importlib.import_module(name)\n",
    "import importlib\nload = importlib.import_module\n",
    "def test_x(name):\n    __import__(f'mapify_cli.{name}')\n",
    "import runpy\ndef test_x(tmp_path):\n    runpy.run_path(str(tmp_path / 'x.py'))\n",
    "import importlib.util as u\ndef test_x(path):\n    u.spec_from_file_location('x', path)\n",
    "def test_x(code):\n    exec(code)\n",
    "from importlib import resources\nT = resources.files('mapify_cli')\n",
    HERE + "def test_x(name):\n    (ROOT / 'docs' / name).read_text()\n",
    HERE + "FILES = sorted((ROOT / 'docs').glob('*.md'))\n",
    HERE + "import shutil\ndef test_x(tmp_path):\n    shutil.copytree(ROOT / 'src', tmp_path / 'src')\n",
    HERE + "T = (ROOT / 'docs/no-such-file.md').read_text()\n",
])
def test_unresolved_runtime_input_fails_without_an_exception(tmp_path, body):
    found = _synthetic(tmp_path, body)
    assert any("test_synthetic.py uses `" in line for line in found), found
    excused = {"test_synthetic.py": {line.split("`")[1]: "checked" for line in found}}
    test = tmp_path / "test_synthetic.py"
    assert problems(ci_lanes.load_lanes(), {test: "wayfind"}, {}, excused) == []


@pytest.mark.parametrize("body", [
    'pytest_plugins = ("pytester",)\n',
    'import importlib\nM = importlib.import_module("json")\n',
    'def test_x(tmp_path):\n    (tmp_path / "docs/USAGE.md").read_text()\n',
    'def test_x(tmp_path):\n    open(tmp_path / "x").read()\n',
    HERE + 'import sys\nsys.path.insert(0, str(ROOT / "src"))\n',
    HERE + 'T = (ROOT / "src/mapify_cli/templates/map/scripts/wayfind_runner.py").read_text()\n',
    HERE + 'T = (ROOT / ".claude/skills/map-wayfind/SKILL.md").read_text()\n',
    HERE + 'T = list((ROOT / ".claude/skills/map-wayfind").iterdir())\n',
    'from pathlib import Path\nPath("README.md").write_text("x")\n',
    # A local name hides the module-level path.
    HERE + 'def test_x(tmp_path):\n    ROOT = tmp_path\n    (ROOT / "docs/USAGE.md").read_text()\n',
])
def test_harmless_runtime_input_is_accepted(tmp_path, body):
    assert _synthetic(tmp_path, body) == []


def test_exception_covers_one_expression_only(tmp_path):
    test = tmp_path / "test_synthetic.py"
    test.write_text(HERE + "def test_x(a, b):\n    (ROOT / 'docs' / a).read_text()\n    (ROOT / 'docs' / b).read_text()\n")
    found = problems(ci_lanes.load_lanes(), {test: "wayfind"}, {}, {"test_synthetic.py": {"ROOT / 'docs' / a": "checked"}})
    assert len(found) == 1 and "`ROOT / 'docs' / b`" in found[0], found
