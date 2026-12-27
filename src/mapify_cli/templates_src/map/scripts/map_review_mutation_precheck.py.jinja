"""Automatic diff-driven mutation precheck for map-review."""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import mutation_check  # type: ignore[import-not-found]
import mutation_discovery  # type: ignore[import-not-found]

SCHEMA_VERSION = "review_mutation_precheck.v1"
DEFAULT_PER_FUNCTION_LIMIT = 3
DEFAULT_MAX_MUTATIONS = 8
DEFAULT_TRIAL_TIMEOUT_SECONDS = 15.0
DEFAULT_ROUND_BUDGET_SECONDS = 45.0
MAX_TEST_FILES_PER_GROUP = 8
MAX_IMPORT_SCAN_FILES = 200
MAX_PATCH_CHARS = 2048

_EXCLUDED_DIR_PARTS = frozenset({".map", ".git", ".claude", ".codex", ".agents", "__pycache__"})
_PYTHON_TEST_DIR_PARTS = frozenset({"tests", "test"})
_NON_PACKAGE_ROOTS = frozenset({"src", "lib", "app"})
_IMPORT_RE = re.compile(r"(?m)^\s*(?:from|import)\s+([A-Za-z0-9_.]+)(?:\s+import\s+([^\n#]+))?")


def _is_python_test_file(rel_path: str) -> bool:
    path = Path(rel_path)
    return (
        path.suffix == ".py"
        and path.name != "conftest.py"
        and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        and not any(part in _EXCLUDED_DIR_PARTS for part in path.parts)
    )


def _is_python_prod_file(rel_path: str) -> bool:
    path = Path(rel_path)
    return (
        path.suffix == ".py"
        and not _is_python_test_file(rel_path)
        and path.name != "conftest.py"
        and not any(part in _EXCLUDED_DIR_PARTS or part in _PYTHON_TEST_DIR_PARTS for part in path.parts)
    )


def _is_go_test_file(rel_path: str) -> bool:
    path = Path(rel_path)
    return rel_path.endswith("_test.go") and not any(part in _EXCLUDED_DIR_PARTS for part in path.parts)


def _is_go_prod_file(rel_path: str) -> bool:
    path = Path(rel_path)
    return (
        rel_path.endswith(".go")
        and not rel_path.endswith("_test.go")
        and not any(part in _EXCLUDED_DIR_PARTS for part in path.parts)
    )


def _python_module_names(prod_path: str) -> tuple[str, set[str]]:
    path = Path(prod_path)
    if path.name == "__init__.py":
        parts = path.parent.parts
    else:
        parts = (*path.parent.parts, path.stem)
    if not parts:
        return "", set()
    stem = parts[-1]
    names: set[str] = set()
    for idx in range(len(parts)):
        suffix = ".".join(parts[idx:])
        if idx == len(parts) - 1 and suffix in _NON_PACKAGE_ROOTS and len(parts) > 1:
            continue
        names.add(suffix)
    return stem, names


def _test_imports_module(test_file: Path, stem: str, mod_names: set[str]) -> bool:
    if not mod_names:
        return False
    try:
        raw = test_file.read_bytes()
    except OSError:
        return False
    try:
        tree = ast.parse(raw)
    except SyntaxError:
        text = raw.decode("utf-8", errors="replace")
        for mod, imported in _IMPORT_RE.findall(text):
            clean_mod = mod.lstrip(".")
            if clean_mod in mod_names or (mod.startswith(".") and clean_mod == stem):
                return True
            if imported:
                for token in re.split(r"[\s,()]+", imported):
                    if token == stem or (clean_mod and f"{clean_mod}.{token}" in mod_names):
                        return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in mod_names:
                    return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in mod_names:
                return True
            if node.level > 0 and (mod == stem or any(alias.name == stem for alias in node.names)):
                return True
            for alias in node.names:
                qualified = f"{mod}.{alias.name}" if mod else alias.name
                if qualified in mod_names:
                    return True
    return False


def _append_bounded(
    selected: list[str],
    seen: set[str],
    path: str,
    limit: int = MAX_TEST_FILES_PER_GROUP,
) -> None:
    if path not in seen and len(selected) < limit:
        seen.add(path)
        selected.append(path)


def pair_python_tests(
    seed: Path,
    prod_files: list[str],
    required_files: list[str],
    context_files: list[str],
) -> list[str]:
    """Select relevant pytest files in priority order from diff and paired repo tests."""
    required_set = set(required_files)
    candidate_pool = sorted(
        p
        for p in (required_set | set(context_files))
        if _is_python_test_file(p) and (seed / p).is_file() and not (seed / p).is_symlink()
    )
    if not candidate_pool:
        return []

    selected: list[str] = []
    seen: set[str] = set()

    # Priority 1: Python test files changed in the review diff.
    for path in candidate_pool:
        if path in required_set:
            _append_bounded(selected, seen, path)

    # Priority 2: Paired filenames for each changed Python production file.
    unmatched_prod: list[str] = []
    for prod in prod_files:
        p_path = Path(prod)
        stem = p_path.parent.name if p_path.name == "__init__.py" and p_path.parent.name else p_path.stem
        matched = False
        for candidate in candidate_pool:
            name = Path(candidate).name
            if name == f"test_{stem}.py" or name == f"{stem}_test.py" or name.startswith(f"test_{stem}_"):
                _append_bounded(selected, seen, candidate)
                matched = True
        if not matched:
            unmatched_prod.append(prod)

    # Priority 3: Bounded AST import fallback for changed files lacking filename pairs.
    if unmatched_prod and len(selected) < MAX_TEST_FILES_PER_GROUP:
        scan_pool = [p for p in candidate_pool[:MAX_IMPORT_SCAN_FILES] if p not in seen]
        already_selected = list(selected)
        for prod in unmatched_prod:
            stem, mod_names = _python_module_names(prod)
            if any(_test_imports_module(seed / p, stem, mod_names) for p in already_selected):
                continue
            for candidate in scan_pool:
                if _test_imports_module(seed / candidate, stem, mod_names):
                    _append_bounded(selected, seen, candidate)
                    if len(selected) >= MAX_TEST_FILES_PER_GROUP:
                        break

    return selected


def pair_go_tests(
    seed: Path,
    prod_files: list[str],
    required_files: list[str],
    context_files: list[str],
) -> dict[str, list[str]]:
    """Select relevant *_test.go files per changed Go package directory."""
    required_set = set(required_files)
    candidate_pool = sorted(
        p
        for p in (required_set | set(context_files))
        if _is_go_test_file(p) and (seed / p).is_file() and not (seed / p).is_symlink()
    )
    by_pkg: dict[str, list[str]] = {}
    for prod in prod_files:
        pkg_dir = Path(prod).parent.as_posix()
        by_pkg.setdefault(pkg_dir, []).append(prod)

    paired: dict[str, list[str]] = {}
    for pkg_dir, pkg_prods in sorted(by_pkg.items()):
        pkg_tests = [t for t in candidate_pool if Path(t).parent.as_posix() == pkg_dir]
        stems = {Path(p).stem for p in pkg_prods}
        ordered: list[str] = []
        seen: set[str] = set()

        for t in pkg_tests:
            if t in required_set:
                _append_bounded(ordered, seen, t)
        for t in pkg_tests:
            if Path(t).stem.removesuffix("_test") in stems:
                _append_bounded(ordered, seen, t)
        for t in pkg_tests:
            _append_bounded(ordered, seen, t)
        paired[pkg_dir] = ordered
    return paired


def _resolve_python_for_pytest(env: dict[str, str]) -> tuple[str | None, str | None]:
    pytest_bin = shutil.which("pytest", path=env.get("PATH"))
    if not pytest_bin:
        return None, "Python test toolchain unavailable: pytest was not found on PATH"
    pytest_path = Path(pytest_bin).resolve()
    if pytest_path.parent == Path(sys.executable).resolve().parent and importlib.util.find_spec("pytest") is not None:
        return sys.executable, None
    try:
        head = pytest_path.read_bytes()[:512]
        if head.startswith(b"#!"):
            line = head.splitlines()[0][2:].decode("utf-8", errors="replace").strip()
            parts = shlex.split(line)
            if parts:
                if Path(parts[0]).name == "env":
                    target = next((arg for arg in parts[1:] if not arg.startswith("-")), "")
                    exe = shutil.which(target, path=env.get("PATH")) if target else None
                else:
                    exe = parts[0]
                if exe and "python" in Path(exe).name.lower() and Path(exe).is_file() and os.access(exe, os.X_OK):
                    return exe, None
    except (OSError, ValueError):
        pass
    if importlib.util.find_spec("pytest") is not None:
        return sys.executable, None
    return None, "Python test toolchain unavailable: no interpreter with pytest found"


def _go_available(env: dict[str, str]) -> tuple[bool, str | None]:
    if not shutil.which("go", path=env.get("PATH")):
        return False, "Go toolchain unavailable: go was not found on PATH"
    return True, None


def _non_passed_items_detail(run: dict[str, Any], limit: int = 240) -> str:
    items = run.get("items")
    if not isinstance(items, dict) or not items:
        return ""
    entries = [
        f"{node}: {state}"
        for node, state in sorted(items.items(), key=lambda kv: str(kv[0]))
        if state != "passed"
    ]
    if not entries:
        return ""
    joined = ", ".join(entries)
    if len(joined) <= limit:
        return joined
    kept: list[str] = []
    for idx, entry in enumerate(entries):
        remaining = len(entries) - idx - 1
        suffix = f" (+{remaining} more)" if remaining else ""
        candidate = ", ".join([*kept, entry]) + suffix
        if len(candidate) <= limit:
            kept.append(entry)
        else:
            break
    if kept:
        remaining = len(entries) - len(kept)
        return ", ".join(kept) + (f" (+{remaining} more)" if remaining else "")
    return entries[0][:limit]


def _short_diagnostic(run: dict[str, Any], default: str) -> str:
    if isinstance(run.get("message"), str) and run["message"].strip():
        return run["message"].strip()[:240]
    for key in ("problems", "assertions"):
        records = run.get(key)
        if isinstance(records, list) and records:
            first = records[0]
            if isinstance(first, list) and len(first) >= 3:
                detail = ": ".join(str(part) for part in first if part)
                if detail:
                    return detail[:240]
    if run.get("execution") == "success" and run.get("exit_code") == 0:
        item_detail = _non_passed_items_detail(run)
        if item_detail:
            return item_detail
    for key in ("stderr", "stdout"):
        val = run.get(key)
        if isinstance(val, str) and val.strip():
            lines = [ln.strip() for ln in val.strip().splitlines() if ln.strip()]
            if lines:
                return lines[-1][:240]
    if run.get("execution") == "success":
        item_detail = _non_passed_items_detail(run)
        if item_detail:
            return item_detail
    return default


def _witnesses(run: dict[str, Any]) -> set[tuple[Any, Any]]:
    return {(node, line) for node, line, _ in run.get("assertions", [])}


def _review_verdict(run, nodes, baseline_skips):
    # Never remove a new skip, a missing test or a skip that changed to a pass.
    items = run.get("items", {})
    if {n for n, state in items.items() if state == "skipped"} != baseline_skips:
        return "inconclusive"
    if baseline_skips:
        run = {**run, "items": {n: v for n, v in items.items() if n not in baseline_skips}}
    return mutation_check.verdict(run, nodes - baseline_skips)


def _baseline_summary(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "execution": run.get("execution"),
        "exit_code": run.get("exit_code"),
        "duration_seconds": run.get("duration_seconds"),
        "problems": list(run.get("problems") or [])[:5],
    }


def _execute_group_trials(
    *,
    seed: Path,
    root: Path,
    group: dict[str, Any],
    candidates: list[dict[str, Any]],
    go_locations: dict[str, Any] | None,
    py_exe: str | None,
    trial_timeout: float,
    deadline: float,
    next_id_fn: Any,
    trunc_stats: dict[str, int],
) -> Iterator[list[dict[str, Any]]]:
    """Yield one mutation per turn and keep the baseline for the next turn.

    A failed baseline returns the remaining untested candidates together.
    """
    tests = group["tests"]
    entries: list[dict[str, Any]] = []

    def run_trial(replacement: tuple[Path, bytes] | None = None) -> dict[str, Any]:
        return mutation_check.trial(
            seed,
            root,
            tests,
            go_locations,
            trial_timeout,
            deadline,
            replacement=replacement,
            python_executable=py_exe,
        )

    def make_entry(case: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": next_id_fn(),
            "runner": group["runner"],
            "package": group["package"],
            "path": case["path"],
            "line": case["line"],
            "column": case.get("column"),
            "kind": case.get("kind", "boundary"),
            "function": case.get("function", ""),
            "op": case.get("op", ""),
            "replacement_token": case.get("replacement_token", ""),
            "replacement": case.get("replacement", f"{case['before']} -> {case['after']}"),
            "before": case["before"],
            "after": case["after"],
            "effect": case["effect"],
            "tests": list(tests),
            "outcome": "not_run",
        }

    def timeout_detail(exc: TimeoutError) -> str:
        return exc.detail if isinstance(exc, mutation_check.CopyTimeout) else ""

    def abort_tail(
        tail: list[dict[str, Any]],
        reason: str,
        *,
        budget_exhausted: bool = True,
        current: dict[str, Any] | None = None,
        current_outcome: str = "inconclusive",
    ) -> list[dict[str, Any]]:
        if budget_exhausted:
            trunc_stats["by_time_budget"] += 1
        if current is not None:
            current["outcome"] = current_outcome
            current["reason"] = reason
        for rem in tail:
            rem_entry = make_entry(rem)
            rem_entry["outcome"] = "not_run"
            rem_entry["reason"] = reason
            entries.append(rem_entry)
        group["status"] = "inconclusive"
        group["reason"] = reason
        return entries

    try:
        mutation_check.remaining(deadline)
        baseline = run_trial()
    except TimeoutError as exc:
        yield abort_tail(
            candidates,
            "Round mutation precheck time budget exhausted during baseline" + timeout_detail(exc),
        )
        return
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        yield abort_tail(
            candidates,
            f"Baseline execution failed: {exc}",
            budget_exhausted=False,
        )
        return

    group["baseline"] = _baseline_summary(baseline)
    nodes = set(baseline.get("items", {}).keys())
    skips = {n for n in nodes if baseline["items"][n] == "skipped"} if go_locations is None else set()
    if skips:
        group["baseline"]["skipped_nodeids"] = sorted(skips)
    if _review_verdict(baseline, nodes, skips) != "passed":
        try:
            mutation_check.remaining(deadline)
        except TimeoutError:
            yield abort_tail(
                candidates,
                "Round mutation precheck time budget exhausted during baseline",
            )
            return
        detail = _short_diagnostic(baseline, "Baseline test run failed or timed out")
        yield abort_tail(
            candidates,
            f"Baseline tests did not pass cleanly: {detail}",
            budget_exhausted=False,
        )
        return

    test_files = list(baseline.get("test_files", []))
    # A passing verdict requires the same non-skipped nodes on the mutant.
    # A module skipped during collection has no node IDs, even when skips is empty.
    passed_files = tests if go_locations is not None else sorted({node.partition("::")[0] for node in nodes - skips})
    for idx, case in enumerate(candidates):
        if idx:
            yield entries
            entries = []
        entry = make_entry(case)
        entries.append(entry)
        tail = candidates[idx + 1 :]
        try:
            mutation_check.remaining(deadline)
        except TimeoutError:
            yield abort_tail(
                tail,
                "Round mutation precheck time budget exhausted",
                current=entry,
                current_outcome="not_run",
            )
            return

        case_copy = dict(case)
        try:
            name, changed, equivalent = mutation_check.prepare(seed, case_copy, test_files)
        except (OSError, ValueError, SyntaxError) as exc:
            entry["outcome"] = "invalid"
            entry["reason"] = str(exc)
            continue

        patch_text = str(case_copy.get("patch") or "")
        entry["patch"] = patch_text[:MAX_PATCH_CHARS]

        try:
            mutation_check.remaining(deadline)
            first = run_trial((name, changed))
        except TimeoutError as exc:
            yield abort_tail(
                tail,
                "Round mutation precheck time budget exhausted" + timeout_detail(exc),
                current=entry,
            )
            return
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            entry["outcome"] = "inconclusive"
            entry["reason"] = str(exc)
            continue

        result = _review_verdict(first, nodes, skips)
        if result == "passed":
            if equivalent:
                entry["outcome"] = "equivalent"
                entry["equivalence"] = equivalent
            else:
                entry["outcome"] = "survived"
                entry["reach_evidence"] = (
                    f"mutation_survived:{entry['path']}:{entry['line']} "
                    f"({entry['replacement']}; tests passed: {', '.join(passed_files)})"
                )
            continue

        if result == "detected":
            try:
                mutation_check.remaining(deadline)
                clean = run_trial()
                mutation_check.remaining(deadline)
                again = run_trial((name, changed))
            except TimeoutError as exc:
                yield abort_tail(
                    tail,
                    "Round mutation precheck time budget exhausted during confirmation" + timeout_detail(exc),
                    current=entry,
                )
                return
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                entry["outcome"] = "inconclusive"
                entry["reason"] = f"Confirmation replay failed: {exc}"
                continue

            confirmed = (
                not equivalent
                and _review_verdict(clean, nodes, skips) == "passed"
                and _review_verdict(again, nodes, skips) == "detected"
                and _witnesses(first) == _witnesses(again)
            )
            if confirmed:
                entry["outcome"] = "detected"
                entry["detected_by"] = [
                    {"test": str(node), "line": int(line), "message": str(msg)[:240]}
                    for node, line, msg in first.get("assertions", [])
                ]
            else:
                entry["outcome"] = "inconclusive"
                entry["reason"] = "Mutant failure did not reproduce deterministically on clean/mutant replay"
            continue

        try:
            mutation_check.remaining(deadline)
        except TimeoutError:
            yield abort_tail(
                tail,
                "Round mutation precheck time budget exhausted",
                current=entry,
            )
            return
        entry["outcome"] = "inconclusive"
        entry["reason"] = _short_diagnostic(first, "Mutant trial ended inconclusively")

    yield entries


def _finalize_counts_and_status(
    report: dict[str, Any],
    *,
    snapshot_drifted: bool = False,
) -> dict[str, Any]:
    mutations = report["mutations"]
    counts_map = Counter(m["outcome"] for m in mutations)
    counts = {
        "total": len(mutations),
        "detected": counts_map.get("detected", 0),
        "survived": counts_map.get("survived", 0),
        "equivalent": counts_map.get("equivalent", 0),
        "inconclusive": counts_map.get("inconclusive", 0),
        "invalid": counts_map.get("invalid", 0),
        "not_run": counts_map.get("not_run", 0),
    }
    report["counts"] = counts
    report["survivors"] = [
        {
            "id": m["id"],
            "path": m["path"],
            "line": m["line"],
            "kind": m["kind"],
            "function": m["function"],
            "replacement": m["replacement"],
            "effect": m["effect"],
            "reach_evidence": m["reach_evidence"],
            "tests": m["tests"],
        }
        for m in mutations
        if m["outcome"] == "survived"
    ]
    report["detections"] = [
        {
            "id": m["id"],
            "path": m["path"],
            "line": m["line"],
            "kind": m["kind"],
            "function": m["function"],
            "replacement": m["replacement"],
            "detected_by": m.get("detected_by", []),
        }
        for m in mutations
        if m["outcome"] == "detected"
    ]

    groups = report["groups"]
    truncated = report["truncated"]
    has_inconclusive_group = any(g.get("status") == "inconclusive" for g in groups)
    has_inconclusive_mutant = any(m["outcome"] in {"inconclusive", "invalid", "not_run"} for m in mutations)
    if snapshot_drifted:
        status = "inconclusive"
    elif counts["survived"] > 0:
        status = "survived"
    elif has_inconclusive_group or has_inconclusive_mutant or truncated.get("by_time_budget", 0) > 0:
        status = "inconclusive"
    elif counts["detected"] > 0:
        status = "detected"
    else:
        status = "not_applicable"

    report["status"] = status
    if not report.get("reason"):
        if status == "survived":
            report["reason"] = f"{counts['survived']} surviving mutation(s) not caught by paired tests"
        elif status == "detected":
            report["reason"] = f"All {counts['detected']} tested mutation(s) caught by paired tests"
        elif status == "inconclusive":
            inc_reasons = [g["reason"] for g in groups if g.get("status") == "inconclusive" and g.get("reason")]
            if not inc_reasons:
                inc_reasons = [m["reason"] for m in mutations if m["outcome"] == "inconclusive" and m.get("reason")]
            report["reason"] = inc_reasons[0] if inc_reasons else "Mutation precheck could not complete cleanly"
        else:
            na_reasons = [g["reason"] for g in groups if g.get("reason")]
            report["reason"] = na_reasons[0] if na_reasons else "No applicable Python/Go production mutations or paired tests"

    parts = [f"{counts[key]} {key}" for key in ("detected", "survived", "equivalent", "inconclusive", "invalid", "not_run") if counts[key]]
    summary_body = ", ".join(parts) if parts else report["reason"]
    report["summary"] = f"{status}: {summary_body}"
    return report


def run_mutation_precheck(
    root: Path,
    base: str,
    head: str,
    round_id: str,
    required_files: list[str],
    context_files: list[str],
    *,
    per_function_limit: int = DEFAULT_PER_FUNCTION_LIMIT,
    max_mutations: int = DEFAULT_MAX_MUTATIONS,
    trial_timeout: float = DEFAULT_TRIAL_TIMEOUT_SECONDS,
    round_budget: float = DEFAULT_ROUND_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Run bounded diff-driven mutation precheck in an isolated temp snapshot."""
    resolved_root = root.resolve()
    trunc_stats = {"by_function_limit": 0, "by_round_limit": 0, "by_time_budget": 0}
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "round_id": round_id,
        "base": base,
        "head": head,
        "status": "not_applicable",
        "reason": "",
        "summary": "",
        "limits": {
            "per_function": per_function_limit,
            "max_mutations": max_mutations,
            "trial_timeout_seconds": trial_timeout,
            "round_budget_seconds": round_budget,
        },
        "truncated": trunc_stats,
        "counts": {},
        "groups": [],
        "mutations": [],
        "survivors": [],
        "detections": [],
    }

    if not base:
        report["reason"] = "No verified attribution.base for mutation precheck"
        return _finalize_counts_and_status(report)

    existing_required = [
        p for p in required_files if (resolved_root / p).is_file() and not (resolved_root / p).is_symlink()
    ]
    py_prod = [p for p in existing_required if _is_python_prod_file(p)]
    go_prod = [p for p in existing_required if _is_go_prod_file(p)]
    if not py_prod and not go_prod:
        report["reason"] = "No changed Python or Go production files"
        return _finalize_counts_and_status(report)

    deadline = time.monotonic() + round_budget
    next_counter = 1

    def next_mut_id() -> str:
        nonlocal next_counter
        value = f"MUT-{next_counter:03d}"
        next_counter += 1
        return value

    def budget_fn() -> float:
        return mutation_check.remaining(deadline)

    env = mutation_check.git_env()
    snapshot_drifted = False

    with tempfile.TemporaryDirectory(prefix="map_review_mut_") as tmp_dir:
        seed = Path(tmp_dir).resolve() / "snapshot"
        if seed.is_relative_to(resolved_root):
            report["reason"] = "Isolated mutation directory must be outside checkout"
            report["groups"].append({"runner": "system", "package": ".", "prod_files": [], "tests": [], "status": "inconclusive", "reason": report["reason"], "baseline": None})
            return _finalize_counts_and_status(report)
        seed.mkdir()

        try:
            before_snapshot = mutation_check.snapshot(resolved_root, deadline, seed)
        except TimeoutError:
            trunc_stats["by_time_budget"] += 1
            report["reason"] = "Round mutation precheck time budget exhausted during snapshot"
            report["groups"].append({"runner": "system", "package": ".", "prod_files": [], "tests": [], "status": "inconclusive", "reason": report["reason"], "baseline": None})
            return _finalize_counts_and_status(report)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            report["reason"] = f"Cannot snapshot checkout for mutation precheck: {exc}"
            report["groups"].append({"runner": "system", "package": ".", "prod_files": [], "tests": [], "status": "inconclusive", "reason": report["reason"], "baseline": None})
            return _finalize_counts_and_status(report)

        remaining_budget = max_mutations
        time_exhausted = False

        pending: deque[tuple[dict[str, Any], Iterator[list[dict[str, Any]]], int]] = deque()

        def run_one(group: dict[str, Any], trials: Iterator[list[dict[str, Any]]], count: int) -> None:
            nonlocal remaining_budget, time_exhausted
            if time_exhausted:
                group.update(status="inconclusive", reason="Round mutation precheck time budget exhausted")
                trunc_stats["by_time_budget"] += count
                return
            if not remaining_budget:
                group.update(status="budget_exhausted", reason="Round mutation candidate limit reached")
                trunc_stats["by_round_limit"] += count
                return
            entries = next(trials)
            report["mutations"].extend(entries)
            time_exhausted = bool(trunc_stats["by_time_budget"])
            remaining_budget -= sum(item["outcome"] not in ("not_run", "invalid") for item in entries)
            if count > len(entries):
                pending.append((group, trials, count - len(entries)))

        def schedule(
            runner_name: str, package: str, prod_files: list[str], tests: list[str],
            candidates: list[dict[str, Any]], go_locations: dict[str, Any] | None = None,
            py_exe: str | None = None,
        ) -> None:
            group: dict[str, Any] = {"runner": runner_name, "package": package, "prod_files": prod_files, "tests": tests,
                     "status": "complete", "reason": "", "baseline": None}
            report["groups"].append(group)
            trials = _execute_group_trials(
                seed=seed, root=resolved_root, group=group, candidates=candidates,
                go_locations=go_locations, py_exe=py_exe, trial_timeout=trial_timeout,
                deadline=deadline, next_id_fn=next_mut_id, trunc_stats=trunc_stats,
            )
            run_one(group, trials, len(candidates))

        # --- Python group ---
        if py_prod:
            tests = pair_python_tests(seed, py_prod, required_files, context_files)
            if not tests:
                report["groups"].append({
                    "runner": "pytest",
                    "package": ".",
                    "prod_files": py_prod,
                    "tests": [],
                    "status": "not_applicable",
                    "reason": "No matching Python tests found",
                    "baseline": None,
                })
            else:
                py_exe, py_err = _resolve_python_for_pytest(env)
                if py_exe is None:
                    report["groups"].append({
                        "runner": "pytest",
                        "package": ".",
                        "prod_files": py_prod,
                        "tests": tests,
                        "status": "inconclusive",
                        "reason": py_err or "Python test toolchain unavailable",
                        "baseline": None,
                    })
                else:
                    try:
                        ranges = mutation_discovery.changed_ranges(
                            resolved_root,
                            seed,
                            base,
                            "pytest",
                            tests,
                            mutation_check.git,
                            budget_fn,
                            allowed_paths=py_prod,
                            exclude_tests=True,
                        )
                        cands = (
                            mutation_discovery.candidates(
                                seed,
                                ranges,
                                None,
                                budget_fn,
                                per_function_limit=per_function_limit,
                                max_candidates=max(1, remaining_budget),
                                stats=trunc_stats,
                            )
                            if ranges
                            else []
                        )
                    except TimeoutError:
                        trunc_stats["by_time_budget"] += 1
                        time_exhausted = True
                        report["groups"].append({
                            "runner": "pytest",
                            "package": ".",
                            "prod_files": py_prod,
                            "tests": tests,
                            "status": "inconclusive",
                            "reason": "Round mutation precheck time budget exhausted during Python discovery",
                            "baseline": None,
                        })
                        cands = []
                    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                        report["groups"].append({
                            "runner": "pytest",
                            "package": ".",
                            "prod_files": py_prod,
                            "tests": tests,
                            "status": "inconclusive",
                            "reason": str(exc),
                            "baseline": None,
                        })
                        cands = []
                    else:
                        if not cands:
                            report["groups"].append({
                                "runner": "pytest",
                                "package": ".",
                                "prod_files": py_prod,
                                "tests": tests,
                                "status": "not_applicable",
                                "reason": "No eligible mutations in changed Python lines",
                                "baseline": None,
                            })
                        else:
                            schedule("pytest", ".", py_prod, tests, cands, py_exe=py_exe)

        # --- Go package groups ---
        if go_prod and not time_exhausted:
            paired_go = pair_go_tests(seed, go_prod, required_files, context_files)
            by_pkg: dict[str, list[str]] = {}
            for prod in go_prod:
                by_pkg.setdefault(Path(prod).parent.as_posix(), []).append(prod)

            for idx, (pkg_dir, pkg_prods) in enumerate(sorted(by_pkg.items())):
                if time_exhausted:
                    break
                go_test_files = paired_go.get(pkg_dir, [])
                if not go_test_files:
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": [],
                        "status": "not_applicable",
                        "reason": "No matching Go tests found",
                        "baseline": None,
                    })
                    continue
                go_ok, go_err = _go_available(env)
                if not go_ok:
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": go_test_files,
                        "status": "inconclusive",
                        "reason": go_err or "Go toolchain unavailable",
                        "baseline": None,
                    })
                    continue
                try:
                    ranges = mutation_discovery.changed_ranges(
                        resolved_root,
                        seed,
                        base,
                        "go",
                        [],
                        mutation_check.git,
                        budget_fn,
                        allowed_paths=pkg_prods,
                    )
                    if not ranges:
                        report["groups"].append({
                            "runner": "go",
                            "package": pkg_dir,
                            "prod_files": pkg_prods,
                            "tests": go_test_files,
                            "status": "not_applicable",
                            "reason": "No eligible mutations in changed Go lines",
                            "baseline": None,
                        })
                        continue
                    attempt_dir = seed.parent / f"inspect-go-{idx}"
                    attempt_dir.mkdir(parents=True, exist_ok=True)
                    source = mutation_discovery.inspect_go(
                        seed,
                        ranges,
                        [],
                        attempt_dir,
                        mutation_check.execute,
                        env,
                        min(trial_timeout, mutation_check.remaining(deadline)),
                        test_files=go_test_files,
                    )
                except TimeoutError:
                    trunc_stats["by_time_budget"] += 1
                    time_exhausted = True
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": go_test_files,
                        "status": "inconclusive",
                        "reason": "Round mutation precheck time budget exhausted during Go inspection",
                        "baseline": None,
                    })
                    continue
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": go_test_files,
                        "status": "inconclusive",
                        "reason": str(exc),
                        "baseline": None,
                    })
                    continue

                parse_errors = source.get("TestParseErrors") or {}
                if parse_errors:
                    first_err = next(iter(parse_errors.values()))
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": go_test_files,
                        "status": "inconclusive",
                        "reason": f"Go test inspection failed: {first_err}",
                        "baseline": None,
                    })
                    continue

                tests: list[str] = []
                seen_go_fn_names: set[str] = set()
                for tf in go_test_files:
                    for sel in (source.get("DiscoveredTests") or {}).get(tf) or []:
                        fn_name = sel.split("::", 1)[1] if "::" in sel else sel
                        if fn_name not in seen_go_fn_names:
                            seen_go_fn_names.add(fn_name)
                            tests.append(sel)
                if not tests:
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": go_test_files,
                        "status": "not_applicable",
                        "reason": "No Go Test* functions found in paired test files",
                        "baseline": None,
                    })
                    continue

                go_locations = {sel: source["Assertions"][sel] for sel in tests}
                try:
                    cands = mutation_discovery.candidates(
                        seed,
                        ranges,
                        source,
                        budget_fn,
                        per_function_limit=per_function_limit,
                        max_candidates=max(1, remaining_budget),
                        stats=trunc_stats,
                    )
                except TimeoutError:
                    trunc_stats["by_time_budget"] += 1
                    time_exhausted = True
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": tests,
                        "status": "inconclusive",
                        "reason": "Round mutation precheck time budget exhausted",
                        "baseline": None,
                    })
                    continue
                except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": tests,
                        "status": "inconclusive",
                        "reason": f"Go mutation discovery failed: {exc}",
                        "baseline": None,
                    })
                    continue

                if not cands:
                    report["groups"].append({
                        "runner": "go",
                        "package": pkg_dir,
                        "prod_files": pkg_prods,
                        "tests": tests,
                        "status": "not_applicable",
                        "reason": "No eligible mutations in changed Go lines",
                        "baseline": None,
                    })
                    continue

                schedule("go", pkg_dir, pkg_prods, tests, cands, go_locations=go_locations)

        while pending:
            run_one(*pending.popleft())

        # Verify checkout stayed completely unchanged throughout the run.
        try:
            after_snapshot = mutation_check.snapshot(resolved_root, time.monotonic() + 30.0)
            snapshot_drifted = after_snapshot != before_snapshot
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError):
            snapshot_drifted = True

        if snapshot_drifted:
            return mark_snapshot_drifted(report, "Checkout changed during mutation precheck")

    return _finalize_counts_and_status(report)


def mark_snapshot_drifted(report: dict[str, Any], reason: str) -> dict[str, Any]:
    """Downgrade detected/survived trials to inconclusive after snapshot or policy drift."""
    report["reason"] = reason
    for item in report.get("mutations", []):
        if item.get("outcome") in {"detected", "survived"}:
            item["outcome"] = "inconclusive"
            item["reason"] = reason
            item.pop("detected_by", None)
            item.pop("reach_evidence", None)
    return _finalize_counts_and_status(report, snapshot_drifted=True)


def build_prompt_summary(report: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    """Return compact prompt-safe summary referencing the frozen mutation_report resource."""
    skipped = [
        node for group in report.get("groups", [])
        for node in (group.get("baseline") or {}).get("skipped_nodeids", [])
    ]
    return {
        "baseline_skipped_count": len(skipped),
        "baseline_skipped_nodeids": [node[:256] for node in skipped[:10]],
        "status": report.get("status", "inconclusive"),
        "summary": report.get("summary", ""),
        "reason": report.get("reason", ""),
        "counts": report.get("counts", {}),
        "truncated": report.get("truncated", {}),
        "resource_id": "mutation_report",
        "sha256": receipt.get("sha256", ""),
        "survivors": [
            {
                "id": item.get("id"),
                "path": item.get("path"),
                "line": item.get("line"),
                "kind": item.get("kind"),
                "function": item.get("function"),
                "replacement": item.get("replacement"),
                "reach_evidence": item.get("reach_evidence"),
            }
            for item in report.get("survivors", [])
        ],
        "detections": [
            {
                "id": item.get("id"),
                "path": item.get("path"),
                "line": item.get("line"),
                "kind": item.get("kind"),
                "function": item.get("function"),
                "replacement": item.get("replacement"),
                "detected_by": [
                    {"test": obs.get("test"), "line": obs.get("line")}
                    for obs in item.get("detected_by", [])
                ],
            }
            for item in report.get("detections", [])
        ],
    }
