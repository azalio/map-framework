"""Composable real Git checkouts for review submodule observation proofs."""

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.test_review_trusted_policy import runner

GIT_REPOSITORY_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def inherited_git_settings() -> set[str]:
    """Keep repository selectors and command-line config out of fixture Git calls."""
    return {*GIT_REPOSITORY_ENV, "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_SYSTEM",
            *(key for key in os.environ if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")))}


def git_at(directory: Path, *args: str, data: bytes | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=directory, input=data, capture_output=True, check=True)
    return os.fsdecode(result.stdout).strip()


def init_repository(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    git_at(directory, "init", "-q", "-b", "main")
    git_at(directory, "config", "user.name", "Cache Test")
    git_at(directory, "config", "user.email", "cache@example.invalid")


def commit_all(directory: Path, message: str) -> str:
    git_at(directory, "add", "--all")
    git_at(directory, "commit", "-qm", message)
    return git_at(directory, "rev-parse", "HEAD")


@dataclass
class SubmoduleRepository:
    parent: Path
    child: Path
    first_child_head: str
    second_child_head: str
    nested: Path | None = None
    first_nested_head: str = ""


def make_repository(root: Path, monkeypatch: Any, *, nested: bool = False, name: str = "sm") -> SubmoduleRepository:
    home = root / "home"
    home.mkdir(parents=True)
    (home / ".gitconfig").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in inherited_git_settings():
        monkeypatch.delenv(key, raising=False)
    source = root / "child-source"
    init_repository(source)
    (source / "file.txt").write_text("value = 1\n")
    (source / "other.txt").write_text("other\n")
    (source / ".gitignore").write_text("ignored/\n")
    (source / "link.txt").symlink_to("file.txt")
    first_nested = ""
    if nested:
        grand_source = root / "nested-source"
        init_repository(grand_source)
        (grand_source / "leaf.txt").write_text("leaf = 1\n")
        first_nested = commit_all(grand_source, "nested one")
        (grand_source / "leaf.txt").write_text("leaf = 2\n")
        commit_all(grand_source, "nested two")
        git_at(source, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(grand_source), "nested")
    first = commit_all(source, "child one")
    (source / "file.txt").write_text("value = 2\n")
    second = commit_all(source, "child two")
    parent = root / "parent"
    init_repository(parent)
    (parent / ".gitignore").write_text(".map/\n")
    (parent / "code.py").write_text("value = 1\n")
    git_at(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "--name", "cache-child", str(source), name)
    if nested:
        git_at(parent, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive", "-q")
    commit_all(parent, "base")
    git_at(parent, "checkout", "-qb", "feature")
    (parent / "code.py").write_text("value = 2\n")
    commit_all(parent, "parent change")
    child = parent / name
    git_at(child, "config", "user.name", "Cache Test")
    git_at(child, "config", "user.email", "cache@example.invalid")
    monkeypatch.chdir(parent)
    monkeypatch.setattr(runner, "_REVIEW_RACY_NS", 0)
    return SubmoduleRepository(parent, child, first, second, child / "nested" if nested else None, first_nested)


class TargetCalls:
    def __init__(self, monkeypatch: Any):
        self.calls = 0
        self.original = runner._review_target_compute

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return self.original(*args, **kwargs)

        monkeypatch.setattr(runner, "_review_target_compute", counted)

    def fresh(self, binding: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.original(binding or {})

    def warm(self, binding: dict[str, Any] | None = None) -> dict[str, Any]:
        binding = binding or {}
        for _ in range(5):
            runner._review_target(binding)
            before = self.calls
            target = runner._review_target(binding)
            runner._review_target(binding)
            if self.calls == before:
                return target
        raise AssertionError("initialized submodule did not warm into real zero-computation cache hits")


def git_path(directory: Path, name: str) -> Path:
    value = Path(git_at(directory, "rev-parse", "--git-path", name))
    return value if value.is_absolute() else directory / value


def tree_image(root: Path) -> dict[str, tuple[Any, ...]]:
    """Detect same-byte writes, replacement, temporary directory writes and content changes."""
    images = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        value = os.readlink(path) if stat.S_ISLNK(info.st_mode) else path.read_bytes() if path.is_file() else None
        images[str(path.relative_to(root))] = (info.st_mode, info.st_size, info.st_ino, info.st_mtime_ns,
                                               info.st_ctime_ns, value)
    return images
