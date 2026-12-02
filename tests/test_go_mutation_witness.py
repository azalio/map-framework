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
