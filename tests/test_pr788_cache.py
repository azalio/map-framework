"""Review fixes bind computed revisions and dirty child bytes to admission."""

import hashlib
import json
import subprocess

import pytest

from tests.review_submodule_fixtures import (
    TargetCalls,
    commit_all,
    git_at,
    make_repository,
)
from tests.test_review_context_delivery import (
    bind,
    deliver_all,
    final_envelope,
    prepare,
)
from tests.test_review_trusted_policy import runner


@pytest.mark.parametrize("operation", ["inventory", "ancestry"])
@pytest.mark.parametrize("explicit", [False, True])
def test_temporary_head_move_cannot_poison_target(tmp_path, monkeypatch, operation, explicit):
    repo = make_repository(tmp_path, monkeypatch)
    parent = repo.parent
    head = git_at(parent, "rev-parse", "HEAD")
    base = git_at(parent, "rev-parse", "main")
    git_at(parent, "checkout", "-q", "main")
    (parent / "ghost.txt").write_text("only on main\n")
    other = commit_all(parent, "unrelated main change")
    git_at(parent, "checkout", "-q", "feature")
    binding = {"base_ref": "main"} if explicit else {}
    expected = runner._review_target_compute(binding)
    assert expected["head"] == head and expected["base"] == base
    assert "ghost.txt" not in expected["context_files"]
    helper = "_review_git_bytes" if operation == "inventory" else "_review_git"
    original = getattr(runner, helper)
    moves = []

    def move_during_read(*args):
        if args[0] == "merge-base" or (args[:3] == ("ls-tree", "-r", "-z") and args[3] != base):
            git_at(parent, "update-ref", "refs/heads/feature", other, head)
            moves.append(args)
            try:
                return original(*args)
            finally:
                git_at(parent, "update-ref", "refs/heads/feature", head, other)
        return original(*args)

    calls = TargetCalls(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(runner, helper, move_during_read)
        observed = runner._review_target(binding)
    assert moves
    assert observed == expected
    before = calls.calls
    assert runner._review_target(binding) == expected
    assert calls.calls == before


def test_shallow_child_missing_base_still_invalidates_capture(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    source = tmp_path / "child-source"
    (source / "file.txt").write_text("new child tip\n")
    tip = commit_all(source, "advance child")
    repo.child.rename(tmp_path / "original-child")
    git_at(repo.parent, "clone", "-q", "--depth=1", source.as_uri(), "sm")
    commit_all(repo.parent, "advance gitlink")
    assert git_at(repo.child, "rev-parse", "HEAD") == tip
    assert git_at(repo.child, "rev-parse", "--is-shallow-repository") == "true"
    assert git_at(repo.parent, "rev-parse", "main:sm") == repo.second_child_head
    missing = subprocess.run(["git", "cat-file", "-e", repo.second_child_head], cwd=repo.child, check=False)
    assert missing.returncode == 1
    assert runner._review_target_signature({}) is None
    assert runner._review_target({})["reusable"] is True
    path = repo.child / "file.txt"
    path.write_text("dirty = 1\n")
    admitted = runner._review_target({})
    ready = deliver_all(bind(prepare(provider="native")["monitor"]))
    ledger = repo.parent / ".map/feature/review-verdict-ledger.json"
    before = ledger.read_bytes()
    path.write_text("dirty = 2\n")
    changed = runner._review_target({})
    assert changed["diff_digest"] == admitted["diff_digest"]
    assert changed["local_digest"] != admitted["local_digest"]
    captured = runner.capture_review_output("monitor", json.dumps(final_envelope(ready)),
                                            "delivery-round", branch="feature")
    assert captured["status"] == "error", captured
    assert ledger.read_bytes() == before
    assert not (ledger.parent / "review-agent-monitor.json").exists()
    assert not runner._review_target_cache_path({}).exists()


@pytest.mark.parametrize("parent", ["HEAD", "main"])
def test_explicit_base_aba_refuses_mixed_computation(tmp_path, monkeypatch, parent):
    repo = make_repository(tmp_path, monkeypatch)
    original_tip = git_at(repo.parent, "rev-parse", "main")
    git_at(repo.parent, "branch", "scope", original_tip)
    other_tip = git_at(repo.parent, "commit-tree", "HEAD^{tree}", "-p", parent, data=b"other tip\n")
    original = runner._review_target_compute

    def compute(*args, **kwargs):
        git_at(repo.parent, "update-ref", "refs/heads/scope", other_tip)
        try:
            return original(*args, **kwargs)
        finally:
            git_at(repo.parent, "update-ref", "refs/heads/scope", original_tip)

    monkeypatch.setattr(runner, "_review_target_compute", compute)
    with pytest.raises(ValueError, match="Cannot verify explicit review target"):
        runner._review_target({"base_ref": "scope"})
    assert not runner._review_target_cache_path({"base_ref": "scope"}).exists()


def test_parent_only_effective_config_include_invalidates_target(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    included = repo.parent / ".git" / "parent-only-config"
    included.write_text("[diff]\n\tignoreSubmodules = all\n")
    git_at(repo.parent, "config", "include.path", str(included))
    (repo.child / "fresh.txt").write_text("untracked\n")
    calls = TargetCalls(monkeypatch)
    before = calls.warm()
    assert "sm" not in before["required_files"]
    included.write_text("[diff]\n\tignoreSubmodules = none\n")
    observed = runner._review_target({})
    assert observed == calls.fresh()
    assert "sm" in observed["required_files"]


@pytest.mark.parametrize("nested", [False, True])
def test_dirty_child_content_change_invalidates_admission(tmp_path, monkeypatch, nested):
    repo = make_repository(tmp_path, monkeypatch, nested=nested)
    path = repo.child / ("nested/leaf.txt" if nested else "file.txt")
    path.write_text("dirty = 1\n")
    prompts = prepare(provider="native")
    ready = deliver_all(bind(prompts["monitor"]))
    ledger = repo.parent / ".map/feature/review-verdict-ledger.json"
    before = ledger.read_bytes()
    path.write_text("dirty = 2\n")
    captured = runner.capture_review_output("monitor", json.dumps(final_envelope(ready)),
                                            "delivery-round", branch="feature")
    assert captured["status"] == "error", captured
    assert ledger.read_bytes() == before
    assert not (repo.parent / ".map/feature/review-agent-monitor.json").exists()


def test_dirty_content_identity_ignores_racy_window_aging(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    (repo.child / "file.txt").write_text("dirty = 1\n")
    monkeypatch.setattr(runner, "_REVIEW_RACY_NS", 10**15)
    before = runner._review_target_compute({})
    monkeypatch.setattr(runner, "_REVIEW_RACY_NS", 0)
    assert runner._review_target_compute({}) == before


@pytest.mark.parametrize("state", ["clean", "uninitialized"])
def test_legacy_parent_digest_survives_clean_or_uninitialized_checkout(tmp_path, monkeypatch, state):
    repo = make_repository(tmp_path, monkeypatch)
    if state == "uninitialized":
        git_at(repo.parent, "submodule", "deinit", "-f", "--", "sm")
    binding = {"base_ref": "main"}
    observed = runner._review_target(binding)
    assert observed["reusable"] is True
    names = observed["context_files"]
    pathspec = runner._review_source_pathspec(names)
    manifest = [runner._review_file_entry(name) for name in names]
    index = runner._review_git_bytes("ls-files", "--stage", "-z", "--", *pathspec)
    diff = runner._review_git_bytes("diff", "--binary", observed["base"], "--", *pathspec)
    legacy = json.dumps(manifest, sort_keys=True).encode() + index + diff
    assert observed["local_digest"] == hashlib.sha256(legacy).hexdigest()
    assert runner._review_target_cache_path(binding).exists() is (state == "clean")


def test_transient_snapshot_loss_cannot_cache_an_incomplete_digest(tmp_path, monkeypatch):
    repo = make_repository(tmp_path, monkeypatch)
    (repo.child / "file.txt").write_text("dirty = 1\n")
    original = runner._review_target_compute

    def deny(*args, **kwargs):
        raise PermissionError("controlled snapshot loss")

    def compute(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(runner, "_review_submodule_snapshot", deny)
            return original(*args, **kwargs)

    monkeypatch.setattr(runner, "_review_target_compute", compute)
    target = runner._review_target({})
    assert target.get("unverified_reason")
    assert not runner._review_target_cache_path({}).exists()


@pytest.mark.parametrize("replay", [False, True])
def test_capture_refuses_drift_during_shard_merge(tmp_path, monkeypatch, replay):
    from tests.test_review_changed_scope import (
        capture_shard,
        current_row,
        shard_budget,
        write_many,
    )

    repository = make_repository(tmp_path, monkeypatch)
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", shard_budget())
    write_many(4)
    admitted = runner.begin_review_run(branch="feature", scheduled_reviewers=["monitor"],
                                      provider="claude", round_id="r", base_ref="main")
    assert admitted["status"] == "success", admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    shards = current_row()["shards"]
    assert len(shards) > 1
    for shard in shards[:-1]:
        assert capture_shard(current_row(), shard)["status"] == "success"
    directory = repository.parent / ".map/feature"
    ledger = directory / "review-verdict-ledger.json"
    canonical = directory / "review-agent-monitor.json"
    last = shards[-1]
    if replay:
        assert capture_shard(current_row(), last)["merged"] is True
        receipt = current_row()["shard_receipts"]["default:monitor"][last["id"]]
        replacement = json.loads((directory / receipt["artifact"]).read_bytes())
        replacement["summary"] = "replacement"
        assert canonical.exists()
    else:
        assert not canonical.exists()

    def published():
        return {path: path.read_bytes() for path in [canonical, *(directory / "review-shards").rglob("*.json")]
                if path.exists()}

    before = published()
    original = runner._review_merge_shard_outputs
    checkpoint = []

    def merge_then_edit(*args, **kwargs):
        merged = original(*args, **kwargs)
        checkpoint.append(ledger.read_bytes())
        (repository.parent / "code.py").write_text("value = 3\n")
        return merged

    monkeypatch.setattr(runner, "_review_merge_shard_outputs", merge_then_edit)
    if replay:
        result = runner.capture_review_output("monitor", json.dumps(replacement), "r",
                                              branch="feature", shard=last["id"])
    else:
        result = capture_shard(current_row(), last)
    assert result["status"] == "error", result
    assert checkpoint == [ledger.read_bytes()]
    assert published() == before


def test_external_symlink_git_config_is_cacheable_and_local_symlink_preserves_dirty_digest(tmp_path, monkeypatch):
    from tests.review_submodule_fixtures import git_path

    repo = make_repository(tmp_path, monkeypatch)
    home = tmp_path / "home"
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    real_gitconfig = dotfiles / "gitconfig"
    real_gitconfig.write_text("[user]\n\tname = Dotfiles User\n")
    (home / ".gitconfig").unlink()
    (home / ".gitconfig").symlink_to(real_gitconfig)
    xdg_git = home / ".config" / "git"
    xdg_git.mkdir(parents=True)
    real_ignore = dotfiles / "ignore"
    real_ignore.write_text("*.ignored-ext\n")
    (xdg_git / "ignore").symlink_to(real_ignore)

    calls = TargetCalls(monkeypatch)
    assert runner._review_target_signature({}) is not None
    warmed = calls.warm()
    before = calls.calls
    assert runner._review_target({}) == warmed == calls.fresh()
    assert calls.calls == before

    # Editing the resolved target of an external symlinked ignore/config file must invalidate the cache.
    real_ignore.write_text("*.other-ext\n")
    after_ignore = runner._review_target({})
    assert calls.calls > before
    assert after_ignore == calls.fresh()

    calls.warm()
    before = calls.calls
    real_gitconfig.write_text("[user]\n\tname = Dotfiles User 2\n")
    after_cfg = runner._review_target({})
    assert calls.calls > before
    assert after_cfg == calls.fresh()

    # Child-local metadata symlink still triggers cache fallback, yet fresh target hashing still binds dirty child bytes.
    exclude = git_path(repo.child, "info/exclude")
    moved = exclude.with_name("local-exclude")
    exclude.rename(moved)
    exclude.symlink_to(moved.name)
    assert runner._review_target_observation({}) == {"signature": None, "reason": "submodule_metadata_unsupported"}
    (repo.child / "file.txt").write_text("dirty = 1\n")
    admitted = runner._review_target({})
    ready = deliver_all(bind(prepare(provider="native")["monitor"]))
    ledger = repo.parent / ".map/feature/review-verdict-ledger.json"
    before_ledger = ledger.read_bytes()
    (repo.child / "file.txt").write_text("dirty = 2\n")
    changed = runner._review_target({})
    assert changed["local_digest"] != admitted["local_digest"]
    assert changed["reusable"] is False
    captured = runner.capture_review_output("monitor", json.dumps(final_envelope(ready)),
                                            "delivery-round", branch="feature")
    assert captured["status"] == "error", captured
    assert ledger.read_bytes() == before_ledger


@pytest.mark.parametrize("direction", ["file_to_dir", "dir_to_file"])
def test_submodule_file_dir_transition_remains_cacheable(tmp_path, monkeypatch, direction):
    repo = make_repository(tmp_path, monkeypatch)
    child = repo.child
    if direction == "file_to_dir":
        (child / "lib").write_text("file v1\n")
        commit_all(child, "child lib file")
        git_at(repo.parent, "checkout", "-q", "main")
        git_at(repo.parent, "add", "sm")
        git_at(repo.parent, "commit", "-qm", "base pins file")
        git_at(repo.parent, "checkout", "-q", "feature")
        git_at(repo.parent, "merge", "--no-edit", "-q", "main")
        (child / "lib").unlink()
        (child / "lib").mkdir()
        (child / "lib" / "code.py").write_text("dir v1\n")
        commit_all(child, "child lib dir")
        git_at(repo.parent, "add", "sm")
        git_at(repo.parent, "commit", "-qm", "head pins dir")
        target_file = child / "lib" / "code.py"
    else:
        (child / "lib").mkdir()
        (child / "lib" / "code.py").write_text("dir v1\n")
        commit_all(child, "child lib dir")
        git_at(repo.parent, "checkout", "-q", "main")
        git_at(repo.parent, "add", "sm")
        git_at(repo.parent, "commit", "-qm", "base pins dir")
        git_at(repo.parent, "checkout", "-q", "feature")
        git_at(repo.parent, "merge", "--no-edit", "-q", "main")
        (child / "lib" / "code.py").unlink()
        (child / "lib").rmdir()
        (child / "lib").write_text("file v1\n")
        commit_all(child, "child lib file")
        git_at(repo.parent, "add", "sm")
        git_at(repo.parent, "commit", "-qm", "head pins file")
        target_file = child / "lib"

    calls = TargetCalls(monkeypatch)
    assert runner._review_target_signature({}) is not None
    warmed = calls.warm()
    before = calls.calls
    assert runner._review_target({}) == warmed == calls.fresh()
    assert calls.calls == before
    target_file.write_text("edited after transition\n")
    updated = runner._review_target({})
    assert calls.calls > before
    assert updated == calls.fresh()
    assert updated["local_digest"] != warmed["local_digest"]


@pytest.mark.parametrize("mutation", ["unchanged", "child_edit", "untracked_add", "config_edit", "head_commit"])
def test_observation_plan_matches_full_observation_and_uses_single_cache_file(tmp_path, monkeypatch, mutation):
    repo = make_repository(tmp_path, monkeypatch, nested=True)
    calls = TargetCalls(monkeypatch)
    calls.warm()
    entries = list((repo.parent / ".map/.review-target-cache").glob("*.json"))
    assert len(entries) == 1
    plan = json.loads(entries[0].read_text())["observation_plan"]
    assert isinstance(plan, dict) and "parent" in plan and "children" in plan

    if mutation == "child_edit":
        (repo.nested / "leaf.txt").write_text("edited nested\n")
    elif mutation == "untracked_add":
        (repo.child / "brand-new.txt").write_text("new untracked\n")
    elif mutation == "config_edit":
        git_at(repo.child, "config", "cache.note", "mutated")
    elif mutation == "head_commit":
        git_at(repo.child, "commit", "-q", "--allow-empty", "-m", "new child head")

    ts = 10**18
    with_plan = runner._review_target_observation({}, observation_time_ns=ts, plan_hint=plan)
    without_plan = runner._review_target_observation({}, observation_time_ns=ts)
    assert with_plan == without_plan
    assert with_plan["signature"] is not None
