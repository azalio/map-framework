"""Independent public report contract for the measured, model-free paired study."""

import copy
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import platform
import select
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mapify_cli.delivery.managed_file_copier import extract_metadata
from tests.test_review_submodule_delivery import private_environment, repository

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tests/review_submodule_benchmark.py"
BASELINE = "cdf8eed534e8880b6f69ffec27af32ed3193fb14"
OPERATIONS = {"status", "serve", "ack", "capture"}
LIFETIMES = {"persistent", "fresh"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def git(root, env, *args):
    return subprocess.check_output(["git", *args], cwd=root, env=env).decode().strip()


def inventory(root, env):
    """Hash actual tracked bytes and gitlink IDs, without reporting source contents."""
    entries = []
    for line in git(root, env, "ls-files", "--stage").splitlines():
        header, name = line.split("\t", 1)
        mode, oid, stage = header.split()
        assert stage == "0", "benchmark fixture must have no unmerged entries"
        path = root / name
        content = (oid if mode == "160000" else hashlib.sha256(
            os.readlink(path).encode() if path.is_symlink() else path.read_bytes()).hexdigest())
        entries.append([mode, name, content])
    return entries


def harness_api():
    assert HARNESS.is_file(), "required paired benchmark harness is not implemented"
    spec = importlib.util.spec_from_file_location("review_submodule_benchmark", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def study(tmp_path_factory):
    if os.environ.get("PYTEST_XDIST_WORKER"):
        shared = tmp_path_factory.getbasetemp().parent / "paired-validation-shared"
        shared.mkdir(parents=True, exist_ok=True)
        work = shared / "work"
        output = work / "report.json"
        env = private_environment(work / "controller")
        if not HARNESS.is_file():
            return None, output, work, env
        meta = shared / "study-result.json"
        with (shared / "study.lock").open("w") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            if not meta.exists():
                work.mkdir(parents=True, exist_ok=True)
                completed = subprocess.run(
                    [sys.executable, str(HARNESS), "run", "--baseline", BASELINE[:12],
                     "--work-root", str(work), "--output", str(output), "--samples", "2"],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=3300, check=False,
                )
                meta.write_text(json.dumps({
                    "args": completed.args, "returncode": completed.returncode,
                    "stdout": completed.stdout, "stderr": completed.stderr,
                }))
            payload = json.loads(meta.read_text())
        result = subprocess.CompletedProcess(
            payload["args"], payload["returncode"], payload["stdout"], payload["stderr"],
        )
        return result, output, work, env
    work = tmp_path_factory.mktemp("paired-validation")
    output = work / "report.json"
    env = private_environment(work / "controller")
    # Missing implementation is an intentional assertion in each test body, never
    # a collection/import/fixture failure disguised as a product RED.
    if not HARNESS.is_file():
        return None, output, work, env
    result = subprocess.run(
        [sys.executable, str(HARNESS), "run", "--baseline", BASELINE[:12],
         "--work-root", str(work), "--output", str(output), "--samples", "2"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=3300, check=False,
    )
    return result, output, work, env


def observed(study):
    result, output, work, env = study
    assert HARNESS.is_file(), "required paired benchmark harness is not implemented"
    assert result is not None and result.returncode == 0, (
        "benchmark setup/execution failure is not a measured assertion outcome", result)
    witness = json.loads(result.stdout)
    raw = output.read_bytes()
    assert witness["sha256"] == hashlib.sha256(raw).hexdigest()
    assert witness["report"] == json.loads(raw)
    api = harness_api()
    assert api.read_report(output, expected_sha256=witness["sha256"]) == witness["report"]
    api.validate_report(witness["report"])
    witness["execution"] = {
        "pytest_worker": os.environ.get("PYTEST_XDIST_WORKER", "master"),
        "work_root": str(work), "output": str(output),
        "scope": "one worker-local module fixture study",
        "timed_cases": witness["report"]["executed_cases"],
    }
    return witness, output, work, env


# Any of the three study consumers can start the fixture on an xdist worker.
# Its subprocess enforces its own 3300s limit. Keep CI's timeout for assertions.
@pytest.mark.timeout(func_only=True)
def test_paired_validation_benchmark(study, capsys):
    witness, _, work, env = observed(study)
    report = witness["report"]
    assert report["schema_version"] == 1
    assert report["scope"] == "model-free public validation replay; setup and inference excluded"
    assert report["samples_per_group"] == 2
    assert report["executed_cases"] == 32
    assert report["environment"]["python"] == sys.version
    assert report["environment"]["git"] == git(ROOT, env, "--version")
    assert report["environment"]["os"] == platform.platform()
    assert report["environment"]["machine"] == platform.machine()
    assert report["environment"]["filesystem_device"] == work.stat().st_dev
    assert report["harness_sha256"] == hashlib.sha256(HARNESS.read_bytes()).hexdigest()
    assert report["revisions"] == {"baseline": BASELINE, "candidate": "working-tree",
                                   "candidate_head": git(ROOT, env, "rev-parse", "HEAD")}
    assert report["limits"] == {"native_reader_proven": False, "original_project_proven": False,
                                "latency_reduction_target_percent": 90, "target_is_advisory": True}
    assert report["counter_scope"] == "worker subprocess.Popen launches; full target computations; timed operation only"
    assert report["result_projection"] == "operation/status/required_files/context_files_count; ephemeral IDs excluded"
    material = []
    for variant in ("baseline", "candidate"):
        fixture = report["fixtures"][variant]
        parent = Path(fixture["root"])
        assert parent.is_relative_to(work) and parent.stat().st_dev == work.stat().st_dev
        entries = inventory(parent, env)
        links = [name for mode, name, _ in entries if mode == "160000"]
        assert len(entries) == fixture["context_files_count"] == 10850
        assert len(links) == fixture["initialized_submodules"] == 26
        assert len(entries) - len(links) == fixture["parent_regular_count"] == 10824
        assert all((parent / name / ".git").exists() for name in links)
        changed = git(parent, env, "diff", "--name-only", "main").splitlines()
        assert fixture["required_files"] == changed == [f"code/f{i:04}.txt" for i in range(82)]
        assert fixture["context_files_sha256"] == digest(sorted(entry[1] for entry in entries))
        children = {name: inventory(parent / name, env) for name in links}
        assert fixture["child_inventory_counts"] == {name: len(items) for name, items in children.items()}
        assert all(len(items) >= 1 for items in children.values())
        assert fixture["nested_inventory_counts"] == {}  # This study has no nested fixture.
        actual = {"parent": entries, "children": children, "nested": {}}
        assert fixture["material_sha256"] == digest(actual)
        material.append(actual)
        runtime = Path(report["runtimes"][variant]["path"])
        assert runtime == parent / ".map/scripts/map_step_runner.py"
        measured = work / "measured-candidate.py" if variant == "candidate" else runtime
        assert report["runtimes"][variant]["sha256"] == hashlib.sha256(measured.read_bytes()).hexdigest()
        if variant == "candidate":
            restored = report["controls"]["old_runtime_rollback"]["restored_runtime"]
            assert restored["sha256"] == hashlib.sha256(runtime.read_bytes()).hexdigest()
            assert extract_metadata(measured.read_text(), ".py")[1] == extract_metadata(runtime.read_text(), ".py")[1]
        source = (subprocess.check_output(["git", "show", f"{BASELINE}:src/mapify_cli/templates/map/scripts/map_step_runner.py"],
                                         cwd=ROOT, env=env) if variant == "baseline" else
                  (ROOT / "src/mapify_cli/templates/map/scripts/map_step_runner.py").read_bytes())
        metadata, payload = extract_metadata(runtime.read_text(), ".py")
        assert metadata and metadata["generated_by"] == "mapify-cli"
        assert payload.encode() == source
        assert report["runtimes"][variant]["template_sha256"] == hashlib.sha256(source).hexdigest()
        warmup = report["warmup"][variant]
        assert warmup["lookups"] >= 2 and warmup["elapsed_ms"] >= 0
        assert warmup["full_computations"] >= 0 and warmup["racy_window_modified"] is False
    assert material[0] == material[1], "equal counts do not establish equal benchmark material"
    # Canonical proof runs capture this actual body and digest even with pytest's
    # normal successful-test capture enabled. A path alone is not evidence.
    with capsys.disabled():
        print("\nPAIRED_VALIDATION_WITNESS=" + json.dumps(witness, sort_keys=True), flush=True)


def assert_distributions(report):
    groups = report["groups"]
    keys = [(g["variant"], g["lifetime"], g["operation"]) for g in groups]
    assert len(keys) == len(set(keys)) == 16
    assert set(keys) == {(v, life, op) for v in ("baseline", "candidate")
                         for life in LIFETIMES for op in OPERATIONS}
    expected_status = {"status": "context_ready", "serve": "context_file", "ack": "context_ready", "capture": "success"}
    order = []
    for group in groups:
        samples = group["samples"]
        assert len(samples) == group["sample_count"] == 2
        times = []
        for sample in samples:
            assert isinstance(sample["elapsed_ms"], (float, int)) and not isinstance(sample["elapsed_ms"], bool)
            assert math.isfinite(sample["elapsed_ms"]) and sample["elapsed_ms"] > 0
            times.append(sample["elapsed_ms"])
            for counter in ("subprocesses", "full_computations", "errors"):
                assert type(sample[counter]) is int and sample[counter] >= 0
            assert sample["errors"] == 0
            assert sample["worker_pid"] > 0
            assert sample["target_sha256"] == sample["fresh_target_sha256"]
            assert len(sample["target_sha256"]) == 64
            expected = {"operation": group["operation"], "status": expected_status[group["operation"]],
                        "required_files": report["fixtures"][group["variant"]]["required_files"],
                        "context_files_count": 10850}
            assert sample["result"] == expected
            assert sample["result"] == group["expected"]
            if group["variant"] == "candidate":
                assert sample["full_computations"] == 0
            else:
                assert sample["full_computations"] > 0
            order.append((sample["sequence"], group["variant"], group["lifetime"], group["operation"]))
        assert group["median_ms"] == pytest.approx(statistics.median(times))
        assert group["p95_ms"] == pytest.approx(sorted(times)[math.ceil(.95 * len(times)) - 1])
        assert group["p95_method"] == "nearest-rank"
        pids = {sample["worker_pid"] for sample in samples}
        assert len(pids) == (1 if group["lifetime"] == "persistent" else len(samples))
    sequence = sorted(order)
    assert [row[0] for row in sequence] == list(range(32))
    for baseline, candidate in zip(sequence[::2], sequence[1::2], strict=True):
        assert (baseline[1], candidate[1]) == ("baseline", "candidate")
        assert baseline[2:] == candidate[2:]
    assert report["executed_cases"] == sum(len(g["samples"]) for g in groups) == 32
    for life in LIFETIMES:
        for op in OPERATIONS:
            pair = {g["variant"]: g for g in groups if g["lifetime"] == life and g["operation"] == op}
            assert pair["baseline"]["expected"] == pair["candidate"]["expected"]
            speedup = report["comparisons"][life][op]
            baseline_ms, candidate_ms = pair["baseline"]["median_ms"], pair["candidate"]["median_ms"]
            assert speedup["ratio"] == pytest.approx(baseline_ms / candidate_ms)
            assert speedup["reduction_percent"] == pytest.approx(100 * (1 - candidate_ms / baseline_ms))
            confirmed = max(s["elapsed_ms"] for s in pair["candidate"]["samples"]) < min(
                s["elapsed_ms"] for s in pair["baseline"]["samples"])
            assert speedup["strict_separation_confirmed"] is confirmed
            assert candidate_ms < baseline_ms, (
                f"warmed candidate ({candidate_ms:.1f} ms) was not faster than baseline ({baseline_ms:.1f} ms) "
                f"for {life}/{op}"
            )
            assert max(s["subprocesses"] for s in pair["candidate"]["samples"]) < min(
                s["subprocesses"] for s in pair["baseline"]["samples"]
            ), f"warmed candidate did not reduce subprocesses for {life}/{op}"


@pytest.mark.timeout(func_only=True)
def test_benchmark_result_contract(study, tmp_path):
    witness, _, _, _ = observed(study)
    report = witness["report"]
    assert_distributions(report)
    api = harness_api()
    # All mutations are deliberately invalid unit inputs, never measurements.
    invalid = []
    for other in (("persistent", "capture"), ("fresh", "status")):
        value = copy.deepcopy(report)
        candidates = {(g["lifetime"], g["operation"]): g["samples"][0]
                      for g in value["groups"] if g["variant"] == "candidate"}
        first, second = candidates["persistent", "status"], candidates[other]
        first["sequence"], second["sequence"] = second["sequence"], first["sequence"]
        with pytest.raises(AssertionError):
            assert_distributions(value)
        invalid.append(value)
    value = copy.deepcopy(report)
    value["revisions"]["candidate"] = value["revisions"]["candidate_head"]
    invalid.append(value)
    stages = ("downgraded", "replayed", "after")
    for moment in stages:
        value = copy.deepcopy(report)
        rollback = value["controls"]["old_runtime_rollback"]
        for stage in ("before", *stages):
            if stage != moment:
                rollback[f"cache_files_{stage}"]["lost.json"] = "0" * 64
                rollback[stage]["cache"] = digest(rollback[f"cache_files_{stage}"])
        invalid.append(value)
    for field in ("environment", "warmup", "runtimes", "limits"):
        value = copy.deepcopy(report)
        del value[field]
        invalid.append(value)
    value = copy.deepcopy(report)
    value["executed_cases"] = 0
    invalid.append(value)
    value = copy.deepcopy(report)
    value["groups"][0]["samples"][0]["result"]["status"] = "wrong"
    invalid.append(value)
    value = copy.deepcopy(report)
    value["groups"][0]["samples"][0]["fresh_target_sha256"] = "0" * 64
    invalid.append(value)
    value = copy.deepcopy(report)
    value["groups"][0]["median_ms"] += 1
    invalid.append(value)
    value = copy.deepcopy(report)
    value["groups"][0]["p95_ms"] += 1
    invalid.append(value)
    value = copy.deepcopy(report)
    value["fixtures"]["candidate"]["context_files_count"] = 26
    invalid.append(value)
    value = copy.deepcopy(report)
    value["groups"][0]["samples"] = []
    invalid.append(value)
    for variant in ("baseline", "candidate"):
        fixture = report["fixtures"][variant]
        for field in ("root", "context_files_sha256", "child_inventory_counts",
                      "nested_inventory_counts", "material_sha256"):
            value = copy.deepcopy(report)
            del value["fixtures"][variant][field]
            invalid.append(value)
        first_child = next(iter(fixture["child_inventory_counts"]))
        for field, malformed in (
            ("root", None), ("root", ""),
            ("context_files_sha256", None), ("context_files_sha256", "g" * 64),
            ("material_sha256", None), ("material_sha256", "g" * 64),
            ("child_inventory_counts", []),
            ("child_inventory_counts", {**fixture["child_inventory_counts"], first_child: True}),
            ("nested_inventory_counts", []),
            ("nested_inventory_counts", {"invented/nested": 1}),
        ):
            value = copy.deepcopy(report)
            value["fixtures"][variant][field] = malformed
            invalid.append(value)
    for field in ("context_files_sha256", "material_sha256"):
        value = copy.deepcopy(report)
        for variant in ("baseline", "candidate"):
            value["fixtures"][variant][field] = "g" * 64
        invalid.append(value)
    value = copy.deepcopy(report)
    value["fixtures"]["candidate"]["material_sha256"] = (
        "0" * 64 if report["fixtures"]["baseline"]["material_sha256"] != "0" * 64 else "1" * 64)
    invalid.append(value)
    value = copy.deepcopy(report)
    value["controls"]["old_runtime_rollback"]["status"] = "context_ready"
    invalid.append(value)
    value = copy.deepcopy(report)
    value["controls"]["same_policy_cache_rollback"]["status"] = "error"
    invalid.append(value)
    for value in invalid:
        with pytest.raises(ValueError):
            api.validate_report(value)
    derived = tmp_path / "derived-report.json"
    derived.write_text(json.dumps(report))
    derived_sha = hashlib.sha256(derived.read_bytes()).hexdigest()
    assert api.read_report(derived, expected_sha256=derived_sha) == report
    damaged = copy.deepcopy(report)
    damaged["executed_cases"] = 0
    derived.write_text(json.dumps(damaged))
    with pytest.raises(ValueError):
        api.read_report(derived, expected_sha256=derived_sha)


@pytest.mark.timeout(func_only=True)
def test_baseline_failure_and_fallback_controls(study):
    witness, _, _, _ = observed(study)
    report = witness["report"]
    controls = report["controls"]
    baseline = controls["baseline_warm_zero_contract"]
    assert baseline["outcome"] == "assertion_failure" and baseline["exception"] == "AssertionError"
    assert baseline["full_computations"] > 0 and baseline["executed_lookups"] >= 2
    assert "full_computations" in baseline["message"]
    current = controls["candidate_warm_zero_contract"]
    assert current["outcome"] == "passed" and current["full_computations"] == 0
    assert current["executed_lookups"] >= 2
    setup = controls["setup_failure"]
    assert setup["outcome"] == "setup_error" and setup["returncode"] != 0
    assert setup["executed_cases"] == 0 and setup["exception"] == "CalledProcessError"
    assert setup["report_written"] is False
    for name in ("unobservable_fallback", "same_policy_cache_rollback"):
        control = controls[name]
        assert control["status"] == "context_ready" and control["full_computations"] > 0
        assert control["target_sha256"] == control["fresh_target_sha256"]
        assert len(control["target_sha256"]) == 64
        assert set(control["before"]) == {"admitted", "ledger", "cache"}
        assert set(control["after"]) == set(control["before"])
        assert control["cache_files_before"].items() <= control["cache_files_after"].items()
        for field in ("admitted", "ledger"):
            assert control["before"][field] == control["after"][field]
        assert all(len(sha) == 64 for image in (control["before"], control["after"]) for sha in image.values())
        assert control["manual_state_edits"] == []
    rollback = controls["old_runtime_rollback"]
    assert rollback["status"] == "policy_mismatch_refused"
    assert "Review snapshot, policy or bundle changed during context delivery" in rollback["error_message"]
    assert rollback["policy_hash_changed"] is True
    assert rollback["full_computations"] > 0
    assert rollback["target_sha256"] == rollback["fresh_target_sha256"]
    assert len(rollback["target_sha256"]) == 64
    assert set(rollback["before"]) == {"admitted", "ledger", "cache"}
    assert set(rollback["after"]) == set(rollback["before"])
    for moment in ("downgraded", "replayed", "after"):
        assert rollback["cache_files_before"].items() <= rollback[f"cache_files_{moment}"].items()
        for field in ("admitted", "ledger"):
            assert rollback["before"][field] == rollback[moment][field]
    assert all(len(sha) == 64 for image in (rollback["before"], rollback["after"]) for sha in image.values())
    assert rollback["manual_state_edits"] == []
    assert rollback["runtime_template_sha256"] == report["runtimes"]["baseline"]["template_sha256"]


def test_fresh_sample_counts_missing_cache(tmp_path, monkeypatch):
    api = harness_api()
    parent, census = repository(tmp_path, monkeypatch, provider="claude")
    worker = api.Worker(parent)
    try:
        prepared = worker.request("prepare")
    finally:
        worker.close()
    cache = parent / ".map/.review-target-cache"
    assert list(cache.glob("*.json"))
    cache.rename(tmp_path / "withheld-cache")
    worker = api.Worker(parent)
    try:
        worker.request("load", contexts=prepared["contexts"])
        assert not cache.exists()
        sample = worker.request("sample", operation="status", required_files=census["changed"])
        assert sample["full_computations"] > 0
    finally:
        worker.close()


def test_worker_handles_large_stderr_and_bounded_wait(tmp_path):
    api = harness_api()
    script = tmp_path / ".map/scripts/map_step_runner.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import subprocess, sys, time\n"
        "sys.stderr.write('d' * 1_000_000)\n"
        "def _review_target_compute(*args): pass\n"
        "def _review_target(*args):\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])\n"
        "    with open('child.pid', 'w') as f: f.write(str(child.pid))\n"
        "    time.sleep(60)\n"
    )
    worker = api.Worker(tmp_path)
    try:
        worker.request("load", contexts=[], timeout=10)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            worker.request("warm_control", timeout=0.25)
        assert time.monotonic() - start < 2.25
        assert worker.process.poll() is not None
        assert int((tmp_path / "child.pid").read_text()) > 0
        # The sleeping child holds stdout until exit. A zombie has released it
        # even when the host has not yet reaped its PID.
        reply = worker.process.stdout
        remaining = max(0, start + 2.25 - time.monotonic())
        assert select.select([reply], [], [], remaining)[0], "worker child survived timeout"
        assert reply.read(1) == b""
    finally:
        worker.close()


def test_fixture_batch_input_does_not_change_measured_calls(monkeypatch):
    api = harness_api()
    run = subprocess.run
    targets = b"HEAD:pyproject.toml\n" * 2048
    seen = []

    def observe(argv, **kwargs):
        if argv[:2] == ["git", "cat-file"]:
            assert "input" not in kwargs
            assert kwargs["stdin"].seekable() and kwargs["stdin"].tell() == 0
            seen.append(kwargs["stdin"])
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", observe)
    with api.fixture_git_batches():
        for option in ("--batch-check", "--batch"):
            result = subprocess.run(["git", "cat-file", option], cwd=ROOT, input=targets,
                                    check=True, capture_output=True, timeout=30)
            assert result.stdout.count(b" blob ") >= 2048
        other = subprocess.run([sys.executable, "-c", "print(input())"], input="control\n",
                               text=True, capture_output=True, check=True, timeout=30)
        assert other.stdout == "control\n"
    assert len(seen) == 2 and all(stream.closed for stream in seen)
    assert subprocess.run is observe
