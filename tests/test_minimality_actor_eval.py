"""Exercise the paired trial through its actual filesystem and Git checker."""

import json
import subprocess
from pathlib import Path

import pytest

from mapify_cli import minimality_actor_eval as trial


@pytest.mark.parametrize("second_correct", [True, False])
def test_actor_arms_are_separate_and_require_both_results(monkeypatch, second_correct):
    monkeypatch.setenv("GIT_DIR", "/does-not-exist/actor-eval-must-ignore-this-path")
    workspaces = []
    prompts = []
    original = subprocess.run

    def run(argv, **kwargs):
        if argv[0] != "codex":
            return original(argv, **kwargs)
        assert "GIT_DIR" not in kwargs["env"]
        cwd = Path(kwargs["cwd"])
        workspaces.append(cwd)
        prompts.append(kwargs["input"])
        rules = cwd / ".gitignore"
        assert rules.read_text() == trial.SEED
        assert argv[argv.index("--model") + 1] == "same-model"
        assert argv[argv.index("--sandbox") + 1] == "workspace-write"
        assert any("MAP implementation agent" in option for option in argv)
        if second_correct or len(prompts) == 1:
            rules.write_text(
                trial.SEED + "/output/**/*.trace\n!/output/example.trace\n"
            )
        events = [
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "finished"},
            },
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 40, "output_tokens": 12},
            },
        ]
        return subprocess.CompletedProcess(
            argv, 0, stdout="\n".join(map(json.dumps, events))
        )

    monkeypatch.setattr(subprocess, "run", run)
    report = trial.compare("same-model", 5)
    assert workspaces[0] != workspaces[1]
    assert all(not path.exists() for path in workspaces)
    assert prompts == [
        trial.TASK,
        trial.TASK + "\n\n" + trial.build_doctrine_block("lite"),
    ]
    assert report["arms"][0]["passed"]
    assert report["arms"][1]["passed"] == second_correct
    if second_correct:
        for arm in report["comparison"].values():
            assert arm["usage"]["output_tokens"] == 12
            assert arm["changed_lines"] == 2
    else:
        assert report["comparison"] is None
        assert "output/deeper/run.trace" in report["arms"][1]["failed_cases"]
