"""Real cache lifecycle boundaries must never bless mixed or corrupted review targets."""

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.review_submodule_fixtures import (
    TargetCalls,
    git_at,
    git_path,
    make_repository,
)
from tests.test_review_context_delivery import (
    acknowledge,
    bind,
    cli,
    deliver_all,
    final_envelope,
    prepare,
    serve,
)
from tests.test_review_trusted_policy import runner


@pytest.mark.parametrize("field,value", [
    ("local_digest", "0" * 64), ("diff_digest", "1" * 64),
    ("required_files", []), ("context_files", ["invented.py"]),
])
def test_well_typed_cached_digest_corruption_recomputes_real_target(tmp_path, monkeypatch, field, value):
    """An old checksum cannot authenticate an edited but structurally valid target."""
    make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    expected = calls.warm()
    path = runner._review_target_cache_path({})
    envelope = json.loads(path.read_text())
    envelope["target"][field] = value
    assert envelope["target"] != expected
    path.write_text(json.dumps(envelope))
    before = calls.calls
    observed = runner._review_target({})
    assert observed == expected == calls.fresh()
    assert calls.calls > before, "corrupt payload must trigger full computation"


@pytest.mark.parametrize("continuous", [False, True])
def test_mutation_after_cache_read_retries_before_returning_hit(tmp_path, monkeypatch, continuous):
    """A cache-read barrier changes real source after its initial observation."""
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    old = calls.warm()
    cache = runner._review_target_cache_path({}).resolve()
    original = Path.read_text
    changed = 0

    def read_then_change(path, *args, **kwargs):
        nonlocal changed
        raw = original(path, *args, **kwargs)
        if path.resolve() == cache and (continuous or not changed):
            changed += 1
            (repo.parent / "code.py").write_text(f"changed during cache read {changed}\n")
        return raw

    monkeypatch.setattr(Path, "read_text", read_then_change)
    observed = runner._review_target({})
    fresh = calls.fresh()
    assert 1 <= changed <= 8 and fresh != old
    if continuous:
        # A miss followed by a consistently observed computation is safe even if
        # repeated cache reads would keep changing the input.
        assert observed == fresh or (observed.get("reusable") is False and observed.get("unverified_reason"))
    else:
        assert observed == fresh, "lookup returned the target from before the cache-read barrier"


def canonical_checksum(envelope):
    body = {key: value for key, value in envelope.items() if key != "payload_checksum"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


@pytest.mark.parametrize("damage", [
    "json", "list", "schema", "signature", "target_list", "missing_field", "digest_type",
    "required_type", "context_type", "reusable_type", "conflicts_type", "policy_type",
    "missing_checksum", "wrong_checksum",
])
def test_corrupt_entry_recovers(tmp_path, monkeypatch, damage):
    """Malformed and incompatible entries are automatic misses, never approval inputs."""
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    expected = calls.warm()
    path = runner._review_target_cache_path({})
    envelope = json.loads(path.read_text())
    if damage == "json":
        raw = '{"schema":'
    elif damage == "list":
        raw = "[]"
    else:
        if damage == "schema":
            envelope["schema"] = "incompatible-cache-format"
        elif damage == "signature":
            envelope["signature"] = [envelope["signature"]]
        elif damage == "target_list":
            envelope["target"] = []
        elif damage == "missing_field":
            envelope["target"].pop("head")
        elif damage == "missing_checksum":
            envelope.pop("payload_checksum", None)
        elif damage == "wrong_checksum":
            envelope["payload_checksum"] = "f" * 64
        else:
            field, value = {
                "digest_type": ("local_digest", 123), "required_type": ("required_files", "code.py"),
                "context_type": ("context_files", [123]), "reusable_type": ("reusable", "true"),
                "conflicts_type": ("conflicts", "false"), "policy_type": ("trusted_policy", []),
            }[damage]
            envelope["target"][field] = value
        # A checksum cannot make an invalid target shape acceptable.
        if damage not in {"missing_checksum", "wrong_checksum"}:
            envelope["payload_checksum"] = canonical_checksum(envelope)
        raw = json.dumps(envelope)
    ledger = repo.parent / ".map/feature/review-verdict-ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(b'{"owned":"admitted-ledger-sentinel"}\n')
    before_ledger = ledger.read_bytes()
    path.write_text(raw)
    before = calls.calls
    observed = runner._review_target({})
    assert observed == expected == calls.fresh()
    assert calls.calls > before, damage
    assert ledger.read_bytes() == before_ledger
    repaired = json.loads(path.read_text())
    assert repaired["target"] == expected
    assert repaired.get("payload_checksum") == canonical_checksum(repaired)


def test_published_checksum_covers_entire_canonical_envelope(tmp_path, monkeypatch):
    make_repository(tmp_path, monkeypatch)
    expected = TargetCalls(monkeypatch).warm()
    envelope = json.loads(runner._review_target_cache_path({}).read_text())
    assert envelope["target"] == expected
    assert envelope.get("payload_checksum") == canonical_checksum(envelope)


@pytest.mark.parametrize("stage", ["observation", "child_file_observation", "compute", "before_publish", "after_publish"])
@pytest.mark.parametrize("continuous", [False, True])
def test_race_and_publication_matrix(tmp_path, monkeypatch, stage, continuous):
    """Every seam delegates real work; each edit changes the authoritative target."""
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    calls.warm()
    # Force a real miss for compute/publication; observation exercises a warm hit.
    if stage not in {"observation", "child_file_observation"}:
        (repo.parent / "code.py").write_text("start race\n")
    mutations = 0

    def mutate():
        nonlocal mutations
        if continuous or not mutations:
            mutations += 1
            source = repo.child / "file.txt" if stage == "child_file_observation" else repo.parent / "code.py"
            source.write_text(f"race generation {mutations}\n")

    name = {"observation": "_review_target_observation", "child_file_observation": "_review_observation_token", "compute": "_review_target_compute",
            "before_publish": "atomic_write_text", "after_publish": "atomic_write_text"}[stage]
    original = getattr(runner, name)

    def barrier(*args, **kwargs):
        if stage == "before_publish":
            mutate()
        result = original(*args, **kwargs)
        if stage == "child_file_observation":
            if Path(args[0]).resolve() == (repo.child / "file.txt").resolve():
                mutate()
        elif stage != "before_publish":
            mutate()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runner, name, barrier)
        before = calls.calls
        observed = runner._review_target({})
        spent = calls.calls - before
    assert 1 <= mutations <= 8, "the lookup must be bounded and exercise its barrier"
    assert spent <= 8, "unstable input must not cause an unbounded full-compute loop"
    if continuous:
        assert observed.get("reusable") is False
        assert isinstance(observed.get("unverified_reason"), str) and observed["unverified_reason"]
    else:
        assert observed == calls.fresh()
    # Any entry left by a failed publication must be rejected on the next stable read.
    assert runner._review_target({}) == calls.fresh()


@pytest.mark.parametrize("loss", ["removed", "denied"])
def test_available_to_unavailable_during_hit_is_unverified(tmp_path, monkeypatch, loss):
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    old = calls.warm()
    cache = runner._review_target_cache_path({}).resolve()
    original_read = Path.read_text
    changed = False
    original_child = runner._review_observe_submodule

    def child(*args, **kwargs):
        if changed and loss == "denied":
            raise PermissionError("controlled observation denial")
        return original_child(*args, **kwargs)

    def read_then_lose(path, *args, **kwargs):
        nonlocal changed
        raw = original_read(path, *args, **kwargs)
        if path.resolve() == cache and not changed:
            changed = True
            if loss == "removed":
                repo.child.rename(repo.parent / "removed-checkout")
        return raw

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read_then_lose)
        patch.setattr(runner, "_review_observe_submodule", child)
        observed = runner._review_target({})
    assert changed
    assert observed != old
    assert observed.get("reusable") is False
    assert observed.get("unverified_reason"), "loss during an observable hit cannot become stable unsupported fallback"


def fresh_process(parent, binding=None, *, summary=True):
    script = """
import json, sys
sys.path.insert(0, sys.argv[1])
import map_step_runner as runner
runner._REVIEW_RACY_NS = 0
calls = []
original = runner._review_target_compute
def counted(*args, **kwargs):
    calls.append(1)
    return original(*args, **kwargs)
runner._review_target_compute = counted
binding = json.loads(sys.argv[2])
summary = sys.argv[3] == 'yes'
target = runner._review_target(binding, include_verification_summary=summary)
fresh = original(binding, include_verification_summary=summary)
print(json.dumps({'target': target, 'fresh': fresh, 'computations': len(calls)}))
"""
    result = subprocess.run([sys.executable, "-c", script, str(Path(runner.__file__).parent),
                             json.dumps(binding or {}), "yes" if summary else "no"],
                            cwd=parent, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout)
    assert observed["target"] == observed["fresh"]
    return observed


@pytest.mark.parametrize("mode", ["default", "explicit", "without_summary"])
def test_restart_reuses_stable_target_and_recomputes_source_mutation(tmp_path, monkeypatch, mode):
    repo = make_repository(tmp_path, monkeypatch)
    binding = {"base_ref": "main"} if mode == "explicit" else {}
    summary = mode != "without_summary"
    for _ in range(5):
        runner._review_target(binding, include_verification_summary=summary)
    first = fresh_process(repo.parent, binding, summary=summary)
    assert first["computations"] == 0
    (repo.child / "file.txt").write_text("source changed across process restart\n")
    second = fresh_process(repo.parent, binding, summary=summary)
    assert second["computations"] > 0
    assert second["target"] != first["target"]
    assert fresh_process(repo.parent, binding, summary=summary)["computations"] == 0


def test_linked_worktree_shared_objects_do_not_hide_private_index_or_checkout(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    original = TargetCalls(monkeypatch).warm()
    linked = tmp_path / "linked"
    git_at(repo.parent, "worktree", "add", "-qb", "linked-review", str(linked), "feature")
    git_at(linked, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    assert git_path(linked, "index").resolve() != git_path(repo.parent, "index").resolve()
    assert git_at(linked, "rev-parse", "--git-common-dir") == str(repo.parent / ".git")
    with monkeypatch.context() as patch:
        patch.chdir(linked)
        calls = TargetCalls(patch)
        linked_target = calls.warm()
        assert linked_target == calls.fresh() == original
        git_at(linked, "update-index", "--chmod=+x", "code.py")
        changed = runner._review_target({})
        assert changed == calls.fresh() and changed != linked_target
        (linked / "sm/file.txt").write_text("linked child dirty\n")
        assert runner._review_target({}) == calls.fresh()
    assert fresh_process(repo.parent)["target"] == original
    assert fresh_process(repo.parent)["computations"] == 0
    assert fresh_process(linked)["target"] != original


def test_custom_parent_index_changes_gitlink_without_reusing_default_index_target(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    default = calls.warm()
    alternate = repo.parent / ".git/alternate-index"
    shutil.copyfile(git_path(repo.parent, "index"), alternate)
    with monkeypatch.context() as patch:
        patch.setenv("GIT_INDEX_FILE", str(alternate))
        git_at(repo.parent, "update-index", "--cacheinfo", f"160000,{repo.first_child_head},sm")
        before = calls.calls
        target = runner._review_target({})
        assert calls.calls > before
        assert target == calls.fresh() and target != default
        # Child Git commands must consume their own actual index, not this parent's override.
        (repo.child / "file.txt").write_text("child with custom parent index\n")
        assert runner._review_target({}) == calls.fresh()
        (repo.child / "file.txt").write_text("value = 2\n")
    assert runner._review_target({}) == calls.fresh() == default


@pytest.mark.parametrize("replacement", ["checkout", "parent_checkout", "git_directory", "common_directory", "runner_bytes"])
def test_same_address_replacement_invalidates_previous_cache(tmp_path, monkeypatch, replacement):
    repo = make_repository(tmp_path, monkeypatch)
    if replacement == "runner_bytes":
        copied = tmp_path / "runner.py"
        shutil.copyfile(runner.__file__, copied)
        monkeypatch.setattr(runner, "__file__", str(copied))
    calls = TargetCalls(monkeypatch)
    old = calls.warm()
    before = calls.calls
    if replacement == "checkout":
        moved = tmp_path / "old-checkout"
        repo.child.rename(moved)
        shutil.copytree(moved, repo.child, symlinks=True)
    elif replacement == "parent_checkout":
        moved = tmp_path / "old-parent-checkout"
        repo.parent.rename(moved)
        shutil.copytree(moved, repo.parent, symlinks=True)
        monkeypatch.chdir(repo.parent)
    elif replacement == "runner_bytes":
        Path(runner.__file__).write_bytes(Path(runner.__file__).read_bytes() + b"\n# delivery revision\n")
    elif replacement == "git_directory":
        directory = Path(git_at(repo.child, "rev-parse", "--absolute-git-dir"))
        moved = directory.with_name("old-child-admin")
        directory.rename(moved)
        shutil.copytree(moved, directory, symlinks=True)
    else:
        directory = repo.parent / ".git"
        moved = tmp_path / "old-parent-admin"
        directory.rename(moved)
        shutil.copytree(moved, directory, symlinks=True)
    observed = runner._review_target({})
    assert calls.calls > before, "same-address replacement must not reuse the previous identity"
    assert observed == calls.fresh() == old


def ledger_path(repo):
    return repo.parent / ".map/feature/review-verdict-ledger.json"


@pytest.mark.parametrize("operation", ["status", "serve", "ack", "capture"])
def test_public_delivery_rejects_stale_observation(tmp_path, monkeypatch, operation):
    """A stale cache hit cannot issue bytes, advance ACKs or persist a final capture."""
    repo = make_repository(tmp_path, monkeypatch)
    state = bind(prepare(provider="native")["monitor"])
    chunk = serve(state, chunk_bytes=512)
    if operation == "capture":
        state = deliver_all(acknowledge(state, chunk))
    calls = TargetCalls(monkeypatch)
    binding = json.loads(ledger_path(repo).read_text())["convergence"]["rounds"][-1]["binding"]
    admitted_target = calls.warm(binding)
    before = ledger_path(repo).read_bytes()
    artifact = ledger_path(repo).parent / "review-agent-monitor.json"
    assert not artifact.exists()
    cache = runner._review_target_cache_path(binding).resolve()
    original_read = Path.read_text
    changed = False

    def read_then_change(path, *args, **kwargs):
        nonlocal changed
        raw = original_read(path, *args, **kwargs)
        if path.resolve() == cache and not changed:
            (repo.child / "file.txt").write_text("changed during public cache read\n")
            changed = True
        return raw

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read_then_change)
        if operation == "status":
            result = runner.review_context_status(state["session_id"], "delivery-round", branch="feature")
        elif operation == "serve":
            result = serve(state, chunk_bytes=512)
        elif operation == "ack":
            result = acknowledge(state, chunk)
        else:
            result = runner.capture_review_output("monitor", json.dumps(final_envelope(state)), "delivery-round", branch="feature")
    assert changed and calls.fresh(binding) != admitted_target
    assert result["status"] == "error", result
    assert ledger_path(repo).read_bytes() == before, "round, pending chunks, offsets, receipts and token must survive"
    assert not artifact.exists()


def test_capture_rechecks_source_after_initial_binding_check(tmp_path, monkeypatch):
    """Valid final payload parsing can overlap a source change before any artifact write."""
    repo = make_repository(tmp_path, monkeypatch)
    state = deliver_all(bind(prepare(provider="native")["monitor"]))
    payload = json.dumps(final_envelope(state))
    before = ledger_path(repo).read_bytes()
    old = runner._review_target_compute({})
    original = json.loads
    changed = False

    def parse_then_change(raw, *args, **kwargs):
        nonlocal changed
        result = original(raw, *args, **kwargs)
        if raw == payload and not changed:
            (repo.parent / "code.py").write_text("changed after capture binding check\n")
            changed = True
        return result

    with monkeypatch.context() as patch:
        patch.setattr(json, "loads", parse_then_change)
        result = runner.capture_review_output("monitor", payload, "delivery-round", branch="feature")
    assert changed and runner._review_target_compute({}) != old
    assert result["status"] == "error", result
    assert ledger_path(repo).read_bytes() == before
    assert not (ledger_path(repo).parent / "review-agent-monitor.json").exists()


def test_corrupt_cache_preserves_pending_progress_and_completion_gates(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    state = bind(prepare(provider="native")["monitor"])
    chunk = serve(state, chunk_bytes=512)
    before = ledger_path(repo).read_bytes()
    binding = json.loads(before)["convergence"]["rounds"][-1]["binding"]
    TargetCalls(monkeypatch).warm(binding)
    runner._review_target_cache_path(binding).write_text('{"interrupted":')
    recovered = cli("review_context_status", "--session-id", state["session_id"], "--round-id", "delivery-round")
    assert recovered["pending_chunk"]["chunk_sha256"] == chunk["chunk_sha256"]
    assert recovered["remaining"] == state["remaining"]
    assert ledger_path(repo).read_bytes() == before
    forged = dict(chunk, content="forged bytes")
    assert acknowledge(state, forged)["status"] == "error"
    assert ledger_path(repo).read_bytes() == before
    early = runner.capture_review_output("monitor", json.dumps({"verdict": "approved", "issues": []}),
                                         "delivery-round", branch="feature")
    assert early["status"] == "error" and ledger_path(repo).read_bytes() == before
    advanced = acknowledge(state, chunk)
    assert advanced["remaining"][0]["offset"] == chunk["next_offset"]
    ready = deliver_all(advanced)
    assert runner.capture_review_output("monitor", json.dumps(final_envelope(ready)), "delivery-round", branch="feature")["status"] == "success"
    ledger = json.loads(ledger_path(repo).read_text())
    row = ledger["convergence"]["rounds"][-1]
    assert row["round_id"] == "delivery-round" and row["receipts"]["default:monitor"]
    assert row["capability"]["status"] == "unverified"
    assert not ledger.get("code_approval", {}).get("approved", False)


def test_interrupted_atomic_replace_keeps_old_complete_entry_and_recovers_in_fresh_process(tmp_path, monkeypatch):
    """Exit after the actual sibling temp write, before replacing the old cache entry."""
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    old_target = calls.warm()
    cache = runner._review_target_cache_path({}).resolve()
    old_bytes = cache.read_bytes()
    (repo.parent / "code.py").write_text("new source before interrupted publication\n")
    expected = calls.fresh()
    assert expected != old_target
    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import map_step_runner as runner
runner._REVIEW_RACY_NS = 0
cache = Path(sys.argv[2])
original = Path.replace
def interrupt(source, destination):
    if Path(destination).resolve() == cache:
        assert source.read_bytes()
        os._exit(73)
    return original(source, destination)
Path.replace = interrupt
runner._review_target({})
raise AssertionError('publication barrier was not reached')
"""
    result = subprocess.run([sys.executable, "-c", script, str(Path(runner.__file__).parent), str(cache)],
                            cwd=repo.parent, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 73, result.stdout + result.stderr
    assert cache.read_bytes() == old_bytes
    assert json.loads(cache.read_text())["target"] == old_target
    abandoned = list(cache.parent.glob(f".{cache.name}.*.tmp"))
    assert abandoned and all(path.read_bytes() for path in abandoned)
    observed = fresh_process(repo.parent)
    assert observed["computations"] > 0 and observed["target"] == expected
    assert fresh_process(repo.parent)["computations"] == 0
    assert cache.parent.is_dir(), "recovery cannot require deletion of the cache directory"


def test_orphan_partial_temp_does_not_override_valid_hit(tmp_path, monkeypatch):
    make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    expected = calls.warm()
    cache = runner._review_target_cache_path({})
    before_bytes = cache.read_bytes()
    orphan = cache.parent / f".{cache.name}.abandoned.tmp"
    orphan.write_bytes(b'{"target":{"head":')
    before = calls.calls
    assert runner._review_target({}) == expected
    assert calls.calls == before and cache.read_bytes() == before_bytes
    assert calls.fresh() == expected


@pytest.mark.parametrize("loss", ["removed", "denied"])
def test_source_loss_after_real_compute_cannot_return_last_verified_target(tmp_path, monkeypatch, loss):
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    calls.warm()
    (repo.parent / "code.py").write_text("force a real computation\n")
    original_child = runner._review_observe_submodule
    changed = False

    def child(*args, **kwargs):
        if changed and loss == "denied":
            raise PermissionError("controlled observation denial")
        return original_child(*args, **kwargs)

    def compute_then_lose(*args, **kwargs):
        nonlocal changed
        target = calls.original(*args, **kwargs)
        if not changed:
            changed = True
            if loss == "removed":
                repo.child.rename(repo.parent / "removed-checkout")
        return target

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_review_target_compute", compute_then_lose)
        patch.setattr(runner, "_review_observe_submodule", child)
        result = runner._review_target({})
    assert changed
    assert result.get("reusable") is False and result.get("unverified_reason")


@pytest.mark.parametrize("kind", ["normal", "malformed", "deep"])
def test_cache_decode_failure_recovers_without_losing_admitted_progress(tmp_path, monkeypatch, kind):
    """Optional cache decode recursion is a miss, while a normal entry remains a hit."""
    repo = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    expected = calls.warm()
    cache = runner._review_target_cache_path({})
    original_bytes = cache.read_bytes()
    if kind == "malformed":
        cache.write_bytes(b'{"schema":')
    elif kind == "deep":
        cache.write_bytes(b"[" * 20_000 + b"0" + b"]" * 20_000)
    progress = ledger_path(repo)
    progress.parent.mkdir(parents=True, exist_ok=True)
    progress.write_bytes(b'{"round_id":"admitted","pending_chunk":{"offset":512},"receipts":["retained"]}\n')
    admitted_bytes = progress.read_bytes()
    before = calls.calls
    observed = None
    failure = None
    try:
        observed = runner._review_target({})
    except RecursionError as exc:
        failure = exc
    assert progress.read_bytes() == admitted_bytes
    assert failure is None, (
        f"optional cache JSON recursion escaped after {calls.calls - before} full computations "
        "instead of triggering fresh recomputation"
    )
    assert observed == expected == calls.fresh()
    assert calls.calls - before == (0 if kind == "normal" else 1)
    assert progress.read_bytes() == admitted_bytes
    rebuilt = json.loads(cache.read_text())
    assert rebuilt["target"] == expected
    assert rebuilt["payload_checksum"] == canonical_checksum(rebuilt)
    if kind == "normal":
        assert cache.read_bytes() == original_bytes
    before = calls.calls
    assert runner._review_target({}) == expected
    assert calls.calls == before, "recovered cache must support a real zero-computation hit"
