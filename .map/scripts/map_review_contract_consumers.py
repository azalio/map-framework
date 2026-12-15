"""Deterministic 1-hop internal consumer graph and contract-delta analyzer for map-review (#792)."""

from __future__ import annotations

import ast
import difflib
import json
import posixpath
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION = "review_contract_consumers.v1"
MAX_CALLERS = 25
MAX_CONTRACT_DELTAS = 30
MAX_CONSUMERS_PER_DELTA = 5
MAX_PAYLOAD_BYTES = 8000
MAX_SCAN_FILE_BYTES = 512 * 1024
MAX_SCAN_FILES = 4000

_PYTHON_EXTENSIONS = frozenset({".py"})
_GO_EXTENSIONS = frozenset({".go"})
_TS_JS_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"})
_TS_PROBE_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".d.ts")
CODE_EXTENSIONS = _PYTHON_EXTENSIONS | _GO_EXTENSIONS | _TS_JS_EXTENSIONS
_SCHEMA_SCAN_EXTENSIONS = CODE_EXTENSIONS | frozenset({".json", ".yaml", ".yml"})
CLI_CONSUMER_EXTENSIONS = CODE_EXTENSIONS | frozenset(
    {".sh", ".bash", ".zsh", ".yaml", ".yml", ".json", ".toml", ".mk"}
)

_WIRE_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,63}$")
_GENERIC_WIRE_KEYS = frozenset(
    {
        "args",
        "base",
        "body",
        "code",
        "data",
        "file",
        "head",
        "info",
        "item",
        "items",
        "keys",
        "line",
        "meta",
        "mode",
        "name",
        "opts",
        "path",
        "size",
        "text",
        "type",
    }
)
_TS_RESERVED_KEYS = frozenset(
    {
        "break",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "default",
        "delete",
        "else",
        "enum",
        "export",
        "extends",
        "false",
        "finally",
        "for",
        "function",
        "if",
        "implements",
        "import",
        "in",
        "instanceof",
        "interface",
        "let",
        "new",
        "null",
        "package",
        "private",
        "protected",
        "public",
        "return",
        "static",
        "super",
        "switch",
        "this",
        "throw",
        "true",
        "try",
        "type",
        "typeof",
        "undefined",
        "var",
        "void",
        "while",
    }
)
_PYTHON_DATACLASS_BASES = frozenset({"TypedDict", "BaseModel", "NamedTuple"})
_STDLIB_NAMES: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset())

_GO_MOD_RE = re.compile(r'^\s*module\s+("?)([^\s"]+)\1', re.MULTILINE)
_GO_SINGLE_IMPORT_RE = re.compile(r'\bimport\s+(?:[A-Za-z_.]\w*\s+)?"([^"\n]+)"')
_GO_GROUP_IMPORT_RE = re.compile(r"\bimport\s*\(([^)]*)\)", re.DOTALL)
_GO_QUOTED_SPEC_RE = re.compile(r'(?:^|\s)(?:[A-Za-z_.]\w*\s+)?"([^"\n]+)"', re.MULTILINE)

_TS_IMPORT_EXPORT_RE = re.compile(
    r"""(?:^|[;\n])\s*(?:import|export)\s+(?:type\s+)?(?:(?:\*\s+as\s+[A-Za-z_$][\w$]*|[A-Za-z_$][\w$]*|\{[^}]*\}|[A-Za-z_$][\w$]*\s*,\s*\{[^}]*\})\s+from\s+)?['"]([^'"]+)['"]""",
    re.MULTILINE,
)
_TS_CALL_IMPORT_RE = re.compile(r"""\b(?:import|require)\s*\(\s*['"]([^'"]+)['"]\s*\)""")

_GO_FLAG_VAR_RE = re.compile(
    r'\bflag\.(?:(?:String|Int|Int64|Uint|Uint64|Bool|Float64|Duration|Text)Var|Var)\(\s*[^,]+,\s*"([A-Za-z0-9][A-Za-z0-9_.-]*)"'
)
_GO_FLAG_DIRECT_RE = re.compile(
    r'\bflag\.(?:String|Int|Int64|Uint|Uint64|Bool|Float64|Duration|Func)\(\s*"([A-Za-z0-9][A-Za-z0-9_.-]*)"'
)
_GO_PFLAG_VAR_RE = re.compile(
    r'\bFlags\(\)\.(?:String|Int|Int64|Uint|Uint64|Bool|Float64|Duration|StringSlice|Count)VarP?\(\s*[^,]+,\s*"([A-Za-z0-9][A-Za-z0-9_.-]*)"'
)
_GO_PFLAG_DIRECT_RE = re.compile(
    r'\bFlags\(\)\.(?:String|Int|Int64|Uint|Uint64|Bool|Float64|Duration|StringSlice|Count)P?\(\s*"([A-Za-z0-9][A-Za-z0-9_.-]*)"'
)
_GO_STRUCT_TAG_RE = re.compile(r'`[^`]*(?:json|yaml):"([^"`\n]+)"[^`]*`')
_GO_STRUCT_START_RE = re.compile(r"\btype\s+([A-Za-z_]\w*)\s+struct\s*\{")
_GO_FUNC_START_RE = re.compile(r"\bfunc\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)\s*\(")
_GO_MAP_KEY_RE = re.compile(r'(?:map\[string\][^{\n]*\{|\b[A-Za-z_]\w*\s*\[)\s*"([A-Za-z][A-Za-z0-9_.-]{1,63})"\s*(?:\]|:\s*)')
_TS_INTERFACE_START_RE = re.compile(r"\b(?:interface|type)\s+([A-Za-z_$][\w$]*)\s*(?:=\s*)?\{")
_TS_PROP_RE = re.compile(r"""(?:^|[{,;])\s*(?:readonly\s+)?(?:['"]([A-Za-z][A-Za-z0-9_.-]{1,63})['"]|([A-Za-z_$][A-Za-z0-9_$]{1,63}))\s*\??\s*:""")

_UNRESOLVED = object()


def empty_contract_consumers(*, base_available: bool = False) -> dict[str, Any]:
    """Return an empty snapshot-bound contract_consumers structure."""
    return {
        "schema_version": SCHEMA_VERSION,
        "base_available": base_available,
        "candidate_callers": [],
        "candidate_callers_total": 0,
        "candidate_callers_truncated": False,
        "contract_delta": [],
        "contract_delta_total": 0,
        "contract_delta_truncated": False,
        "truncated": False,
    }


def _is_safe_rel_path(name: str) -> bool:
    if not name or "\0" in name or name.startswith("/"):
        return False
    return not any(part in {"", ".", ".."} for part in name.split("/"))


def _read_snapshot_text(
    repo_root: Path, rel_path: str, cache: dict[str, str | None]
) -> str | None:
    if rel_path in cache:
        return cache[rel_path]
    if not _is_safe_rel_path(rel_path):
        cache[rel_path] = None
        return None
    full = repo_root / rel_path
    try:
        if full.is_symlink():
            cache[rel_path] = None
            return None
        resolved = full.resolve()
        if not resolved.is_relative_to(repo_root) or not resolved.is_file():
            cache[rel_path] = None
            return None
        if resolved.stat().st_size > MAX_SCAN_FILE_BYTES:
            cache[rel_path] = None
            return None
        raw = resolved.read_bytes()
        if b"\0" in raw:
            cache[rel_path] = None
            return None
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        text = None
    cache[rel_path] = text
    return text


def _language_for_path(rel_path: str) -> str:
    ext = PurePosixPath(rel_path).suffix.lower()
    if ext in _PYTHON_EXTENSIONS:
        return "python"
    if ext in _GO_EXTENSIONS:
        return "go"
    if ext in {".ts", ".tsx", ".mts", ".cts"}:
        return "typescript"
    if ext in {".js", ".jsx", ".mjs", ".cjs"}:
        return "javascript"
    return "other"


def _is_test_path(rel_path: str) -> bool:
    posix = PurePosixPath(rel_path)
    name = posix.name
    if (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.go"))
        or ".test." in name
        or ".spec." in name
    ):
        return True
    lower_parts = {part.lower() for part in posix.parts[:-1]}
    return bool(lower_parts & {"test", "tests", "__tests__"})


def _strip_c_style_comments(text: str, *, allow_backtick: bool = True) -> str:
    """Replace // and /* ... */ comments with spaces while preserving line numbers and literals."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_quote = ""
    escaped = False
    while i < n:
        ch = text[i]
        if in_quote:
            out.append(ch)
            if in_quote == "`":
                if ch == "`":
                    in_quote = ""
            elif escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote or ch == "\n":
                in_quote = ""
            i += 1
            continue
        if ch in {'"', "'"} or (allow_backtick and ch == "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            if i + 1 < n:
                out.append("  ")
                i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _python_module_roots_for_caller(
    caller_path: str, changed_py: set[str]
) -> list[str]:
    """Return directory prefixes from which ``caller_path`` may resolve absolute imports."""
    parents: list[str] = []
    cur = PurePosixPath(caller_path).parent
    while True:
        prefix = "" if cur.as_posix() == "." else cur.as_posix()
        parents.append(prefix)
        src_prefix = f"{prefix}/src" if prefix else "src"
        if any(p.startswith(src_prefix + "/") for p in changed_py):
            parents.append(src_prefix)
        if not prefix:
            break
        cur = cur.parent
    # Deduplicate while keeping order (closest ancestor first, repo root/src included).
    return list(dict.fromkeys(parents))


def _resolve_python_abs(
    module_name: str,
    roots: list[str],
    changed_lookup: dict[str, str],
    *,
    allow_single_stdlib: bool,
) -> set[str]:
    if not module_name:
        return set()
    rel_stem = module_name.replace(".", "/")
    is_single = "." not in module_name
    matched: set[str] = set()
    for root in roots:
        if is_single and root not in {"", "src"} and not allow_single_stdlib and module_name in _STDLIB_NAMES:
            continue
        base = f"{root}/{rel_stem}" if root else rel_stem
        for candidate in (f"{base}.py", f"{base}/__init__.py"):
            if candidate in changed_lookup:
                matched.add(changed_lookup[candidate])
    return matched


def _resolve_python_rel(
    caller_path: str,
    level: int,
    module_name: str | None,
    aliases: list[str],
    changed_lookup: dict[str, str],
) -> set[str]:
    pkg = PurePosixPath(caller_path).parent
    for _ in range(level - 1):
        if pkg.as_posix() == ".":
            return set()
        pkg = pkg.parent
    base_parts = [] if pkg.as_posix() == "." else list(pkg.parts)
    mod_parts = module_name.split(".") if module_name else []
    probe_parts_list: list[list[str]] = []
    if mod_parts:
        probe_parts_list.append(base_parts + mod_parts)
        for alias in aliases:
            if alias and alias != "*":
                probe_parts_list.append(base_parts + mod_parts + [alias])
    else:
        if base_parts:
            probe_parts_list.append(base_parts)
        for alias in aliases:
            if alias and alias != "*":
                probe_parts_list.append(base_parts + [alias])
    matched: set[str] = set()
    for parts in probe_parts_list:
        if not parts:
            continue
        rel = "/".join(parts)
        for candidate in (f"{rel}.py", f"{rel}/__init__.py"):
            if candidate in changed_lookup:
                matched.add(changed_lookup[candidate])
    return matched


def _python_imports_targets(
    caller_path: str,
    text: str,
    changed_py: set[str],
    changed_lookup: dict[str, str],
) -> set[str]:
    if "import" not in text:
        return set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    roots = _python_module_roots_for_caller(caller_path, changed_py)
    matched: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                matched.update(
                    _resolve_python_abs(
                        alias.name,
                        roots,
                        changed_lookup,
                        allow_single_stdlib=False,
                    )
                )
        elif isinstance(node, ast.ImportFrom):
            aliases = [alias.name for alias in node.names]
            if node.level > 0:
                matched.update(
                    _resolve_python_rel(
                        caller_path, node.level, node.module, aliases, changed_lookup
                    )
                )
            elif node.module:
                matched.update(
                    _resolve_python_abs(
                        node.module,
                        roots,
                        changed_lookup,
                        allow_single_stdlib=True,
                    )
                )
                for alias in aliases:
                    if alias and alias != "*":
                        matched.update(
                            _resolve_python_abs(
                                f"{node.module}.{alias}",
                                roots,
                                changed_lookup,
                                allow_single_stdlib=True,
                            )
                        )
    return matched


def _load_go_modules(
    repo_root: Path, context_files: list[str], cache: dict[str, str | None]
) -> list[tuple[str, str]]:
    modules: list[tuple[str, str]] = []
    for path in context_files:
        if PurePosixPath(path).name != "go.mod":
            continue
        text = _read_snapshot_text(repo_root, path, cache)
        if not text:
            continue
        match = _GO_MOD_RE.search(text)
        if not match:
            continue
        parent = PurePosixPath(path).parent.as_posix()
        mod_dir = "" if parent == "." else parent
        modules.append((mod_dir, match.group(2)))
    modules.sort(key=lambda item: len(item[0]), reverse=True)
    return modules


def _go_import_path_for_file(
    rel_path: str, go_modules: list[tuple[str, str]]
) -> tuple[str, str]:
    parent = PurePosixPath(rel_path).parent.as_posix()
    pkg_dir = "" if parent == "." else parent
    for mod_dir, mod_name in go_modules:
        if not mod_dir or pkg_dir == mod_dir or pkg_dir.startswith(mod_dir + "/"):
            rel_pkg = (
                pkg_dir
                if not mod_dir
                else ("" if pkg_dir == mod_dir else pkg_dir[len(mod_dir) + 1 :])
            )
            import_path = f"{mod_name}/{rel_pkg}" if rel_pkg else mod_name
            return pkg_dir, import_path
    return pkg_dir, ""


def _go_imports_targets(
    caller_path: str,
    text: str,
    go_import_to_targets: dict[str, set[str]],
    go_dir_to_targets: dict[str, set[str]],
) -> tuple[set[str], str]:
    caller_dir_raw = PurePosixPath(caller_path).parent.as_posix()
    caller_dir = "" if caller_dir_raw == "." else caller_dir_raw
    if caller_path.endswith("_test.go") and caller_dir in go_dir_to_targets:
        return set(go_dir_to_targets[caller_dir]), "same_go_package"
    if "import" not in text:
        return set(), "import"
    stripped = _strip_c_style_comments(text, allow_backtick=True)
    specs: list[str] = _GO_SINGLE_IMPORT_RE.findall(stripped)
    for block in _GO_GROUP_IMPORT_RE.findall(stripped):
        specs.extend(_GO_QUOTED_SPEC_RE.findall(block))
    matched: set[str] = set()
    for spec in specs:
        if spec in go_import_to_targets:
            matched.update(go_import_to_targets[spec])
        elif not go_import_to_targets:
            for pkg_dir, targets in go_dir_to_targets.items():
                if pkg_dir and (spec == pkg_dir or spec.endswith("/" + pkg_dir)):
                    matched.update(targets)
    return matched, "import"


def _load_ts_configs(
    repo_root: Path, context_files: list[str], cache: dict[str, str | None]
) -> tuple[list[tuple[str, str, dict[str, list[str]]]], list[tuple[str, str]]]:
    tsconfigs: list[tuple[str, str, dict[str, list[str]]]] = []
    pkg_names: list[tuple[str, str]] = []
    for path in context_files:
        name = PurePosixPath(path).name
        if name in {"tsconfig.json", "jsconfig.json"}:
            text = _read_snapshot_text(repo_root, path, cache)
            if not text:
                continue
            try:
                data = json.loads(_strip_c_style_comments(text, allow_backtick=False))
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            opts = data.get("compilerOptions")
            if not isinstance(opts, dict):
                continue
            parent = PurePosixPath(path).parent.as_posix()
            cfg_dir = "" if parent == "." else parent
            base_raw = opts.get("baseUrl")
            if isinstance(base_raw, str):
                joined = f"{cfg_dir}/{base_raw}" if cfg_dir else base_raw
                norm_base = posixpath.normpath(joined)
                base_url = "" if norm_base == "." else norm_base
            else:
                base_url = cfg_dir
            paths_raw = opts.get("paths")
            paths_map: dict[str, list[str]] = {}
            if isinstance(paths_raw, dict):
                for key, vals in paths_raw.items():
                    if isinstance(key, str) and isinstance(vals, list):
                        clean_vals = [v for v in vals if isinstance(v, str)]
                        if clean_vals:
                            paths_map[key] = clean_vals
            tsconfigs.append((cfg_dir, base_url, paths_map))
        elif name == "package.json":
            text = _read_snapshot_text(repo_root, path, cache)
            if not text:
                continue
            try:
                data = json.loads(text)
            except ValueError:
                continue
            pkg_name = data.get("name") if isinstance(data, dict) else None
            if isinstance(pkg_name, str) and pkg_name:
                parent = PurePosixPath(path).parent.as_posix()
                pkg_dir = "" if parent == "." else parent
                pkg_names.append((pkg_dir, pkg_name))
    tsconfigs.sort(key=lambda item: len(item[0]), reverse=True)
    pkg_names.sort(key=lambda item: len(item[1]), reverse=True)
    return tsconfigs, pkg_names


def _probe_ts_candidates(base_path: str, changed_lookup: dict[str, str]) -> set[str]:
    norm = posixpath.normpath(base_path.lstrip("/"))
    if norm.startswith(".."):
        return set()
    stem = norm
    for ext in _TS_PROBE_EXTENSIONS:
        if norm.endswith(ext):
            stem = norm[: -len(ext)]
            break
    probes = [norm]
    for ext in _TS_PROBE_EXTENSIONS:
        probes.append(f"{stem}{ext}")
        probes.append(f"{norm}/index{ext}")
        probes.append(f"{stem}/index{ext}")
    return {changed_lookup[p] for p in probes if p in changed_lookup}


def _ts_imports_targets(
    caller_path: str,
    text: str,
    changed_lookup: dict[str, str],
    tsconfigs: list[tuple[str, str, dict[str, list[str]]]],
    pkg_names: list[tuple[str, str]],
) -> set[str]:
    if "import" not in text and "require" not in text and "export" not in text:
        return set()
    stripped = _strip_c_style_comments(text, allow_backtick=False)
    specs = _TS_IMPORT_EXPORT_RE.findall(stripped) + _TS_CALL_IMPORT_RE.findall(stripped)
    if not specs:
        return set()
    caller_dir = PurePosixPath(caller_path).parent.as_posix()
    caller_dir = "" if caller_dir == "." else caller_dir
    matched: set[str] = set()
    for spec in specs:
        if spec.startswith(("./", "../")):
            joined = f"{caller_dir}/{spec}" if caller_dir else spec
            matched.update(_probe_ts_candidates(joined, changed_lookup))
            continue
        for cfg_dir, base_url, paths_map in tsconfigs:
            if cfg_dir and caller_dir != cfg_dir and not caller_dir.startswith(cfg_dir + "/"):
                continue
            for pattern, targets in paths_map.items():
                if "*" in pattern:
                    prefix, _, suffix = pattern.partition("*")
                    if spec.startswith(prefix) and spec.endswith(suffix) and len(spec) >= len(prefix) + len(suffix):
                        captured = spec[len(prefix) : len(spec) - len(suffix) if suffix else None]
                        for tgt in targets:
                            mapped = tgt.replace("*", captured, 1)
                            joined = f"{base_url}/{mapped}" if base_url else mapped
                            matched.update(_probe_ts_candidates(joined, changed_lookup))
                elif spec == pattern:
                    for tgt in targets:
                        joined = f"{base_url}/{tgt}" if base_url else tgt
                        matched.update(_probe_ts_candidates(joined, changed_lookup))
            if base_url:
                matched.update(_probe_ts_candidates(f"{base_url}/{spec}", changed_lookup))
        for pkg_dir, pkg_name in pkg_names:
            if spec == pkg_name:
                base_probes = [f"{pkg_dir}/index", f"{pkg_dir}/src/index"] if pkg_dir else ["index", "src/index"]
                for bp in base_probes:
                    matched.update(_probe_ts_candidates(bp, changed_lookup))
            elif spec.startswith(pkg_name + "/"):
                rest = spec[len(pkg_name) + 1 :]
                for root in (pkg_dir, f"{pkg_dir}/src" if pkg_dir else "src"):
                    bp = f"{root}/{rest}" if root else rest
                    matched.update(_probe_ts_candidates(bp, changed_lookup))
        matched.update(_probe_ts_candidates(spec, changed_lookup))
    return matched


def _paired_test_stem(rel_path: str) -> str:
    posix = PurePosixPath(rel_path)
    stem = posix.stem
    if stem == "__init__":
        stem = posix.parent.name
    return stem


def _is_paired_test_match(test_path: str, target_path: str) -> bool:
    if _language_for_path(test_path) != _language_for_path(target_path):
        return False
    target_stem = _paired_test_stem(target_path)
    if len(target_stem) < 3:
        return False
    test_stem = PurePosixPath(test_path).stem
    return test_stem in {
        f"test_{target_stem}",
        f"{target_stem}_test",
        f"{target_stem}.test",
        f"{target_stem}.spec",
    }


def _collect_candidate_callers(
    repo_root: Path,
    untouched_paths: list[str],
    changed_targets: set[str],
    rename_map: dict[str, str],
    context_files: list[str],
    cache: dict[str, str | None],
) -> tuple[list[dict[str, Any]], dict[str, set[str]], bool]:
    """Find 1-hop untouched callers and paired tests importing changed modules/packages."""
    py_lookup: dict[str, str] = {}
    ts_lookup: dict[str, str] = {}
    go_targets: dict[str, str] = {}
    for path in sorted(changed_targets):
        canonical = rename_map.get(path, path)
        ext = PurePosixPath(path).suffix.lower()
        if ext in _PYTHON_EXTENSIONS:
            py_lookup[path] = canonical
        elif ext in _TS_JS_EXTENSIONS:
            ts_lookup[path] = canonical
        elif ext in _GO_EXTENSIONS:
            go_targets[path] = canonical
    changed_py = set(py_lookup)
    changed_non_test_code = [
        p
        for p in sorted(changed_targets)
        if PurePosixPath(p).suffix.lower() in CODE_EXTENSIONS and not _is_test_path(p)
    ]

    go_modules = _load_go_modules(repo_root, context_files, cache) if go_targets else []
    go_import_to_targets: dict[str, set[str]] = {}
    go_dir_to_targets: dict[str, set[str]] = {}
    for gpath, canonical in go_targets.items():
        pkg_dir, imp = _go_import_path_for_file(gpath, go_modules)
        go_dir_to_targets.setdefault(pkg_dir, set()).add(canonical)
        if imp:
            go_import_to_targets.setdefault(imp, set()).add(canonical)

    tsconfigs: list[tuple[str, str, dict[str, list[str]]]] = []
    pkg_names: list[tuple[str, str]] = []
    if ts_lookup:
        tsconfigs, pkg_names = _load_ts_configs(repo_root, context_files, cache)

    scan_paths = [
        p
        for p in untouched_paths
        if PurePosixPath(p).suffix.lower() in CODE_EXTENSIONS
    ]
    scan_truncated = len(scan_paths) > MAX_SCAN_FILES
    callers: list[dict[str, Any]] = []
    direct_callers_by_target: dict[str, set[str]] = {}

    for cpath in scan_paths[:MAX_SCAN_FILES]:
        lang = _language_for_path(cpath)
        ext = PurePosixPath(cpath).suffix.lower()
        matched_targets: set[str] = set()
        via = "import"
        if ext in _PYTHON_EXTENSIONS and py_lookup:
            text = _read_snapshot_text(repo_root, cpath, cache)
            if text:
                matched_targets = _python_imports_targets(cpath, text, changed_py, py_lookup)
        elif ext in _GO_EXTENSIONS and go_targets:
            text = _read_snapshot_text(repo_root, cpath, cache)
            if text:
                matched_targets, via = _go_imports_targets(
                    cpath, text, go_import_to_targets, go_dir_to_targets
                )
        elif ext in _TS_JS_EXTENSIONS and ts_lookup:
            text = _read_snapshot_text(repo_root, cpath, cache)
            if text:
                matched_targets = _ts_imports_targets(
                    cpath, text, ts_lookup, tsconfigs, pkg_names
                )

        if matched_targets:
            for tgt in matched_targets:
                direct_callers_by_target.setdefault(tgt, set()).add(cpath)
            kind = "paired_test" if _is_test_path(cpath) else "caller"
            callers.append(
                {
                    "resource_id": f"repo:{cpath}",
                    "path": cpath,
                    "kind": kind,
                    "language": lang,
                    "via": via,
                    "targets": sorted(matched_targets)[:5],
                }
            )
            continue

        if _is_test_path(cpath):
            paired = {
                rename_map.get(tgt, tgt)
                for tgt in changed_non_test_code
                if _is_paired_test_match(cpath, tgt)
            }
            if paired:
                callers.append(
                    {
                        "resource_id": f"repo:{cpath}",
                        "path": cpath,
                        "kind": "paired_test",
                        "language": lang,
                        "via": "paired_name",
                        "targets": sorted(paired)[:5],
                    }
                )

    callers.sort(
        key=lambda row: (
            0 if row["kind"] == "caller" else (1 if row["via"] != "paired_name" else 2),
            -len(row["targets"]),
            row["path"],
        )
    )
    return callers, direct_callers_by_target, scan_truncated


def _eval_schema_ast(
    node: ast.AST, env_values: dict[str, Any], depth: int = 0
) -> Any:
    if depth > 24:
        return _UNRESOLVED
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return env_values.get(node.id, _UNRESOLVED)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [_eval_schema_ast(item, env_values, depth + 1) for item in node.elts]
    if isinstance(node, ast.Dict):
        out: dict[str, Any] = {}
        for key, val in zip(node.keys, node.values, strict=True):
            if key is None:
                spread = _eval_schema_ast(val, env_values, depth + 1)
                if isinstance(spread, dict):
                    out.update(spread)
                continue
            eval_key = _eval_schema_ast(key, env_values, depth + 1)
            if isinstance(eval_key, str):
                out[eval_key] = _eval_schema_ast(val, env_values, depth + 1)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _eval_schema_ast(node.left, env_values, depth + 1)
        right = _eval_schema_ast(node.right, env_values, depth + 1)
        if isinstance(left, dict) and isinstance(right, dict):
            return {**left, **right}
    return _UNRESOLVED


def _looks_like_json_schema(name: str, obj: Any, *, explicit_file: bool = False) -> bool:
    if not isinstance(obj, dict):
        return False
    has_schema_keywords = (
        "$schema" in obj
        or "properties" in obj
        or "required" in obj
        or "$defs" in obj
        or "definitions" in obj
    )
    if not has_schema_keywords:
        return False
    if explicit_file or "$schema" in obj:
        return True
    if obj.get("type") == "object" and ("properties" in obj or "required" in obj):
        return True
    return "schema" in name.lower() and ("properties" in obj or "required" in obj)


def _extract_schemas_from_text(rel_path: str, text: str) -> dict[str, dict[str, Any]]:
    ext = PurePosixPath(rel_path).suffix.lower()
    if ext == ".json":
        if not text.strip():
            return {}
        try:
            loaded = json.loads(text)
        except ValueError:
            return {}
        name = PurePosixPath(rel_path).name
        explicit = rel_path.endswith(".schema.json")
        if _looks_like_json_schema(name, loaded, explicit_file=explicit):
            return {name: loaded}
        return {}
    if ext not in _PYTHON_EXTENSIONS or not text.strip():
        return {}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    env_values: dict[str, Any] = {}
    schemas: dict[str, dict[str, Any]] = {}

    def record_assign(target: ast.AST, value: ast.AST | None) -> None:
        if value is None or not isinstance(target, ast.Name):
            return
        evaluated = _eval_schema_ast(value, env_values)
        if evaluated is not _UNRESOLVED:
            env_values[target.id] = evaluated
        if _looks_like_json_schema(target.id, evaluated):
            schemas[target.id] = evaluated

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                record_assign(tgt, stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            record_assign(stmt.target, stmt.value)
        elif isinstance(stmt, ast.ClassDef):
            for sub in stmt.body:
                if isinstance(sub, ast.Assign):
                    for tgt in sub.targets:
                        record_assign(tgt, sub.value)
                elif isinstance(sub, ast.AnnAssign):
                    record_assign(sub.target, sub.value)
    return schemas


def _closest_match(needle: str, pool: list[str], *, cutoff: float = 0.55) -> str | None:
    if not pool:
        return None
    matches = difflib.get_close_matches(needle, pool, n=1, cutoff=cutoff)
    if matches:
        return matches[0]
    needle_tokens = set(re.split(r"[_.-]+", needle.lower())) - {""}
    if not needle_tokens:
        return None
    best: tuple[int, str] | None = None
    for item in pool:
        item_tokens = set(re.split(r"[_.-]+", item.lower())) - {""}
        overlap = len(needle_tokens & item_tokens)
        if overlap > 0 and (best is None or overlap > best[0]):
            best = (overlap, item)
    return best[1] if best else None


def _diff_json_schema_objects(
    schema_name: str,
    file_path: str,
    base_obj: dict[str, Any],
    curr_obj: dict[str, Any],
    pointer: str,
    findings: list[dict[str, Any]],
) -> None:
    base_props = base_obj.get("properties")
    curr_props = curr_obj.get("properties")
    if isinstance(base_props, dict) and isinstance(curr_props, dict):
        removed = sorted(k for k in base_props if isinstance(k, str) and k not in curr_props)
        added = sorted(k for k in curr_props if isinstance(k, str) and k not in base_props)
        unused_added = list(added)
        for prop in removed:
            cand: str | None = None
            if len(removed) == 1 and len(unused_added) == 1:
                cand = unused_added.pop(0)
            else:
                cand = _closest_match(prop, unused_added, cutoff=0.5)
                if cand and cand in unused_added:
                    unused_added.remove(cand)
            findings.append(
                {
                    "kind": "json_schema",
                    "change_type": "property_removed",
                    "file": file_path,
                    "schema": schema_name,
                    "symbol": f"{pointer}.properties.{prop}",
                    "key": prop,
                    "base": prop,
                    "current": cand,
                    "change": f"{prop} -> {cand}" if cand else f"{prop} -> removed",
                    **({"nearest_candidate": cand} if cand else {}),
                }
            )
        for prop in sorted(set(base_props) & set(curr_props)):
            if isinstance(prop, str) and isinstance(base_props[prop], dict) and isinstance(curr_props[prop], dict):
                _diff_json_schema_objects(
                    schema_name,
                    file_path,
                    base_props[prop],
                    curr_props[prop],
                    f"{pointer}.properties.{prop}",
                    findings,
                )

    base_req_raw = base_obj.get("required")
    curr_req_raw = curr_obj.get("required")
    base_req = {x for x in base_req_raw if isinstance(x, str)} if isinstance(base_req_raw, list) else set()
    curr_req = {x for x in curr_req_raw if isinstance(x, str)} if isinstance(curr_req_raw, list) else set()
    for req in sorted(curr_req - base_req):
        findings.append(
            {
                "kind": "json_schema",
                "change_type": "required_added",
                "file": file_path,
                "schema": schema_name,
                "symbol": f"{pointer}.required.{req}",
                "key": req,
                "base": "optional",
                "current": "required",
                "change": "optional -> required",
            }
        )

    for subkey in ("$defs", "definitions"):
        b_defs = base_obj.get(subkey)
        c_defs = curr_obj.get(subkey)
        if isinstance(b_defs, dict) and isinstance(c_defs, dict):
            for name in sorted(set(b_defs) & set(c_defs)):
                if isinstance(name, str) and isinstance(b_defs[name], dict) and isinstance(c_defs[name], dict):
                    _diff_json_schema_objects(
                        schema_name,
                        file_path,
                        b_defs[name],
                        c_defs[name],
                        f"{pointer}.{subkey}.{name}",
                        findings,
                    )

    for subkey in ("items", "additionalProperties"):
        b_sub = base_obj.get(subkey)
        c_sub = curr_obj.get(subkey)
        if isinstance(b_sub, dict) and isinstance(c_sub, dict):
            _diff_json_schema_objects(
                schema_name, file_path, b_sub, c_sub, f"{pointer}.{subkey}", findings
            )


def _call_attr_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_typer_option_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "Option"
    if isinstance(func, ast.Attribute):
        return func.attr == "Option"
    return False


def _extract_typer_option_from_annotation(ann: ast.AST | None) -> ast.Call | None:
    if not isinstance(ann, ast.Subscript):
        return None
    val = ann.value
    is_annotated = (isinstance(val, ast.Name) and val.id == "Annotated") or (
        isinstance(val, ast.Attribute) and val.attr == "Annotated"
    )
    if not is_annotated:
        return None
    if isinstance(ann.slice, ast.Tuple):
        for item in ann.slice.elts[1:]:
            if _is_typer_option_call(item):
                return cast_call(item)
    return None


def cast_call(node: ast.AST) -> ast.Call:
    assert isinstance(node, ast.Call)
    return node


def _select_cli_flags(call: ast.Call) -> list[str]:
    raw_opts = [
        arg.value
        for arg in call.args
        if isinstance(arg, ast.Constant)
        and isinstance(arg.value, str)
        and arg.value.startswith("-")
    ]
    explicit_long = [flag for flag in raw_opts if flag.startswith("--")]
    return explicit_long or raw_opts


def _extract_cli_flags(rel_path: str, text: str) -> dict[str, str]:
    """Return mapping flag -> enclosing scope name."""
    ext = PurePosixPath(rel_path).suffix.lower()
    flags: dict[str, str] = {}
    if ext in _PYTHON_EXTENSIONS:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return flags

        def visit_stmt(node: ast.AST, scope: str) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_scope = f"{scope}.{node.name}" if scope else node.name
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and _call_attr_name(dec.func) == "option":
                        for opt in _select_cli_flags(dec):
                            flags[opt] = fn_scope
                pos_args = list(node.args.posonlyargs) + list(node.args.args)
                defaults = [None] * (len(pos_args) - len(node.args.defaults)) + list(node.args.defaults)
                all_params: list[tuple[ast.arg, ast.expr | None]] = list(zip(pos_args, defaults, strict=True))
                all_params.extend(zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True))
                for param, default in all_params:
                    opt_call: ast.Call | None = None
                    if default is not None and _is_typer_option_call(default):
                        opt_call = cast_call(default)
                    else:
                        opt_call = _extract_typer_option_from_annotation(param.annotation)
                    if opt_call is not None:
                        chosen = _select_cli_flags(opt_call)
                        if chosen:
                            for flag in chosen:
                                flags[flag] = fn_scope
                        else:
                            flags["--" + param.arg.replace("_", "-")] = fn_scope
                for child in ast.iter_child_nodes(node):
                    visit_stmt(child, fn_scope)
                return
            if isinstance(node, ast.ClassDef):
                cls_scope = f"{scope}.{node.name}" if scope else node.name
                for child in node.body:
                    visit_stmt(child, cls_scope)
                return
            if isinstance(node, ast.Call) and _call_attr_name(node.func) == "add_argument":
                for opt in _select_cli_flags(node):
                    flags[opt] = scope or "<module>"
            for child in ast.iter_child_nodes(node):
                visit_stmt(child, scope)

        visit_stmt(tree, "")
        return flags

    if ext in _GO_EXTENSIONS:
        stripped = _strip_c_style_comments(text, allow_backtick=True)
        for regex in (_GO_FLAG_VAR_RE, _GO_FLAG_DIRECT_RE, _GO_PFLAG_VAR_RE, _GO_PFLAG_DIRECT_RE):
            for match in regex.finditer(stripped):
                flag_name = match.group(1)
                if flag_name:
                    flags[f"--{flag_name}"] = "go_flag"
    return flags


def _search_cli_flag_consumers(
    repo_root: Path,
    flag: str,
    source_path: str,
    untouched_paths: list[str],
    cache: dict[str, str | None],
) -> list[dict[str, Any]]:
    bare = flag.lstrip("-")
    if not bare:
        return []
    if flag.startswith("--"):
        pattern = re.compile(rf"(?<![A-Za-z0-9_])--?{re.escape(bare)}(?![A-Za-z0-9_-])")
    else:
        pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])")
    matches: list[dict[str, Any]] = []
    for cpath in untouched_paths:
        if cpath == source_path:
            continue
        posix = PurePosixPath(cpath)
        if posix.suffix.lower() not in CLI_CONSUMER_EXTENSIONS and posix.name != "Makefile":
            continue
        text = _read_snapshot_text(repo_root, cpath, cache)
        if not text or bare not in text:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                matches.append(
                    {
                        "path": cpath,
                        "resource_id": f"repo:{cpath}",
                        "line": lineno,
                        "scope": "untouched",
                    }
                )
                break
        if len(matches) >= MAX_CONSUMERS_PER_DELTA:
            break
    return matches


def _extract_python_wire_keys(
    text: str, schema_names: set[str]
) -> tuple[dict[str, set[str]], set[str]]:
    """Return ({key: {scopes...}}, typed_attribute_keys) for a Python file."""
    keys: dict[str, set[str]] = {}
    typed_keys: set[str] = set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return keys, typed_keys

    def add_key(key: str, scope: str, *, typed: bool = False) -> None:
        if not _WIRE_KEY_RE.match(key):
            return
        if key.startswith("__") and key.endswith("__"):
            return
        keys.setdefault(key, set()).add(scope or "<module>")
        if typed:
            typed_keys.add(key)

    def class_is_model(cls: ast.ClassDef) -> bool:
        for base in cls.bases:
            if _call_attr_name(base) in _PYTHON_DATACLASS_BASES:
                return True
        return any(_call_attr_name(dec.func if isinstance(dec, ast.Call) else dec) == "dataclass" for dec in cls.decorator_list)

    def walk_node(node: ast.AST, scope: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_scope = f"{scope}.{node.name}" if scope else node.name
            for child in ast.iter_child_nodes(node):
                walk_node(child, fn_scope)
            return
        if isinstance(node, ast.ClassDef):
            cls_scope = f"{scope}.{node.name}" if scope else node.name
            is_model = class_is_model(node)
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and is_model and isinstance(stmt.target, ast.Name):
                    add_key(stmt.target.id, cls_scope, typed=True)
                walk_node(stmt, cls_scope)
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in schema_names for t in targets):
                return
            for tgt in targets:
                if isinstance(tgt, ast.Subscript) and isinstance(tgt.slice, ast.Constant) and isinstance(tgt.slice.value, str):
                    add_key(tgt.slice.value, scope)
            if node.value is not None:
                walk_node(node.value, scope)
            return
        if isinstance(node, ast.Dict):
            for k in node.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    add_key(k.value, scope)
        elif isinstance(node, ast.Call):
            attr = _call_attr_name(node.func)
            if attr == "dict":
                for kw in node.keywords:
                    if kw.arg:
                        add_key(kw.arg, scope)
            elif attr == "setdefault" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    add_key(arg0.value, scope)
        for child in ast.iter_child_nodes(node):
            walk_node(child, scope)

    walk_node(tree, "")
    return keys, typed_keys


def _extract_go_wire_keys(text: str) -> tuple[dict[str, set[str]], set[str]]:
    keys: dict[str, set[str]] = {}
    scope = "<package>"
    lines = _strip_c_style_comments(text, allow_backtick=False).splitlines()
    for line in lines:
        sm = _GO_STRUCT_START_RE.search(line)
        if sm:
            scope = sm.group(1)
        fm = _GO_FUNC_START_RE.search(line)
        if fm:
            scope = fm.group(1)
        for tm in _GO_STRUCT_TAG_RE.finditer(line):
            tag_val = tm.group(1).split(",", 1)[0].strip()
            if tag_val and tag_val != "-" and _WIRE_KEY_RE.match(tag_val):
                keys.setdefault(tag_val, set()).add(scope)
        for mm in _GO_MAP_KEY_RE.finditer(line):
            k = mm.group(1)
            if _WIRE_KEY_RE.match(k):
                keys.setdefault(k, set()).add(scope)
    return keys, set()


def _extract_ts_wire_keys(text: str) -> tuple[dict[str, set[str]], set[str]]:
    keys: dict[str, set[str]] = {}
    scope = "<module>"
    stripped = _strip_c_style_comments(text, allow_backtick=False)
    for line in stripped.splitlines():
        im = _TS_INTERFACE_START_RE.search(line)
        if im:
            scope = im.group(1)
        fnm = re.search(r"\b(?:function|const|class)\s+([A-Za-z_$][\w$]*)", line)
        if fnm and ("=>" in line or "(" in line or "{" in line):
            scope = fnm.group(1)
        for pm in _TS_PROP_RE.finditer(line):
            k = pm.group(1) or pm.group(2)
            if k and k not in _TS_RESERVED_KEYS and _WIRE_KEY_RE.match(k):
                keys.setdefault(k, set()).add(scope)
    return keys, set()


def _extract_wire_keys(
    rel_path: str, text: str, schema_names: set[str]
) -> tuple[dict[str, set[str]], set[str]]:
    ext = PurePosixPath(rel_path).suffix.lower()
    if ext in _PYTHON_EXTENSIONS:
        return _extract_python_wire_keys(text, schema_names)
    if ext in _GO_EXTENSIONS:
        return _extract_go_wire_keys(text)
    if ext in _TS_JS_EXTENSIONS:
        return _extract_ts_wire_keys(text)
    return {}, set()


def _find_python_key_read_line(
    text: str, key: str, *, allow_attr: bool
) -> int | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    best: int | None = None

    def consider(lineno: int | None) -> None:
        nonlocal best
        if lineno is not None and (best is None or lineno < best):
            best = lineno

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == key
        ):
            consider(getattr(node, "lineno", None))
        elif isinstance(node, ast.Call):
            name = _call_attr_name(node.func)
            if name in {"get", "pop"} and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and arg0.value == key:
                    consider(getattr(node, "lineno", None))
            elif name == "getattr" and len(node.args) >= 2:
                arg1 = node.args[1]
                if isinstance(arg1, ast.Constant) and arg1.value == key:
                    consider(getattr(node, "lineno", None))
        elif isinstance(node, ast.Compare):
            if (
                any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
                and isinstance(node.left, ast.Constant)
                and node.left.value == key
            ):
                consider(getattr(node, "lineno", None))
        elif (
            allow_attr
            and isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node.attr == key
        ):
            consider(getattr(node, "lineno", None))
    return best


def _find_go_key_read_line(text: str, key: str) -> int | None:
    esc = re.escape(key)
    subscript_re = re.compile(rf'\[\s*"{esc}"\s*\](?!\s*=(?!=))')
    tag_re = re.compile(rf'`[^`]*(?:json|yaml):"{esc}(?:,|")[^`]*`')
    for lineno, line in enumerate(_strip_c_style_comments(text, allow_backtick=False).splitlines(), 1):
        if subscript_re.search(line) or tag_re.search(line):
            return lineno
    return None


def _find_ts_key_read_line(text: str, key: str, *, allow_attr: bool) -> int | None:
    esc = re.escape(key)
    subscript_re = re.compile(rf"""\[\s*['"]{esc}['"]\s*\](?!\s*=(?!=))""")
    attr_re = re.compile(rf"(?:\.|{{\s*(?:[^}}]*,\s*)?){esc}\b(?!\s*:)") if allow_attr else None
    for lineno, line in enumerate(_strip_c_style_comments(text, allow_backtick=False).splitlines(), 1):
        if subscript_re.search(line) or (attr_re is not None and attr_re.search(line)):
            return lineno
    return None


def _search_wire_key_consumers(
    repo_root: Path,
    source_path: str,
    key: str,
    *,
    is_typed: bool,
    direct_callers: set[str],
    untouched_paths: list[str],
    changed_current_texts: dict[str, str],
    cache: dict[str, str | None],
) -> list[dict[str, Any]]:
    is_generic = key in _GENERIC_WIRE_KEYS or len(key) < 4
    ordered_untouched = sorted(
        (p for p in untouched_paths if p != source_path and PurePosixPath(p).suffix.lower() in CODE_EXTENSIONS),
        key=lambda p: (0 if p in direct_callers else 1, p),
    )
    consumers: list[dict[str, Any]] = []

    def inspect_text(cpath: str, text: str, scope_label: str) -> None:
        if key not in text:
            return
        imports_source = cpath in direct_callers
        if is_generic and not imports_source:
            return
        ext = PurePosixPath(cpath).suffix.lower()
        lineno: int | None = None
        if ext in _PYTHON_EXTENSIONS:
            lineno = _find_python_key_read_line(text, key, allow_attr=imports_source or is_typed)
        elif ext in _GO_EXTENSIONS:
            lineno = _find_go_key_read_line(text, key)
        elif ext in _TS_JS_EXTENSIONS:
            lineno = _find_ts_key_read_line(text, key, allow_attr=imports_source)
        if lineno is not None:
            entry: dict[str, Any] = {"path": cpath, "line": lineno, "scope": scope_label}
            if scope_label == "untouched":
                entry["resource_id"] = f"repo:{cpath}"
            consumers.append(entry)

    for cpath in ordered_untouched[:MAX_SCAN_FILES]:
        text = _read_snapshot_text(repo_root, cpath, cache)
        if text:
            inspect_text(cpath, text, "untouched")
        if len(consumers) >= MAX_CONSUMERS_PER_DELTA:
            return consumers

    for spath, stext in sorted(changed_current_texts.items()):
        if spath == source_path:
            continue
        inspect_text(spath, stext, "changed_sibling")
        if len(consumers) >= MAX_CONSUMERS_PER_DELTA:
            break
    return consumers


def _schema_consumers(
    repo_root: Path,
    source_path: str,
    schema_name: str,
    key_name: str,
    direct_callers: set[str],
    untouched_paths: list[str],
    cache: dict[str, str | None],
) -> list[dict[str, Any]]:
    consumers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cpath in sorted(direct_callers):
        if cpath == source_path or cpath in seen:
            continue
        consumers.append({"path": cpath, "resource_id": f"repo:{cpath}", "scope": "untouched"})
        seen.add(cpath)
        if len(consumers) >= MAX_CONSUMERS_PER_DELTA:
            return consumers
    schema_stem = PurePosixPath(source_path).name
    schema_refs_without_key: list[dict[str, Any]] = []
    for cpath in untouched_paths:
        if cpath == source_path or cpath in seen:
            continue
        if PurePosixPath(cpath).suffix.lower() not in _SCHEMA_SCAN_EXTENSIONS:
            continue
        text = _read_snapshot_text(repo_root, cpath, cache)
        if not text:
            continue
        mentions_schema = schema_stem in text or (len(schema_name) >= 5 and schema_name in text)
        if not mentions_schema:
            continue
        if not key_name or key_name in text:
            consumers.append({"path": cpath, "resource_id": f"repo:{cpath}", "scope": "untouched"})
            seen.add(cpath)
            if len(consumers) >= MAX_CONSUMERS_PER_DELTA:
                return consumers
        else:
            schema_refs_without_key.append(
                {"path": cpath, "resource_id": f"repo:{cpath}", "scope": "untouched"}
            )
    for extra in schema_refs_without_key:
        consumers.append(extra)
        if len(consumers) >= MAX_CONSUMERS_PER_DELTA:
            break
    return consumers


def _enforce_payload_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure UTF-8 JSON size never exceeds MAX_PAYLOAD_BYTES."""
    callers = list(payload.get("candidate_callers", []))
    deltas = list(payload.get("contract_delta", []))
    callers_truncated = bool(payload.get("candidate_callers_truncated"))
    deltas_truncated = bool(payload.get("contract_delta_truncated"))
    result = {
        **payload,
        "candidate_callers": callers,
        "contract_delta": deltas,
    }
    while (
        len(json.dumps(result, sort_keys=True, ensure_ascii=True).encode("utf-8"))
        > MAX_PAYLOAD_BYTES
    ):
        if len(callers) >= len(deltas) and callers:
            callers.pop()
            callers_truncated = True
        elif deltas:
            deltas.pop()
            deltas_truncated = True
        else:
            break
        result["candidate_callers_truncated"] = callers_truncated
        result["contract_delta_truncated"] = deltas_truncated
        result["truncated"] = callers_truncated or deltas_truncated
    result["candidate_callers_truncated"] = callers_truncated
    result["contract_delta_truncated"] = deltas_truncated
    result["truncated"] = callers_truncated or deltas_truncated
    return result


def analyze_contract_consumers(
    repo_root: Path,
    target: Mapping[str, Any],
    attribution: Mapping[str, Any],
    *,
    required_files: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build snapshot-bound 1-hop untouched consumers and base->current contract deltas."""
    resolved_root = repo_root.resolve()
    context_files = sorted(
        {
            p
            for p in target.get("context_files", [])
            if isinstance(p, str) and _is_safe_rel_path(p)
        }
    )
    own_required = {
        p
        for p in (
            required_files
            if required_files is not None
            else target.get("required_files", [])
        )
        if isinstance(p, str) and _is_safe_rel_path(p)
    }
    all_changed = own_required | {
        p
        for p in target.get("required_files", [])
        if isinstance(p, str) and _is_safe_rel_path(p)
    }
    untouched_paths = sorted(set(context_files) - all_changed)

    attribution_files = [
        item
        for item in attribution.get("files", [])
        if isinstance(item, Mapping) and isinstance(item.get("path"), str)
    ]
    rename_map: dict[str, str] = {}
    changed_targets = set(own_required)
    for item in attribution_files:
        old_path = item.get("renamed_from")
        cur_path = item["path"]
        if isinstance(old_path, str) and _is_safe_rel_path(old_path):
            rename_map[old_path] = cur_path
            if cur_path in own_required:
                changed_targets.add(old_path)

    cache: dict[str, str | None] = {}
    callers, direct_callers_by_target, scan_truncated = _collect_candidate_callers(
        resolved_root,
        untouched_paths,
        changed_targets,
        rename_map,
        context_files,
        cache,
    )

    base_available = bool(attribution.get("base"))
    deltas: list[dict[str, Any]] = []
    if base_available:
        changed_current_texts = {
            str(item["path"]): str(item.get("current_content", ""))
            for item in attribution_files
            if item.get("encoding") == "utf-8" and item.get("status") not in {"deleted", "renamed_to"}
        }
        for item in sorted(attribution_files, key=lambda row: str(row.get("path", ""))):
            path = str(item["path"])
            if item.get("encoding") != "utf-8" or item.get("baseline_known") is False:
                continue
            status = str(item.get("status", ""))
            if status not in {"present", "renamed", "deleted"}:
                continue
            base_text = str(item.get("base_content", ""))
            curr_text = str(item.get("current_content", ""))
            direct_callers = direct_callers_by_target.get(path, set())

            # 1. JSON Schema
            base_schemas = _extract_schemas_from_text(path, base_text)
            curr_schemas = _extract_schemas_from_text(path, curr_text)
            for schema_name in sorted(set(base_schemas) & set(curr_schemas)):
                schema_findings: list[dict[str, Any]] = []
                _diff_json_schema_objects(
                    schema_name,
                    path,
                    base_schemas[schema_name],
                    curr_schemas[schema_name],
                    schema_name,
                    schema_findings,
                )
                for finding in schema_findings:
                    key_name = str(finding.pop("key", ""))
                    finding["consumers"] = _schema_consumers(
                        resolved_root,
                        path,
                        schema_name,
                        key_name,
                        direct_callers,
                        untouched_paths,
                        cache,
                    )
                    deltas.append(finding)

            # 2. CLI Flag declarations
            base_flags = _extract_cli_flags(path, base_text)
            curr_flags = _extract_cli_flags(path, curr_text)
            removed_flags = sorted(set(base_flags) - set(curr_flags))
            added_flags = sorted(set(curr_flags) - set(base_flags))
            if removed_flags:
                unused_added = list(added_flags)
                for flag in removed_flags:
                    scope = base_flags[flag]
                    cand: str | None = None
                    same_scope_added = [f for f in unused_added if curr_flags.get(f) == scope]
                    same_scope_removed = [f for f in removed_flags if base_flags.get(f) == scope]
                    if len(same_scope_removed) == 1 and len(same_scope_added) == 1:
                        cand = same_scope_added[0]
                    else:
                        cand = _closest_match(flag, unused_added, cutoff=0.55)
                    if cand and cand in unused_added:
                        unused_added.remove(cand)
                    deltas.append(
                        {
                            "kind": "cli_flag",
                            "change_type": "flag_renamed" if cand else "flag_removed",
                            "file": path,
                            "symbol": f"{scope}:{flag}" if scope else flag,
                            "base": flag,
                            "current": cand,
                            "change": f"{flag} -> {cand}" if cand else f"{flag} -> removed",
                            **({"nearest_candidate": cand} if cand else {}),
                            "consumers": _search_cli_flag_consumers(
                                resolved_root, flag, path, untouched_paths, cache
                            ),
                        }
                    )

            # 3. Serializable wire / dict keys (phantom_wire_key)
            if PurePosixPath(path).suffix.lower() in CODE_EXTENSIONS:
                base_keys, base_typed = _extract_wire_keys(
                    path, base_text, set(base_schemas)
                )
                curr_keys, _ = _extract_wire_keys(path, curr_text, set(curr_schemas))
                removed_keys = sorted(set(base_keys) - set(curr_keys))
                added_keys = sorted(set(curr_keys) - set(base_keys))
                if removed_keys:
                    unused_added_keys = list(added_keys)
                    for old_key in removed_keys:
                        consumers = _search_wire_key_consumers(
                            resolved_root,
                            path,
                            old_key,
                            is_typed=old_key in base_typed,
                            direct_callers=direct_callers,
                            untouched_paths=untouched_paths,
                            changed_current_texts=changed_current_texts,
                            cache=cache,
                        )
                        if not consumers:
                            continue
                        scopes = base_keys[old_key]
                        scope_label = min(scopes) if scopes else ""
                        same_scope_added = [
                            k for k in unused_added_keys if curr_keys[k] & scopes
                        ]
                        same_scope_removed = [
                            k for k in removed_keys if base_keys[k] & scopes
                        ]
                        cand = None
                        if len(same_scope_removed) == 1 and len(same_scope_added) == 1:
                            cand = same_scope_added[0]
                        if cand is None and same_scope_added:
                            cand = _closest_match(old_key, same_scope_added, cutoff=0.45)
                        if cand is None:
                            cand = _closest_match(old_key, unused_added_keys, cutoff=0.45)
                        if cand and cand in unused_added_keys:
                            unused_added_keys.remove(cand)
                        deltas.append(
                            {
                                "kind": "phantom_wire_key",
                                "change_type": "wire_key_renamed" if cand else "wire_key_removed",
                                "file": path,
                                "symbol": f"{scope_label}:{old_key}" if scope_label else old_key,
                                "key": old_key,
                                "base": old_key,
                                "current": cand,
                                "change": f"{old_key} -> {cand}" if cand else f"{old_key} -> removed",
                                **({"nearest_candidate": cand} if cand else {}),
                                "consumers": consumers,
                            }
                        )

    deltas.sort(key=lambda row: (str(row.get("file", "")), str(row.get("kind", "")), str(row.get("symbol", ""))))
    total_callers = len(callers)
    total_deltas = len(deltas)
    callers_truncated = scan_truncated or total_callers > MAX_CALLERS
    deltas_truncated = total_deltas > MAX_CONTRACT_DELTAS
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "base_available": base_available,
        "candidate_callers": callers[:MAX_CALLERS],
        "candidate_callers_total": total_callers,
        "candidate_callers_truncated": callers_truncated,
        "contract_delta": deltas[:MAX_CONTRACT_DELTAS],
        "contract_delta_total": total_deltas,
        "contract_delta_truncated": deltas_truncated,
        "truncated": callers_truncated or deltas_truncated,
    }
    return _enforce_payload_budget(payload)


def scope_contract_consumers(
    payload: Mapping[str, Any] | None,
    eligible_repo_paths: set[str],
    own_required_files: set[str] | None = None,
    *,
    filter_targets: bool = False,
) -> dict[str, Any]:
    """Filter frozen contract_consumers so every emitted repo:<path> belongs to eligible_repo_paths."""
    if not isinstance(payload, Mapping):
        return empty_contract_consumers()
    base_available = bool(payload.get("base_available"))
    allowed_siblings = own_required_files or set()
    active_filter = own_required_files if filter_targets and own_required_files is not None else None

    scoped_callers: list[dict[str, Any]] = []
    for entry in payload.get("candidate_callers", []):
        if not isinstance(entry, Mapping):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or path not in eligible_repo_paths:
            continue
        targets = [t for t in entry.get("targets", []) if isinstance(t, str)]
        if active_filter is not None and not (set(targets) & active_filter):
            continue
        scoped_callers.append(
            {
                **dict(entry),
                "resource_id": f"repo:{path}",
                "targets": (
                    sorted(t for t in targets if t in active_filter)
                    if active_filter is not None
                    else targets
                ),
            }
        )

    scoped_deltas: list[dict[str, Any]] = []
    for delta in payload.get("contract_delta", []):
        if not isinstance(delta, Mapping):
            continue
        file_path = delta.get("file")
        if active_filter is not None and (
            not isinstance(file_path, str) or file_path not in active_filter
        ):
            continue
        scoped_consumers: list[dict[str, Any]] = []
        for consumer in delta.get("consumers", []):
            if not isinstance(consumer, Mapping):
                continue
            cpath = consumer.get("path")
            if not isinstance(cpath, str):
                continue
            if cpath in eligible_repo_paths:
                item = {**dict(consumer), "resource_id": f"repo:{cpath}"}
                scoped_consumers.append(item)
            elif cpath in allowed_siblings:
                item = {k: v for k, v in consumer.items() if k != "resource_id"}
                item["scope"] = "changed_sibling"
                scoped_consumers.append(item)
        scoped_deltas.append({**dict(delta), "consumers": scoped_consumers})

    callers_truncated = bool(payload.get("candidate_callers_truncated"))
    deltas_truncated = bool(payload.get("contract_delta_truncated"))
    result: dict[str, Any] = {
        "schema_version": str(payload.get("schema_version") or SCHEMA_VERSION),
        "base_available": base_available,
        "candidate_callers": scoped_callers[:MAX_CALLERS],
        "candidate_callers_total": int(
            payload.get("candidate_callers_total", len(scoped_callers))
            if active_filter is None
            else len(scoped_callers)
        ),
        "candidate_callers_truncated": callers_truncated or len(scoped_callers) > MAX_CALLERS,
        "contract_delta": scoped_deltas[:MAX_CONTRACT_DELTAS],
        "contract_delta_total": int(
            payload.get("contract_delta_total", len(scoped_deltas))
            if active_filter is None
            else len(scoped_deltas)
        ),
        "contract_delta_truncated": deltas_truncated or len(scoped_deltas) > MAX_CONTRACT_DELTAS,
        "truncated": False,
    }
    return _enforce_payload_budget(result)
