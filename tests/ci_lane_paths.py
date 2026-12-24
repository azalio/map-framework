"""Find the repository files that a test reaches without an ``import`` statement.

``tests/test_ci_lane_inputs.py`` uses this to keep ``tests/lanes.toml`` complete.
``Source.scan`` reads a test's syntax tree and never runs it. It reports:

- ``pytest_plugins`` and constant names given to ``import_module``, ``__import__``,
  ``run_module`` and ``importorskip``, as imports;
- paths built from ``__file__``, a module's ``__file__`` or another test module's
  path constant, and literal relative paths, as the file or folder they name;
- every other dynamic load (``exec``, ``eval``, a computed module name, a path that
  is not in the repository), as an ``Unknown`` that needs an explicit exception.

A path with a computed part counts as reading the whole folder before that part.

It cannot see a path that comes from product code, an environment variable or
``Path.cwd()``, nor what a child process or Python source inside a string reads.
"""

from __future__ import annotations

import ast
import posixpath
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

IMPORT_CALLS = frozenset({"import_module", "__import__", "run_module", "importorskip"})
FILE_LOADERS = {"spec_from_file_location": 1, "SourceFileLoader": 1, "run_path": 0}
CODE_CALLS = frozenset({"exec", "eval"})
PACKAGE_DATA = ("resources.files", "pkgutil.get_data")
PATH_TYPES = frozenset({"Path", "PurePath", "PurePosixPath", "PosixPath"})
SAME_PATH_CALLS = frozenset({"str", "fspath", "abspath", "realpath", "normpath"})
SAME_PATH_METHODS = frozenset({"resolve", "absolute", "as_posix", "expanduser"})
# These use a path's text or write the file. They do not read it.
NOT_READS = frozenset({
    "name", "stem", "suffix", "suffixes", "parts", "relative_to", "is_relative_to",
    "mkdir", "touch", "unlink", "rmdir", "write_text", "write_bytes", "symlink_to",
})
SEARCH_PATH_CALLS = frozenset({"sys.path.insert", "sys.path.append", "syspath_prepend"})


@dataclass(frozen=True)
class Place:
    """A path in the repository, or relative to the working directory."""

    path: str
    exact: bool = True  # False: some path below this folder
    from_cwd: bool = False


@dataclass(frozen=True)
class Unknown:
    """A dynamic load whose target cannot be determined."""

    expression: str


@dataclass
class Scan:
    imports: set[str] = field(default_factory=set)
    places: set[tuple[Place, str]] = field(default_factory=set)  # with the expression
    unknown: set[Unknown] = field(default_factory=set)


Value = frozenset["str | Place | None"]  # None: a value that cannot be determined
NOTHING: Value = frozenset({None})
Scope = dict[str, list[ast.expr | None]]


def _last(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _join(left: str | Place | None, right: str | Place | None) -> str | Place | None:
    if isinstance(right, Place) and not right.from_cwd:
        return right
    if not isinstance(left, Place):
        return None
    tail = right.path if isinstance(right, Place) else right
    if tail is None or not left.exact:
        return Place(left.path, False, left.from_cwd)
    if tail.startswith("/"):
        return None
    exact = not isinstance(right, Place) or right.exact
    return Place(posixpath.normpath(posixpath.join(left.path, tail)), exact, left.from_cwd)


def _parent(item: str | Place | None) -> str | Place | None:
    if not isinstance(item, Place):
        return None
    return Place(posixpath.dirname(item.path) or ".", item.exact, item.from_cwd)


def _concatenated(left: str | Place | None, right: str | Place | None) -> str | Place | None:
    if isinstance(left, str) and isinstance(right, str):
        return left + right
    if isinstance(left, Place):
        if isinstance(right, str) and right.startswith("/"):
            return _join(left, right.lstrip("/"))
        if not left.exact:
            return left
        return Place(posixpath.dirname(left.path) or ".", False, left.from_cwd)  # "path" + ".bak"
    return right if isinstance(right, Place) else None  # a message or command that names a path


class Source:
    """The syntax tree of the test at repository path ``path``.

    ``module_file`` returns the repository path of a module, and ``constant`` the
    value of a module-level name in another test module.
    """

    def __init__(self, path: str, tree: ast.Module, module_file: Callable[[str], str | None],
                 constant: Callable[[str, str], Value]) -> None:
        self.path, self.tree = path, tree
        self.module_file, self.constant = module_file, constant
        self.parents: dict[ast.AST, ast.AST] = {}
        self.scopes: dict[ast.AST, Scope] = {tree: {}}
        self.modules: dict[str, str] = {}  # local name -> module it was imported as
        self.members: dict[str, tuple[str, str]] = {}  # local name -> module and attribute
        self.active: set[tuple[int, str]] = set()
        self.known: dict[ast.expr, Value] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                self.scopes[node] = {}
        for node in ast.walk(tree):
            self._bind(node)

    def _enclosing(self, node: ast.AST) -> Iterator[ast.AST]:
        while node in self.parents:
            node = self.parents[node]
            if node in self.scopes:
                yield node

    def _bind(self, node: ast.AST) -> None:
        def add(target: ast.AST, value: ast.expr | None) -> None:
            if isinstance(target, ast.Name):
                self.scopes[next(self._enclosing(target))].setdefault(target.id, []).append(value)
            else:
                for child in ast.iter_child_nodes(target):
                    if isinstance(child, (ast.Name, ast.Tuple, ast.List, ast.Starred)) and isinstance(
                        getattr(child, "ctx", None), ast.Store
                    ):
                        add(child, None)

        if isinstance(node, ast.Assign):
            for target in node.targets:
                add(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            add(node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            listed = isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)) and isinstance(node.target, ast.Name)
            for value in node.iter.elts if listed else [None]:  # type: ignore[attr-defined]
                add(node.target, value)
        elif isinstance(node, ast.withitem) and node.optional_vars:
            add(node.optional_vars, None)
        elif isinstance(node, ast.arg):
            scope = next(self._enclosing(node), self.tree)
            self.scopes[scope].setdefault(node.arg, []).append(None)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                self.modules[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                self.modules[alias.asname or alias.name] = f"{node.module}.{alias.name}"
                self.members[alias.asname or alias.name] = (node.module, alias.name)

    def _name(self, node: ast.Name) -> Value:
        if node.id == "__file__":
            return frozenset({Place(self.path)})
        for scope in self._enclosing(node):
            if node.id in self.scopes[scope]:
                key = (id(scope), node.id)
                if key in self.active:
                    return NOTHING
                self.active.add(key)
                try:
                    values = (self.value(item) for item in self.scopes[scope][node.id])
                    return frozenset[str | Place | None]().union(*values)
                finally:
                    self.active.discard(key)
        return self.constant(*self.members[node.id]) if node.id in self.members else NOTHING

    def value(self, node: ast.expr | None) -> Value:
        """Return every value that this expression is known to take."""
        if node is None:
            return NOTHING
        if node in self.known:
            return self.known[node]
        value = self._evaluate(node)
        if not self.active:  # Otherwise a name that refers to itself may have cut it short.
            self.known[node] = value
        return value

    def constant_value(self, name: str) -> Value:
        """Return the known values of a module-level name."""
        return frozenset[str | Place | None]().union(*map(self.value, self.scopes[self.tree].get(name, [None])))

    def _evaluate(self, node: ast.expr) -> Value:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return frozenset({node.value})
        if isinstance(node, ast.Name):
            return self._name(node)
        if isinstance(node, ast.IfExp):
            return self.value(node.body) | self.value(node.orelse)
        if isinstance(node, ast.Attribute):
            if node.attr == "parent":
                return frozenset(map(_parent, self.value(node.value)))
            if node.attr == "name":
                return frozenset(
                    posixpath.basename(item.path) if isinstance(item, Place) and item.exact else None
                    for item in self.value(node.value)
                )
            module = self.modules.get(ast.unparse(node.value))
            if module and node.attr == "__file__":
                file = self.module_file(module)
                return frozenset({Place(file)}) if file else NOTHING
            return self.constant(module, node.attr) if module else NOTHING
        if isinstance(node, ast.Subscript):
            target = node.value
            if (isinstance(target, ast.Attribute) and target.attr == "parents"
                    and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int)):
                items = self.value(target.value)
                for _ in range(node.slice.value + 1):
                    items = frozenset(map(_parent, items))
                return items
            return NOTHING
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            return self._joined([node.left, node.right], isinstance(node.op, ast.Add))
        if isinstance(node, ast.JoinedStr):
            parts = [part.value if isinstance(part, ast.FormattedValue) else part for part in node.values]
            if not parts:
                return NOTHING
            if isinstance(node.values[0], ast.FormattedValue):
                return self._joined(parts, True)
            # Text comes first, so this is a message or a command that names paths.
            named = {item for part in parts for item in self.value(part) if isinstance(item, Place)}
            text = {None} if named or not all(isinstance(part, ast.Constant) for part in parts) else set()
            return frozenset(named | text) or self._joined(parts, True)
        return self._call(node) if isinstance(node, ast.Call) else NOTHING

    def _joined(self, parts: list[ast.expr], text: bool = False) -> Value:
        """Join path parts, or concatenate text."""
        items = self.value(parts[0])
        for part in parts[1:]:
            right = self.value(part)
            if text:
                items = frozenset(_concatenated(a, b) for a in items for b in right)
            else:
                items = frozenset(_join(a, b) for a in items for b in right)
        return items

    def _call(self, node: ast.Call) -> Value:
        name = self._called(node)
        if name in PATH_TYPES and node.args:
            first = frozenset(
                Place(posixpath.normpath(item), from_cwd=True)
                if isinstance(item, str) and not item.startswith("/") else None if isinstance(item, str) else item
                for item in self.value(node.args[0])
            )
            for part in node.args[1:]:
                first = frozenset(_join(a, b) for a in first for b in self.value(part))
            return first
        if name in SAME_PATH_CALLS and node.args:
            return self.value(node.args[0])
        if name == "dirname" and node.args:
            return frozenset(map(_parent, self.value(node.args[0])))
        if name == "join" and ast.unparse(node.func).endswith("path.join") and node.args:
            return self._joined(list(node.args))
        if isinstance(node.func, ast.Attribute):
            owner = node.func.value
            if name in SAME_PATH_METHODS:
                return self.value(owner)
            if name == "joinpath":
                return self._joined([owner, *node.args])
            if name in {"with_name", "with_suffix"}:
                names = self.value(node.args[0]) if name == "with_name" and node.args else NOTHING
                return frozenset(_join(_parent(item), new) for item in self.value(owner) for new in names)
        return NOTHING

    def _called(self, node: ast.Call) -> str:
        """Return the function's own name, also when it was imported under another one."""
        if isinstance(node.func, ast.Name) and node.func.id in self.members:
            return self.members[node.func.id][1]
        return _last(node.func)

    def _full_name(self, node: ast.expr) -> str:
        text = ast.unparse(node)
        return ".".join(self.members.get(text, (text,)))

    def _is_use(self, node: ast.expr) -> bool:
        """Whether this is a whole path expression that is used, not just named."""
        parent = self.parents[node]
        if isinstance(parent, ast.keyword):
            parent = self.parents[parent]
        if isinstance(parent, ast.expr) and any(isinstance(item, Place) for item in self.value(parent)):
            return False
        if isinstance(parent, ast.Attribute):
            if parent.attr in NOT_READS | {"parents", "joinpath", *SAME_PATH_METHODS}:
                return False
            grand = self.parents[parent]
            return not (isinstance(grand, ast.expr) and any(isinstance(item, Place) for item in self.value(grand)))
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            return not all(isinstance(target, ast.Name) for target in targets)
        if isinstance(parent, ast.Call):
            called = ast.unparse(parent.func)
            return not (called in SEARCH_PATH_CALLS or called.endswith(".syspath_prepend") or _last(parent.func) in NOT_READS)
        return not isinstance(parent, (ast.Compare, ast.Expr))

    def scan(self) -> Scan:
        result = Scan()
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(_last(target) == "pytest_plugins" for target in targets if isinstance(target, ast.expr)):
                    listed = isinstance(node.value, (ast.Tuple, ast.List))
                    self._import(result, node.value.elts if listed else [node.value], node)  # type: ignore[attr-defined]
            if isinstance(node, ast.Call):
                self._load(result, node)
            elif isinstance(node, (ast.Name, ast.Attribute)) and _last(node) in {*IMPORT_CALLS, *FILE_LOADERS}:
                # Stored or passed on, so its later calls are out of sight.
                parent = self.parents[node]
                if not (isinstance(parent, ast.Call) and parent.func is node):
                    result.unknown.add(Unknown(ast.unparse(node)))
            if isinstance(node, ast.expr) and isinstance(getattr(node, "ctx", ast.Load()), ast.Load):
                places = [item for item in self.value(node) if isinstance(item, Place)]
                if places and self._is_use(node):
                    result.places.update((place, ast.unparse(node)) for place in places)
        return result

    def _import(self, result: Scan, names: list[ast.expr], node: ast.AST) -> None:
        for name in names:
            values = self.value(name)
            result.imports.update(item for item in values if isinstance(item, str))
            if not all(isinstance(item, str) for item in values):
                result.unknown.add(Unknown(ast.unparse(node)))

    def _load(self, result: Scan, node: ast.Call) -> None:
        name = self._called(node)
        if name in IMPORT_CALLS:
            self._import(result, node.args[:1] or [node], node)
        elif (name in CODE_CALLS and isinstance(node.func, ast.Name)) or self._full_name(node.func).endswith(PACKAGE_DATA):
            result.unknown.add(Unknown(ast.unparse(node)))
        elif name in FILE_LOADERS:
            position = FILE_LOADERS[name]
            values = self.value(node.args[position]) if len(node.args) > position else NOTHING
            if not all(isinstance(item, Place) and item.exact for item in values):
                result.unknown.add(Unknown(ast.unparse(node)))
        elif name == "open" and isinstance(node.func, ast.Name) and node.args:
            result.places.update(
                (Place(posixpath.normpath(item), from_cwd=True), ast.unparse(node))
                for item in self.value(node.args[0]) if isinstance(item, str) and not item.startswith("/")
            )
