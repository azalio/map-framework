"""Parent-mediated review context is lossless, bounded and role/snapshot fenced."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mapify_cli import app
from tests.review_paraphrase_helpers import with_paraphrase
from tests.test_review_context_delivery import acknowledge, bind, delivery_round, serve
from tests.test_review_context_delivery import repository as _repository
from tests.test_review_trusted_policy import runner

repository = _repository
__all__ = ["repository"]

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "src/mapify_cli/templates/map/scripts"
SOURCE = "".join(f"LINE_{i:04d} = 'original source content {i:04d}'\n" for i in range(220))


def git(root, *args):
    """Run literal Git arguments in an isolated repository."""
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True).stdout.strip()


def make_seed(root, count):
    """Create a real branch with individually small changed sources."""
    git(root, "init", "-q", "-b", "main")
    # Each test copies the seed, including .git, as soon as the commits return.
    git(root, "config", "maintenance.auto", "false")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    (root / ".gitignore").write_text(".map/\n")
    for index in range(count):
        (root / f"source_{index:03d}.py").write_text(SOURCE)
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    git(root, "checkout", "-qb", "feature")
    for path in root.glob("source_*.py"):
        path.write_text(SOURCE.replace("LINE_0000", "LINE_0000_CHANGED"))
    git(root, "commit", "-qam", "small changes")
    return root


@pytest.fixture(scope="module")
def seed(tmp_path_factory):
    """Keep aggregate overflow and fresh installs on a genuinely large source inventory."""
    return make_seed(tmp_path_factory.mktemp("review-context-seed"), 36)


@pytest.fixture(scope="module")
def small_seed(tmp_path_factory):
    """Identity/tamper tests need the same Git contract, not dozens of unrelated sources."""
    return make_seed(tmp_path_factory.mktemp("review-context-small-seed"), 3)


@pytest.fixture
def repo(seed, small_seed, tmp_path, monkeypatch, request):
    """Keep each admission and immutable context independent from other tests."""
    root = tmp_path / "repo"
    large_cases = {
        "test_aggregate_context_roundtrip_preserves_prompt_inventory_and_all_sources",
        "test_manifest_itself_is_chunkable_and_abandoned_context_is_unavailable",
    }
    source = seed if request.node.originalname in large_cases else small_seed
    shutil.copytree(source, root)
    monkeypatch.chdir(root)
    # These fixtures intentionally exceed the default byte budget; budget behavior is tested separately.
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "100000000")
    # Direct, sessionless reads exercise the provider-neutral transport.
    admission = runner.begin_review_run(branch="feature", round_id="context-round", provider="native")
    assert admission["status"] == "success", admission
    bundle = runner.create_review_bundle(branch="feature")
    assert bundle["status"] == "success", bundle
    return root, admission, bundle


def request(entry, resource="manifest", offset=0):
    """Use only the opaque identifiers supplied by the prompt builder."""
    return {"type": "context_request", "context_id": entry["context_transport"]["context_id"],
            "resource_id": resource, "offset": offset}


def fetch(entry, reviewer, resource="manifest", chunk_bytes=65536):
    """Reassemble exact UTF-8 bytes using the protocol's offsets and digests."""
    chunks = []
    offset = 0
    while True:
        result = runner.serve_review_context(reviewer, json.dumps(request(entry, resource, offset)),
                                             "context-round", branch="feature", chunk_bytes=chunk_bytes)
        assert result["status"] == "context_response", result
        assert len(json.dumps(result, ensure_ascii=True).encode()) + 1 <= runner.REVIEW_PROMPT_MAX_BYTES
        raw = result["content"].encode("utf-8")
        assert hashlib.sha256(raw).hexdigest() == result["chunk_sha256"]
        assert result["offset"] == offset
        assert result["next_offset"] == offset + len(raw)
        chunks.append(raw)
        if result["eof"]:
            combined = b"".join(chunks)
            assert len(combined) == result["total_bytes"]
            assert hashlib.sha256(combined).hexdigest() == result["sha256"]
            return combined.decode("utf-8")
        assert result["next_offset"] > offset
        offset = result["next_offset"]


def test_undecodable_git_filename_roundtrips_through_context(tmp_path, monkeypatch):
    """A deleted Git path can contain bytes that the current filesystem cannot create."""
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    Path(".gitignore").write_text(".map/\n")
    git(tmp_path, "add", ".gitignore")
    raw_name = b"deleted-\xff.py"
    name = os.fsdecode(raw_name)
    oid = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"value = 1\n",
                         capture_output=True, check=True).stdout.decode().strip()
    git(tmp_path, "update-index", "--add", "--cacheinfo", f"100644,{oid},{name}")
    git(tmp_path, "commit", "-qm", "base with byte filename")
    git(tmp_path, "checkout", "-qb", "feature")
    assert runner.begin_review_run(branch="feature", round_id="context-round", provider="native")["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    built = runner.build_review_prompts(branch="feature")
    assert built["status"] == "success", built
    entry = built["prompts"]["monitor"]
    manifest = json.loads(fetch(entry, "monitor"))
    inventory = json.loads(fetch(entry, "monitor", "inventory"))
    assert name in inventory["snapshot"]["required_files"]
    resource = next(key for key, item in manifest["resources"].items() if item.get("path") == name)
    source = json.loads(fetch(entry, "monitor", resource))
    assert os.fsencode(source["path"]) == raw_name
    assert source["base_content"] == "value = 1\n"
    assert source["current_content"] == ""


def test_aggregate_context_roundtrip_preserves_prompt_inventory_and_all_sources(repo, monkeypatch):
    """The full pre-transport prompt and admitted source evidence survive without clipping."""
    root, admission, bundle = repo
    assert Path(bundle["bundle_path_md"]).stat().st_size > runner.REVIEW_PROMPT_MAX_BYTES
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_prepare_review_context", lambda *_args, **_kwargs: {"status": "success"})
        patch.setattr(runner, "_review_prompt_size_error", lambda *_args: None)
        original = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]["prompt"]
    result = runner.build_review_prompts(branch="feature")
    assert result["status"] == "success", result
    assert all(len(entry["prompt"].encode()) < 30_000 for entry in result["prompts"].values())
    entry = result["prompts"]["monitor"]
    assert entry["truncated"] is False and entry["clipped_sections"] == []
    manifest = json.loads(fetch(entry, "monitor"))
    assert fetch(entry, "monitor", "prompt") == original
    inventory = json.loads(fetch(entry, "monitor", "inventory"))
    assert inventory["snapshot"]["required_files"] == admission["required_files"]
    target = admission["target"]
    inventoried = inventory["snapshot"]["target"]
    # Every identity field survives; bulky policy text, risk detail and path lists are replaced by hashes and counts.
    heavy = {"context_files", "required_files", "trusted_policy", "shadow_risk"}
    assert {key: value for key, value in inventoried.items() if key in target and key not in heavy} == {
        key: value for key, value in target.items() if key not in heavy}
    assert inventoried["context_files_count"] == len(target["context_files"])
    assert inventoried["required_files_count"] == len(target["required_files"])
    assert "context_files_sha256" in inventoried
    assert inventoried["trusted_policy"]["hash"] == target["trusted_policy"]["hash"]
    assert all("content" not in item for item in inventoried["trusted_policy"]["files"])
    assert inventoried["shadow_risk"]["tier"] == target["shadow_risk"]["tier"]
    assert inventoried["shadow_risk"]["reasons_count"] == len(target["shadow_risk"]["reasons"])
    assert inventory["attribution"]["base"] == git(root, "rev-parse", "main")
    source_resources = {key: value for key, value in manifest["resources"].items() if key.startswith("source_") and value.get("required", True)}
    assert len(source_resources) == 36
    for key, metadata in source_resources.items():
        source = json.loads(fetch(entry, "monitor", key))
        assert source["base_content"] == SOURCE
        assert source["current_content"] == (root / source["path"]).read_text()
        assert source["line_mapping"]
        assert hashlib.sha256(source["base_content"].encode()).hexdigest() == metadata["base_sha256"]
        assert hashlib.sha256(source["current_content"].encode()).hexdigest() == metadata["current_sha256"]
    ledger = json.loads((root / ".map/feature/review-verdict-ledger.json").read_text())
    assert ledger["convergence"]["rounds"][-1]["capability"]["status"] == "unverified"
    assert not ledger.get("code_approval", {}).get("approved", False)


@pytest.mark.parametrize("builder,reviewer", [("build_review_prompts", "monitor"),
    ("build_role_review_prompts", "maintainer"), ("build_adversarial_review_prompts", "blind")])
def test_all_builders_deliver_large_unicode_diff_without_message_overflow(repo, monkeypatch, builder, reviewer):
    """UTF-8 and JSON escaping count toward the unchanged per-message cap."""
    del repo
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "100000000")
    diff = "diff --git a/x b/x\n+" + ('🙂\\"\x00\n' * 80_000) + "END_OF_DIFF"
    result = getattr(runner, builder)(branch="feature", git_diff_text=diff)
    assert result["status"] == "success", result
    entry = result["prompts"][reviewer]
    original = fetch(entry, reviewer, "diff")
    assert len(original.encode()) > runner.REVIEW_PROMPT_MAX_BYTES
    assert diff in original
    assert "END_OF_DIFF" in original
    assert "END_OF_DIFF" not in fetch(entry, reviewer, "prompt")
    assert len(entry["prompt"].encode()) < 30_000


def test_role_access_and_peer_independence_survive_transport(repo):
    """Blind cannot fetch repository inventory or another role's context; edge cannot see spec."""
    root, _, _ = repo
    (root / ".map/feature/review-agent-maintainer.json").write_text('{"private_peer":"PEER_SECRET"}')
    result = runner.build_adversarial_review_prompts(branch="feature", spec_text="SPEC_SECRET")
    prompts = result["prompts"]
    blind = json.loads(fetch(prompts["blind"], "blind"))
    assert set(blind["resources"]) == {"prompt", "diff"}
    assert "SPEC_SECRET" not in fetch(prompts["blind"], "blind", "prompt")
    assert "SPEC_SECRET" not in fetch(prompts["edge_case"], "edge_case", "prompt")
    assert "SPEC_SECRET" in fetch(prompts["acceptance"], "acceptance", "prompt")
    for entry, resource in [(prompts["blind"], "inventory"), (prompts["acceptance"], "prompt")]:
        denied = runner.serve_review_context("blind", json.dumps(request(entry, resource)),
                                             "context-round", branch="feature")
        assert denied["status"] == "error"
        assert "SPEC_SECRET" not in json.dumps(denied)
    for role in ("blind", "edge_case", "acceptance"):
        assert "PEER_SECRET" not in fetch(prompts[role], role, "prompt")


@pytest.mark.parametrize("resource", ["manifest", "prompt", "source_000000"])
def test_tampered_or_symlinked_resource_is_never_delivered(repo, resource):
    """Content hashes and path ownership are checked before emitting source text."""
    root, _, _ = repo
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    context_id = entry["context_transport"]["context_id"]
    manifest = json.loads(fetch(entry, "monitor"))
    digest = context_id if resource == "manifest" else manifest["resources"][resource]["sha256"]
    path = root / ".map/feature/review-context-objects" / digest
    original = path.read_bytes()
    path.write_bytes(b"TAMPERED_SECRET")
    result = runner.serve_review_context("monitor", json.dumps(request(entry, resource)),
                                         "context-round", branch="feature")
    assert result["status"] == "error" and "TAMPERED_SECRET" not in json.dumps(result)
    path.unlink()
    outside = root.parent / "outside"
    outside.write_bytes(original)
    path.symlink_to(outside)
    result = runner.serve_review_context("monitor", json.dumps(request(entry, resource)),
                                         "context-round", branch="feature")
    assert result["status"] == "error"


@pytest.mark.parametrize("mutation", ["round", "source", "bundle", "policy"])
def test_stale_context_is_rejected(repo, mutation):
    """A request cannot cross an admission or silently read a changed source snapshot."""
    root, _, _ = repo
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    round_id = "context-round"
    if mutation == "round":
        round_id = "other-round"
    elif mutation == "source":
        (root / "source_000.py").write_text("changed after admission\n")
    elif mutation == "bundle":
        ledger = json.loads((root / ".map/feature/review-verdict-ledger.json").read_text())
        artifact = ledger["convergence"]["rounds"][-1]["bundle_receipt"]["artifact"]
        (root / ".map/feature" / artifact).write_text("{}")
    else:
        (root / ".map/config.yaml").write_text("minimality: strict\n")
    result = runner.serve_review_context("monitor", json.dumps(request(entry)), round_id, branch="feature")
    assert result["status"] == "error", result


@pytest.mark.parametrize("field,value", [("offset", -1), ("offset", True), ("offset", 10**12),
    ("offset", "0"), ("resource_id", "../../secret"), ("context_id", "../secret"), ("extra", 1)])
def test_invalid_request_fails_closed(repo, field, value):
    """No caller-controlled path or ambiguous offset reaches the object store."""
    del repo
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    payload = request(entry)
    payload[field] = value
    result = runner.serve_review_context("monitor", json.dumps(payload), "context-round", branch="feature")
    assert result["status"] == "error", result


def test_intermediate_request_is_not_captured_or_counted_as_final_review(repo):
    """Context delivery leaves ledger/capture state intact; existing final validation still applies."""
    root, _, _ = repo
    assert runner.capture_review_output("monitor", json.dumps(with_paraphrase({"verdict": "approved", "issues": []})),
                                        "context-round", branch="feature")["status"] == "success"
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    directory = root / ".map/feature"
    before = {name: (directory / name).read_bytes() for name in ("review-verdict-ledger.json", "review-agent-monitor.json")}
    payload = json.dumps(request(entry))
    assert runner.serve_review_context("monitor", payload, "context-round", branch="feature")["status"] == "context_response"
    assert runner.capture_review_output("monitor", payload, "context-round", branch="feature")["status"] == "error"
    assert {name: (directory / name).read_bytes() for name in before} == before
    for final in ('{"verdict":"approved","issues":[]}', "malformed JSON", "Lean already. Ship."):
        assert runner.serve_review_context("monitor", final, "context-round", branch="feature") == {"status": "not_context_request"}


def test_mid_codepoint_offset_is_rejected(repo):
    """UTF-8 offsets cannot start inside a multi-byte character."""
    del repo
    entry = runner.build_review_prompts(branch="feature", review_preferences="🙂")["prompts"]["monitor"]
    original = fetch(entry, "monitor", "prompt").encode()
    offset = original.index("🙂".encode()) + 1
    result = runner.serve_review_context("monitor", json.dumps(request(entry, "prompt", offset)),
                                         "context-round", branch="feature")
    assert result["status"] == "error"


def test_parent_chunk_override_cannot_exceed_the_transport_limit(repo):
    """Output capture tuning cannot raise the cap or stop UTF-8 progress."""
    del repo
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    for chunk_bytes in (0, 3, True, "1024", 65537):
        result = runner.serve_review_context("monitor", json.dumps(request(entry)),
                                             "context-round", branch="feature", chunk_bytes=chunk_bytes)
        assert result["status"] == "error", result


def test_manifest_itself_is_chunkable_and_abandoned_context_is_unavailable(repo):
    """A large inventory uses the same protocol and cannot outlive its admission."""
    del repo
    entry = runner.build_review_prompts(branch="feature")["prompts"]["monitor"]
    manifest = json.loads(fetch(entry, "monitor", chunk_bytes=2048))
    assert len(manifest["resources"]) == 39
    assert sum(item.get("required", True) for item in manifest["resources"].values()) == 39
    abandoned = runner.abandon_review_round("context-round", reason="source changed", branch="feature")
    assert abandoned["status"] == "success", abandoned
    result = runner.serve_review_context("monitor", json.dumps(request(entry)), "context-round", branch="feature")
    assert result["status"] == "error"


@pytest.mark.parametrize("builder,role,field", [
    ("build_review_prompts", "monitor", "review_bundle_text"),
    ("build_role_review_prompts", "maintainer", "repo_context_text"),
    ("build_adversarial_review_prompts", "acceptance", "spec_text"),
])
@pytest.mark.parametrize("large", [False, True])
def test_source_free_start(repository, monkeypatch, builder, role, field, large):
    """Only a verified followup receives the original project-bearing role prompt."""
    marker = "PRIVATE_PROJECT_MARKER"
    text = marker + ("x" * runner.REVIEW_CONTEXT_INLINE_BYTES if large else "")
    # Bundled role rubrics can exceed the normal cutoff even with a tiny review.
    # Exercise both sides for every builder, retaining the real cutoff for acceptance.
    if not large and role != "acceptance":
        monkeypatch.setattr(runner, "REVIEW_CONTEXT_INLINE_BYTES", 256 * 1024)
    admission = runner.begin_review_run(branch="feature", round_id="delivery-round", provider="codex")
    assert admission["status"] == "success"
    assert runner.create_review_bundle(branch="feature")["status"] == "success"
    result = getattr(runner, builder)(branch="feature", **{field: text})
    assert result["status"] == "success", result
    entry = result["prompts"][role]
    original_size = entry["context_transport"]["original_prompt_bytes"]
    assert (original_size > runner.REVIEW_CONTEXT_INLINE_BYTES) == large
    leaked = marker in json.dumps(result["prompts"])
    assert not leaked
    assert "code.py" not in entry["prompt"]
    assert entry["context_transport"]["context_id"] in entry["prompt"]
    state = bind(entry, role)
    assert state["isolation"]["status"] == "verified"
    row = delivery_round()
    assert row["context_manifests"][state["context_id"]]["prompt_inline"] is False
    assert row["context_sessions"][state["session_id"]]["offsets"].get("prompt", 0) == 0
    content = b""
    while len(content) < original_size:
        chunk = serve(state, "prompt", offset=len(content))
        assert chunk["type"] == "context_chunk" and chunk["content"]
        content += chunk["content"].encode()
        state = acknowledge(state, chunk)
        assert state["status"] == "context_pending"
    assert text in content.decode()
    assert len(content) == original_size


def test_codex_renewal_invalidates_a_rejected_final_response(repository, monkeypatch):
    from tests.test_review_context_delivery import deliver_all, prepare
    from tests.test_review_native_readers import _monitor_reply

    entry = prepare()["monitor"]
    ready = deliver_all(bind(entry))

    def submit(reply):
        assert not runner.detect_truncated_agent_output(reply, agent_kind="review-monitor")["truncated"]
        return runner.capture_review_output("monitor", reply, "delivery-round", branch="feature")

    old = _monitor_reply(ready)
    with monkeypatch.context() as lost:
        lost.setattr(runner, "_codex_host_observations", lambda *_: None)
        assert submit(old)["status"] == "error"
    renewed = runner.bind_review_context("monitor", ready["context_id"], ready["agent_id"],
                                         "delivery-round", branch="feature")
    assert renewed["session_id"] == ready["session_id"]
    assert renewed["status"] == "context_ready" and not renewed["remaining"]
    assert submit(old)["status"] == "error"
    assert renewed["finalization_token"] != ready["finalization_token"]
    assert submit(_monitor_reply(renewed))["status"] == "success"


def test_codex_admission_cannot_fall_back_to_raw_prompt_without_bundle(repository):
    admitted = runner.begin_review_run(branch="feature", round_id="delivery-round", provider="codex")
    assert admitted["status"] == "success"
    result = runner.build_review_prompts(branch="feature", review_bundle_text="PRIVATE_PROJECT_MARKER")
    assert result["status"] == "error"
    assert "PRIVATE_PROJECT_MARKER" not in json.dumps(result)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_fresh_install_routes_intermediate_context_before_final_validation(seed, tmp_path, monkeypatch, provider):
    """Installed CLI and provider instructions preserve same-agent continuation and final gating."""
    root = tmp_path / provider
    shutil.copytree(seed, root)
    monkeypatch.chdir(root)
    monkeypatch.setenv("MAP_REVIEW_CONTEXT_BUDGET_BYTES", "100000000")
    installed = CliRunner().invoke(app, ["init", ".", "--force", "--no-git", "--mcp", "none", "--provider", provider])
    assert installed.exit_code == 0, installed.output
    git(root, "add", ".")
    git(root, "commit", "-qm", "install provider")
    script = root / ".map/scripts/map_step_runner.py"

    def invoke(*args, payload=None, expected_exit=0):
        """Run the actual installed entry point, including stdin protocol parsing."""
        completed = subprocess.run([sys.executable, str(script), *args], input=payload,
                                   text=True, capture_output=True, timeout=60, check=False)
        assert completed.returncode == expected_exit, completed.stdout + completed.stderr
        return json.loads(completed.stdout)

    assert invoke("begin_review_run", "--provider", provider, "--round-id", "installed-round")["status"] == "success"
    assert invoke("create_review_bundle")["status"] == "success"
    built = invoke("build_review_prompts")
    assert built["status"] == "success", built
    entry = built["prompts"]["monitor"]
    assert len(entry["prompt"].encode()) < 30_000
    binding = invoke("bind_review_context", "--reviewer", "monitor", "--agent-id", "installed-native-agent",
                     "--context-id", entry["context_transport"]["context_id"], "--round-id", "installed-round")
    assert binding["status"] == "context_pending"
    response = invoke("serve_review_context", "--reviewer", "monitor", "--round-id", "installed-round",
                      "--delivery", "chunk", "--chunk-bytes", "1024",
                      "--session-id", binding["session_id"], "--agent-id", "installed-native-agent",
                      payload=json.dumps(request(entry)), expected_exit=1 if provider == "codex" else 0)
    if provider == "codex":
        assert binding["isolation"]["status"] == "unsupported"
        assert response["status"] == "error"
        assert "content" not in response and "path" not in response
    else:
        assert response["status"] == "context_response"
        assert len(response["content"].encode()) <= 1024
        assert len(json.dumps(response).encode()) < 10_000
        assert response["context_id"] == entry["context_transport"]["context_id"]
        acknowledged = invoke("ack_review_context", "--session-id", binding["session_id"],
                              "--agent-id", "installed-native-agent", "--round-id", "installed-round",
                              payload=json.dumps(response))
        assert acknowledged["status"] == "context_pending"
        assert invoke("review_context_status", "--session-id", binding["session_id"],
                      "--round-id", "installed-round") == acknowledged
    assert invoke("serve_review_context", "--reviewer", "monitor", "--round-id", "installed-round",
                  payload='{"verdict":"approved","issues":[]}') == {"status": "not_context_request"}
    skill = root / (".claude/skills/map-review/SKILL.md" if provider == "claude" else ".agents/skills/map-review/SKILL.md")
    instructions = skill.read_text()
    if provider == "claude":
        assert instructions.index("### Step A.2a:") < instructions.index("### Step A.2b:")
        assert "serve_review_context" in instructions
    else:
        assert 'spawn_agent(agent_type="review-reader"' in instructions
        assert "capture_review_output" in instructions
    continuation = "Task(resume=<same agent_id>" if provider == "claude" else "followup_task(target=<same agent_id>"
    assert continuation in (skill.parent / "review-reference.md").read_text()
