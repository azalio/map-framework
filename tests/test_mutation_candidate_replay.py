import json
import subprocess
import sys

import pytest

from tests.test_mutation_check import cli, outcomes
from tests.test_mutation_discovery import GO_AVAILABLE, GO_POINT, discover, price_change

pytest_plugins = ("tests.test_mutation_check",)


def test_published_plan_replays_only_requested_column_and_rejects_drift(repo, tmp_path_factory):
    product = repo / "value.py"
    original_line = "    return qty[0] >= 10 and qty[1] >= 10"
    product.write_text("def discount(qty):\n" + original_line + "\n")
    witness = tmp_path_factory.mktemp("observations") / "trials"
    proof = repo / "checks/test_discount.py"
    proof.write_text(
        "from pathlib import Path\nfrom value import discount\n\n"
        "def test_discount():\n"
        f"    with Path({str(witness)!r}).open('a') as f:\n"
        "        print(int(discount((10, 11, 11))), int(discount((11, 10, 11))), file=f)\n"
        "    assert discount((10, 10, 11))\n"
    )
    code, discovered = discover(repo, "pytest", "checks/test_discount.py::test_discount")
    assert code == 0 and outcomes(discovered) == ["detected", "detected"], discovered
    saved = json.loads((repo / discovered["report"]).read_bytes())
    original_proof = proof.read_bytes()
    plan = repo / saved["plan"]
    original_plan = plan.read_bytes()

    witness.unlink()
    code, repeated = cli(repo, plan, "--candidate", 2)
    assert code == 0, repeated
    executed = [row for row in repeated["mutations"] if row["outcome"] != "not_run"]
    assert len(executed) == 1 and executed[0]["outcome"] == "detected", repeated
    assert executed[0]["patch"] == saved["mutations"][1]["patch"]
    assert witness.read_text().splitlines() == ["1 1", "1 0", "1 1", "1 0"]

    for ordinal in ("0", "3"):
        witness.unlink(missing_ok=True)
        invalid = subprocess.run(
            [sys.executable, ".map/scripts/mutation_check.py", str(plan), "--candidate", ordinal],
            cwd=repo, capture_output=True, text=True, check=False,
        )
        assert invalid.returncode != 0, invalid.stdout
        assert not witness.exists() or set(witness.read_text().splitlines()) <= {"1 1"}

    # The same two columns now compare other inputs. Rebinding by operator text would alter the wrong condition.
    drift = "def discount(qty):\n    return qty[2] >= 10 and qty[0] >= 10\n"
    product.write_text(drift)
    witness.unlink(missing_ok=True)
    code, stale = cli(repo, plan, "--candidate", 2)
    assert code != 0, stale
    assert all(row["outcome"] in {"invalid", "not_run", "inconclusive"}
               for row in stale.get("mutations", [])), stale
    assert not witness.exists() or set(witness.read_text().splitlines()) <= {"1 1"}
    assert product.read_text() == drift
    assert proof.read_bytes() == original_proof and plan.read_bytes() == original_plan


@pytest.mark.skipif(not GO_AVAILABLE, reason="Go toolchain unavailable")
def test_go_progress_log_cannot_supply_a_failure_location(repo):
    price_change(repo, "go")
    (repo / "price_test.go").write_text(
        'package price\nimport "testing"\n'
        'func TestDiscount(t *testing.T) {\n'
        '  t.Log("starting price calculation")\n'
        '  if !Discount(10) { t.Fail() }\n'
        '}\n'
    )
    code, report = discover(repo, "go", GO_POINT)
    assert code != 0 and outcomes(report) == ["inconclusive"], report
