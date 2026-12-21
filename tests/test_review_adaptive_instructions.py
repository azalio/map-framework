"""Verify the delivery contract at the point where a review parent reads it."""

import re
from pathlib import Path

from tests.test_review_reader_capabilities import installed_reader as _installed_reader

installed_reader = _installed_reader
ROOT = Path(__file__).resolve().parents[1]
FLAG = "MAP_CODEX_REVIEW_ADAPTIVE_CHUNKS=1"
OPTION = "--adaptive-chunks"


def delivery_loop(reference):
    section = reference.split("### Parent-served context loop", 1)[1].split("\n### ", 1)[0]
    return " ".join(section.replace("`", "").split())


def test_installed_guidance(installed_reader):
    root, provider = installed_reader
    directory = ".agents" if provider == "codex" else ".claude"
    path = Path(directory) / "skills/map-review/review-reference.md"
    installed = (root / path).read_text()
    if provider == "claude":
        assert OPTION not in installed and FLAG not in installed
        assert "--delivery file" in installed
        return
    instructions = delivery_loop(installed)
    assert OPTION in instructions and FLAG in instructions
    assert instructions == delivery_loop((ROOT / path).read_text())


def test_capacity_gate():
    loop = delivery_loop((ROOT / ".agents/skills/map-review/review-reference.md").read_text())
    assert "MAP_REVIEW_HOST=codex" in loop and FLAG in loop and OPTION in loop
    assert re.search(r"65,?536[ -]tokens?", loop)
    assert re.search(r"50 KiB|51,?200 bytes", loop)
    assert re.search(r"32 KiB|32,?768", loop)
    assert "verbatim" in loop
    assert "--chunk-bytes 8192" in loop and "1024" in loop and "10000" in loop
    assert not re.search(r"--adaptive-chunks\s+--chunk-bytes 8192|--chunk-bytes 8192\s+--adaptive-chunks", loop)


def test_recovery_guidance():
    loop = delivery_loop((ROOT / ".agents/skills/map-review/review-reference.md").read_text())
    assert loop.index("review_context_status") < loop.index("pending_chunk") < loop.index("followup_task(")
    assert "same agent" in loop and "truncated" in loop
    recovery = loop.split("pending_chunk", 1)[1].split("For an agent's context_request", 1)[0]
    assert re.search(r"Only .{0,60}--adaptive-chunks.{0,80}ack_review_context alone", recovery)
    assert re.search(r"fixed chunks.{0,80}MAP_REVIEW_HOST=native.{0,50}replay", recovery, re.IGNORECASE)
    assert re.search(r"host.{0,60}accept|confirm.{0,60}followup", loop, re.IGNORECASE)
    assert re.search(r"exact.{0,40}JSON", loop)
    assert re.search(r"(ack_review_context|\bACK\b) (alone|only|itself|without)|only (the )?(ack_review_context|ACK)\b", loop, re.IGNORECASE)
    assert re.search(r"(uncertain|unknown|unconfirmed|unsure).{0,140}(replay|resend|re-send)", loop, re.IGNORECASE)
    assert "Crash after acceptance but before ACK: replay the same pending file or chunk" not in loop


def test_public_opt_in():
    for path in ("README.md", "docs/USAGE.md", "docs/ARCHITECTURE.md"):
        text = (ROOT / path).read_text()
        assert FLAG in text, path
        if path != "README.md":
            assert OPTION in text, path
