"""Regression tests for null Go Operators slices and discovery errors in mutation precheck (#821)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import map_review_mutation_precheck  # type: ignore[import-not-found]
import mutation_discovery  # type: ignore[import-not-found]

precheck_mod = cast(Any, map_review_mutation_precheck)
discovery_mod = cast(Any, mutation_discovery)


def _init_go_repo(
    tmp_path: Path, prod_base: str, prod_feat: str
) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "fixture@example.com"], cwd=repo, check=True
    )

    (repo / "go.mod").write_text(
        "module example.test/opts\n\ngo 1.22\n", encoding="utf-8"
    )
    (repo / "opts.go").write_text(prod_base, encoding="utf-8")
    (repo / "opts_test.go").write_text(
        'package opts\n\nimport "testing"\n\nfunc TestOption(t *testing.T) {}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
        cwd=repo,
        check=True,
    )
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    (repo / "opts.go").write_text(prod_feat, encoding="utf-8")
    subprocess.run(["git", "add", "opts.go"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-qm", "feature"],
        cwd=repo,
        check=True,
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return repo, base_sha, head_sha


def test_candidates_treats_null_go_operators_slice_as_empty(tmp_path: Path) -> None:
    """JSON null for Operators[path] must produce [] rather than raising TypeError."""
    (tmp_path / "types.go").write_text(
        "package opts\n\ntype Option struct{ Name string }\n", encoding="utf-8"
    )
    go_source = {"Operators": {"types.go": None}}
    cands = discovery_mod.candidates(
        tmp_path,
        {"types.go": [range(1, 4)]},
        go_source,
        lambda: None,
    )
    assert cands == []


def test_run_mutation_precheck_handles_null_go_operators_as_not_applicable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed Go file with null Operators slice yields not_applicable without crashing."""
    repo, base_sha, head_sha = _init_go_repo(
        tmp_path,
        prod_base="package opts\n\ntype Option struct{ Name string }\n",
        prod_feat="package opts\n\ntype Option struct{ Name string; Label string }\n",
    )

    monkeypatch.setattr(precheck_mod, "_go_available", lambda _env: (True, None))
    monkeypatch.setattr(
        discovery_mod,
        "inspect_go",
        lambda *_a, **_kw: {
            "Operators": {"opts.go": None},
            "DiscoveredTests": {"opts_test.go": ["opts_test.go::TestOption"]},
            "Assertions": {"opts_test.go::TestOption": {}},
            "TestParseErrors": {},
        },
    )

    report = precheck_mod.run_mutation_precheck(
        root=repo,
        base=base_sha,
        head=head_sha,
        round_id="round-1",
        required_files=["opts.go"],
        context_files=["opts_test.go"],
    )

    assert report["status"] == "not_applicable", report
    assert len(report["groups"]) == 1
    assert report["groups"][0]["status"] == "not_applicable"
    assert report["groups"][0]["reason"] == "No eligible mutations in changed Go lines"


def test_run_mutation_precheck_records_inconclusive_on_go_discovery_type_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected TypeError/KeyError during Go candidate discovery records inconclusive."""
    repo, base_sha, head_sha = _init_go_repo(
        tmp_path,
        prod_base="package opts\n\ntype Option struct{ Name string }\n",
        prod_feat="package opts\n\ntype Option struct{ Name string; Label string }\n",
    )

    monkeypatch.setattr(precheck_mod, "_go_available", lambda _env: (True, None))
    monkeypatch.setattr(
        discovery_mod,
        "inspect_go",
        lambda *_a, **_kw: {
            "Operators": {"opts.go": []},
            "DiscoveredTests": {"opts_test.go": ["opts_test.go::TestOption"]},
            "Assertions": {"opts_test.go::TestOption": {}},
            "TestParseErrors": {},
        },
    )

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise TypeError("malformed operator payload")

    monkeypatch.setattr(discovery_mod, "candidates", _boom)

    report = precheck_mod.run_mutation_precheck(
        root=repo,
        base=base_sha,
        head=head_sha,
        round_id="round-1",
        required_files=["opts.go"],
        context_files=["opts_test.go"],
    )

    assert report["status"] == "inconclusive", report
    assert len(report["groups"]) == 1
    assert report["groups"][0]["status"] == "inconclusive"
    assert "malformed operator payload" in report["groups"][0]["reason"]
