"""Real submodule observations invalidate reuse without expanding review scope."""

import os
import re
import shutil
import subprocess
import time

import pytest

from tests.review_submodule_fixtures import (
    TargetCalls,
    commit_all,
    git_at,
    git_path,
    make_repository,
    tree_image,
)
from tests.test_review_target_cache import commit_on
from tests.test_review_trusted_policy import runner


def test_initialized_child_warms_into_cache_hits(tmp_path, monkeypatch):
    repository = make_repository(tmp_path, monkeypatch)
    calls = TargetCalls(monkeypatch)
    cached = calls.warm()
    before = calls.calls
    assert runner._review_target({}) == cached == calls.fresh()
    assert calls.calls == before
    assert cached["context_files"] == [".gitignore", ".gitmodules", "code.py", "sm"]
    assert cached["required_files"] == ["code.py"]
    assert cached["reusable"] is True
    assert repository.child.is_dir()


TARGET_FIELDS = {"head", "base", "base_ref", "base_tip", "trusted_policy", "shadow_risk",
                 "security_gate_policy", "reusable", "local_digest", "diff_digest", "policy_hash",
                 "required_files", "context_files", "conflicts"}


@pytest.mark.parametrize("state", ["clean", "dirty", "nested", "nested_dirty"])
def test_fresh_target_preserves_parent_scope_and_eligibility(tmp_path, monkeypatch, state):
    repository = make_repository(tmp_path, monkeypatch, nested=state.startswith("nested"))
    if state == "dirty":
        (repository.child / "file.txt").write_text("dirty = 1\n")
    if state == "nested_dirty":
        (repository.nested / "leaf.txt").write_text("dirty = 1\n")
    fresh = runner._review_target_compute({})
    assert TARGET_FIELDS <= fresh.keys()
    assert fresh["context_files"] == [".gitignore", ".gitmodules", "code.py", "sm"]
    assert fresh["required_files"] == (["code.py", "sm"] if "dirty" in state else ["code.py"])
    assert fresh["reusable"] is ("dirty" not in state)


@pytest.mark.parametrize("state", ["clean", "dirty", "nested", "nested_dirty"])
def test_cached_target_matches_fresh_target(tmp_path, monkeypatch, state):
    repository = make_repository(tmp_path, monkeypatch, nested=state.startswith("nested"))
    if state == "dirty":
        (repository.child / "file.txt").write_text("dirty = 1\n")
    if state == "nested_dirty":
        (repository.nested / "leaf.txt").write_text("dirty = 1\n")
    calls = TargetCalls(monkeypatch)
    target = calls.warm()
    count = calls.calls
    cached = runner._review_target({})
    fresh = calls.fresh()
    assert TARGET_FIELDS <= cached.keys()
    assert cached == fresh == target
    assert calls.calls == count
    assert cached["context_files"] == [".gitignore", ".gitmodules", "code.py", "sm"]
    assert cached["required_files"] == (["code.py", "sm"] if "dirty" in state else ["code.py"])
    assert cached["reusable"] is ("dirty" not in state)
    assert not any(name.startswith("sm/") for name in cached["context_files"])


MUTATIONS = ["parent_gitlink_staged", "parent_gitlink_unstaged", "parent_gitlink_unstage",
             "child_head_commit", "child_staged", "child_unstaged", "already_dirty",
             "untracked_add", "untracked_edit", "untracked_remove", "nested_head", "nested_dirty",
             "nested_already_dirty", "nested_config", "child_config", "worktree_config",
             "attributes", "info_attributes", "excludes", "external_attributes", "external_excludes",
             "mode", "symlink", "restored_mtime", "future_mtime"]


def prepare_mutation(repository, mutation, monkeypatch):
    child = repository.child
    if mutation == "parent_gitlink_unstage":
        git_at(repository.parent, "update-index", "--cacheinfo", f"160000,{repository.first_child_head},sm")
    if mutation in {"already_dirty", "untracked_edit", "untracked_remove"}:
        (child / ("file.txt" if mutation == "already_dirty" else "fresh.txt")).write_text("dirty = 1\n")
    if mutation == "nested_already_dirty":
        (repository.nested / "leaf.txt").write_text("dirty = 1\n")
    if mutation == "worktree_config":
        git_at(child, "config", "extensions.worktreeConfig", "true")
    if mutation in {"external_attributes", "external_excludes"}:
        external = repository.parent.parent / mutation
        external.write_text("")
        key = "core.attributesFile" if mutation == "external_attributes" else "core.excludesFile"
        git_at(child, "config", key, str(external))
    if mutation in {"restored_mtime", "future_mtime"}:
        monkeypatch.setattr(runner, "_REVIEW_RACY_NS", 10_000_000_000)
    if mutation == "future_mtime":
        future = time.time_ns() + 3_600_000_000_000
        os.utime(child / "file.txt", ns=(future, future))


def mutate(repository, mutation):
    child = repository.child
    if mutation == "parent_gitlink_staged":
        git_at(repository.parent, "update-index", "--cacheinfo", f"160000,{repository.first_child_head},sm")
    elif mutation == "parent_gitlink_unstaged":
        git_at(child, "checkout", "-q", repository.first_child_head)
    elif mutation == "parent_gitlink_unstage":
        git_at(repository.parent, "reset", "-q", "HEAD", "--", "sm")
    elif mutation == "child_head_commit":
        git_at(child, "commit", "-q", "--allow-empty", "-m", "child head")
    elif mutation in {"child_staged", "child_unstaged", "already_dirty", "restored_mtime", "future_mtime"}:
        path = child / "file.txt"
        before = path.stat()
        path.write_text("dirty = 2\n" if mutation == "already_dirty" else "value = 9\n")
        if mutation == "child_staged":
            git_at(child, "add", "file.txt")
        if mutation in {"restored_mtime", "future_mtime"}:
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif mutation in {"untracked_add", "untracked_edit"}:
        (child / "fresh.txt").write_text("dirty = 2\n")
    elif mutation == "untracked_remove":
        (child / "fresh.txt").unlink()
    elif mutation == "nested_head":
        git_at(repository.nested, "checkout", "-q", repository.first_nested_head)
    elif mutation in {"nested_dirty", "nested_already_dirty"}:
        (repository.nested / "leaf.txt").write_text("dirty = 2\n")
    elif mutation == "nested_config":
        git_at(repository.nested, "config", "cache.note", "changed")
    elif mutation == "child_config":
        git_at(child, "config", "cache.note", "changed")
    elif mutation == "worktree_config":
        git_at(child, "config", "--worktree", "cache.note", "changed")
    elif mutation == "attributes":
        (child / ".gitattributes").write_text("file.txt -diff\n")
    elif mutation in {"info_attributes", "excludes"}:
        git_path(child, "info/attributes" if mutation == "info_attributes" else "info/exclude").write_text("fresh.txt -diff\n")
    elif mutation in {"external_attributes", "external_excludes"}:
        (repository.parent.parent / mutation).write_text("file.txt -diff\n")
    elif mutation == "mode":
        (child / "file.txt").chmod(0o755)
    elif mutation == "symlink":
        (child / "link.txt").unlink()
        (child / "link.txt").symlink_to("other.txt")
    else:
        raise AssertionError(mutation)


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_submodule_mutation_matrix(tmp_path, monkeypatch, mutation):
    repository = make_repository(tmp_path, monkeypatch, nested=mutation.startswith("nested"))
    prepare_mutation(repository, mutation, monkeypatch)
    signature = runner._review_target_signature({})
    assert signature is not None, "initialized supported child must produce a reusable observation"
    calls = TargetCalls(monkeypatch)
    before = calls.warm()
    count = calls.calls
    mutate(repository, mutation)
    assert runner._review_target_signature({}) != signature, mutation
    after = runner._review_target({})
    assert calls.calls > count, f"prior observation was incorrectly reused after {mutation}"
    assert after == calls.fresh()
    if mutation in {"already_dirty", "nested_already_dirty", "untracked_edit"}:
        assert after["local_digest"] != before["local_digest"], "dirty-marker equality must not conceal changed bytes"


@pytest.mark.parametrize("origin", ["head", "base"])
def test_gitlink_in_head_or_base_remains_observed_when_absent_from_index(tmp_path, monkeypatch, origin):
    repository = make_repository(tmp_path, monkeypatch)
    if origin == "head":
        # The merge base must genuinely lack the link; merely removing it from the index
        # otherwise leaves both HEAD and the base as discovery sources.
        git_at(repository.parent, "checkout", "-q", "main")
        git_at(repository.parent, "rm", "--cached", "-q", "sm")
        git_at(repository.parent, "commit", "-qm", "base without link")
        git_at(repository.parent, "checkout", "-q", "feature")
        git_at(repository.parent, "merge", "--no-edit", "-q", "main")
        git_at(repository.parent, "update-index", "--add", "--cacheinfo",
               f"160000,{repository.second_child_head},sm")
        git_at(repository.parent, "commit", "-qm", "head-only link")
    git_at(repository.parent, "rm", "--cached", "-q", "sm")
    if origin == "base":
        git_at(repository.parent, "commit", "-qm", "remove link from head")
    base = git_at(repository.parent, "merge-base", "main", "HEAD")
    assert not git_at(repository.parent, "ls-files", "--stage", "--", "sm")
    assert bool(git_at(repository.parent, "ls-tree", "HEAD", "--", "sm")) is (origin == "head")
    assert bool(git_at(repository.parent, "ls-tree", base, "--", "sm")) is (origin == "base")
    (repository.child / "file.txt").write_text("value = 8\n")
    calls = TargetCalls(monkeypatch)
    admitted = calls.warm()
    before = calls.calls
    signature = runner._review_target_signature({})
    (repository.child / "file.txt").write_text("value = 9\n")
    assert runner._review_target_signature({}) != signature
    target = runner._review_target({})
    assert calls.calls > before
    assert target == calls.fresh()
    assert target["local_digest"] != admitted["local_digest"]


def test_parent_ignore_does_not_make_a_dirty_child_reusable(tmp_path, monkeypatch):
    repository = make_repository(tmp_path, monkeypatch)
    git_at(repository.parent, "config", "submodule.cache-child.ignore", "all")
    calls = TargetCalls(monkeypatch)
    clean = calls.warm()
    assert clean["reusable"] is True
    (repository.child / "file.txt").write_text("dirty\n")
    assert not git_at(repository.parent, "status", "--porcelain")
    dirty = calls.warm()
    assert dirty == calls.fresh()
    assert dirty["required_files"] == clean["required_files"]
    assert dirty["local_digest"] != clean["local_digest"]
    assert dirty["reusable"] is False


def observation():
    function = getattr(runner, "_review_target_observation", None)
    assert callable(function), "observer must carry an opaque signature or a stable unavailable reason"
    value = function({})
    assert isinstance(value, dict) and {"signature", "reason"} <= value.keys()
    return value


FALLBACKS = ["missing", "uninitialized", "removed_gitfile", "broken_gitfile", "empty_replacement",
             "foreign_replacement", "symlink_checkout", "denied_required_input", "unmerged_gitlink",
             "cyclic_gitdir", "nested_uninitialized"]


def make_unavailable(repository, fallback, monkeypatch):
    child = repository.child
    if fallback in {"missing", "empty_replacement", "foreign_replacement"}:
        shutil.rmtree(child)
        if fallback != "missing":
            child.mkdir()
        if fallback == "foreign_replacement":
            from tests.review_submodule_fixtures import init_repository

            init_repository(child)
            (child / "foreign.txt").write_text("foreign\n")
            commit_all(child, "foreign")
    elif fallback == "uninitialized":
        git_at(repository.parent, "submodule", "deinit", "-f", "--", "sm")
    elif fallback == "removed_gitfile":
        (child / ".git").unlink()
    elif fallback == "broken_gitfile":
        (child / ".git").write_text("gitdir: /missing/PRIVATE_SENTINEL\n")
    elif fallback == "cyclic_gitdir":
        (child / ".git").write_text(f"gitdir: {repository.parent / '.git'}\n")
    elif fallback == "symlink_checkout":
        moved = repository.parent.parent / "moved-child"
        shutil.move(child, moved)
        child.symlink_to(moved, target_is_directory=True)
    elif fallback == "unmerged_gitlink":
        git_at(repository.parent, "update-index", "--force-remove", "sm")
        records = f"160000 {repository.first_child_head} 1\tsm\n160000 {repository.second_child_head} 2\tsm\n"
        git_at(repository.parent, "update-index", "--index-info", data=records.encode())
    elif fallback == "nested_uninitialized":
        git_at(child, "submodule", "deinit", "-f", "--", "nested")
    elif fallback == "denied_required_input":
        denied = os.path.abspath(git_path(child, "index"))
        for name in ("stat", "lstat"):
            original = getattr(os, name)

            def failing(path, *args, _original=original, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)) and os.path.abspath(os.fsdecode(path)) == denied:
                    raise PermissionError("PRIVATE_SENTINEL required input denied")
                return _original(path, *args, **kwargs)

            monkeypatch.setattr(os, name, failing)
    else:
        raise AssertionError(fallback)


@pytest.mark.parametrize("fallback", FALLBACKS)
def test_unavailable_submodules_have_explicit_stable_fallback(tmp_path, monkeypatch, fallback):
    repository = make_repository(tmp_path, monkeypatch, nested=fallback == "nested_uninitialized")
    make_unavailable(repository, fallback, monkeypatch)
    first = observation()
    second = observation()
    assert first["signature"] is None and second["signature"] is None
    assert re.fullmatch(r"[a-z][a-z0-9_]*", first["reason"]), first
    assert first["reason"] == second["reason"]
    assert "PRIVATE_SENTINEL" not in first["reason"]
    assert runner._review_target_signature({}) is None
    calls = TargetCalls(monkeypatch)
    runner._review_target({})
    result = runner._review_target({})
    assert calls.calls >= 2, "unavailable observation must bypass reuse"
    assert result == calls.fresh()


def test_initialization_transition_recovers_without_observing_parent_as_child(tmp_path, monkeypatch):
    repository = make_repository(tmp_path, monkeypatch, nested=True)
    git_at(repository.child, "submodule", "deinit", "-f", "--", "nested")
    assert observation()["signature"] is None
    git_at(repository.child, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q", "nested")
    value = observation()
    assert isinstance(value["signature"], str)
    assert value["signature"] == runner._review_target_signature({})
    calls = TargetCalls(monkeypatch)
    assert calls.warm() == calls.fresh()


@pytest.mark.parametrize("name", ["space child", "line\nchild", "punctuation-;[$]child", "café-雪"])
def test_literal_unusual_submodule_paths_are_observable(tmp_path, monkeypatch, name):
    repository = make_repository(tmp_path, monkeypatch, name=name)
    calls = TargetCalls(monkeypatch)
    cached = calls.warm()
    assert cached == calls.fresh()
    assert name in cached["context_files"]
    assert not any(path.startswith(name + "/") for path in cached["context_files"])
    count = calls.calls
    (repository.child / "file.txt").write_text("value = 9\n")
    assert runner._review_target({}) == calls.fresh()
    assert calls.calls > count


def test_ignored_child_changes_do_not_invalidate_relevant_observation(tmp_path, monkeypatch):
    repository = make_repository(tmp_path, monkeypatch)
    ignored = repository.child / "ignored"
    ignored.mkdir()
    (ignored / "noise.txt").write_text("one\n")
    calls = TargetCalls(monkeypatch)
    target = calls.warm()
    signature = runner._review_target_signature({})
    count = calls.calls
    (ignored / "noise.txt").write_text("two\n")
    assert runner._review_target_signature({}) == signature
    assert runner._review_target({}) == target == calls.fresh()
    assert calls.calls == count


def test_absolute_gitfile_indirection_is_observable(tmp_path, monkeypatch):
    repository = make_repository(tmp_path, monkeypatch)
    actual_gitdir = git_path(repository.child, "index").parent.resolve()
    (repository.child / ".git").write_text(f"gitdir: {actual_gitdir}\n")
    calls = TargetCalls(monkeypatch)
    assert calls.warm() == calls.fresh()


def test_byte_encoded_child_file_names_are_observed(tmp_path, monkeypatch):
    repository = make_repository(tmp_path, monkeypatch)
    raw = os.fsencode(repository.child) + b"/caf\xc3\xa9-\xe9\x9b\xaa\nfile.txt"
    with open(raw, "wb") as stream:
        stream.write(b"one\n")
    git_at(repository.child, "add", "--all")
    git_at(repository.child, "commit", "-qm", "byte path")
    calls = TargetCalls(monkeypatch)
    calls.warm()
    before = calls.calls
    with open(raw, "wb") as stream:
        stream.write(b"two\n")
    assert runner._review_target({}) == calls.fresh()
    assert calls.calls > before


@pytest.mark.parametrize("state", ["clean", "nested_dirty", "uninitialized"])
def test_observation_is_read_only(tmp_path, monkeypatch, state):
    repository = make_repository(tmp_path, monkeypatch, nested=state == "nested_dirty")
    if state == "nested_dirty":
        (repository.nested / "leaf.txt").write_text("dirty = 1\n")
    if state == "uninitialized":
        git_at(repository.parent, "submodule", "deinit", "-f", "--", "sm")
    before = tree_image(repository.parent.parent)
    invoked = []
    original = subprocess.run

    def recorded(argv, *args, **kwargs):
        invoked.append((argv, kwargs.get("shell", False)))
        return original(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recorded)
    result = runner._review_target_signature({})
    assert tree_image(repository.parent.parent) == before
    assert all(isinstance(argv, (list, tuple)) and not shell for argv, shell in invoked)
    assert not any(any(arg in {"init", "fetch", "checkout", "update-index", "commit", "deinit"}
                       for arg in argv[1:]) for argv, _shell in invoked)
    assert (result is None) is (state == "uninitialized")


@pytest.mark.parametrize("mutation", ["head", "index", "content", "config", "attributes", "excludes",
                                      "policy", "default_ref", "explicit_ref", "mode", "symlink",
                                      "restored_mtime", "future_mtime"])
def test_parent_invalidation_with_submodules(tmp_path, monkeypatch, mutation):
    repository = make_repository(tmp_path, monkeypatch)
    git_at(repository.parent, "branch", "devel", "main")
    binding = {"base_ref": "devel"} if mutation in {"default_ref", "explicit_ref"} else {}
    if mutation == "symlink":
        (repository.parent / "link.py").symlink_to("code.py")
        commit_all(repository.parent, "parent symlink")
    if mutation in {"restored_mtime", "future_mtime"}:
        monkeypatch.setattr(runner, "_REVIEW_RACY_NS", 10_000_000_000)
    if mutation == "future_mtime":
        future = time.time_ns() + 3_600_000_000_000
        os.utime(repository.parent / "code.py", ns=(future, future))
    calls = TargetCalls(monkeypatch)
    calls.warm(binding)
    before = calls.calls
    if mutation == "head":
        git_at(repository.parent, "commit", "-q", "--allow-empty", "-m", "new head")
    elif mutation == "index":
        git_at(repository.parent, "update-index", "--chmod=+x", "code.py")
    elif mutation in {"content", "restored_mtime", "future_mtime"}:
        path = repository.parent / "code.py"
        old = path.stat()
        path.write_text("value = 9\n")
        if mutation in {"restored_mtime", "future_mtime"}:
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    elif mutation == "config":
        git_at(repository.parent, "config", "cache.note", "changed")
    elif mutation in {"attributes", "excludes"}:
        git_path(repository.parent, "info/attributes" if mutation == "attributes" else "info/exclude").write_text("code.py -diff\n")
    elif mutation == "policy":
        (repository.parent / "CLAUDE.md").write_text("Keep authorization checks.\n")
    elif mutation in {"default_ref", "explicit_ref"}:
        ref = "refs/heads/main" if mutation == "default_ref" else "refs/heads/devel"
        commit_on(ref, {"REVIEW.md": "Require authorization checks.\n"}, "trusted rule")
    elif mutation == "mode":
        (repository.parent / "code.py").chmod(0o755)
    elif mutation == "symlink":
        (repository.parent / "link.py").unlink()
        (repository.parent / "link.py").symlink_to(".gitignore")
    assert runner._review_target(binding) == calls.fresh(binding)
    assert calls.calls > before
    if mutation == "default_ref":
        target = calls.fresh(binding)
        assert target["base_ref"] == "devel"
        assert target["trusted_policy"]["ref"] == "refs/heads/main"
        assert target["trusted_policy"]["files"]


@pytest.mark.parametrize("configured_hook", [False, True])
def test_parent_fsmonitor_hook_is_never_executed_by_observation(tmp_path, monkeypatch, configured_hook):
    repository = make_repository(tmp_path, monkeypatch)
    marker = tmp_path / "fsmonitor-executed"
    hook = tmp_path / "fsmonitor-hook.sh"
    hook.write_text(f'#!/bin/sh\nprintf x >> "{marker}"\nprintf "token\\000/\\000"\n')
    hook.chmod(0o755)
    git_at(repository.parent, "config", "core.fsmonitor", str(hook) if configured_hook else "false")
    before = tree_image(tmp_path)
    first = runner._review_target_observation({})
    second = runner._review_target_observation({})
    executions = len(marker.read_bytes()) if marker.exists() else 0
    assert executions == 0, f"read-only observation executed the configured fsmonitor hook {executions} times"
    assert tree_image(tmp_path) == before
    if not configured_hook:
        assert isinstance(first["signature"], str)
        assert isinstance(second["signature"], str)
    elif first["signature"] is None:
        assert second["signature"] is None
        assert re.fullmatch(r"[a-z][a-z0-9_]*", first["reason"])
        assert first["reason"] == second["reason"]
    else:
        assert isinstance(first["signature"], str)
        assert isinstance(second["signature"], str)
