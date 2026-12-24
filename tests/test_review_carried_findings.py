"""Carried findings are delivered compactly, per shard, with full rows as a lazy resource (#664)."""

import json
from pathlib import Path
from typing import Any

import pytest

from tests.review_context_helpers import fetch_review_resource, original_review_prompt
from tests.test_review_changed_scope import (
    read_resource,
    runner,
    shard_budget,
    shard_manifest,
    write_changes,
    write_many,
)
from tests.test_review_changed_scope import repo as _base_repo
from tests.test_review_roster_budget import required_bytes

repo = _base_repo
__all__ = ["repo"]

FINDING_COUNT = 132
SAFE_LINE_CHARS = 2000
BULK = "evidence bulk that only the full ledger row carries. " * 60
FILES = [f"pkg_{'abc'[index % 3]}/module_{index:02d}.py" for index in range(6)]


def seed_carried(count: int = FINDING_COUNT, files: list[str] | None = None) -> list[dict[str, Any]]:
    """Round-1 ledger: ``count`` active findings spread over ``files`` plus two findings without a file."""
    targets = files or FILES
    directory = Path(".map/feature")
    directory.mkdir(parents=True, exist_ok=True)
    ledger: dict[str, Any] = runner._read_review_ledger(directory) or {"schema_version": "review_verdict_ledger.v1"}
    rows: list[dict[str, Any]] = []
    for index in range(count):
        rows.append({
            "id": f"RVF-{index:03d}", "status": "active", "severity": "important",
            "source_agent": "role", "originating_reviewer": "maintainer",
            "claim": f"Carried claim number {index}. " + "It must be rechecked. " * 40,
            "affected_files": [targets[index % len(targets)]] if index < count - 2 else [],
            "line_range": "10-12", "bug_class": "logic", "cause": "c" * 80, "failure_scenario": "f" * 80,
            "evidence": [{"source": "evidence", "quote": BULK}],
            "validation": {"notes": BULK}, "reachability": {"status": "reachable", "reason": BULK}})
    ledger["findings_registry"] = rows
    runner._write_json_file(directory / "review-verdict-ledger.json", ledger)
    return rows


def test_colocation_preserves_overlaps_scope_and_limits():
    shards = [["a", "b"], ["c", "d"], ["e", "f"]]
    sizes = dict.fromkeys("abcdef", 1)
    rows = [{"affected_files": paths} for paths in (["a", "c"], ["e", "c", "e"], ["d", "outside"])]

    def fits(paths):
        return len(paths) <= 3

    plan = runner._review_colocate_findings(shards, sizes, rows, fits, 2)
    assert plan == [["a", "c", "e"], ["b", "d", "f"]]
    assert runner._review_colocate_findings(shards, sizes, rows[::-1], fits, 2) == plan
    assert runner._review_colocate_findings(shards, sizes, rows, lambda paths: len(paths) == 1, 3) == shards
    # Two big residual files cannot share a shard after moving their small siblings.
    weights = {"a": 1, "b": 3, "c": 1, "d": 3}

    def within_budget(paths):
        return sum(weights[name] for name in paths) <= 4

    assert runner._review_colocate_findings(shards[:2], weights, rows, within_budget, 2) == shards[:2]


def test_cross_directory_finding_has_one_required_context(repo, monkeypatch):
    del repo
    budget = int(shard_budget(80_000))
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(budget))
    write_changes()
    write_many(6)
    directory = Path(".map/feature")
    rows = seed_carried(3)
    affected = [FILES[0], FILES[-1]]
    rows[0]["affected_files"] = affected
    ledger = runner._read_review_ledger(directory)
    ledger["findings_registry"] = rows
    runner._write_json_file(directory / "review-verdict-ledger.json", ledger)
    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="carry", base_ref="main")
    assert admitted["status"] == "success", admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    row = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]
    shards = row["shards"]
    assert len(shards) > 1
    assert sorted(name for shard in shards for name in shard["files"]) == sorted(row["required_files"])
    owners = [s for s in shards if set(affected).intersection(s["files"])]
    assert len(owners) == 1, owners
    built = runner.build_review_prompts(branch="feature", shard=owners[0]["id"])
    entry = built["prompts"]["maintainer"]
    assert required_bytes(entry) <= budget
    sources = {item["path"] for key, item in shard_manifest(entry)["resources"].items() if key.startswith("source_")}
    assert set(affected) <= sources
    assert "RVF-000" in read_resource(directory, entry, "prompt")


@pytest.fixture
def carried_shards(repo, monkeypatch):
    """A sharded adversarial round admitted on top of 132 carried findings."""
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", shard_budget(300_000))
    write_changes()
    write_many(6)
    rows = seed_carried()
    admitted = runner.begin_review_run(branch="feature", provider="claude", arguments="--adversarial",
                                      round_id="carry", base_ref="main")
    assert admitted["status"] == "success", {k: v for k, v in admitted.items() if k in ("reason", "hints", "overhead_breakdown")}
    assert len(admitted.get("shard_ids", [])) >= 2, admitted.get("shard_ids")
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    return admitted, row, rows


def build_shard(shard_id):
    built = runner.build_adversarial_review_prompts(branch="feature", shard=shard_id)
    assert built["status"] == "success", {k: v for k, v in built.items() if k != "prompts"}
    return built


def max_line(text):
    return max((len(line) for line in text.split("\n")), default=0)


def test_vc1_per_reviewer_context_is_bounded_and_every_line_is_short(carried_shards):
    _, row, rows = carried_shards
    full_rows = len(json.dumps(rows, ensure_ascii=True))
    assert full_rows > 600_000
    directory = Path(".map/feature")
    for shard in row["shards"]:
        built = build_shard(shard["id"])
        for reviewer, entry in built["prompts"].items():
            resources = shard_manifest(entry)["resources"]
            assert resources["diff"]["bytes"] < 150_000, (reviewer, shard["id"], resources["diff"]["bytes"])
            assert required_bytes(entry) < 400_000, (reviewer, shard["id"])
            assert len(entry["prompt"]) < 150_000
            for name in ("prompt", "diff"):
                raw = runner._review_context_read(directory, resources[name])
                view = runner._review_context_view(name, raw, resources[name]["sha256"],
                                                   part_bytes=runner._review_part_bytes(len(raw)))
                assert max_line(raw.decode()) <= SAFE_LINE_CHARS, (reviewer, name, max_line(raw.decode()))
                assert max_line(view) <= SAFE_LINE_CHARS, (reviewer, name, "view")


def test_vc2_each_shard_receives_only_the_findings_of_its_files(carried_shards):
    _, row, rows = carried_shards
    directory = Path(".map/feature")
    by_file = {}
    for finding in rows:
        for name in finding["affected_files"]:
            by_file.setdefault(name, set()).add(finding["id"])
    fileless = {finding["id"] for finding in rows if not finding["affected_files"]}
    assert fileless and by_file
    for shard in row["shards"]:
        entry = build_shard(shard["id"])["prompts"]["blind"]
        diff = read_resource(directory, entry, "diff")
        own = set().union(*(by_file.get(name, set()) for name in shard["files"]))
        others = set().union(*by_file.values()) - own
        assert own and others
        assert all(f'"{identifier}"' in diff for identifier in own), shard["id"]
        assert not any(f'"{identifier}"' in diff for identifier in others), shard["id"]
        assert all(f'"{identifier}"' in diff for identifier in fileless)
        assert BULK[:40] not in diff
        assert "finding:<id>" in diff


def test_vc3_full_rows_are_a_lazy_frozen_resource(carried_shards):
    _, row, rows = carried_shards
    shard = row["shards"][0]
    target = next(finding for finding in rows if set(finding["affected_files"]) & set(shard["files"]))
    built = build_shard(shard["id"])
    maintainer = built["prompts"]["maintainer"]
    text = fetch_review_resource(runner, maintainer, "maintainer", f"finding:{target['id']}", branch="feature")
    assert json.loads(text)["evidence"] == target["evidence"]
    ledger_row = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    assert ledger_row["context_lazy"][f"finding:{target['id']}"]["kind"] == "finding"
    with pytest.raises(AssertionError):
        fetch_review_resource(runner, maintainer, "maintainer", "finding:RVF-9999", branch="feature")
    # A blind (diff-only) reviewer did not originate the finding and cannot fetch its evidence.
    blind = built["prompts"]["blind"]
    with pytest.raises(AssertionError):
        fetch_review_resource(runner, blind, "blind", f"finding:{target['id']}", branch="feature")


def test_vc4_the_originating_reviewer_sees_and_can_resolve_its_findings(carried_shards):
    _, row, rows = carried_shards
    for shard in row["shards"]:
        entry = build_shard(shard["id"])["prompts"]["maintainer"]
        prompt = original_review_prompt(runner, entry, "maintainer", branch="feature")
        mine = [finding for finding in rows if set(finding["affected_files"]) & set(shard["files"])]
        assert mine
        section = prompt.split("<carried_findings_for_this_reviewer>")[1].split("</carried_findings_for_this_reviewer>")[0]
        assert all(f'"{finding["id"]}"' in section for finding in mine), shard["id"]
        assert "finding:<id>" in section and "resolved_findings" in section
        assert len(section) < 120_000
        # Resolution still goes through the structured resolved_findings object (#659).
        assert "structured object in resolved_findings" in section


def test_vc5_admission_estimate_covers_the_exact_compact_rendering(repo, monkeypatch):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "420000")
    write_changes("a.py", "b.py")
    rows = seed_carried(files=["a.py", "b.py"])
    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="carry", base_ref="main")
    assert admitted["status"] == "success", {k: admitted.get(k) for k in ("reason", "overhead_breakdown")}
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_review_prompts(branch="feature")
    assert built["status"] == "success", {k: v for k, v in built.items() if k != "prompts"}
    exact = max(shard_manifest(entry)["resources"]["prompt"]["bytes"] + shard_manifest(entry)["resources"]["diff"]["bytes"]
                for entry in built["prompts"].values())
    overhead = runner._review_fixed_overhead(
        admitted["target"], "claude", admitted["scheduled_reviewers"], "feature", admitted["required_files"], [], {}, rows)
    assert overhead["total"] >= exact, (overhead["total"], exact)
    # The originating reviewer's section is complete by design; it is far below the full ledger rows.
    assert overhead["breakdown"]["carried_findings"] < len(json.dumps(rows, ensure_ascii=True)) / 2


def test_vc6_a_plan_that_cannot_fit_fails_fast_with_a_breakdown(repo, monkeypatch):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "420000")
    write_changes("a.py", "b.py")
    seed_carried(1500, files=["a.py", "b.py"])
    result = runner.begin_review_run(branch="feature", provider="claude", round_id="carry", base_ref="main")
    assert result["stop_reason"] == "review_context_budget_exceeded", result
    assert result["reason"] == "fixed_overhead_too_large"
    assert result["overhead_breakdown"]["carried_findings"] > 0
    assert not runner._read_review_ledger(Path(".map/feature")).get("convergence", {}).get("rounds")


def parse_entries(section):
    """The JSON objects of an originating-reviewer section, in order."""
    decoder = json.JSONDecoder()
    body = section[section.index("\n{") + 1:]
    body = body.split("\n</carried_findings_for_this_reviewer>")[0]
    entries, position = [], 0
    while position < len(body):
        if body[position].isspace():
            position += 1
            continue
        value, position = decoder.raw_decode(body, position)
        entries.append(value)
    return entries


def joined(value):
    return "".join(value["parts"]) if isinstance(value, dict) else value


LONG_PATH = "deep/" + "segment/" * 24 + "module.py"


def five_file_row():
    files = ["pkg_a/one.py", "pkg_a/two.py", "pkg_b/three.py", "pkg_b/four.py", LONG_PATH]
    assert len(LONG_PATH) > 160
    return {"id": "RVF-500", "status": "active", "severity": "important", "category": "correctness",
            "source_agent": "role", "originating_reviewer": "maintainer", "affected_files": files,
            "claim": "Retry loses writes when the queue is flushed twice. " * 20, "line_range": "10-12",
            "bug_class": "lost-write", "cause": "flush ignores the pending marker " * 5,
            "failure_scenario": "two flushes race and the second drops the first batch " * 3,
            "evidence": [{"source": "finding_location", "quote": json.dumps({"file": files[0], "line": 10})}]}


def test_vc7_originating_section_is_complete_untruncated_and_short_lined():
    row = five_file_row()
    prompt = runner._review_resolution_request("base", {"unresolved_findings": [row]}, "maintainer")
    section = prompt.split("<carried_findings_for_this_reviewer>")[1].split("</carried_findings_for_this_reviewer>")[0]
    (entry,) = parse_entries(section)
    # Resolution needs every affected file inside searched_scope, so none may be cut or omitted.
    assert [joined(name) for name in entry["affected_files"]] == row["affected_files"]
    assert joined(entry["claim"]) == row["claim"] and len(row["claim"]) > 200
    assert joined(entry["bug_class"]) == row["bug_class"] and joined(entry["cause"]) == row["cause"]
    assert joined(entry["failure_scenario"]) == row["failure_scenario"]
    assert "EVERY path" in section and "affected_files" in section
    assert max_line(prompt) <= SAFE_LINE_CHARS
    assert runner._review_resolution_request("base", {"unresolved_findings": [row]}, "predictor") == "base"


def test_vc7_very_long_values_wrap_instead_of_being_cut():
    row = five_file_row()
    row["cause"] = "cause text " * 600
    row["affected_files"] = ["x/" + "d" * 4000 + ".py"]
    prompt = runner._review_resolution_request("base", {"unresolved_findings": [row]}, "maintainer")
    section = prompt.split("<carried_findings_for_this_reviewer>")[1]
    (entry,) = parse_entries(section)
    assert joined(entry["cause"]) == row["cause"] and isinstance(entry["cause"], dict)
    assert joined(entry["affected_files"][0]) == row["affected_files"][0]
    assert max_line(prompt) <= SAFE_LINE_CHARS


def test_vc7_the_compact_listing_marks_what_it_shortens():
    row = five_file_row()
    row["affected_files"] = [LONG_PATH, *row["affected_files"][:4]]
    entry = json.loads(runner._review_compact_finding(row))
    assert LONG_PATH not in json.dumps(entry)
    assert "file" in entry["shortened"] and "claim" in entry["shortened"]
    assert entry["files_total"] == 5
    short = json.loads(runner._review_compact_finding({**row, "affected_files": ["a.py"], "claim": "short"}))
    assert "shortened" not in short and short["file"] == "a.py:10-12"


def test_vc7_the_incremental_trailer_uses_short_lines_and_a_bounded_reason():
    rows = [five_file_row()]
    scope = {"kind": "incremental", "reason": "r" * 5000, "affected_files": [f"p/{n}.py" for n in range(300)],
             "delta_base": "0" * 40, "head": "1" * 40}
    trailer = runner._review_scope_trailer(scope, rows)
    assert max_line(trailer) <= SAFE_LINE_CHARS and "r" * 401 not in trailer


@pytest.mark.parametrize("value", [
    {"log": "\x1b[0m" * 250}, {"path": "\\" * 999}, {"k" * 5000: 1}, {"nested": {"k" * 3000: ["v" * 900] * 4}},
    {"emoji": "\U0001F600" * 990}, {"text": "a" * 10000}])
def test_vc3_the_published_view_never_exceeds_the_line_cap(value):
    raw = json.dumps(value).encode()
    with_parts = runner._review_context_view("x", raw, "0" * 64, part_bytes=runner._review_part_bytes(len(raw)))
    plain = runner._review_context_view("x", raw, "0" * 64)
    assert max_line(with_parts) <= SAFE_LINE_CHARS, max_line(with_parts)
    assert max_line(plain) <= SAFE_LINE_CHARS, max_line(plain)


def test_vc3_a_compact_line_with_wide_text_stays_within_its_budget():
    row = {"id": "F-" + "1" * 60, "severity": "high", "affected_files": ["\U0001F600" * 300] * 5, "status": "active",
           "claim": "\U0001F600" * 300, "line_range": "\U0001F600" * 40}
    assert len(runner._review_compact_finding(row)) <= runner.REVIEW_CARRIED_LINE_BUDGET


def test_vc4_the_estimate_counts_the_incremental_trailer_and_a_long_reason(repo, monkeypatch):
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "420000")
    write_changes("a.py", "b.py")
    rows = seed_carried(40, files=["a.py", "b.py"])
    admitted = runner.begin_review_run(branch="feature", provider="claude", round_id="carry", base_ref="main")
    assert admitted["status"] == "success", {k: admitted.get(k) for k in ("reason", "overhead_breakdown")}
    overhead = runner._review_fixed_overhead(
        admitted["target"], "claude", admitted["scheduled_reviewers"], "feature", admitted["required_files"], [], {}, rows)
    scope = {"kind": "incremental", "reason": "r" * 5000, "affected_files": admitted["required_files"],
             "delta_base": "0" * 40, "head": "1" * 40}
    exact = len(("\n\n" + runner.REVIEW_INCREMENTAL_NOTE + runner._review_scope_trailer(scope, rows)).encode())
    assert overhead["breakdown"]["carried_findings"] >= exact


def test_vc5_a_re_reported_finding_keeps_its_identity_from_the_inline_section():
    row = five_file_row()
    prompt = runner._review_resolution_request("base", {"unresolved_findings": [row]}, "maintainer")
    (entry,) = parse_entries(prompt.split("<carried_findings_for_this_reviewer>")[1])
    report = {"source_agent": "role", "originating_reviewer": "maintainer", "category": entry["category"],
              "claim": joined(entry["claim"]), "bug_class": joined(entry["bug_class"]), "cause": joined(entry["cause"]),
              "failure_scenario": joined(entry["failure_scenario"]),
              "evidence": [{"source": "finding_location",
                            "quote": json.dumps({"file": joined(entry["affected_files"][0]), "line": 99})}]}
    assert runner._review_finding_key(report) == runner._review_finding_key(row)
    drop = {"bug_class", "cause", "failure_scenario"}
    incomplete = {key: value for key, value in row.items() if key not in drop}
    report_incomplete = {key: value for key, value in report.items() if key not in drop}
    assert runner._review_finding_key(report_incomplete) == runner._review_finding_key(incomplete)


def test_vc6_a_blind_co_reporter_cannot_fetch_evidence_authored_by_others(repo, monkeypatch):
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", shard_budget(300_000))
    write_changes()
    write_many(6)
    seed_carried()
    directory = Path(".map/feature")
    ledger = runner._read_review_ledger(directory)
    merged = {"id": "RVF-900", "status": "active", "severity": "important", "source_agent": "adversarial",
              "reported_by": ["acceptance", "blind"], "originating_reviewer": "acceptance",
              "claim": "merged", "affected_files": [FILES[0]],
              "evidence": [{"source": "spec", "quote": "SPEC-ONLY-EVIDENCE"}]}
    ledger["findings_registry"] = [*ledger["findings_registry"], merged]
    runner._write_json_file(directory / "review-verdict-ledger.json", ledger)
    admitted = runner.begin_review_run(branch="feature", provider="claude", arguments="--adversarial",
                                      round_id="carry", base_ref="main")
    assert admitted["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    shards = runner._read_review_ledger(directory)["convergence"]["rounds"][-1]["shards"]
    shard = next(item for item in shards if FILES[0] in item["files"])
    built = build_shard(shard["id"])
    with pytest.raises(AssertionError):
        fetch_review_resource(runner, built["prompts"]["blind"], "blind", "finding:RVF-900", branch="feature")
    text = fetch_review_resource(runner, built["prompts"]["acceptance"], "acceptance", "finding:RVF-900", branch="feature")
    assert "SPEC-ONLY-EVIDENCE" in text


def _rebuild(entry, **runner_fields):
    """The re-report a reviewer can build from the section alone, plus the fields the runner assigns on ingest."""
    report = {**runner_fields, "category": entry["category"], "claim": joined(entry["claim"])}
    for field in ("bug_class", "cause", "failure_scenario"):
        if field in entry:
            report[field] = joined(entry[field])
    report["evidence"] = [
        {"source": "finding_location",
         "quote": json.dumps({key: joined(value) for key, value in details.items()}, sort_keys=True)}
        for details in entry.get("finding_location", [])]
    return report


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("row", [
    {"id": "RVF-600", "source_agent": "monitor", "originating_reviewer": "monitor", "category": "correctness",
     "claim": "Monitor claim", "affected_files": ["svc/a.py"], "status": "active",
     "evidence": [{"source": "finding_location", "quote": json.dumps({
         "file": "svc/a.py", "line": 7, "location": "svc/a.py:7", "failure_scenario": "boom"}, sort_keys=True)}]},
    {"id": "RVF-601", "source_agent": "monitor", "originating_reviewer": "monitor", "category": "correctness",
     "claim": "Monitor claim", "affected_files": ["svc/b.py"], "status": "active",
     "evidence": [{"source": "finding_location", "quote": json.dumps({"path": "svc/b.py", "line_range": "3-9"})}]},
    {"id": "RVF-602", "source_agent": "adversarial", "originating_reviewer": "blind", "reported_by": ["blind"],
     "category": "correctness", "claim": "Adversarial claim", "affected_files": ["svc/c.py"], "status": "active",
     "evidence": [{"source": "finding_location", "quote": json.dumps({
         "file_path": "svc/c.py", "symbol": "Worker.run", "failure_mode": "drops the batch"}, sort_keys=True)}]}])
def test_vc5_identity_fields_are_repeated_for_monitor_and_adversarial_rows(row, complete):
    row = dict(row)
    if complete:
        row.update(bug_class="lost-write", cause="flush ignores the marker", failure_scenario="two flushes race")
    reviewer = row["originating_reviewer"]
    prompt = runner._review_resolution_request("base", {"unresolved_findings": [row]}, reviewer)
    (entry,) = parse_entries(prompt.split("<carried_findings_for_this_reviewer>")[1])
    assert entry["finding_location"] and not any("line" in details for details in entry["finding_location"])
    runner_fields = {"source_agent": row["source_agent"], "originating_reviewer": row["originating_reviewer"]}
    report = _rebuild(entry, **runner_fields)
    report["evidence"][0]["quote"] = json.dumps(
        {**json.loads(report["evidence"][0]["quote"]), "line": 99}, sort_keys=True)
    assert runner._review_finding_key(report) == runner._review_finding_key(row)


def test_vc3_an_oversized_number_moves_to_a_text_block():
    raw = ('{"n": ' + "9" * 3000 + "}").encode()
    view = runner._review_context_view("x", raw, "0" * 64, part_bytes=runner._review_part_bytes(len(raw)))
    assert max_line(view) <= SAFE_LINE_CHARS and "9" * 100 in view
    plain = runner._review_context_view("x", raw, "0" * 64)
    assert max_line(plain) <= SAFE_LINE_CHARS
    listed = json.dumps([10**400, {"k": 1.5}]).encode()
    assert max_line(runner._review_context_view("x", listed, "0" * 64)) <= SAFE_LINE_CHARS


@pytest.mark.parametrize("shape", ["diff", "json"])
def test_vc8_the_estimate_covers_the_published_view_of_a_one_megabyte_resource(shape):
    if shape == "diff":
        raw = "".join(f"+value_{index} = {index}\n" for index in range(60_000)).encode()
    else:
        raw = json.dumps({"current_content": "".join(f"line {index}\n" for index in range(110_000))}).encode()
    assert len(raw) > 900_000
    view = runner._review_context_view("x", raw, "0" * 64, part_bytes=runner._review_part_bytes(len(raw)))
    published = len(view.encode())
    assert shape == "json" or published > len(raw), "the diff view must add headers for this test to mean anything"
    assert len(raw) + runner._review_view_overhead(len(raw)) >= published, (len(raw), published)


def test_pending_round_reuses_admitted_findings_after_ledger_updates(repo):
    write_changes("a.py", "b.py")
    rows = seed_carried(3, files=["a.py"])
    directory = Path(".map/feature")
    admitted = runner.begin_review_run(branch="feature", provider="codex", round_id="pending", base_ref="main")
    assert admitted["status"] == "success"
    before = runner._scoped_review_diff("feature", None)
    ledger = runner._read_review_ledger(directory)
    ledger["findings_registry"][0]["status"] = "tombstoned"
    ledger["findings_registry"].append({**rows[1], "id": "RVF-123"})
    runner._write_json_file(directory / "review-verdict-ledger.json", ledger)
    after = runner._scoped_review_diff("feature", None)
    assert after == before
    assert after[1]["unresolved_findings"] == rows
    row = ledger["convergence"]["rounds"][-1]
    meta, _ = runner._review_lazy_finding_resource(directory, row, {}, "maintainer", "finding:RVF-000")
    assert json.loads(runner._review_context_read(directory, meta)) == rows[0]
    assert runner.abandon_review_round("pending", "new snapshot", branch="feature")["status"] == "success"
    assert runner.begin_review_run(branch="feature", provider="codex", round_id="next", base_ref="main")["status"] == "success"
    assert runner._scoped_review_diff("feature", None)[1]["unresolved_findings"] == ledger["findings_registry"][1:]
