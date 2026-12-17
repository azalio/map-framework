"""Every scheduled reviewer of every shard fits the per-reviewer budget the planner promised (#642)."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from tests.test_review_changed_scope import repo as _base_repo
from tests.test_review_changed_scope import runner, shard_manifest

repo = _base_repo
__all__ = ["repo"]

BUDGET = 260_000
CODEX_BUDGET = 560_000


def codex_rubrics():
    """The bundled role rubrics the Codex runner inlines into every normal-review prompt."""
    path = Path(runner.__file__).with_name("codex_review_runner.py")
    spec = importlib.util.spec_from_file_location("codex_review_runner_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module.ROLE_RUBRICS


def seed_near_full_shards(files=24, lines=200):
    """Many medium files so every shard is packed close to the planner capacity, plus real task artifacts."""
    directory = Path(".map/feature")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "spec_feature.md").write_text("# Spec\n" + "A requirement paragraph that is realistic.\n" * 1500)
    (directory / "task_plan_feature.md").write_text("# Plan\n" + "A planned step with detail.\n" * 1500)
    for index in range(files):
        package = Path(f"pkg_{index:02d}")
        package.mkdir(exist_ok=True)
        (package / f"module_{index:02d}.py").write_text(
            "".join(f"value_{index}_{line} = {line} * {index}  # padding text\n" for line in range(lines)))


def required_bytes(entry):
    context_id = entry["context_transport"]["context_id"]
    manifest_path = Path(".map/feature/review-context-objects") / context_id
    resources = shard_manifest(entry)["resources"]
    return manifest_path.stat().st_size + sum(item["bytes"] for item in resources.values() if item.get("required", True))


def assert_fits(built, budget, label):
    assert built["status"] == "success", (label, {k: v for k, v in built.items() if k != "prompts"})
    for role, entry in built["prompts"].items():
        size = required_bytes(entry)
        assert size <= budget, (label, role, size, budget)


def check_round(provider, arguments, monkeypatch, label):
    # Codex inlines ~240 KiB of role rubrics and the acceptance reader receives the bounded spec twice (prompt and
    # artifacts), so those rosters need a larger budget to leave room for sources.
    budget = BUDGET if provider == "claude" and "--adversarial" not in arguments else CODEX_BUDGET
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(budget))
    monkeypatch.setenv("MAP_REVIEW_MAX_SHARDS", "40")
    # Task artifacts are lazy now, so the adversarial rosters need more source bytes to still need shards.
    seed_near_full_shards(files=48 if "--adversarial" in arguments or provider == "codex" else 24)
    admitted = runner.begin_review_run(branch="feature", provider=provider, arguments=arguments,
                                      round_id="roster", base_ref="main")
    assert admitted["status"] == "success", (label, admitted)
    assert len(admitted.get("shard_ids", [])) >= 2, (label, admitted)
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    reviewers = list(admitted["scheduled_reviewers"])
    codex = provider == "codex"
    built_any = 0
    for shard in admitted["shard_ids"]:
        if "monitor" in reviewers:
            built = runner.build_review_prompts(branch="feature", shard=shard, pack_sources=codex,
                                                role_rubrics=codex_rubrics() if codex else None)
            assert_fits(built, budget, (label, shard, "normal"))
            assert {"monitor", "predictor", "user_experience", "maintainer"} <= set(built["prompts"])
            assert "evaluator" not in built["prompts"]
        else:
            built = runner.build_adversarial_review_prompts(branch="feature", reviewers=reviewers,
                                                            pack_sources=codex, shard=shard)
            assert_fits(built, budget, (label, shard, "adversarial"))
            assert set(reviewers) <= set(built["prompts"])
        built_any += 1
    assert built_any == len(admitted["shard_ids"])


def test_vc16_the_scenario_is_tight_enough_to_catch_a_small_reserve(repo, monkeypatch):
    """Negative proof: with the overhead measurement disabled and a small reserve the same shards overflow at prompt build."""
    del repo
    monkeypatch.setattr(runner, "REVIEW_CONTEXT_RESERVE_BYTES", 20_000)
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(BUDGET))
    monkeypatch.setenv("MAP_REVIEW_MAX_SHARDS", "40")
    monkeypatch.setattr(runner, "_review_fixed_overhead", lambda *_args, **_kwargs: {"total": 0, "breakdown": {}})
    # The published-view allowance is a measured safety too; the negative proof removes it with the rest.
    monkeypatch.setattr(runner, "_review_view_overhead", lambda _size: 0)
    # Added-file hunks are stubbed now; disabling that restores the duplicated bytes this scenario is sized against.
    monkeypatch.setattr(runner, "_review_stub_added_hunks", lambda diff, _stubs: diff)
    seed_near_full_shards()
    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="roster", base_ref="main")
    assert admitted["status"] == "success", admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    results = [runner.build_review_prompts(branch="feature", shard=shard) for shard in admitted["shard_ids"]]
    assert any(item["status"] == "error" and item["stop_reason"] == "review_context_budget_exceeded"
               for item in results), [item["status"] for item in results]


def test_vc17_unsharded_round_is_never_admitted_when_a_role_cannot_fit(repo, monkeypatch):
    del repo
    seed_near_full_shards(files=3)
    admitted_probe = runner.begin_review_run(branch="feature", provider="claude", round_id="probe", base_ref="main")
    sources = sum(runner._review_required_bytes(admitted_probe["target"], admitted_probe["required_files"]).values())
    runner.abandon_review_round("probe", reason="probe", branch="feature")
    # Old rule: sources + 64 KiB fits. Measured overhead (task artifacts, role prompts) does not.
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(sources + runner.REVIEW_CONTEXT_RESERVE_BYTES + 5_000))
    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="tight", base_ref="main")
    if admitted["status"] == "error":
        assert admitted["stop_reason"] == "review_context_budget_exceeded"
        return
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    for shard in admitted.get("shard_ids") or [""]:
        assert_fits(runner.build_review_prompts(branch="feature", shard=shard), sources + runner.REVIEW_CONTEXT_RESERVE_BYTES + 5_000,
                    ("unsharded", shard))


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("arguments", ["", "--adversarial", "--compare-orderings"])
def test_vc15_every_role_of_every_shard_fits_the_budget(repo, monkeypatch, provider, arguments):
    del repo
    check_round(provider, arguments, monkeypatch, (provider, arguments))




@pytest.mark.parametrize("sharded", [False, True])
def test_late_reports_fit_admitted_codex_context_and_preserve_frozen_evidence(repo, monkeypatch, sharded):
    del repo
    directory = Path(".map/feature")
    budget = 384 * 1024
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(budget))
    seed_near_full_shards(files=12 if sharded else 1, lines=680)
    admitted = runner.begin_review_run(branch="feature", provider="codex", round_id="late", base_ref="main")
    assert admitted["status"] == "success", admitted
    assert bool(admitted.get("shard_ids")) == sharded
    paths = admitted["required_files"]
    tests = ["test_" + "проверка" * 100] * 24
    survivor = {"id": "M1", "path": paths[0], "line": 1, "replacement": ">= -> >",
                "reach_evidence": "FIRST_SURVIVOR", "tests": tests}
    detection = {"id": "M2", "path": paths[-1], "line": 2, "replacement": "< -> <=",
                 "detected_by": [{"test": "LAST_DETECTION", "line": 3}]}
    mutation = {"status": "survived", "survivors": [survivor], "detections": [detection],
                "mutations": [{"path": paths[0], "outcome": "survived", "tests": tests},
                              {"path": paths[-1], "outcome": "detected", "tests": tests}],
                "groups": [{"tests": tests}]}
    signals = [{"path": paths[-1], "line": 2, "reach_evidence": "LAST_SIGNAL"},
               {"path": paths[-1], "line": 3, "reach_evidence": "大" * 70000}]
    sensor = {"status": "signals_detected", "signals": signals, "signal_count": len(signals)}
    monkeypatch.setattr(runner._load_review_mutation_precheck(), "run_mutation_precheck", lambda *a, **kw: mutation)
    monkeypatch.setattr(runner._load_review_diff_hygiene_sensor(), "analyze_diff_hygiene", lambda *a: sensor)
    precheck = runner.run_review_mutation_precheck(branch="feature")
    assert precheck["status"] == "survived"
    assert runner.run_review_mutation_precheck(branch="feature")["reused"]
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    row = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
    shards = row.get("shards") or [{"id": "", "files": paths}]
    assert [s["id"] for s in shards] == admitted.get("shard_ids", [""])
    sizes = runner._review_required_bytes(row["target"], paths)
    measure = runner._review_overhead_model(row["target"], "codex", admitted["scheduled_reviewers"],
                                             "feature", paths, [])
    bundle = runner._review_compact_bundle("feature")
    for shard in shards:
        built = runner.build_review_prompts(branch="feature", review_bundle_text=bundle, shard=shard["id"],
                                            pack_sources=True, role_rubrics=codex_rubrics())
        assert_fits(built, budget, shard["id"])
        overhead = measure([], set(shard["files"]) if sharded else None)
        estimate = overhead["total"] + sum(sizes[name] for name in shard["files"])
        assert estimate <= budget
        assert all(required_bytes(entry) <= estimate for entry in built["prompts"].values())
        monitor = built["prompts"]["monitor"]
        resources = shard_manifest(monitor)["resources"]
        prompt = runner._review_context_read(directory, resources["prompt"]).decode()
        for name, receipt, original in [("mutation_report", "mutation_precheck", mutation),
                                        ("sensor:diff-hygiene", "diff_hygiene_sensor", sensor)]:
            assert resources[name]["required"]
            assert resources[name]["bytes"] <= overhead["breakdown"][name]
            view = json.loads(runner._review_context_read(directory, resources[name]))
            assert "groups" not in view and "mutations" not in view
            full = view["full_resource_id"]
            assert resources[full]["required"] is False
            assert resources[full]["sha256"] == row[receipt]["sha256"]
            request = {"type": "context_request", "context_id": monitor["context_transport"]["context_id"],
                       "resource_id": full, "offset": 0}
            response = runner.serve_review_context("monitor", json.dumps(request), "late", branch="feature")
            assert response["status"] == "context_response" and response["content"]
            assert response["content"] == (directory / row[receipt]["artifact"]).read_text()[:len(response["content"])]
            assert json.loads(runner._review_context_read(directory, resources[full])) == original
            if name == "mutation_report":
                assert [v["path"] for v in view["survivors"]] == ([paths[0]] if paths[0] in shard["files"] else [])
                assert [v["path"] for v in view["detections"]] == ([paths[-1]] if paths[-1] in shard["files"] else [])
                if view["survivors"]:
                    assert view["survivors"][0]["reach_evidence"] == "FIRST_SURVIVOR"
                if paths[0] not in shard["files"]:
                    assert "FIRST_SURVIVOR" not in prompt
            elif paths[-1] in shard["files"]:
                assert view["signals"] == signals[:1] and view["omitted"]["signals"] == 1
            else:
                assert view["signals"] == []
                assert "LAST_SIGNAL" not in prompt and "LAST_DETECTION" not in prompt
        assert not shard_manifest(built["prompts"]["predictor"])["resources"]["sensor:diff-hygiene"]["required"]


def test_inconclusive_mutation_view_counts_only_shard_trials():
    report = {"status": "inconclusive", "groups": [{"tests": ["slow"]}], "survivors": [], "detections": [],
              "mutations": [{"path": path, "outcome": "not_run", "tests": ["slow"]} for path in ("x", "y")]}
    view = runner._review_report_view("mutation_report", report, {"x"}, 1024)
    assert view["counts"] == {"not_run": 1, "total": 1}
    assert "slow" not in json.dumps(view)


def test_report_view_keeps_whole_entries_at_the_utf8_limit():
    signal = {"path": "a.py", "reach_evidence": "界" * 400}
    report = {"status": "signals_detected", "signals": [signal]}
    name = "sensor:diff-hygiene"
    expected = runner._review_report_view(name, report, None, 4096)
    exact = runner._review_json_size(expected)
    assert runner._review_report_view(name, report, None, exact)["signals"] == [signal]
    smaller = runner._review_report_view(name, report, None, exact - 1)
    assert smaller["signals"] == [] and smaller["omitted"] == {"signals": 1}
    assert runner._review_json_size(smaller) <= exact - 1


def test_full_reports_are_unavailable_to_blind_reviewers(repo, monkeypatch):
    del repo
    Path("first.py").write_text("value = 2  # noqa: F401\n")
    admitted = runner.begin_review_run(branch="feature", provider="codex", arguments="--adversarial",
                                      round_id="access", base_ref="main")
    assert admitted["status"] == "success"
    monkeypatch.setattr(runner._load_review_mutation_precheck(), "run_mutation_precheck",
                        lambda *a, **kw: {"status": "inconclusive"})
    sensor = {"status": "signals_detected", "signal_count": 1,
              "signals": [{"path": "first.py", "reach_evidence": "X" * 10000}]}
    monkeypatch.setattr(runner._load_review_diff_hygiene_sensor(), "analyze_diff_hygiene", lambda *a: sensor)
    assert runner.run_review_mutation_precheck(branch="feature")["status"] == "inconclusive"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    prompts = runner.build_adversarial_review_prompts(branch="feature")["prompts"]
    blind = prompts["blind"]
    for name in ("mutation_report:full", "sensor:diff-hygiene:full"):
        assert name in shard_manifest(prompts["maintainer"])["resources"]
        assert name not in shard_manifest(blind)["resources"]
        request = {"type": "context_request", "context_id": blind["context_transport"]["context_id"],
                   "resource_id": name, "offset": 0}
        result = runner.serve_review_context("blind", json.dumps(request), "access", branch="feature")
        assert result["status"] == "error" and result["reason"] == "not_permitted"
