import json
import runpy

import pytest

from tests.test_mutation_check import outcomes
from tests.test_mutation_discovery import GO_AVAILABLE, GO_POINT, discover, price_change

pytest_plugins = ("tests.test_mutation_check",)
pytestmark = pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        ('if !logFallback(t, Discount(10)) { t.Fatal("unreachable direct assertion") }', "inconclusive"),
        ('if !Discount(10) { t.Fatal("discount missing") }', "detected"),
    ],
    ids=["failure-inside-helper", "direct-fatal"],
)
def test_go_failure_attribution_requires_the_assertion_to_run(repo, check, expected):
    price_change(repo, "go")
    (repo / "price_test.go").write_text(
        'package price\nimport "testing"\n\n'
        'func logFallback(t *testing.T, entitled bool) bool {\n'
        '    t.Helper()\n'
        '    if !entitled { t.Log("fallback path"); t.Fail() }\n'
        '    return true\n'
        '}\n\n'
        'func TestDiscount(t *testing.T) {\n'
        f'    {check}\n'
        '}\n'
    )
    code, report = discover(repo, "go", GO_POINT)
    assert outcomes(report) == [expected], report
    assert (code == 0) is (expected == "detected")


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        ('if !Discount(11) { sub.Fatal("discount") }', "survived"),
        ('if !Discount(10) { sub.Fatal("discount") }', "detected"),
        ('if !Discount(10) { panic("setup") }', "inconclusive"),
        ('if !Discount(10) { sub.Log("setup"); sub.Fail() }', "inconclusive"),
    ],
)
def test_go_subtest_evidence_uses_parent_selector(repo, check, expected):
    price_change(repo, "go")
    (repo / "price_test.go").write_text(
        'package price\nimport "testing"\n'
        'func TestDiscount(t *testing.T) {\n'
        '    t.Run("group", func(child *testing.T) {\n'
        '        child.Run("boundary", func(sub *testing.T) {\n'
        '            sub.Parallel()\n'
        f'            {check}\n'
        '        })\n'
        '        child.Run("other", func(sub *testing.T) {})\n'
        '    })\n'
        '    t.Run("optional", func(t *testing.T) { t.Skip() })\n'
        '}\n'
    )
    code, report = discover(repo, "go", GO_POINT)
    assert report["baseline"]["items"] == {GO_POINT: "passed"}
    assert report["baseline"]["problems"] == []
    assert outcomes(report) == [expected], report
    assert (code == 0) is (expected == "detected")
    if expected == "detected":
        trial = report["mutations"][0]["runs"][0]
        assert trial["items"] == {GO_POINT: "failed"}
        assert trial["assertions"] == [[GO_POINT, 7, "discount"]]


@pytest.mark.parametrize(
    ("child", "actions"),
    [
        ("TestDiscountExtra/other", ["run", "pass"]),
        ("TestDiscount/missing", ["run"]),
        ("TestDiscount/broken", ["run", "fail"]),
    ],
)
def test_go_subtests_cannot_mask_inconsistent_evidence(repo, child, actions):
    parse = runpy.run_path(str(repo / ".map/scripts/mutation_discovery.py"))["go_evidence"]
    stream = repo / "events"
    events = [
        ("TestDiscount", "run"),
        *((child, action) for action in actions),
        ("TestDiscount", "pass"),
        ("", "pass"),
    ]
    stream.write_text("".join(json.dumps({"Test": test, "Action": act}) + "\n" for test, act in events))
    assert parse(stream, {GO_POINT: {}})["problems"]
