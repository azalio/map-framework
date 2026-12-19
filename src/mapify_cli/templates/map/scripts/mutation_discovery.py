import ast
import hashlib
import io
import json
import os
import re
import shutil
import tokenize
from collections import Counter
from pathlib import Path

BOUNDARIES = {">=": ">", ">": ">=", "<=": "<", "<": "<="}
EQUALITY = {"==": "!=", "!=": "=="}
BOOL_RETURNS = {"True": "False", "False": "True", "true": "false", "false": "true"}
ALL_KINDS = ("boundary", "equality", "bool_return")
_PYTHON_TEST_EXCLUDED_PARTS = frozenset({"tests", "test", "__pycache__", ".map", ".claude", ".codex", ".agents"})
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _is_python_test_path(name):
    path = Path(name)
    return (
        path.name.startswith("test_")
        or path.name.endswith("_test.py")
        or path.name == "conftest.py"
        or any(part in _PYTHON_TEST_EXCLUDED_PARTS for part in path.parts)
    )


def changed_ranges(root, seed, base, runner, tests, git, budget, *, allowed_paths=None, exclude_tests=False):
    suffix = ".go" if runner == "go" else ".py"
    scope = ["--", "*" + suffix, ":(exclude,top).map"]
    changed = git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, *scope, timeout=budget())
    other = git(root, "ls-files", "--others", "--exclude-standard", "-z", *scope, timeout=budget())
    new = {os.fsdecode(p) for p in other.split(b"\0") if p}
    names = new | {os.fsdecode(p) for p in changed.split(b"\0") if p}
    protected = {str(Path(t.split("::", 1)[0])) for t in tests}
    allowed = set(allowed_paths) if allowed_paths is not None else None
    ranges = {}
    for name in sorted(names):
        if allowed is not None and name not in allowed:
            continue
        path = seed / name
        if (
            name in protected
            or not path.is_file()
            or path.is_symlink()
            or (runner == "go" and name.endswith("_test.go"))
            or (exclude_tests and runner != "go" and _is_python_test_path(name))
        ):
            continue
        if name in new:
            ranges[name] = None  # The entire untracked file is new.
            continue
        patch = git(root, "--literal-pathspecs", "diff", "--unified=0", "--inter-hunk-context=0", "--no-color", "--no-renames",
                    "--no-ext-diff", "--no-textconv", base, "--", name, timeout=budget())
        lines = [range(int(start), int(start) + int(count or 1)) for start, count in HUNK.findall(patch)]
        if any(lines):
            ranges[name] = lines
    return ranges


def source_encoding(path, raw):
    if path.suffix != ".py":
        return "utf-8"
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    except SyntaxError as exc:
        raise ValueError(f"Cannot read the Python encoding in {path}: {exc}") from exc
    return "utf-8" if encoding == "utf-8-sig" else encoding


def _utf8_col_to_char_col(lines, bom, lineno, utf8_col):
    if lineno < 1 or lineno > len(lines):
        return 0
    line_text = lines[lineno - 1]
    no_bom = line_text[bom:] if lineno == 1 else line_text
    return len(no_bom.encode("utf-8")[:utf8_col].decode("utf-8"))


def _char_col_to_byte_col(lines, bom, lineno, char_col, encoding):
    end = char_col + (bom if lineno == 1 else 0)
    return len(lines[lineno - 1][:end].encode(encoding)) + 1


def _main_guard_role(node):
    if isinstance(node, ast.Name) and node.id == "__name__":
        return "name"
    if isinstance(node, ast.Constant) and node.value == "__main__":
        return "main"
    return None


def _collect_python_ast_info(raw, lines, bom):
    try:
        tree = ast.parse(raw)
    except SyntaxError as exc:
        raise ValueError(f"Cannot parse Python source: {exc}") from exc

    scopes = []
    bool_returns = []
    skipped_eq_spans = []

    def visit(node, prefix):
        if isinstance(node, ast.ClassDef):
            for child in ast.iter_child_nodes(node):
                visit(child, [*prefix, node.name])
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            label = ".".join([*prefix, f"{node.name}@{node.lineno}"])
            end_line = getattr(node, "end_lineno", None) or node.lineno
            scopes.append((node.lineno, end_line, len(prefix) + 1, label))
            next_prefix = [*prefix, f"{node.name}@{node.lineno}"]
            for child in ast.iter_child_nodes(node):
                visit(child, next_prefix)
            return
        if (
            isinstance(node, ast.Return)
            and node.value is not None
            and isinstance(node.value, ast.Constant)
            and type(node.value.value) is bool
        ):
            lineno = node.value.lineno
            char_col = _utf8_col_to_char_col(lines, bom, lineno, node.value.col_offset)
            op = "True" if node.value.value else "False"
            bool_returns.append((lineno, char_col, op))
        elif (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
            and len(node.comparators) == 1
        ):
            roles = {_main_guard_role(node.left), _main_guard_role(node.comparators[0])}
            if roles == {"name", "main"} and node.left.end_lineno is not None and node.left.end_col_offset is not None:
                start_pos = (
                    node.left.end_lineno,
                    _utf8_col_to_char_col(lines, bom, node.left.end_lineno, node.left.end_col_offset),
                )
                comp = node.comparators[0]
                end_pos = (
                    comp.lineno,
                    _utf8_col_to_char_col(lines, bom, comp.lineno, comp.col_offset),
                )
                skipped_eq_spans.append((start_pos, end_pos))
        for child in ast.iter_child_nodes(node):
            visit(child, prefix)

    visit(tree, [])
    return scopes, bool_returns, skipped_eq_spans


def _scope_for_line(scopes, line):
    matching = [(depth, start, label) for start, end, depth, label in scopes if start <= line <= end]
    if not matching:
        return "<module>"
    return max(matching, key=lambda item: (item[0], item[1]))[2]


def python_operators(raw, encoding):
    lines = raw.decode(encoding).split("\n")
    bom = 1 if lines[0].startswith("\ufeff") else 0
    try:
        for token in tokenize.tokenize(io.BytesIO(raw).readline):
            if token.type == tokenize.OP and token.string in BOUNDARIES:
                line, col = token.start
                yield line, _char_col_to_byte_col(lines, bom, line, col, encoding), token.string
    except (SyntaxError, tokenize.TokenError) as exc:
        raise ValueError(f"Cannot read Python comparisons: {exc}") from exc


def python_candidates(raw, encoding, kinds=ALL_KINDS):
    lines = raw.decode(encoding).split("\n")
    bom = 1 if lines and lines[0].startswith("\ufeff") else 0
    scopes, bool_returns, skipped_eq_spans = _collect_python_ast_info(raw, lines, bom)
    entries = []
    try:
        for token in tokenize.tokenize(io.BytesIO(raw).readline):
            if token.type != tokenize.OP:
                continue
            line, col = token.start
            if token.string in BOUNDARIES and "boundary" in kinds:
                entries.append((
                    line,
                    _char_col_to_byte_col(lines, bom, line, col, encoding),
                    token.string,
                    BOUNDARIES[token.string],
                    "boundary",
                    _scope_for_line(scopes, line),
                ))
            elif token.string in EQUALITY and "equality" in kinds:
                if any(start_pos <= token.start and token.end <= end_pos for start_pos, end_pos in skipped_eq_spans):
                    continue
                entries.append((
                    line,
                    _char_col_to_byte_col(lines, bom, line, col, encoding),
                    token.string,
                    EQUALITY[token.string],
                    "equality",
                    _scope_for_line(scopes, line),
                ))
    except (SyntaxError, tokenize.TokenError) as exc:
        raise ValueError(f"Cannot read Python comparisons: {exc}") from exc
    if "bool_return" in kinds:
        for lineno, char_col, op in bool_returns:
            entries.append((
                lineno,
                _char_col_to_byte_col(lines, bom, lineno, char_col, encoding),
                op,
                BOOL_RETURNS[op],
                "bool_return",
                _scope_for_line(scopes, lineno),
            ))
    entries.sort(key=lambda item: (item[0], item[1]))
    return entries


def candidates(
    seed,
    ranges,
    go_source,
    budget,
    *,
    kinds=ALL_KINDS,
    per_function_limit=None,
    max_candidates=None,
    stats=None,
):
    rows = []
    func_counts = Counter()
    for name, changes in ranges.items():
        budget()
        raw = (seed / name).read_bytes()
        encoding = source_encoding(Path(name), raw)
        digest = hashlib.sha256(raw).hexdigest()
        lines = raw.split(b"\n")
        if go_source is None:
            operators = python_candidates(raw, encoding, kinds=kinds)
        else:
            operators = [
                (
                    t["Line"],
                    t["Column"],
                    t["Op"],
                    t.get("Replacement") or BOUNDARIES[t["Op"]],
                    t.get("Kind") or "boundary",
                    t.get("Function") or "<package>",
                )
                for t in (go_source.get("Operators") or {}).get(name) or []
                if (t.get("Kind") or "boundary") in kinds
            ]
        for line, column, op, rep, kind, function in operators:
            if changes is not None and not any(line in chunk for chunk in changes):
                continue
            before = lines[line - 1].removesuffix(b"\r")
            start = column - 1
            op_bytes = op.encode(encoding)
            if before[start:start + len(op_bytes)] != op_bytes:
                raise ValueError(f"Comparison does not match the source at {name}:{line}:{column}")
            if per_function_limit is not None and func_counts[(name, function)] >= per_function_limit:
                if stats is not None:
                    stats["by_function_limit"] = stats.get("by_function_limit", 0) + 1
                continue
            if max_candidates is not None and len(rows) >= max_candidates:
                if stats is not None:
                    stats["by_round_limit"] = stats.get("by_round_limit", 0) + 1
                continue
            func_counts[(name, function)] += 1
            after = before[:start] + rep.encode(encoding) + before[start + len(op_bytes):]
            if kind == "boundary":
                change = "false" if len(op) == 2 else "true"
                effect = f"The comparison becomes {change} when the operands are equal."
            elif kind == "equality":
                effect = f"Inverts the equality check from {op} to {rep}."
            else:
                effect = f"Flips the boolean return value from {op} to {rep}."
            rows.append({
                "path": name,
                "line": line,
                "column": column,
                "source_sha256": digest,
                "before": before.decode(encoding),
                "after": after.decode(encoding),
                "effect": effect,
                "kind": kind,
                "function": function,
                "op": op,
                "replacement_token": rep,
                "replacement": f"{op} -> {rep}",
            })
    return rows


def go_command(tests):
    targets = {}
    for selector in tests:
        path, sep, test = selector.partition("::")
        if (not sep or not path.endswith("_test.go") or not test.isidentifier()
                or not test.startswith("Test") or test[4:5].islower()):
            raise ValueError("Select a named Go test as path/file_test.go::TestName")
        if test in targets:
            raise ValueError(f"Go test selected more than once: {test}")
        targets[test] = Path(path)
    packages = {path.parent for path in targets.values()}
    if len(packages) != 1:
        raise ValueError("Select Go tests from one package per mutation plan")
    pattern = "^(" + "|".join(re.escape(test) for test in sorted(targets)) + ")$"
    return packages.pop(), ["go", "test", "-json", "-count=1", "-run", pattern, "."]


def inspect_go(seed, files, tests, attempt, execute, env, seconds, *, test_files=None):
    if not shutil.which("go", path=env.get("PATH")):
        raise ValueError("Go toolchain unavailable: go was not found on PATH")
    request = attempt / "request.json"
    payload = {"Files": list(files), "Tests": tests}
    if test_files:
        payload["TestFiles"] = list(test_files)
    request.write_text(json.dumps(payload))
    tool = Path(__file__).with_name("mutation_go_source.go")
    env = {**env, "GO111MODULE": "off", "GOFLAGS": "", "GOWORK": "off", "GOTOOLCHAIN": "local"}
    run = execute(attempt, seed, ["go", "run", str(tool.resolve()), str(request)], env, seconds)
    if run["status"] != "success" or run["exit_code"] != 0:
        stderr = attempt / "stderr"
        detail = stderr.read_text(errors="replace")[-512:] if stderr.exists() else ""
        raise ValueError(f"Go source inspection failed (status={run['status']}, exit={run.get('exit_code')}): {detail}")
    return json.loads((attempt / "stdout").read_bytes())


def _cached_go(tree, attempt, execute, env, budget, required):
    directory = attempt / "go-env"
    directory.mkdir()
    command = ["go", "env", "-json", "GOMODCACHE", "GOHOSTOS", "GOHOSTARCH", "GOVERSION"]
    run = execute(directory, directory, command, {**env, "GOWORK": "off", "PWD": str(directory)}, budget())
    if run["status"] != "success" or run["exit_code"] != 0:
        return None, None
    info = json.loads((directory / "stdout").read_bytes())
    if not isinstance(info, dict) or any(not isinstance(info.get(key), str) or not info[key] for key in command[3:]):
        return None, None
    cache = Path(info["GOMODCACHE"])
    if not cache.is_absolute() or cache.resolve().is_relative_to(tree):
        return None, info["GOVERSION"]
    platform = f'{info["GOHOSTOS"]}-{info["GOHOSTARCH"]}'
    minimum = tuple(map(int, required.split(".")))
    matches = []
    for root in (cache / "golang.org").glob(f"toolchain@v0.0.1-go*.{platform}"):
        budget()
        version = re.fullmatch(r"toolchain@v0\.0\.1-go(\d+\.\d+\.\d+)\." + re.escape(platform), root.name)
        if not version:
            continue
        parts = tuple(map(int, version[1].split(".")))
        binary = root / "bin/go"
        if parts >= minimum and binary.is_file() and os.access(binary, os.X_OK) and not binary.resolve().is_relative_to(tree):
            matches.append((parts, binary))
    return (min(matches)[1] if matches else None), info["GOVERSION"]


def check_go_modules(tree, cwd, attempt, execute, env, budget):
    directory = attempt / "go-list"
    directory.mkdir()
    fields = "{{if .Module}}{{if or .Module.Main (and .Module.Replace (not .Module.Replace.Version))}}{{.Module.Dir}}{{end}}{{end}}"
    command = ["go", "list", "-deps", "-test", "-f", fields, "."]
    run = execute(directory, cwd, command, env, budget())
    if run["status"] == "success" and run["exit_code"] != 0 and (directory / "stderr").exists():
        message = (directory / "stderr").read_text(errors="replace")[-512:]
        requirement = re.search(r"requires go >= (\d+\.\d+(?:\.\d+)?) \(running go ", message)
        legacy = re.search(
            r"invalid go version '([1-9]\d*\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))': must match format 1\.23$",
            message, re.MULTILINE,
        )
        required = requirement[1] if requirement else None
        if legacy:
            required = legacy[1] if tuple(map(int, legacy[1].split("."))) >= (1, 21, 0) else "1.21.0"
        if required:
            binary, version = _cached_go(tree, attempt, execute, env, budget, required)
            if binary is None:
                detail = message.strip()
                if version and legacy:
                    detail += f" (running {version})"
                raise ValueError(f"{detail}. Put Go {required} or newer first on PATH. Downloads are disabled.")
            env.update(GOROOT=str(binary.parent.parent), PATH=str(binary.parent) + os.pathsep + env.get("PATH", ""))
            command[0] = str(binary)
            directory = attempt / "go-list-cached"
            directory.mkdir()
            run = execute(directory, cwd, command, env, budget())
    if run["status"] != "success" or run["exit_code"] != 0:
        detail = directory / "stderr"
        message = detail.read_text(errors="replace")[-512:] if detail.exists() else run.get("message", "")
        raise ValueError(f"go list failed (status={run['status']}, exit={run.get('exit_code')}): {message}")
    for location in set((directory / "stdout").read_text().splitlines()) - {""}:
        if not Path(location).resolve().is_relative_to(tree):
            raise ValueError(f"Go resolves a local module outside the snapshot: {location}")
    return command[0]


def go_evidence(stream, locations):
    nodes = {sel.split("::")[1]: sel for sel in locations}
    items = {}
    running = set()
    failed_children = set()
    assertions = []
    problems = []
    completed = False
    with stream.open("rb") as records:
        for record in records:
            event = json.loads(record)
            name, action = event.get("Test"), event.get("Action")
            output = event.get("Output", "")
            if event.get("FailedBuild") or action == "build-fail" or re.search(r"^(?:panic:|fatal error:|runtime:)", output, re.MULTILINE):
                problems.append([name, action, output[:512] or "build failure"])
            if not name:
                if action in ("pass", "fail"):
                    completed = True
                continue
            parent, nested, _ = name.partition("/")
            selector = nodes.get(parent)
            if selector is None:
                if action in ("run", "fail", "skip"):
                    problems.append([name, action, "subtest outside selected observations"])
                continue
            if action == "run":
                if name in running or (nested and parent not in running):
                    problems.append([name, action, "unexpected test start"])
                running.add(name)
            elif action in ("fail", "pass", "skip"):
                if name not in running:
                    problems.append([name, action, "missing test start"])
                running.discard(name)
                if nested:
                    if action == "fail":
                        failed_children.add(selector)
                    continue
                if selector in failed_children and action != "fail":
                    problems.append([name, action, "subtest failed but parent did not"])
                items[selector] = {"pass": "passed", "fail": "failed", "skip": "skipped"}[action]
            elif action == "output":
                match = re.match(r"^\s+(.+?):(\d+): (.*)", output)
                if match:
                    where, line, msg = match.groups()
                    if where == Path(selector.split("::")[0]).name and line in locations[selector]:
                        assertions.append([selector, int(line), msg[:512]])
    if not completed or running or items.keys() != locations.keys():
        problems.append(["go test", "selection", "selected package or test did not finish"])
    # Keep contradictory or incomplete streams inconclusive, but never let a
    # passing parent or sibling erase a failure observed under that selector.
    items.update(dict.fromkeys(failed_children, "failed"))
    return {"items": items, "assertions": assertions, "problems": problems,
            "test_files": sorted({sel.split("::")[0] for sel in locations})}
