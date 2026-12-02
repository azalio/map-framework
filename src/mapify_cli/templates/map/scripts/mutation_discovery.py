import hashlib
import io
import json
import os
import re
import shutil
import tokenize
from pathlib import Path

BOUNDARIES = {">=": ">", ">": ">=", "<=": "<", "<": "<="}
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def changed_ranges(root, seed, base, runner, tests, git, budget):
    suffix = ".go" if runner == "go" else ".py"
    scope = ["--", "*" + suffix, ":(exclude,top).map"]
    changed = git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, *scope, timeout=budget())
    other = git(root, "ls-files", "--others", "--exclude-standard", "-z", *scope, timeout=budget())
    new = {os.fsdecode(p) for p in other.split(b"\0") if p}
    names = new | {os.fsdecode(p) for p in changed.split(b"\0") if p}
    protected = {str(Path(t.split("::", 1)[0])) for t in tests}
    ranges = {}
    for name in sorted(names):
        path = seed / name
        if name in protected or not path.is_file() or path.is_symlink() or (runner == "go" and name.endswith("_test.go")):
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


def python_operators(raw, encoding):
    lines = raw.decode(encoding).split("\n")
    bom = 1 if lines[0].startswith("\ufeff") else 0
    try:
        for token in tokenize.tokenize(io.BytesIO(raw).readline):
            if token.type == tokenize.OP and token.string in BOUNDARIES:
                line, col = token.start
                end = col + (bom if line == 1 else 0)
                yield line, len(lines[line - 1][:end].encode(encoding)) + 1, token.string
    except (SyntaxError, tokenize.TokenError) as exc:
        raise ValueError(f"Cannot read Python comparisons: {exc}") from exc


def candidates(seed, ranges, go_source, budget):
    rows = []
    for name, changes in ranges.items():
        budget()
        raw = (seed / name).read_bytes()
        encoding = source_encoding(Path(name), raw)
        digest = hashlib.sha256(raw).hexdigest()
        lines = raw.split(b"\n")
        if go_source is None:
            operators = python_operators(raw, encoding)
        else:
            operators = ((t["Line"], t["Column"], t["Op"]) for t in go_source["Operators"].get(name, []))
        for line, column, op in operators:
            if changes is not None and not any(line in chunk for chunk in changes):
                continue
            before = lines[line - 1].removesuffix(b"\r")
            start = column - 1
            if before[start:start+len(op)] != op.encode():
                raise ValueError(f"Comparison does not match the source at {name}:{line}:{column}")
            after = before[:start] + BOUNDARIES[op].encode() + before[start + len(op):]
            change = "false" if len(op) == 2 else "true"
            rows.append({"path": name, "line": line, "column": column, "source_sha256": digest,
                         "before": before.decode(encoding), "after": after.decode(encoding),
                         "effect": f"The comparison becomes {change} when the operands are equal."})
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


def inspect_go(seed, files, tests, attempt, execute, env, seconds):
    if not shutil.which("go", path=env.get("PATH")):
        raise ValueError("Go toolchain unavailable: go was not found on PATH")
    request = attempt / "request.json"
    request.write_text(json.dumps({"Files": list(files), "Tests": tests}))
    tool = Path(__file__).with_name("mutation_go_source.go")
    env = {**env, "GO111MODULE": "off", "GOFLAGS": "", "GOWORK": "off", "GOTOOLCHAIN": "local"}
    run = execute(attempt, seed, ["go", "run", str(tool.resolve()), str(request)], env, seconds)
    if run["status"] != "success" or run["exit_code"] != 0:
        stderr = attempt / "stderr"
        detail = stderr.read_text(errors="replace")[-512:] if stderr.exists() else ""
        raise ValueError(f"Go source inspection failed (status={run['status']}, exit={run.get('exit_code')}): {detail}")
    return json.loads((attempt / "stdout").read_bytes())


def check_go_modules(tree, cwd, attempt, execute, env, seconds):
    directory = attempt / "go-list"
    directory.mkdir()
    fields = "{{if .Module}}{{if or .Module.Main (and .Module.Replace (not .Module.Replace.Version))}}{{.Module.Dir}}{{end}}{{end}}"
    command = ["go", "list", "-deps", "-test", "-f", fields, "."]
    run = execute(directory, cwd, command, env, seconds)
    if run["status"] != "success" or run["exit_code"] != 0:
        detail = directory / "stderr"
        message = detail.read_text(errors="replace")[-512:] if detail.exists() else run.get("message", "")
        raise ValueError(f"go list failed (status={run['status']}, exit={run.get('exit_code')}): {message}")
    for location in set((directory / "stdout").read_text().splitlines()) - {""}:
        if not Path(location).resolve().is_relative_to(tree):
            raise ValueError(f"Go resolves a local module outside the snapshot: {location}")


def go_evidence(stream, locations):
    nodes = {sel.split("::")[1]: sel for sel in locations}
    items = {}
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
            selector = nodes.get(name)
            if selector is None:
                if action in ("run", "fail", "skip"):
                    problems.append([name, action, "subtest outside selected observations"])
                continue
            if action == "run":
                items[selector] = "running"
            elif action in ("fail", "pass", "skip"):
                if items.get(selector) != "running":
                    problems.append([name, action, "missing test start"])
                items[selector] = {"pass": "passed", "fail": "failed", "skip": "skipped"}[action]
            elif action == "output":
                match = re.match(r"^\s+(.+?):(\d+): (.*)", output)
                if match:
                    where, line, msg = match.groups()
                    if where == Path(selector.split("::")[0]).name and line in locations[selector]:
                        assertions.append([selector, int(line), msg[:512]])
    if not completed or items.keys() != locations.keys():
        problems.append(["go test", "selection", "selected package or test did not finish"])
    return {"items": items, "assertions": assertions, "problems": problems,
            "test_files": sorted({sel.split("::")[0] for sel in locations})}
