"""Check a controlled disposable install. Native host provenance requires separate evidence."""

import subprocess
from contextlib import chdir
from pathlib import Path

from mapify_cli import __version__
from mapify_cli.delivery.managed_file_copier import compute_hash, extract_metadata
from tests.load_tolerance import LOAD_DEADLINE
from tests.test_review_trusted_policy import runner

CODEX_VERSION = "0.177.4"
ROOT = Path(__file__).resolve().parents[1]


def _check_install() -> None:
    """Reject an older build with the same version, including changed provider instructions."""
    for relative in (
        ".map/scripts/map_step_runner.py",
        ".codex/agents/review-reader.toml",
        ".agents/skills/map-review/SKILL.md",
        ".agents/skills/map-review/review-reference.md",
        ".agents/skills/map-review/adversarial-reference.md",
    ):
        path = Path(relative)
        if path.is_symlink() or not path.is_file():
            raise ValueError
        expected = (ROOT / path).read_text(encoding="utf-8")
        metadata, body = extract_metadata(path.read_text(encoding="utf-8"), path.suffix)
        if not metadata or metadata.get("template_hash") != compute_hash(expected):
            raise ValueError
        if path.suffix in {".md", ".toml"}:
            marker = "<!-- map:{} -->\n" if path.suffix == ".md" else "# map:{}\n"
            body = body.replace(marker.format("start"), "", 1).replace(marker.format("end"), "", 1)
        if body != expected:
            raise ValueError


def _collection() -> dict[str, str | int]:
    status = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True, check=True, timeout=LOAD_DEADLINE,
    )
    if status.stdout or runner._codex_map_version() != __version__:
        raise ValueError
    _check_install()

    directory = runner._review_branch_dir()
    ledger = runner._read_review_ledger(directory)
    row = runner._review_admitted_row()
    binding = row["binding"]
    roles = runner.ADVERSARIAL_REVIEWERS
    expected = {f"default:{role}" for role in roles}
    if (
        row != ledger["convergence"]["rounds"][-1]
        or not row.get("completed_at")
        or row.get("shards")
        or binding["provider"] != "codex"
        or binding["review_mode"] != "adversarial"
        or binding["scheduled_reviewers"] != list(roles)
        or len(expected) != 5
        or set(row["context_active"]) != expected
        or set(row["receipts"]) != expected | {"default:adversarial"}
        or len(list(runner._review_report_receipts(row))) != 6
        or not row["required_files"]
        or not row["target"]["reusable"]
        or row["target"]["head"] == row["target"]["base"]
        or row["target"]["head"] != runner._review_git("rev-parse", "HEAD").strip()
        or not runner._review_binding_current(row)
    ):
        raise ValueError

    agents = set()
    for session_id in row["context_active"].values():
        session = runner._review_delivery_session(row, session_id)
        proof = session["isolation"]
        if (
            not runner._codex_proof_valid(row, session_id)
            or proof["map_version"] != __version__
            or proof["codex_version"] != CODEX_VERSION
            or not session["agent_id"]
        ):
            raise ValueError
        agents.add(session["agent_id"])

    # Reopen the aggregate and every hash-bound report, including delivery witnesses.
    completeness = runner._review_completeness(row, directory)
    if (len(agents) != 5 or completeness["status"] != "COMPLETE"
            or row["completeness"] != completeness or ledger["completeness"] != completeness):
        raise ValueError

    findings = [item for item in ledger["findings_registry"] if item["status"] in runner._VERDICT_INPUT_STATUSES]
    verdict, _ = runner._apply_verdict_table(findings)
    if not (row["verdict"] == ledger["computed_verdict"] == ledger["findings_verdict"] == verdict):
        raise ValueError
    return {
        "reviewer_count": len(agents), "computed_verdict": verdict, "completeness": "COMPLETE",
        "map_version": __version__, "codex_version": CODEX_VERSION,
    }


def verify_collection(project: Path) -> dict[str, str | int]:
    """Return bounded release metadata without running the candidate's scripts."""
    try:
        with chdir(project):
            return _collection()
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError, subprocess.SubprocessError):
        raise ValueError("Invalid Codex release collection") from None
