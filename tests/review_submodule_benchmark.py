"""Reproducible, model-free installed review-validation benchmark.

Setup and independent fresh-target oracles deliberately sit outside each clock.
The JSON witness records observations, including slower or overlapping samples.
"""

import argparse
import hashlib
import io
import json
import math
import os
import platform
import selectors
import signal
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
OPERATIONS = ("status", "serve", "ack", "capture")
LIFETIMES = ("persistent", "fresh")
VARIANTS = ("baseline", "candidate")
STATUSES = {
    "status": "context_ready",
    "serve": "context_file",
    "ack": "context_ready",
    "capture": "success",
}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def private_env(root: Path) -> dict[str, str]:
    # Import lazily: workers must select installed siblings before proof helpers.
    from tests.test_review_submodule_delivery import private_environment

    return private_environment(root)


def git(root: Path, *args: str) -> str:
    return (
        subprocess.check_output(["git", *args], cwd=root, env=private_env(root))
        .decode()
        .strip()
    )


def inventory(root: Path) -> list[list[str]]:
    entries = []
    for line in git(root, "ls-files", "--stage").splitlines():
        header, name = line.split("\t", 1)
        mode, oid, stage = header.split()
        assert stage == "0"
        path = root / name
        content = (
            oid
            if mode == "160000"
            else hashlib.sha256(
                os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
            ).hexdigest()
        )
        entries.append([mode, name, content])
    return entries


def fixture(root: Path, source: Path, checkout: Path) -> dict[str, Any]:
    from tests.review_submodule_fixtures import commit_all, git_at, init_repository
    from tests.test_review_submodule_delivery import install

    env = private_env(root)
    os.environ.clear()
    os.environ.update(env)
    init_repository(root)
    install(root, checkout=checkout)
    installed_ignore = (root / ".gitignore").read_text()
    # map:simplification: compare only the declared source fixture; provider assets
    # are ordinary installs but ignored. Expand this allowlist for a larger study.
    (root / ".gitignore").write_text(
        installed_ignore.rstrip()
        + "\n*\n!.gitignore\n!.gitmodules\n!code/\n!code/**\n!unchanged/\n!unchanged/**\n!module*\n"
    )
    for index in range(26):
        git_at(
            root,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(source),
            f"module{index:02}",
        )
    (root / "code").mkdir()
    required = [f"code/f{i:04}.txt" for i in range(82)]
    for name in required:
        (root / name).write_text("value = 1\n")
    git_at(root, "add", "--all")
    regular = sum(
        not row.startswith("160000 ")
        for row in git_at(root, "ls-files", "--stage").splitlines()
    )
    (root / "unchanged").mkdir()
    for index in range(10824 - regular):
        (root / "unchanged" / f"p{index:05}.txt").write_text("unchanged\n")
    commit_all(root, "benchmark parent base")
    git_at(root, "checkout", "-qb", "feature")
    for name in required:
        (root / name).write_text("value = 2\n")
    commit_all(root, "benchmark parent changes")
    entries = inventory(root)
    children = {
        name: inventory(root / name) for mode, name, _ in entries if mode == "160000"
    }
    assert len(entries) == 10850 and len(children) == 26
    assert git(root, "diff", "--name-only", "main").splitlines() == required
    return {
        "root": str(root),
        "context_files_count": len(entries),
        "initialized_submodules": len(children),
        "parent_regular_count": len(entries) - len(children),
        "required_files": required,
        "context_files_sha256": digest(sorted(row[1] for row in entries)),
        "child_inventory_counts": {
            name: len(items) for name, items in children.items()
        },
        "nested_inventory_counts": {},
        "material_sha256": digest(
            {"parent": entries, "children": children, "nested": {}}
        ),
    }


class Worker:
    """One actual interpreter, with synchronous JSON-line requests and no timed IPC."""

    def __init__(self, root: Path):
        self.root = root
        env = private_env(root)
        env["PYTHONPATH"] = str(ROOT / "src")
        # Diagnostics can exceed a pipe's capacity before a single reply.
        self.logs = tempfile.TemporaryDirectory()
        self.stderr = Path(self.logs.name) / "stderr"
        self.failed = False
        with self.stderr.open("wb") as stderr:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(Path(__file__).resolve()),
                    "worker",
                    str(root),
                ],
                cwd=root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                bufsize=0,
                start_new_session=True,
            )

    def _exchange(self, message: str, deadline: float) -> bytes:
        """Bound writes and partial replies even if a descendant inherits a pipe."""
        assert self.process.stdin is not None and self.process.stdout is not None
        writer = self.process.stdin.fileno()
        reader = self.process.stdout.fileno()
        os.set_blocking(writer, False)
        os.set_blocking(reader, False)
        pending = memoryview((message + "\n").encode())
        reply = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(writer, selectors.EVENT_WRITE)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError
                try:
                    if pending:
                        pending = pending[os.write(writer, pending):]
                        if not pending:
                            selector.unregister(writer)
                            selector.register(reader, selectors.EVENT_READ)
                    else:
                        chunk = os.read(reader, 65536)
                        if not chunk:
                            return b""
                        reply.extend(chunk)
                        if reply.endswith(b"\n"):
                            return bytes(reply)
                except BlockingIOError:
                    continue

    def _kill_group(self) -> None:
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=2)

    def request(self, command: str, *, timeout: float = 600, **kwargs: Any) -> Any:
        message = json.dumps(dict(command=command, **kwargs))
        try:
            line = self._exchange(message, time.monotonic() + timeout)
        except TimeoutError as exc:
            self.failed = True
            self._kill_group()
            raise TimeoutError(f"benchmark worker timed out on {command}") from exc
        except BrokenPipeError:
            line = b""
        if not line:
            self.failed = True
            self.process.wait(timeout=30)
            raise RuntimeError(
                f"benchmark worker exited {self.process.returncode}: "
                f"{self.stderr.read_text(errors='replace')}"
            )
        result = json.loads(line)
        if "worker_error" in result:
            raise RuntimeError(result["worker_error"])
        return result

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self._kill_group()
            raise
        finally:
            if self.process.stdout is not None:
                self.process.stdout.close()
            self.logs.cleanup()
        assert self.failed or self.process.returncode == 0


def snapshot(control: dict[str, Any], root: Path, moment: str) -> None:
    cache = {
        str(path.relative_to(root)): sha(path)
        for path in sorted((root / ".map/.review-target-cache").glob("*.json"))
    }
    assert cache, "preservation control requires an existing cache"
    control[f"cache_files_{moment}"] = cache
    control[moment] = {
        "admitted": sha(root / ".map/feature/benchmark-admitted.json"),
        "ledger": sha(root / ".map/feature/review-verdict-ledger.json"),
        "cache": digest(cache),
    }


@contextmanager
def fixture_git_batches() -> Iterator[None]:
    # The pinned runner predates #825. Keep Git and Python from blocking on each
    # other's pipes during setup. Restore ordinary subprocess calls before timing.
    run = subprocess.run

    def staged(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if (isinstance(argv, list) and argv[:3] in (["git", "cat-file", "--batch"],
                                                    ["git", "cat-file", "--batch-check"])
                and isinstance(kwargs.get("input"), bytes)):
            with tempfile.TemporaryFile() as batch:
                batch.write(kwargs.pop("input"))
                batch.seek(0)
                return run(argv, *args, stdin=batch, **kwargs)
        return run(argv, *args, **kwargs)

    with patch.object(subprocess, "run", staged):
        yield


def worker(root: Path) -> None:
    sys.path.insert(0, str(root / ".map/scripts"))
    import map_step_runner as module  # type: ignore[import-not-found]

    sys.path.insert(1, str(ROOT))
    from tests.test_review_submodule_delivery import (
        Computations,
        ack,
        admit,
        assert_all_captured,
        capture,
        envelope,
        file_ack,
        serve,
        status,
    )

    assert Path(module.__file__).resolve() == root / ".map/scripts/map_step_runner.py"
    saved = root / ".map/feature/benchmark-admitted.json"
    contexts: list[dict[str, Any]] = []

    def warm() -> dict[str, Any]:
        start = time.perf_counter()
        with Computations(module) as counted:
            for _ in range(2):
                module._review_target({})
        return {
            "lookups": 2,
            "elapsed_ms": (time.perf_counter() - start) * 1000,
            "full_computations": counted.calls,
            "racy_window_modified": False,
        }

    def execute(request: dict[str, Any]) -> Any:
        nonlocal contexts
        command = request["command"]
        if command == "prepare":
            with fixture_git_batches():
                target = module._review_target({})
                admitted, contexts = admit(module, mode="lightweight")
            assert admitted["scheduled_reviewers"] == ["monitor"]
            results = []
            for context in contexts:
                served = serve(module, context["state"])
                proof = file_ack(context["state"], served)
                ready = ack(module, context["state"], proof)
                assert ready["status"] == "context_ready", ready
                context.update(ready=ready, proof=proof)
                result = capture(
                    module, context, envelope(ready, target["required_files"])
                )
                assert result["status"] == "success", result
                results.append(result)
            assert_all_captured(contexts, results)
            saved.write_text(
                json.dumps(
                    {"admitted": admitted, "contexts": contexts, "target": target}
                )
            )
            # Let the shipped clock protection settle, without modifying its window.
            time.sleep(module._REVIEW_RACY_NS / 1_000_000_000 + 0.1)
            return {"contexts": contexts, "warmup": warm()}
        if command == "load":
            contexts = request["contexts"]
            # The first lookup after restart belongs to the public operation.
            return {"loaded": len(contexts)}
        if command == "warm_control":
            value = warm()
            try:
                assert (
                    value["full_computations"] == 0
                ), f"full_computations={value['full_computations']}"
            except AssertionError as exc:
                return {
                    "outcome": "assertion_failure",
                    "exception": type(exc).__name__,
                    "message": str(exc),
                    "full_computations": value["full_computations"],
                    "executed_lookups": value["lookups"],
                }
            return {
                "outcome": "passed",
                "full_computations": value["full_computations"],
                "executed_lookups": value["lookups"],
            }
        if command == "control":
            with Computations(module) as counted:
                result = status(module, contexts[0]["state"])
            assert result["status"] == "context_ready", result
            target = module._review_target({})
            fresh = module._review_target_compute({})
            assert target == fresh
            return {
                "status": result["status"],
                "full_computations": counted.calls,
                "target_sha256": digest(target),
                "fresh_target_sha256": digest(fresh),
                "cache_snapshot_scope": "canonical SHA256 of existing relative cache-file paths and byte hashes",
                "manual_state_edits": [],
            }
        if command == "control_policy_mismatch":
            with Computations(module) as counted:
                result = status(module, contexts[0]["state"])
            assert result["status"] == "error", result
            assert (
                "Review snapshot, policy or bundle changed during context delivery"
                in str(result.get("message", ""))
            )
            assert counted.calls > 0
            target = module._review_target({})
            fresh = module._review_target_compute({})
            assert target == fresh
            return {
                "status": "policy_mismatch_refused",
                "error_message": str(result["message"]),
                "full_computations": counted.calls,
                "target_sha256": digest(target),
                "fresh_target_sha256": digest(fresh),
                "cache_snapshot_scope": "canonical SHA256 of existing relative cache-file paths and byte hashes",
                "manual_state_edits": [],
            }
        assert command == "sample"
        operation = request["operation"]
        context = contexts[-1]
        state = context["state"]
        capture_payload = (
            envelope(context["ready"], request["required_files"])
            if operation == "capture"
            else {}
        )
        calls = 0
        original_popen = subprocess.Popen

        def popen(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            return original_popen(*args, **kwargs)

        # The operation alone owns both counters and the clock. Fresh oracle,
        # context/proof setup and process startup do not inflate these figures.
        with Computations(module) as counted:
            subprocess.Popen = popen  # type: ignore[misc,assignment]
            start = time.perf_counter()
            try:
                if operation == "status":
                    result = status(module, state)
                elif operation == "serve":
                    result = serve(module, state, "prompt")
                elif operation == "ack":
                    result = ack(module, state, context["proof"])
                else:
                    assert operation == "capture"
                    result = capture(module, context, capture_payload)
            finally:
                elapsed = (time.perf_counter() - start) * 1000
                subprocess.Popen = original_popen  # type: ignore[misc]
        if operation == "serve":
            assert result["status"] == "context_response", result
            actual_status = result["type"]
        else:
            actual_status = result["status"]
        assert actual_status == STATUSES[operation], result
        target = module._review_target({})
        fresh = module._review_target_compute({})
        assert target == fresh
        projection = {
            "operation": operation,
            "status": actual_status,
            "required_files": target["required_files"],
            "context_files_count": len(target["context_files"]),
        }
        return {
            "elapsed_ms": elapsed,
            "subprocesses": calls,
            "full_computations": counted.calls,
            "errors": 0,
            "worker_pid": os.getpid(),
            "target_sha256": digest(target),
            "fresh_target_sha256": digest(fresh),
            "result": projection,
        }

    for line in sys.stdin:
        # Worker failures deliberately terminate nonzero with their real traceback.
        print(json.dumps(execute(json.loads(line))), flush=True)


def runtime(root: Path) -> dict[str, str]:
    from mapify_cli.delivery.managed_file_copier import extract_metadata

    path = root / ".map/scripts/map_step_runner.py"
    metadata, payload = extract_metadata(path.read_text(), ".py")
    assert metadata and metadata["generated_by"] == "mapify-cli"
    return {
        "path": str(path),
        "sha256": sha(path),
        "template_sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }


def setup_failure_control(work: Path) -> dict[str, Any]:
    """Make the real entrypoint fail at baseline export, before any measurement."""
    output = work / "report.json"
    failed = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "run",
            "--baseline",
            "0" * 40,
            "--work-root",
            str(work),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        env=private_env(work / "controller"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert failed.returncode != 0 and not failed.stdout and not output.exists(), failed
    return {
        **json.loads(failed.stderr),
        "returncode": failed.returncode,
        "report_written": output.exists(),
    }


def run_study(baseline: str, work: Path, samples: int) -> dict[str, Any]:
    from tests.review_submodule_fixtures import commit_all, init_repository
    from tests.test_review_submodule_delivery import install

    work.mkdir(parents=True, exist_ok=True)
    controller_env = private_env(work / "controller")
    os.environ.clear()
    os.environ.update(controller_env)
    # Repository metadata is read using the private controller's environment,
    # never by deriving a user home from the source checkout's parent directory.
    environment = {
        "python": sys.version,
        "git": subprocess.check_output(
            ["git", "--version"], cwd=ROOT, env=controller_env
        )
        .decode()
        .strip(),
        "os": platform.platform(),
        "machine": platform.machine(),
        "filesystem_device": work.stat().st_dev,
    }
    candidate_revision = (
        subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, env=controller_env
        )
        .decode()
        .strip()
    )
    sequence = 0
    try:
        baseline = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{baseline}^{{commit}}"],
            cwd=ROOT,
            env=controller_env,
            stderr=subprocess.PIPE,
        ).decode().strip()
        archive = subprocess.check_output(
            ["git", "archive", baseline, "src"],
            cwd=ROOT,
            env=controller_env,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        failure = {
            "outcome": "setup_error",
            "executed_cases": sequence,
            "exception": type(exc).__name__,
            "message": exc.stderr.decode(errors="replace").strip(),
        }
        print(json.dumps(failure), file=sys.stderr)
        raise SystemExit(1) from exc
    old = work / "baseline-export"
    old.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as source_tar:
        source_tar.extractall(old, filter="data")
    source = work / "child-source"
    init_repository(source)
    (source / "leaf.txt").write_text("child = 1\n")
    commit_all(source, "benchmark child base")
    fixtures = {
        v: fixture(work / v / "parent", source, old if v == "baseline" else ROOT)
        for v in VARIANTS
    }
    assert (
        fixtures["baseline"]["material_sha256"]
        == fixtures["candidate"]["material_sha256"]
    )
    workers: dict[str, Worker] = {}
    prepared = {}
    groups: list[dict[str, Any]] = []
    controls: dict[str, Any] = {}
    runtimes = {v: runtime(Path(fixtures[v]["root"])) for v in VARIANTS}
    try:
        for variant in VARIANTS:
            workers[variant] = Worker(Path(fixtures[variant]["root"]))
            # Setup delivers every shard of the 10,850-entry fixture before
            # warming the cache. Keep the shorter deadline for timed samples.
            prepared[variant] = workers[variant].request("prepare", timeout=1800)
            controls[f"{variant}_warm_zero_contract"] = workers[variant].request(
                "warm_control"
            )
        for life in LIFETIMES:
            for operation in OPERATIONS:
                pair: dict[str, Any] = {
                    v: {
                        "variant": v,
                        "lifetime": life,
                        "operation": operation,
                        "samples": [],
                    }
                    for v in VARIANTS
                }
                for _ in range(samples):
                    for variant in VARIANTS:
                        active = (
                            workers[variant]
                            if life == "persistent"
                            else Worker(Path(fixtures[variant]["root"]))
                        )
                        try:
                            if life == "fresh":
                                active.request(
                                    "load", contexts=prepared[variant]["contexts"]
                                )
                            sample = active.request(
                                "sample",
                                operation=operation,
                                required_files=fixtures[variant]["required_files"],
                            )
                            sample["sequence"] = sequence
                            sequence += 1
                            pair[variant]["samples"].append(sample)
                        finally:
                            if life == "fresh":
                                active.close()
                for group in pair.values():
                    times = [s["elapsed_ms"] for s in group["samples"]]
                    group.update(
                        expected=group["samples"][0]["result"],
                        sample_count=len(times),
                        median_ms=statistics.median(times),
                        p95_ms=sorted(times)[math.ceil(0.95 * len(times)) - 1],
                        p95_method="nearest-rank",
                    )
                    groups.append(group)
        candidate = Path(fixtures["candidate"]["root"])
        # Real Git metadata with identical contents but unsupported symlink layout.
        exclude = candidate / ".git/modules/module00/info/exclude"
        moved = exclude.with_name("benchmark-exclude")
        exclude.rename(moved)
        exclude.symlink_to(moved.name)
        try:
            fallback: dict[str, Any] = {}
            snapshot(fallback, candidate, "before")
            fallback.update(workers["candidate"].request("control"))
            snapshot(fallback, candidate, "after")
            controls["unobservable_fallback"] = fallback
        finally:
            exclude.unlink()
            moved.rename(exclude)
    finally:
        for active in workers.values():
            active.close()
    # Ordinary old installation/restart across policy change fails closed and preserves state.
    baseline_root = Path(fixtures["baseline"]["root"])
    baseline_ledger = json.loads(
        (baseline_root / ".map/feature/review-verdict-ledger.json").read_text()
    )
    candidate = Path(fixtures["candidate"]["root"])
    candidate_ledger = json.loads(
        (candidate / ".map/feature/review-verdict-ledger.json").read_text()
    )
    assert (
        baseline_ledger["convergence"]["rounds"][-1]["policy_hash"]
        != candidate_ledger["convergence"]["rounds"][-1]["policy_hash"]
    )
    control: dict[str, Any] = {}
    # Keep the exact timed bytes. A restore stamps a fresh installed_at header.
    measured = work / "measured-candidate.py"
    measured.write_bytes(Path(runtimes["candidate"]["path"]).read_bytes())
    assert sha(measured) == runtimes["candidate"]["sha256"]
    snapshot(control, candidate, "before")
    try:
        install(candidate, checkout=old)
        snapshot(control, candidate, "downgraded")
        control["runtime_template_sha256"] = runtime(candidate)["template_sha256"]
        rollback = Worker(candidate)
        try:
            rollback.request("load", contexts=prepared["candidate"]["contexts"])
            control.update(rollback.request("control_policy_mismatch"))
        finally:
            rollback.close()
        snapshot(control, candidate, "replayed")
    finally:
        install(candidate)
    snapshot(control, candidate, "after")
    control["policy_hash_changed"] = True
    restored = runtime(candidate)
    assert restored["template_sha256"] == runtimes["candidate"]["template_sha256"]
    control["restored_runtime"] = restored
    controls["old_runtime_rollback"] = control

    cache_dir = baseline_root / ".map/.review-target-cache"
    if cache_dir.exists():
        for cache_file in cache_dir.glob("*.json"):
            cache_file.unlink()
    v2_scripts = ROOT / "src/mapify_cli/templates/map/scripts"
    seed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import map_step_runner; map_step_runner._review_target({})",
            str(v2_scripts),
        ],
        cwd=baseline_root,
        env=private_env(baseline_root),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert seed.returncode == 0, seed.stdout + seed.stderr
    v2_files = list(cache_dir.glob("*.json"))
    assert v2_files and all(
        json.loads(path.read_text())["schema"] == "review_target_cache.v2"
        for path in v2_files
    )
    same_policy: dict[str, Any] = {}
    snapshot(same_policy, baseline_root, "before")
    baseline_worker = Worker(baseline_root)
    try:
        baseline_worker.request("load", contexts=prepared["baseline"]["contexts"])
        same_policy.update(baseline_worker.request("control"))
    finally:
        baseline_worker.close()
    snapshot(same_policy, baseline_root, "after")
    controls["same_policy_cache_rollback"] = same_policy
    controls["setup_failure"] = setup_failure_control(work / "failed-setup")
    comparisons: dict[str, Any] = {}
    for life in LIFETIMES:
        comparisons[life] = {}
        for op in OPERATIONS:
            pair = {
                g["variant"]: g
                for g in groups
                if g["lifetime"] == life and g["operation"] == op
            }
            b, c = pair["baseline"], pair["candidate"]
            comparisons[life][op] = {
                "ratio": b["median_ms"] / c["median_ms"],
                "reduction_percent": 100 * (1 - c["median_ms"] / b["median_ms"]),
                "strict_separation_confirmed": max(
                    s["elapsed_ms"] for s in c["samples"]
                )
                < min(s["elapsed_ms"] for s in b["samples"]),
            }
    return {
        "schema_version": 1,
        "scope": "model-free public validation replay; setup and inference excluded",
        "samples_per_group": samples,
        "executed_cases": sequence,
        "environment": environment,
        "revisions": {
            "baseline": baseline,
            "candidate": "working-tree",
            "candidate_head": candidate_revision,
        },
        "harness_sha256": sha(Path(__file__)),
        "fixtures": fixtures,
        "runtimes": runtimes,
        "warmup": {v: prepared[v]["warmup"] for v in VARIANTS},
        "counter_scope": "worker subprocess.Popen launches; full target computations; timed operation only",
        "result_projection": "operation/status/required_files/context_files_count; ephemeral IDs excluded",
        "limits": {
            "native_reader_proven": False,
            "original_project_proven": False,
            "latency_reduction_target_percent": 90,
            "target_is_advisory": True,
        },
        "groups": groups,
        "comparisons": comparisons,
        "controls": controls,
    }


def validate_report(report: Any) -> None:
    """Reject incomplete, inconsistent or non-measurement reports."""

    def require(condition: bool) -> None:
        if not condition:
            raise ValueError("invalid paired validation report")

    try:
        require(report["schema_version"] == 1)
        for key in (
            "environment",
            "warmup",
            "runtimes",
            "limits",
            "fixtures",
            "revisions",
            "controls",
        ):
            require(isinstance(report[key], dict) and report[key])
        require(
            report["scope"]
            == "model-free public validation replay; setup and inference excluded"
        )
        require(
            report["counter_scope"]
            == "worker subprocess.Popen launches; full target computations; timed operation only"
        )
        require(
            report["result_projection"]
            == "operation/status/required_files/context_files_count; ephemeral IDs excluded"
        )
        require(
            all(
                isinstance(report["environment"][key], str)
                and report["environment"][key]
                for key in ("python", "git", "os", "machine")
            )
        )
        require(type(report["environment"]["filesystem_device"]) is int)
        require(
            report["limits"]
            == {
                "native_reader_proven": False,
                "original_project_proven": False,
                "latency_reduction_target_percent": 90,
                "target_is_advisory": True,
            }
        )
        require(report["revisions"]["candidate"] == "working-tree")
        require(
            all(
                isinstance(report["revisions"][v], str)
                and len(report["revisions"][v]) == 40
                for v in ("baseline", "candidate_head")
            )
        )
        require(len(report["harness_sha256"]) == 64)
        n = report["samples_per_group"]
        require(type(n) is int and n >= 2)
        require(report["executed_cases"] == 16 * n)
        for variant in VARIANTS:
            f = report["fixtures"][variant]
            require(isinstance(f, dict))
            require(isinstance(f["root"], str) and bool(f["root"].strip()))
            for field in ("context_files_sha256", "material_sha256"):
                value = f[field]
                require(
                    isinstance(value, str)
                    and len(value) == 64
                    and all(character in "0123456789abcdef" for character in value)
                )
            require(
                type(f["context_files_count"]) is int
                and f["context_files_count"] == 10850
                and type(f["initialized_submodules"]) is int
                and f["initialized_submodules"] == 26
            )
            require(
                type(f["parent_regular_count"]) is int
                and f["parent_regular_count"] == 10824
            )
            children = f["child_inventory_counts"]
            require(
                isinstance(children, dict)
                and len(children) == f["initialized_submodules"]
            )
            require(
                all(
                    isinstance(name, str)
                    and bool(name.strip())
                    and type(count) is int
                    and count >= 1
                    for name, count in children.items()
                )
            )
            nested = f["nested_inventory_counts"]
            require(isinstance(nested, dict) and not nested)
            require(f["required_files"] == [f"code/f{i:04}.txt" for i in range(82)])
            require(report["warmup"][variant]["lookups"] >= 2)
            require(report["warmup"][variant]["elapsed_ms"] >= 0)
            require(type(report["warmup"][variant]["full_computations"]) is int)
            require(report["warmup"][variant]["racy_window_modified"] is False)
            require(
                all(
                    report["runtimes"][variant][k]
                    for k in ("path", "sha256", "template_sha256")
                )
            )
        for field in (
            "context_files_sha256",
            "material_sha256",
            "child_inventory_counts",
            "nested_inventory_counts",
        ):
            require(
                report["fixtures"]["baseline"][field]
                == report["fixtures"]["candidate"][field]
            )
        groups = report["groups"]
        keys = {(g["variant"], g["lifetime"], g["operation"]) for g in groups}
        require(len(groups) == len(keys) == 16)
        require(
            keys
            == {
                (v, life, op)
                for v in VARIANTS
                for life in LIFETIMES
                for op in OPERATIONS
            }
        )
        order = []
        for g in groups:
            rows = g["samples"]
            require(len(rows) == g["sample_count"] == n)
            expected = {
                "operation": g["operation"],
                "status": STATUSES[g["operation"]],
                "required_files": report["fixtures"][g["variant"]]["required_files"],
                "context_files_count": 10850,
            }
            require(g["expected"] == expected)
            for row in rows:
                require(row["result"] == expected)
                require(
                    type(row["elapsed_ms"]) in (int, float)
                    and math.isfinite(row["elapsed_ms"])
                    and (row["elapsed_ms"] > 0)
                )
                require(
                    all(
                        type(row[c]) is int and row[c] >= 0
                        for c in ("subprocesses", "full_computations", "errors")
                    )
                )
                require(row["errors"] == 0 and row["worker_pid"] > 0)
                require(
                    row["target_sha256"] == row["fresh_target_sha256"]
                    and len(row["target_sha256"]) == 64
                )
                require(
                    row["full_computations"] == 0
                    if g["variant"] == "candidate"
                    else row["full_computations"] > 0
                )
                require(type(row["sequence"]) is int)
                order.append(
                    (row["sequence"], g["variant"], g["lifetime"], g["operation"])
                )
            times = [r["elapsed_ms"] for r in rows]
            require(g["median_ms"] == statistics.median(times))
            require(
                g["p95_ms"] == sorted(times)[math.ceil(0.95 * n) - 1]
                and g["p95_method"] == "nearest-rank"
            )
            require(
                len({r["worker_pid"] for r in rows})
                == (1 if g["lifetime"] == "persistent" else n)
            )
        order.sort()
        for index in range(0, len(order), 2):
            first, second = order[index : index + 2]
            require(first[:2] == (index, "baseline"))
            require(second[:2] == (index + 1, "candidate"))
            require(first[2:] == second[2:])
        for life in LIFETIMES:
            for op in OPERATIONS:
                pair = {
                    g["variant"]: g
                    for g in groups
                    if g["lifetime"] == life and g["operation"] == op
                }
                b, c = pair["baseline"], pair["candidate"]
                comparison = report["comparisons"][life][op]
                require(comparison["ratio"] == b["median_ms"] / c["median_ms"])
                require(
                    comparison["reduction_percent"]
                    == 100 * (1 - c["median_ms"] / b["median_ms"])
                )
                require(
                    comparison["strict_separation_confirmed"]
                    == (
                        max(r["elapsed_ms"] for r in c["samples"])
                        < min(r["elapsed_ms"] for r in b["samples"])
                    )
                )
        controls = report["controls"]
        baseline = controls["baseline_warm_zero_contract"]
        require(
            baseline["outcome"] == "assertion_failure"
            and baseline["exception"] == "AssertionError"
        )
        require(baseline["full_computations"] > 0 and baseline["executed_lookups"] >= 2)
        require("full_computations" in baseline["message"])
        candidate = controls["candidate_warm_zero_contract"]
        require(
            candidate["outcome"] == "passed"
            and candidate["full_computations"] == 0
            and (candidate["executed_lookups"] >= 2)
        )
        setup = controls["setup_failure"]
        require(
            setup["outcome"] == "setup_error"
            and setup["returncode"] != 0
            and (setup["executed_cases"] == 0)
        )
        require(setup["exception"] == "CalledProcessError")
        require(setup["report_written"] is False)
        for name in ("unobservable_fallback", "same_policy_cache_rollback"):
            control = controls[name]
            require(
                control["status"] == "context_ready"
                and control["full_computations"] > 0
            )
            require(
                control["target_sha256"] == control["fresh_target_sha256"]
                and len(control["target_sha256"]) == 64
            )
            require(control["manual_state_edits"] == [])
            require(
                control["cache_snapshot_scope"]
                == "canonical SHA256 of existing relative cache-file paths and byte hashes"
            )
            for moment in ("before", "after"):
                image = control[moment]
                require(
                    isinstance(image, dict)
                    and set(image) == {"admitted", "ledger", "cache"}
                )
                require(all(len(value) == 64 for value in image.values()))
                for field in ("admitted", "ledger"):
                    require(image[field] == control["before"][field])
                cache_files = control[f"cache_files_{moment}"]
                require(isinstance(cache_files, dict) and bool(cache_files))
                require(image["cache"] == digest(cache_files))
                require(control["cache_files_before"].items() <= cache_files.items())
        rollback = controls["old_runtime_rollback"]
        require(
            rollback["status"] == "policy_mismatch_refused"
            and (
                "Review snapshot, policy or bundle changed during context delivery"
                in rollback["error_message"]
            )
            and rollback["policy_hash_changed"] is True
            and rollback["full_computations"] > 0
        )
        require(
            rollback["target_sha256"] == rollback["fresh_target_sha256"]
            and len(rollback["target_sha256"]) == 64
        )
        require(rollback["manual_state_edits"] == [])
        require(
            rollback["cache_snapshot_scope"]
            == "canonical SHA256 of existing relative cache-file paths and byte hashes"
        )
        for moment in ("before", "downgraded", "replayed", "after"):
            image = rollback[moment]
            require(
                isinstance(image, dict)
                and set(image) == {"admitted", "ledger", "cache"}
            )
            require(all(len(value) == 64 for value in image.values()))
            for field in ("admitted", "ledger"):
                require(image[field] == rollback["before"][field])
            cache_files = rollback[f"cache_files_{moment}"]
            require(isinstance(cache_files, dict) and bool(cache_files))
            require(image["cache"] == digest(cache_files))
            require(rollback["cache_files_before"].items() <= cache_files.items())
        require(
            rollback["runtime_template_sha256"]
            == report["runtimes"]["baseline"]["template_sha256"]
        )
        restored = rollback["restored_runtime"]
        require(all(restored[k] == report["runtimes"]["candidate"][k] for k in ("path", "template_sha256")))
        require(len(restored["sha256"]) == 64)
    except (
        AssertionError,
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        ZeroDivisionError,
    ) as exc:
        raise ValueError("invalid paired validation report") from exc


def read_report(path: Path, *, expected_sha256: str) -> Any:
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("paired validation report digest mismatch")
    report = json.loads(raw)
    validate_report(report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--baseline", required=True)
    run.add_argument("--work-root", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--samples", type=int, default=2)
    child = commands.add_parser("worker")
    child.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.command == "worker":
        worker(args.root.resolve())
        return
    if args.samples < 2:
        parser.error("--samples must be at least two")
    report = run_study(args.baseline, args.work_root.resolve(), args.samples)
    validate_report(report)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"report": report, "sha256": sha(args.output)}))


if __name__ == "__main__":
    # The script entrypoint needs this checkout's package/tests without installing
    # or changing dependencies. Workers still put installed siblings first.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "src"))
    main()
