"""Deterministic 1-hop untouched consumer graph and contract-delta tests (#792)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mapify_cli import app
from tests.review_context_helpers import (
    bound_reader,
    codex_cli,
    fetch_review_resource,
    install_test_codex_host,
)
from tests.test_review_trusted_policy import git, runner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/mapify_cli/templates/map/scripts"))
import map_review_contract_consumers as contract_mod  # type: ignore[import-not-found]


def _init_git_repo(root: Path, monkeypatch, files: dict[str, str], *, branch: str = "feature") -> None:
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (root / ".gitignore").write_text(".map/\n.claude/\n.codex/\n", encoding="utf-8")
    install_test_codex_host(runner, monkeypatch)
    profile = root / ".claude/agents/review-reader.md"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("---\nname: review-reader\ntools: Read, Glob, Grep\n---\n", encoding="utf-8")
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-qb", branch)


def _admit_bundle_and_prompts(
    *,
    branch: str = "feature",
    provider: str = "codex",
    arguments: str = "",
    round_id: str = "r1",
    adversarial: bool = False,
    shard: str = "",
) -> tuple[dict, dict, dict]:
    admitted = runner.begin_review_run(
        branch=branch,
        provider=provider,
        arguments=arguments,
        round_id=round_id,
        base_ref="main",
    )
    assert admitted["status"] == "success", admitted
    bundle = runner.create_review_bundle(branch=branch)
    assert bundle["status"] == "success", bundle
    assert "schema_validation_error" not in bundle, bundle.get("schema_validation_error")
    builder = runner.build_adversarial_review_prompts if adversarial else runner.build_review_prompts
    built = builder(branch=branch, shard=shard)
    assert built["status"] == "success", built
    return admitted, bundle, built


def _assert_all_repo_refs_serve(built: dict, roles: list[str], *, branch: str = "feature") -> None:
    for role in roles:
        entry = built["prompts"][role]
        inventory = json.loads(fetch_review_resource(runner, entry, role, "inventory", branch=branch))
        cc = inventory["contract_consumers"]
        rids = {item["resource_id"] for item in cc["candidate_callers"]}
        for delta in cc["contract_delta"]:
            for cons in delta.get("consumers", []):
                if "resource_id" in cons:
                    rids.add(cons["resource_id"])
        for rid in sorted(rids):
            assert rid.startswith("repo:")
            payload = json.loads(fetch_review_resource(runner, entry, role, rid, branch=branch))
            assert payload["path"] == rid.removeprefix("repo:")


def test_python_nested_packages_surface_round1_consumers_and_serve_cleanly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_git_repo(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "",
            "pkg/sub/__init__.py": "",
            "pkg/sub/provider.py": "def compute(x: int) -> int:\n    return x + 1\n",
            "pkg/sub/rel_caller.py": "from . import provider\n\ndef run() -> int:\n    return provider.compute(1)\n",
            "pkg/other/__init__.py": "",
            "pkg/other/abs_caller.py": "from pkg.sub.provider import compute\n\ndef call() -> int:\n    return compute(2)\n",
            "tests/test_provider.py": "from pkg.sub.provider import compute\n\ndef test_ok():\n    assert compute(1) == 2\n",
            "pkg/unrelated.py": "import json\n\ndef noop() -> str:\n    return json.dumps({})\n",
        },
    )
    # Uncommitted working tree edit on A.
    (tmp_path / "pkg/sub/provider.py").write_text("def compute(x: int, scale: int = 1) -> int:\n    return x * scale\n")

    _, bundle, built = _admit_bundle_and_prompts(round_id="py-1hop")
    cc = bundle["contract_consumers"]
    callers_by_path = {row["path"]: row for row in cc["candidate_callers"]}
    assert set(callers_by_path) == {
        "pkg/sub/rel_caller.py",
        "pkg/other/abs_caller.py",
        "tests/test_provider.py",
    }
    assert callers_by_path["pkg/sub/rel_caller.py"]["kind"] == "caller"
    assert callers_by_path["pkg/other/abs_caller.py"]["kind"] == "caller"
    assert callers_by_path["tests/test_provider.py"]["kind"] == "paired_test"
    assert "pkg/unrelated.py" not in callers_by_path

    for role in ("predictor", "user_experience", "maintainer", "monitor"):
        entry = built["prompts"][role]
        prompt = fetch_review_resource(runner, entry, role, "prompt", branch="feature")
        inventory = json.loads(fetch_review_resource(runner, entry, role, "inventory", branch="feature"))
        assert "repo:pkg/sub/rel_caller.py" in prompt
        assert "repo:pkg/other/abs_caller.py" in prompt
        assert "repo:tests/test_provider.py" in prompt
        inv_rids = {row["resource_id"] for row in inventory["contract_consumers"]["candidate_callers"]}
        assert inv_rids == {
            "repo:pkg/sub/rel_caller.py",
            "repo:pkg/other/abs_caller.py",
            "repo:tests/test_provider.py",
        }

    # Verify Codex codex_read lookup also serves emitted repo:<path> cleanly.
    entry = built["prompts"]["predictor"]
    state = runner.bind_review_context(
        "predictor", entry["context_transport"]["context_id"], "codex-thread", "py-1hop", branch="feature"
    )
    served = runner.serve_review_context(
        "predictor",
        json.dumps(
            {
                "type": "context_request",
                "context_id": entry["context_transport"]["context_id"],
                "resource_id": "repo:pkg/sub/rel_caller.py",
                "offset": 0,
            }
        ),
        "py-1hop",
        branch="feature",
        session_id=state["session_id"],
        agent_id="codex-thread",
        codex_read=True,
        line_range=(1, 4),
    )
    assert served["status"] == "context_response", served
    assert "from . import provider" in served["content"]
    _assert_all_repo_refs_serve(built, ["predictor", "user_experience", "maintainer", "monitor"])


def test_go_and_ts_js_1hop_consumers_and_paired_tests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_git_repo(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/service\n\ngo 1.22\n",
            "internal/auth/token.go": "package auth\n\nfunc Issue() string { return \"v1\" }\n",
            "internal/auth/token_test.go": "package auth\n\nimport \"testing\"\n\nfunc TestIssue(t *testing.T) {}\n",
            "cmd/server/main.go": "package main\n\nimport (\n\t\"example.com/service/internal/auth\"\n)\n\nfunc main() { _ = auth.Issue() }\n",
            "cmd/worker/main.go": "package main\n\nfunc main() {}\n",
            "tsconfig.json": '{\n  // alias config\n  "compilerOptions": {\n    "baseUrl": ".",\n    "paths": {\n      "@core/*": ["src/core/*"]\n    }\n  }\n}\n',
            "src/core/api.ts": "export function fetchOrder(): number { return 1; }\n",
            "src/web/client.ts": 'import { fetchOrder } from "../core/api.js";\nexport const n = fetchOrder();\n',
            "src/web/alias_consumer.ts": 'import { fetchOrder } from "@core/api";\nexport const m = fetchOrder();\n',
            "src/web/legacy.js": 'const { fetchOrder } = require("../core/api");\nmodule.exports = fetchOrder;\n',
            "src/core/api.test.ts": 'import { fetchOrder } from "./api";\ntest("ok", () => fetchOrder());\n',
        },
    )
    (tmp_path / "internal/auth/token.go").write_text('package auth\n\nfunc Issue() string { return "v2" }\n')
    (tmp_path / "src/core/api.ts").write_text("export function fetchOrder(): number { return 2; }\n")
    git("commit", "-qam", "edit go and ts")

    _, bundle, built = _admit_bundle_and_prompts(round_id="polyglot")
    callers = {row["path"]: row for row in bundle["contract_consumers"]["candidate_callers"]}
    expected = {
        "cmd/server/main.go": ("caller", "go", "import"),
        "internal/auth/token_test.go": ("paired_test", "go", "same_go_package"),
        "src/web/client.ts": ("caller", "typescript", "import"),
        "src/web/alias_consumer.ts": ("caller", "typescript", "import"),
        "src/web/legacy.js": ("caller", "javascript", "import"),
        "src/core/api.test.ts": ("paired_test", "typescript", "import"),
    }
    assert set(callers) == set(expected)
    for path, (kind, lang, via) in expected.items():
        assert callers[path]["kind"] == kind
        assert callers[path]["language"] == lang
        assert callers[path]["via"] == via
    assert "cmd/worker/main.go" not in callers
    _assert_all_repo_refs_serve(built, ["predictor", "user_experience", "maintainer"])


def test_contract_delta_json_schema_cli_flags_and_phantom_wire_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_git_repo(
        tmp_path,
        monkeypatch,
        {
            "schemas/order.schema.json": json.dumps(
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "legacy_id": {"type": "string"},
                        "tenant_id": {"type": "string"},
                    },
                    "required": ["id"],
                }
            ),
            "pkg/__init__.py": "",
            "pkg/contracts.py": (
                "EVENT_SCHEMA = {\n"
                '    "type": "object",\n'
                '    "properties": {"event_id": {"type": "string"}, "old_attr": {"type": "string"}},\n'
                '    "required": ["event_id"],\n'
                "}\n"
            ),
            "pkg/validator.py": (
                "from pkg import contracts\n"
                'SCHEMA_FILE = "schemas/order.schema.json"\n'
                'def check(doc):\n    return doc.get("legacy_id") or contracts.EVENT_SCHEMA\n'
            ),
            "pkg/cli.py": (
                "import argparse\n"
                "import typer\n"
                "def build_parser():\n"
                "    p = argparse.ArgumentParser()\n"
                '    p.add_argument("--dry-run", action="store_true")\n'
                '    p.add_argument("--legacy-mode", action="store_true")\n'
                "    return p\n"
                'def cmd(verbose: bool = typer.Option(False, "--verbose")):\n    return verbose\n'
            ),
            "cmd/tool/main.go": (
                'package main\n\nimport "flag"\n\n'
                "func main() {\n"
                '    var out string\n'
                '    flag.String("timeout", "5s", "timeout")\n'
                '    flag.StringVar(&out, "out-file", "", "out")\n'
                "}\n"
            ),
            "scripts/deploy.sh": "#!/bin/sh\npython3 -m pkg.cli --dry-run --legacy-mode\n",
            "scripts/run.sh": "#!/bin/sh\ngo run ./cmd/tool -timeout 10s --out-file out.json\n",
            ".github/workflows/ci.yml": "run: python3 -m pkg.cli --verbose\n",
            "pkg/producer.py": (
                "def emit_order(order):\n"
                '    return {"total_amount": order.total, "_internal_debug": 1}\n'
            ),
            "pkg/consumer.py": (
                "from pkg.producer import emit_order\n\n"
                "def read_total(order):\n"
                '    payload = emit_order(order)\n'
                '    return payload["total_amount"]\n'
            ),
            "pkg/sibling.py": (
                "def read_sibling(payload):\n"
                '    return payload.get("total_amount")\n'
            ),
            "internal/wire/msg.go": (
                'package wire\n\ntype Msg struct {\n    UserName string `json:"user_name"`\n}\n'
            ),
            "internal/client/parse.go": (
                "package client\n\n"
                "func Read(m map[string]string) string {\n"
                '    return m["user_name"]\n'
                "}\n"
            ),
        },
    )

    # Apply breaking changes + one backward-compatible optional addition in each surface.
    (tmp_path / "schemas/order.schema.json").write_text(
        json.dumps(
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "tenant_id": {"type": "string"},
                    "trace_note": {"type": "string"},  # compatible optional property
                },
                "required": ["id", "tenant_id"],
            }
        )
    )
    (tmp_path / "pkg/contracts.py").write_text(
        "EVENT_SCHEMA = {\n"
        '    "type": "object",\n'
        '    "properties": {"event_id": {"type": "string"}, "optional_note": {"type": "string"}},\n'
        '    "required": ["event_id"],\n'
        "}\n"
    )
    (tmp_path / "pkg/cli.py").write_text(
        "import argparse\n"
        "import typer\n"
        "def build_parser():\n"
        "    p = argparse.ArgumentParser()\n"
        '    p.add_argument("--check-only", action="store_true")\n'
        '    p.add_argument("--json-output", action="store_true")\n'
        "    return p\n"
        'def cmd(quiet: bool = typer.Option(False, "--quiet")):\n    return quiet\n'
    )
    (tmp_path / "cmd/tool/main.go").write_text(
        'package main\n\nimport "flag"\n\n'
        "func main() {\n"
        "    var out string\n"
        '    flag.StringVar(&out, "output-file", "", "out")\n'
        "}\n"
    )
    (tmp_path / "pkg/producer.py").write_text(
        "def emit_order(order):\n"
        '    return {"total_cents": order.total, "currency": "USD"}\n'
    )
    (tmp_path / "pkg/sibling.py").write_text(
        "def read_sibling(payload):\n"
        '    # Still reads old key in sibling changed file\n'
        '    return payload.get("total_amount")\n'
    )
    (tmp_path / "internal/wire/msg.go").write_text(
        'package wire\n\ntype Msg struct {\n    UserName string `json:"username"`\n}\n'
    )
    git("commit", "-qam", "breaking contract changes")

    _, bundle, built = _admit_bundle_and_prompts(round_id="contracts")
    cc = bundle["contract_consumers"]
    assert cc["base_available"] is True
    deltas = cc["contract_delta"]

    # 1. JSON Schema breaks (and optional additions ignored).
    schema_deltas = [d for d in deltas if d["kind"] == "json_schema"]
    assert any(
        d["file"] == "schemas/order.schema.json"
        and d["change_type"] == "property_removed"
        and d["base"] == "legacy_id"
        and any(c.get("resource_id") == "repo:pkg/validator.py" for c in d["consumers"])
        for d in schema_deltas
    ), schema_deltas
    assert any(
        d["file"] == "schemas/order.schema.json"
        and d["change_type"] == "required_added"
        and d["symbol"].endswith(".required.tenant_id")
        and d["change"] == "optional -> required"
        for d in schema_deltas
    ), schema_deltas
    assert any(
        d["file"] == "pkg/contracts.py"
        and d["change_type"] == "property_removed"
        and d["base"] == "old_attr"
        and any(c.get("resource_id") == "repo:pkg/validator.py" for c in d["consumers"])
        for d in schema_deltas
    ), schema_deltas
    assert not any("trace_note" in d["symbol"] or "optional_note" in d["symbol"] for d in schema_deltas)

    # 2. CLI Flag removals/renames (and added --json-output ignored).
    flag_deltas = [d for d in deltas if d["kind"] == "cli_flag"]
    assert any(
        d["file"] == "pkg/cli.py"
        and d["base"] == "--dry-run"
        and any(c.get("resource_id") == "repo:scripts/deploy.sh" for c in d["consumers"])
        for d in flag_deltas
    ), flag_deltas
    assert any(
        d["file"] == "pkg/cli.py"
        and d["base"] == "--legacy-mode"
        and any(c.get("resource_id") == "repo:scripts/deploy.sh" for c in d["consumers"])
        for d in flag_deltas
    ), flag_deltas
    assert any(
        d["file"] == "pkg/cli.py"
        and d["base"] == "--verbose"
        and any(c.get("resource_id") == "repo:.github/workflows/ci.yml" for c in d["consumers"])
        for d in flag_deltas
    ), flag_deltas
    assert any(
        d["file"] == "cmd/tool/main.go"
        and d["base"] == "--out-file"
        and d.get("nearest_candidate") == "--output-file"
        and any(c.get("resource_id") == "repo:scripts/run.sh" for c in d["consumers"])
        for d in flag_deltas
    ), flag_deltas
    assert any(
        d["file"] == "cmd/tool/main.go"
        and d["base"] == "--timeout"
        and any(c.get("resource_id") == "repo:scripts/run.sh" for c in d["consumers"])
        for d in flag_deltas
    ), flag_deltas
    assert not any("--json-output" in str(d) for d in flag_deltas)

    # 3. Phantom wire keys (and unread _internal_debug / new currency ignored).
    wire_deltas = [d for d in deltas if d["kind"] == "phantom_wire_key"]
    py_wire = next(d for d in wire_deltas if d["file"] == "pkg/producer.py" and d["key"] == "total_amount")
    assert py_wire["nearest_candidate"] == "total_cents"
    assert py_wire["change"] == "total_amount -> total_cents"
    assert any(c.get("resource_id") == "repo:pkg/consumer.py" and c["scope"] == "untouched" for c in py_wire["consumers"])
    sibling_refs = [c for c in py_wire["consumers"] if c["path"] == "pkg/sibling.py"]
    assert sibling_refs and sibling_refs[0]["scope"] == "changed_sibling"
    assert "resource_id" not in sibling_refs[0]

    go_wire = next(d for d in wire_deltas if d["file"] == "internal/wire/msg.go" and d["key"] == "user_name")
    assert go_wire["nearest_candidate"] == "username"
    assert any(c.get("resource_id") == "repo:internal/client/parse.go" for c in go_wire["consumers"])
    assert not any(d.get("key") in {"_internal_debug", "currency"} for d in wire_deltas)

    _assert_all_repo_refs_serve(built, ["predictor", "user_experience", "maintainer"])


def test_blind_reviewer_never_receives_consumers_or_repo_access(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_git_repo(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "",
            "pkg/a.py": 'def build():\n    return {"old_wire_key": 1}\n',
            "pkg/b.py": 'from pkg.a import build\n\ndef use():\n    return build()["old_wire_key"]\n',
        },
    )
    (tmp_path / "pkg/a.py").write_text('def build():\n    return {"new_wire_key": 1}\n')
    git("commit", "-qam", "rename key")

    _, _, built = _admit_bundle_and_prompts(
        round_id="adv-iso",
        arguments="--adversarial --quick",
        adversarial=True,
    )
    blind_entry = built["prompts"]["blind"]
    blind_manifest = json.loads(fetch_review_resource(runner, blind_entry, "blind", "manifest", branch="feature"))
    assert set(blind_manifest["resources"]) == {"prompt", "diff"}
    blind_prompt = fetch_review_resource(runner, blind_entry, "blind", "prompt", branch="feature")
    blind_diff = fetch_review_resource(runner, blind_entry, "blind", "diff", branch="feature")
    assert "pkg/b.py" not in blind_prompt and "pkg/b.py" not in blind_diff
    assert "contract_consumers" not in blind_prompt
    assert "candidate_callers" not in blind_prompt

    reader = bound_reader(runner, blind_entry, "blind")
    for forbidden in ("inventory", "repo:pkg/b.py"):
        request = {"type": "context_request", "context_id": blind_entry["context_transport"]["context_id"],
                   "resource_id": forbidden, "offset": 0}
        denied = runner.serve_review_context("blind", json.dumps(request), "adv-iso", branch="feature", **reader)
        assert denied["status"] == "error", (forbidden, denied)

    for role in ("user_experience", "maintainer", "acceptance"):
        entry = built["prompts"][role]
        inv = json.loads(fetch_review_resource(runner, entry, role, "inventory", branch="feature"))
        assert inv["contract_consumers"]["candidate_callers"][0]["resource_id"] == "repo:pkg/b.py"
        assert inv["contract_consumers"]["contract_delta"][0]["nearest_candidate"] == "new_wire_key"
    _assert_all_repo_refs_serve(built, ["user_experience", "maintainer", "acceptance"])


def test_sharded_round_scopes_contract_consumers_and_serves_every_repo_ref(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", str(runner.REVIEW_CONTEXT_RESERVE_BYTES + 100_000))
    pad = "\n".join(f"LINE_{i:03d} = {i}" for i in range(1200))
    _init_git_repo(
        tmp_path,
        monkeypatch,
        {
            "pkg_a/__init__.py": "",
            "pkg_a/mod.py": "def fn_a():\n    return 1\n",
            "pkg_b/__init__.py": "",
            "pkg_b/mod.py": "def fn_b():\n    return 2\n",
            "pkg_c/__init__.py": "",
            "pkg_c/mod.py": "def fn_c():\n    return 3\n",
            "callers/use_a.py": "from pkg_a.mod import fn_a\n\ndef run():\n    return fn_a()\n",
            "callers/use_b.py": "from pkg_b.mod import fn_b\n\ndef run():\n    return fn_b()\n",
            "callers/use_c.py": "from pkg_c.mod import fn_c\n\ndef run():\n    return fn_c()\n",
        },
    )
    (tmp_path / "pkg_a/mod.py").write_text("def fn_a():\n    return 10\n" + pad + "\n")
    (tmp_path / "pkg_b/mod.py").write_text("def fn_b():\n    return 20\n" + pad + "\n")
    (tmp_path / "pkg_c/mod.py").write_text("def fn_c():\n    return 30\n" + pad + "\n")
    git("commit", "-qam", "edit three shards")

    admitted = runner.begin_review_run(
        branch="feature",
        provider="claude",
        round_id="sharded",
        base_ref="main",
    )
    assert admitted["status"] == "success", admitted
    assert len(admitted.get("shard_ids", [])) >= 2, admitted
    assert runner.create_review_bundle(branch="feature")["status"] == "success"

    ledger = runner._read_review_ledger(Path(".map/feature"))["convergence"]["rounds"][-1]
    caller_map = {"pkg_a/mod.py": "repo:callers/use_a.py", "pkg_b/mod.py": "repo:callers/use_b.py", "pkg_c/mod.py": "repo:callers/use_c.py"}
    for shard_row in ledger["shards"]:
        built = runner.build_review_prompts(branch="feature", shard=shard_row["id"])
        assert built["status"] == "success", built
        expected_rids = {caller_map[p] for p in shard_row["files"] if p in caller_map}
        pred_inv = json.loads(fetch_review_resource(runner, built["prompts"]["predictor"], "predictor", "inventory", branch="feature"))
        inv_rids = {row["resource_id"] for row in pred_inv["contract_consumers"]["candidate_callers"]}
        assert inv_rids == expected_rids
        _assert_all_repo_refs_serve(built, ["monitor", "predictor", "user_experience", "maintainer"])


def test_bounding_unknown_base_and_ignored_files_stay_excluded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    files = {"pkg/__init__.py": "", "pkg/core.py": "VAL = 1\n"}
    for i in range(40):
        files[f"callers/c_{i:02d}.py"] = f"from pkg.core import VAL\nV_{i} = VAL\n"
    _init_git_repo(tmp_path, monkeypatch, files)
    (tmp_path / "pkg/core.py").write_text("VAL = 2\n")
    # Ignored file importing pkg.core must never enter snapshot-admitted candidate_callers.
    (tmp_path / ".map/local_ignored.py").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".map/local_ignored.py").write_text("from pkg.core import VAL\n")
    git("commit", "-qam", "edit core")

    _, bundle, built = _admit_bundle_and_prompts(round_id="bounded")
    cc = bundle["contract_consumers"]
    assert cc["candidate_callers_total"] == 40
    assert len(cc["candidate_callers"]) == contract_mod.MAX_CALLERS
    assert cc["candidate_callers_truncated"] is True
    assert cc["truncated"] is True
    assert len(json.dumps(cc, sort_keys=True, ensure_ascii=True).encode("utf-8")) <= contract_mod.MAX_PAYLOAD_BYTES
    assert not any(row["path"].startswith(".map/") for row in cc["candidate_callers"])
    _assert_all_repo_refs_serve(built, ["predictor", "user_experience", "maintainer"])

    # Unknown base disables contract_delta without crashing.
    runner.abandon_review_round("bounded", "switch to unknown base", branch="feature")
    git("branch", "-D", "main")
    admitted = runner.begin_review_run(branch="feature", provider="codex", round_id="nobase")
    assert admitted["status"] == "success", admitted
    nobase_bundle = runner.create_review_bundle(branch="feature")
    assert nobase_bundle["status"] == "success", nobase_bundle
    assert nobase_bundle["contract_consumers"]["base_available"] is False
    assert nobase_bundle["contract_consumers"]["contract_delta"] == []


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_fresh_install_round1_serves_candidate_caller_end_to_end(tmp_path, monkeypatch, provider):
    monkeypatch.chdir(tmp_path)
    cli = CliRunner().invoke(app, ["init", ".", "--provider", provider, "--no-git", "--mcp", "none"])
    assert cli.exit_code == 0, cli.output
    helper = tmp_path / ".map/scripts/map_review_contract_consumers.py"
    assert helper.is_file()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "pkg/__init__.py").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pkg/__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg/a.py").write_text('def make_item():\n    return {"old_name": "x"}\n', encoding="utf-8")
    (tmp_path / "pkg/b.py").write_text('from pkg.a import make_item\n\ndef read_item():\n    return make_item()["old_name"]\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "feature")
    (tmp_path / "pkg/a.py").write_text('def make_item():\n    return {"new_name": "x"}\n', encoding="utf-8")

    def run_cli(*args: str, stdin_text: str | None = None) -> dict:
        script = ".map/scripts/map_step_runner.py"
        command = codex_cli(script) if provider == "codex" and args[0] in {
            "bind_review_context", "serve_review_context"
        } else [sys.executable, script]
        proc = subprocess.run(
            [*command, *args],
            input=stdin_text,
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    admitted = run_cli("begin_review_run", "--branch", "feature", "--provider", provider, "--round-id", "e2e")
    assert admitted["status"] == "success", admitted
    bundle = run_cli("create_review_bundle", "--branch", "feature")
    assert bundle["status"] == "success", bundle
    assert any(row["resource_id"] == "repo:pkg/b.py" for row in bundle["contract_consumers"]["candidate_callers"])
    assert any(
        d["kind"] == "phantom_wire_key" and d["base"] == "old_name" and d.get("nearest_candidate") == "new_name"
        for d in bundle["contract_consumers"]["contract_delta"]
    )
    built = run_cli("build_review_prompts", "--branch", "feature")
    assert built["status"] == "success", built

    predictor = built["prompts"]["predictor"]
    context_id = predictor["context_transport"]["context_id"]
    binding = []
    if provider == "codex":
        state = run_cli("bind_review_context", "--reviewer", "predictor", "--context-id", context_id,
                        "--agent-id", "predictor-thread", "--round-id", "e2e", "--branch", "feature")
        assert state["isolation"]["status"] == "verified", state
        binding = ["--agent-id", state["agent_id"], "--session-id", state["session_id"]]
    served = run_cli(
        "serve_review_context",
        "--reviewer",
        "predictor",
        "--round-id",
        "e2e",
        "--branch",
        "feature",
        *binding,
        stdin_text=json.dumps({"type": "context_request", "context_id": context_id, "resource_id": "repo:pkg/b.py", "offset": 0}),
    )
    assert served["status"] == "context_response", served
    assert 'make_item()["old_name"]' in json.loads(served["content"])["current_content"]
