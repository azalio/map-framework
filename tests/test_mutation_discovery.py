import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_mutation_check import assert_current, cli, outcomes

pytest_plugins = ("tests.test_mutation_check",)

CRITERION = "Ten items qualify for the discount."
GO_POINT = "price_test.go::TestDiscount"
PYTHON_POINT = "checks/test_discount.py::test_discount"
GO_AVAILABLE = shutil.which("go") is not None


def price_change(repo, runner):
    if runner == "go":
        (repo / "go.mod").write_text("module example.test/price\n\ngo 1.20\n")
        product = repo / "price.go"
        rules = (
            "package price\n\nfunc other(quantity int) bool {\n\treturn quantity >= 10\n}\n\n"
            "func Discount(quantity int) bool {\n\treturn quantity > 10\n}\n"
        )
        decoration = '\n/*\nquantity >= 10\n*/\nconst note = `first\nquantity >= 10\nlast`\n'
    else:
        product = repo / "price.py"
        rules = (
            "def other(quantity):\n    return quantity >= 10\n\n"
            "def discount(quantity):\n    return quantity > 10\n"
        )
        decoration = '\n# quantity >= 10\nnote = """first\nquantity >= 10\nlast"""\n'
    product.write_text(rules)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
         "-c", "commit.gpgsign=false", "commit", "-qm", "strict discount"],
        cwd=repo, check=True,
    )
    product.write_text(rules.replace("quantity > 10", "quantity >= 10") + decoration)
    return product


def price_test(repo, runner, witness):
    if runner == "go":
        proof = repo / "price_test.go"
        proof.write_text(
            'package price\nimport ("testing"; "fmt"; "os")\n'
            'func TestDiscount(t *testing.T) {\n'
            f'  f, err := os.OpenFile({json.dumps(str(witness))}, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)\n'
            '  if err != nil { panic(err) }; cwd, err := os.Getwd(); if err != nil { panic(err) }\n'
            '  fmt.Fprintf(f, "%t\\t%s\\n", Discount(10), cwd); f.Close()\n'
            '  if !Discount(11) { t.Fatalf("discount missing") }\n}\n'
            'func TestDiscountExtra(t *testing.T) { t.Fatal("unselected test") }\n'
        )
        return proof, GO_POINT
    proof = repo / "checks/test_discount.py"
    proof.write_text(
        "from pathlib import Path\nfrom price import discount\n\n"
        "def test_discount():\n"
        f"    with Path({str(witness)!r}).open('a') as f:\n"
        "        print(str(discount(10)).lower(), Path.cwd(), sep='\\t', file=f)\n"
        "    assert discount(11)\n"
    )
    return proof, PYTHON_POINT


def discover(repo, runner, point, *args):
    options = ["--runner", "go"] if runner == "go" else []
    return cli(repo, "--discover", "HEAD", "--criterion", CRITERION, "--test", point, *options, *args)


def observe_trials(witness, repo):
    rows = [line.split("\t") for line in witness.read_text().splitlines()]
    assert all(Path(cwd).resolve() != repo.resolve() for _, cwd in rows)
    return [value for value, _ in rows]


@pytest.mark.parametrize(
    "runner", ["pytest", pytest.param("go", marks=pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable"))],
)
def test_discovery_measures_only_changed_comparison_and_replays_its_plan(repo, tmp_path_factory, runner):
    product = price_change(repo, runner)
    witness = tmp_path_factory.mktemp("observed") / "trials"
    proof, point = price_test(repo, runner, witness)
    original = product.read_bytes(), proof.read_bytes()

    code, weak = discover(repo, runner, point)
    assert code != 0 and outcomes(weak) == ["survived"], weak
    assert (product.read_bytes(), proof.read_bytes()) == original
    assert observe_trials(witness, repo) == ["true", "false"]
    assert_current(repo, weak["report"], True)

    proof.write_text(proof.read_text().replace("(11)", "(10)"))
    strong_proof = proof.read_bytes()
    assertion = next(i for i, line in enumerate(proof.read_text().splitlines(), 1)
                     if "assert discount" in line or "t.Fatalf" in line)
    assert_current(repo, weak["report"], False)
    witness.unlink()
    code, strong = discover(repo, runner, point)
    assert code == 0 and outcomes(strong) == ["detected"], strong
    assert observe_trials(witness, repo) == ["true", "false", "true", "false"]

    saved = json.loads((repo / strong["report"]).read_bytes())
    assert saved["criterion"] == CRITERION and saved["tests"] == [point]
    row, = saved["mutations"]
    assert row["path"] == product.name and ">=" in row["before"] and ">" in row["after"]
    assert row["effect"].strip() and row["patch"]
    assert saved["baseline"]["exit_code"] == 0
    assert [trial["exit_code"] == 0 for trial in row["runs"]] == [False, True, False]
    for trial in (row["runs"][0], row["runs"][2]):
        assert any(obs[0] == point and obs[1] == assertion for obs in trial["assertions"]), trial

    witness.unlink()
    code, repeated = cli(repo, saved["plan"])
    assert code == 0 and outcomes(repeated) == ["detected"], repeated
    assert repeated["mutations"][0]["patch"] == row["patch"]
    assert observe_trials(witness, repo) == ["true", "false", "true", "false"]
    assert (product.read_bytes(), proof.read_bytes()) == (original[0], strong_proof)


def test_discovery_reports_candidates_excluded_by_limit(repo, tmp_path_factory):
    product = price_change(repo, "pytest")
    with product.open("a") as out:
        out.write("\ndef secondary(quantity):\n    return quantity >= 20\n")
    proof, point = price_test(repo, "pytest", tmp_path_factory.mktemp("observed") / "trials")
    proof.write_text(proof.read_text().replace("(11)", "(10)"))
    code, report = discover(repo, "pytest", point, "--limit", 1)
    assert code != 0 and len(report["mutations"]) == 2, report
    assert outcomes(report).count("not_run") == 1
    assert len(set(outcomes(report)) & {"detected", "survived"}) == 1


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
@pytest.mark.parametrize("failure", ["build", "panic", "timeout"])
def test_go_execution_errors_are_not_detections(repo, tmp_path_factory, failure):
    product = price_change(repo, "go")
    witness = tmp_path_factory.mktemp("observed") / "trials"
    proof, point = price_test(repo, "go", witness)
    options = []
    if failure == "build":
        product.write_text(product.read_text() + "\nvar broken int = false\n")
    elif failure == "panic":
        proof.write_text(proof.read_text().replace("if !Discount(11)", 'if !Discount(10) { panic("fixture setup") }; if !Discount(11)'))
    else:
        proof.write_text(proof.read_text().replace('"testing";', '"time"; "testing";')
                         .replace("if !Discount(11)", "if !Discount(10) { time.Sleep(2*time.Minute) }; if !Discount(11)"))
        options = ["--timeout", 10, "--total-timeout", 60]
    original = product.read_bytes(), proof.read_bytes()
    code, report = discover(repo, "go", point, *options)
    assert code != 0, report
    if failure == "build":
        assert outcomes(report) == ["not_run"], report
    else:
        assert outcomes(report) == ["inconclusive"], report
        assert observe_trials(witness, repo)[:2] == ["true", "false"]
    assert (product.read_bytes(), proof.read_bytes()) == original


def test_missing_go_reports_unavailable_execution(repo, tmp_path_factory, monkeypatch):
    price_change(repo, "go")
    _, point = price_test(repo, "go", tmp_path_factory.mktemp("observed") / "trials")
    # Keep Git available to calculate the selected change.
    path = tmp_path_factory.mktemp("without-go")
    git = shutil.which("git")
    assert git
    os.symlink(git, path / "git")
    monkeypatch.setenv("PATH", str(path))
    code, report = discover(repo, "go", point)
    assert code != 0, report
    assert all(row["outcome"] in {"not_run", "inconclusive"} for row in report.get("mutations", [])), report
    diagnostic = json.dumps(report).lower()
    assert "go" in diagnostic and any(term in diagnostic for term in ("unavailable", "not found", "missing", "no such file")), report


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_nested_subtests_report_assertions_on_selected_parent(repo, tmp_path_factory):
    price_change(repo, "go")
    proof, point = price_test(repo, "go", tmp_path_factory.mktemp("observed") / "trials")
    proof.write_text(proof.read_text().replace('  if !Discount(11) { t.Fatalf("discount missing") }', """
    setup(t)
    t.Run("group", (func(t *testing.T) {
        t.Run("exact", func(child *testing.T) {
            if !Discount(10) { child.Fatalf("discount missing") }
        })
    }))
    t.Run("sibling", func(t *testing.T) {})
""") + "func setup(t *testing.T) { t.Helper() }\n")
    code, report = discover(repo, "go", point)
    assert code == 0 and outcomes(report) == ["detected"], report
    trial = report["mutations"][0]["runs"][0]
    assert any(obs[0] == point and "discount missing" in obs[2] for obs in trial["assertions"])


def test_go_subtest_cannot_complete_another_parent_or_mask_a_failure(tmp_path):
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts/mutation_discovery.py"
    spec = importlib.util.spec_from_file_location("mutation_discovery", script)
    assert spec and spec.loader
    discovery = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(discovery)
    stream = tmp_path / "events.json"
    events = [("TestDiscount", "run"), ("TestDiscount/group/child", "run"),
              ("TestDiscount/group/child", "fail"), ("TestDiscount/other", "run"),
              ("TestDiscount/other", "pass"),
              ("TestDiscount", "pass"), ("TestDiscountExtra/child", "run"), ("", "fail")]
    stream.write_text("".join(json.dumps({"Test": name, "Action": action}) + "\n" for name, action in events))
    evidence = discovery.go_evidence(stream, {GO_POINT: {}})
    assert evidence["items"] == {GO_POINT: "failed"}
    assert evidence["problems"] == [
        ["TestDiscount", "pass", "subtest failed but parent did not"],
        ["TestDiscountExtra/child", "run", "subtest outside selected observations"],
    ]


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_shared_line_with_logging_subtest_is_ambiguous(tmp_path):
    source = tmp_path / "price_test.go"
    source.write_text(
        'package price\nimport "testing"\nfunc TestDiscount(t *testing.T) {\n'
        't.Run("assert", func(c *testing.T) { c.Error("bad") }); t.Run("log", func(c *testing.T) { c.Log("ok") })\n'
        't.Run("clear", func(c *testing.T) { c.Error("clear") })\n'
        't.Run("a", func(c *testing.T) { c.Error("bad") }); t.Run("b", func(c *testing.T) { helper(c) })\n'
        'if false { t.Error("bad") }; t.Run("capture", func(c *testing.T) { t.Log("ok") })\n'
        't.Run("named", checkNamed); t.Run("again", checkNamed)\n}\n'
        'func helper(c *testing.T) { c.Helper(); c.Log("ok") }\n'
        'func checkNamed(c *testing.T) { c.Error("named"); if false { c.Run("loop", checkNamed) } }\n'
    )
    request = tmp_path / "selection.json"
    request.write_text(json.dumps({"Tests": [GO_POINT]}))
    script = Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts/mutation_go_source.go"
    result = subprocess.check_output(["go", "run", str(script), str(request)], cwd=tmp_path)
    assert json.loads(result)["Assertions"][GO_POINT] == {"5": True, "11": True}


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_same_file_named_subtest_exercises_mutant(repo):
    price_change(repo, "go")
    (repo / "price_test.go").write_text(
        'package price\nimport "testing"\n'
        'func TestDiscount(t *testing.T) { t.Run("named", checkDiscount) }\n'
        'func checkDiscount(c *testing.T) { if !Discount(10) { c.Fatal("discount missing") } }\n'
    )
    code, report = discover(repo, "go", GO_POINT)
    assert code == 0 and outcomes(report) == ["detected"], report


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_callback_evidence_tracks_parent_receiver_aliases_and_helper_calls(tmp_path):
    source = tmp_path / "price_test.go"
    source.write_text("""package price
import "testing"
type SubT = testing.T
func TestDiscount(t *testing.T) {
    fail := func() { t.Helper(); t.Error("from closure") }
    var logOnly = func() { t.Log("note") }
    note := func() { t.Helper(); t.Log("note") }
    changed := func() {}
    changed = func() { t.Helper(); t.Error("replacement") }
    cb := func(c *SubT) { c.Error("unused") }; cb = func(c *SubT) { c.Log("ok") }
    t.Run("reassigned", cb)
    stable := func(c *SubT) { c.Error("stable") } // witness
    t.Run("stable", stable)
    t.Run("group", func(c *SubT) {
        t.Error("parent") // witness
        t.Run("sibling", func(s *SubT) {
            s.
                Error("split") // witness
        })
        if false { c.Error("never") }; fail()
        if false { c.Error("unused") }; note()
        if false { c.Error("stale") }; changed()
        if false { c.Error("direct") }; logOnly() // witness
    })
    t.Run("one", func(c *testing.T) { c.Error("bad") }); t.Run("two", func(c *SubT) { c.Log("ok") })
}
""")
    request = tmp_path / "selection.json"
    request.write_text(json.dumps({"Tests": [GO_POINT]}))
    script = Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts/mutation_go_source.go"
    result = subprocess.check_output(["go", "run", str(script), str(request)], cwd=tmp_path)
    expected = {str(i): True for i, line in enumerate(source.read_text().splitlines(), 1) if "// witness" in line}
    assert json.loads(result)["Assertions"][GO_POINT] == expected
