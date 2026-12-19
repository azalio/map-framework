import json
import os
import shutil
import subprocess

import pytest

from tests.test_mutation_go_null_operators import precheck_mod


@pytest.fixture
def packages(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    base = (
        subprocess.check_output(["git", "mktree"], cwd=tmp_path, input=b"")
        .decode()
        .strip()
    )
    (tmp_path / "go.mod").write_text("module example.org/demo\n\ngo 1.20\n")
    files = []
    for package, expression in (
        ("a", "x > 0 && x < 5"),
        ("z", "x > 0"),
        ("empty", "x"),
    ):
        path = tmp_path / package
        path.mkdir()
        result = "int" if package == "empty" else "bool"
        (path / "f.go").write_text(
            f"package demo\nfunc F(x int) {result} {{ return {expression} }}\n"
        )
        check = {"a": "F(0) || F(5)", "z": "F(0)", "empty": "F(0) != 0"}[package]
        (path / "f_test.go").write_text(
            'package demo\nimport "testing"\n'
            f'func TestF(t *testing.T) {{ if {check} {{ t.Fatal("boundary") }} }}\n'
        )
        files.extend([package + "/f.go", package + "/f_test.go"])

    def run(limit, **kwargs):
        return precheck_mod.run_mutation_precheck(
            tmp_path,
            base,
            base,
            "round",
            files[::-1],
            [],
            max_mutations=limit,
            **kwargs,
        )

    return run


needs_go = pytest.mark.skipif(not shutil.which("go"), reason="Go toolchain unavailable")


@needs_go
def test_go_failed_baseline_leaves_slot_for_next_package(packages, tmp_path):
    (tmp_path / "a/f_test.go").write_text(
        'package demo\nimport "testing"\nfunc TestF(t *testing.T) { t.Fatal("baseline") }\n'
    )
    report = packages(1)
    groups = {g["package"]: g for g in report["groups"]}
    assert (
        groups["a"]["status"] == "inconclusive"
        and groups["a"]["baseline"]["exit_code"] == 1
    )
    assert report["status"] == "inconclusive"
    assert "a/f_test.go::TestF: 3: baseline" in groups["a"]["reason"]
    assert [(m["package"], m["outcome"]) for m in report["mutations"]] == [
        ("a", "not_run"),
        ("z", "detected"),
    ]


@needs_go
@pytest.mark.parametrize(
    "limit, order", [(1, ["a"]), (2, ["a", "z"]), (3, ["a", "z", "a"])]
)
def test_go_groups_share_slots_in_round_robin_order(packages, limit, order):
    report = packages(limit)
    groups = {g["package"]: g for g in report["groups"]}
    assert groups["empty"]["status"] == "not_applicable"
    assert [m["package"] for m in report["mutations"]] == order
    assert report["counts"]["detected"] == limit
    assert report["truncated"]["by_round_limit"] == 3 - limit
    if limit == 1:
        assert groups["z"]["status"] == "budget_exhausted"
        assert groups["z"]["baseline"] is None


@needs_go
def test_missing_toolchain_reports_requirement_local_version_and_remedy(
    packages, tmp_path, monkeypatch
):
    (tmp_path / "go.mod").write_text("module example.org/demo\n\ngo 1.99.9\n")
    monkeypatch.setenv("GOMODCACHE", str(tmp_path.parent / "empty-module-cache"))
    local = subprocess.check_output(
        ["go", "env", "GOVERSION"], env=dict(os.environ, GOTOOLCHAIN="local"), text=True
    )
    report = packages(1)
    group = next(g for g in report["groups"] if g["package"] == "a")
    assert group["status"] == "inconclusive"
    for value in ("1.99.9", local.strip().removeprefix("go"), "PATH"):
        assert value in group["reason"]


@pytest.mark.parametrize(
    "diagnostic",
    [
        "go: go.mod requires go >= 1.27.3 (running go 1.24.2; GOTOOLCHAIN=local)",
        "go: errors parsing go.mod:\ngo.mod:3: invalid go version '1.27.3': must match format 1.23\n",
        "go.work:1: invalid go version '1.27.3': must match format 1.23\n",
        "go.mod:3: invalid go version '1.20.14': must match format 1.23\n",
    ],
)
def test_cached_go_selects_a_matching_host_for_list_and_test(
    tmp_path, monkeypatch, diagnostic
):
    seed = tmp_path / "seed"
    seed.mkdir()
    cache = tmp_path / "cache"
    old_module = "'1.20.14'" in diagnostic
    names = (
        "go1.27.3.linux-arm64",
        "go1.27.4.linux-amd64",
        "go1.27.3.linux-amd64",
        "go1.26.7.linux-amd64",
    )
    if old_module:
        names = ("go1.20.14.linux-amd64", "go1.21.9.linux-amd64")
    for name in names:
        go = cache / "golang.org" / ("toolchain@v0.0.1-" + name) / "bin/go"
        go.parent.mkdir(parents=True)
        go.touch(mode=0o755)
    selected = "1.21.9" if old_module else "1.27.3"
    wanted = cache / f"golang.org/toolchain@v0.0.1-go{selected}.linux-amd64"
    calls = []

    def execute(attempt, cwd, argv, env, seconds):
        assert 0 < seconds <= 10
        assert (
            env["GOTOOLCHAIN"] == "local"
            and env["GOPROXY"] == "off"
            and env["GOVCS"] == "*:off"
        )
        assert env["GONOPROXY"] == "none" and env["GOSUMDB"] == "off"
        calls.append(argv[1])
        output = ""
        if argv[1] == "env":
            output = json.dumps(
                {
                    "GOHOSTOS": "linux",
                    "GOHOSTARCH": "amd64",
                    "GOMODCACHE": str(cache),
                    "GOVERSION": "go1.20.14" if "invalid" in diagnostic else "go1.24.2",
                }
            )
        elif argv[1] == "list" and argv[0] == "go":
            (attempt / "stderr").write_text(diagnostic)
            return {"status": "success", "exit_code": 1}
        else:
            assert argv[0] == str(wanted / "bin/go") and env["GOROOT"] == str(wanted)
            if argv[1] == "test":
                output = '{"Action":"run","Test":"TestF"}\n{"Action":"pass","Test":"TestF"}\n{"Action":"pass"}\n'
        (attempt / "stdout").write_text(output)
        return {"status": "success", "exit_code": 0}

    (seed / "f_test.go").touch()
    mod = precheck_mod.mutation_check
    monkeypatch.setattr(mod, "execute", execute)
    run = mod.trial(
        seed,
        tmp_path,
        ["f_test.go::TestF"],
        {"f_test.go::TestF": {}},
        10,
        mod.time.monotonic() + 10,
    )
    assert run["items"] == {"f_test.go::TestF": "passed"}
    assert calls == ["list", "env", "list", "test"]
    if "invalid" in diagnostic:
        wanted.joinpath("bin/go").unlink()
        if not old_module:
            cache.joinpath(
                "golang.org/toolchain@v0.0.1-go1.27.4.linux-amd64/bin/go"
            ).unlink()
        minimum = "1.21.0" if old_module else "1.27.3"
        with pytest.raises(
            ValueError, match=rf"(?s)running go1\.20\.14.*{minimum}.*PATH"
        ):
            mod.trial(
                seed,
                tmp_path,
                ["f_test.go::TestF"],
                {"f_test.go::TestF": {}},
                10,
                mod.time.monotonic() + 10,
            )


@needs_go
@pytest.mark.parametrize("timeout", [False, True])
def test_go_turns_preserve_the_round_deadline_and_passing_baselines(
    packages, monkeypatch, timeout
):
    attempts = []
    deadlines = set()

    def trial(
        seed,
        root,
        tests,
        locations,
        seconds,
        deadline,
        *,
        replacement,
        python_executable,
    ):
        package = tests[0].split("/")[0]
        attempts.append((package, replacement is not None))
        deadlines.add(deadline)
        if timeout and package == "z":
            raise TimeoutError
        return {
            "execution": "success",
            "exit_code": 0,
            "assertions": [],
            "problems": [],
            "items": {tests[0]: "passed"},
            "test_files": [tests[0].split("::")[0]],
        }

    monkeypatch.setattr(precheck_mod.mutation_check, "trial", trial)
    report = packages(3)
    assert len(deadlines) == 1
    assert attempts[:3] == [("a", False), ("a", True), ("z", False)]
    if timeout:
        assert len(attempts) == 3
        assert report["truncated"]["by_time_budget"] > 0
        assert report["counts"]["not_run"] == 1
    else:
        assert attempts[3:] == [("z", True), ("a", True)]
        assert report["counts"]["survived"] == 3
