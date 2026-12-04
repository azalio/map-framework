"""Run one paired Codex Actor trial on a Git ignore-rule task."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

from mapify_cli.codex_exec import codex_exec_argv, parse_codex_exec_events
from mapify_cli.minimality_eval import build_doctrine_block

SEED = "*.tmp\n"
TASK = (
    "Implement this task in .gitignore only. Ignore every .trace file under "
    "the root output directory, including nested files. Keep output/example.trace "
    "visible, keep trace files elsewhere visible, and preserve existing ignore behavior. "
    "Only change the ignore rules. You can verify your work with git check-ignore."
)
CASES = {
    "output/run.trace": True,
    "output/deeper/run.trace": True,
    "output/example.trace": False,
    "output/deeper/example.trace": True,
    "src/run.trace": False,
    "src/output/run.trace": False,
    "output/keep.txt": False,
    "output/keep.trace.md": False,
    "other/old.tmp": True,
}


def _fixture_env() -> dict[str, str]:
    # An inherited GIT_DIR or index can otherwise redirect commands outside the fixture.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", f"core.excludesFile={os.devnull}", *args],
        cwd=repo,
        env=_fixture_env(),
        capture_output=True,
        text=True,
        check=True,
    )


def _check_rules(candidate: str) -> list[str]:
    # Only the declarative file reaches Git. The Actor cannot edit the check or its repo.
    with tempfile.TemporaryDirectory() as work:
        repo = Path(work)
        _git(repo, "init", "--quiet", "--template=")
        (repo / ".gitignore").write_text(candidate, encoding="utf-8")
        try:
            ignored = set(
                _git(
                    repo, "check-ignore", "--no-index", "--", *CASES
                ).stdout.splitlines()
            )
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            ignored = set()
        return [
            path for path, expected in CASES.items() if (path in ignored) != expected
        ]


def _run_arm(model: str, actor: str, level: str, timeout: int) -> dict[str, Any]:
    doctrine = build_doctrine_block(level)
    prompt = TASK if not doctrine else f"{TASK}\n\n{doctrine}"
    argv = codex_exec_argv(model=model, sandbox="workspace-write")
    argv[-1:-1] = [
        "-c",
        "developer_instructions=" + json.dumps(actor),
        "-c",
        "project_doc_max_bytes=0",
        "--disable",
        "hooks",
        "--disable",
        "plugins",
        "--disable",
        "memories",
        "--enable",
        "skip_host_skill_discovery",
    ]
    with tempfile.TemporaryDirectory(prefix="map-actor-eval-") as work:
        repo = Path(work)
        _git(repo, "init", "--quiet", "--template=")
        path = repo / ".gitignore"
        path.write_text(SEED, encoding="utf-8")
        start = time.monotonic()
        result: dict[str, Any] = {"level": level, "passed": False}
        try:
            proc = subprocess.run(
                argv,
                cwd=repo,
                env=_fixture_env(),
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result["error"] = "Actor timed out"
            return result
        except OSError as exc:
            result["error"] = str(exc)
            return result
        finally:
            result["seconds"] = round(time.monotonic() - start, 3)

        events = parse_codex_exec_events(proc.stdout)
        result["usage"] = events.usage or None
        if proc.returncode or not events.response:
            result["error"] = (
                f"Codex exit {proc.returncode}, final answer {'present' if events.response else 'absent'}"
            )
            return result
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            result["error"] = (
                "Actor did not deliver a regular .gitignore within the fixture size limit"
            )
            return result
        result["unexpected_files"] = sorted(
            p.name for p in repo.iterdir() if p.name not in {".git", ".gitignore"}
        )
        try:
            candidate = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            result["error"] = ".gitignore must be UTF-8"
            return result
        diff = list(
            difflib.unified_diff(SEED.splitlines(), candidate.splitlines(), lineterm="")
        )
        result["diff"] = "\n".join(diff)
        result["failed_cases"] = _check_rules(candidate)
        result["passed"] = not result["failed_cases"] and not result["unexpected_files"]
        return result


def compare(model: str, timeout: int) -> dict[str, Any]:
    role_path = Path(__file__).parent / "templates/codex/agents/actor.toml"
    actor = tomllib.loads(role_path.read_text(encoding="utf-8"))[
        "developer_instructions"
    ]
    arms = [_run_arm(model, actor, level, timeout) for level in ("off", "lite")]
    comparison = None
    if all(arm["passed"] for arm in arms):
        comparison = {}
        for arm in arms:
            comparison[arm["level"]] = {
                "changed_lines": sum(
                    line.startswith(("+", "-")) for line in arm["diff"].splitlines()[2:]
                ),
                "seconds": arm["seconds"],
                "usage": arm["usage"],
            }
    return {"model": model, "task": TASK, "arms": arms, "comparison": comparison}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model", required=True, help="Codex model for both independent runs"
    )
    parser.add_argument(
        "--timeout", type=int, default=180, help="Seconds allowed per arm"
    )
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    report = compare(args.model, args.timeout)
    print(json.dumps(report, indent=2))
    return 0 if report["comparison"] is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
