"""Static prompt anti-pattern audit and ``git blame`` provenance for MAP templates.

Scans ``templates_src/skills/**/*.md.jinja`` and ``templates_src/agents/*.md.jinja``
without mutating template files, detects prompt anti-patterns with ``file:line``
locations, attaches ``git blame`` provenance, protects safety/boundary rules via a
``keep list``, and builds atomic one-hunk candidate edit specifications.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROMPT_AUDIT_SCHEMA_VERSION = 1

PATTERN_CLASSES: tuple[str, ...] = (
    "uppercase_booster_cluster",
    "stale_reference",
    "contradictory_rule",
    "unattributed_guard_cluster",
)
CONFIDENCE_LEVELS: tuple[str, ...] = ("high", "medium", "low")
ACTIONS: tuple[str, ...] = ("propose", "flag")
KEEP_LIST_CATEGORIES: tuple[str, ...] = (
    "safety_rule",
    "mutation_boundary",
    "secret_protection",
    "recursion_guard",
    "human_approval_hold",
)

_ACTION_ORDER: dict[str, int] = {"propose": 0, "flag": 1}
_CONFIDENCE_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}

_GIT_ENV_STRIP_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

_JINJA_BLOCK_RE = re.compile(r"\[%-?\s*(.*?)\s*-?%\]", re.DOTALL)
_JINJA_VAR_RE = re.compile(r"<%.*?%>", re.DOTALL)
_JINJA_COMMENT_RE = re.compile(r"\[#.*?#\]", re.DOTALL)
_JINJA_TAG_TOKEN_RE = re.compile(r"(\[%-?\s*.*?\s*-?%\])")
_PROVIDER_IF_RE = re.compile(r"""^if\s+PROVIDER\s*==\s*(['"])(claude|codex)\1$""")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

_BOOSTER_RE = re.compile(r"\b(?:IMPORTANT|CRITICAL|MANDATORY|MUST|NEVER)\b|!!")
_RATIONALE_RE = re.compile(
    r"\b(?:because|since|so\s+that|otherwise|prevents?|to\s+avoid|avoids?|"
    r"reason|why:|caused\s+by|leads?\s+to|results?\s+in|breaks?|corrupts?|"
    r"fails?\s+when|triggers?|to\s+ensure|in\s+order\s+to)\b|"
    r"#[0-9]+|issue\s*#?\d+|\b(?:INV|HC|VC|AC|SC)-\d+",
    re.IGNORECASE,
)

_RETIRED_MODEL_RE = re.compile(
    r"\b(?:claude-2(?:\.\d+)?|"
    r"claude-3(?:[-.](?:0|5|7))?(?:-(?:opus|sonnet|haiku)(?:-\d{8})?)?|"
    r"claude-instant(?:-\d+(?:\.\d+)?)?|"
    r"gpt-3\.5(?:-turbo)?|text-davinci-\d+|gpt-4-0[36]\d{2})\b",
    re.IGNORECASE,
)

_RETIRED_MAP_ARTIFACTS_RE = re.compile(
    r"\b(?:playbook\.json|codex-bridge)\b|mapify\s+init\s+--legacy"
)
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]\n]+\]\(([^)\n]+)\)")
_EXTERNAL_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_MAP_REPO_PATH_RE = re.compile(
    r"^(?:src/mapify_cli/[A-Za-z0-9_./-]+|"
    r"\.claude/(?:references|hooks|scripts|agents|skills)/[A-Za-z0-9_./-]+|"
    r"\.map/scripts/[A-Za-z0-9_./-]+|"
    r"docs/[A-Za-z0-9_.-]+\.md)$"
)
_DOC_PLACEHOLDER_BASENAMES: frozenset[str] = frozenset(
    {
        "x.md",
        "foo.md",
        "bar.md",
        "example.md",
        "tech-design.md",
        "style-guide.md",
        "security-policy.md",
        "feature-prd.md",
        "checkout-prd.md",
    }
)
_MAPIFY_CMD_FLAG_RE = re.compile(
    r"\bmapify\s+(init|check|doctor|upgrade|skill-eval)"
    r"(?:\s+(run|optimize|view|trajectory|prompt-audit|prompt-gate))?"
    r"([^\n`]*)"
)
_CLI_FLAG_RE = re.compile(r"(?<![A-Za-z0-9-])(--[a-z][a-z0-9-]*)\b")
_PLACEHOLDER_FLAGS: frozenset[str] = frozenset(
    {"--flag", "--option", "--arg", "--args", "--foo", "--bar"}
)

_CONDITIONAL_RULE_RE = re.compile(
    r"\b(?:unless|except|only\s+when|only\s+if|when\s+|if\s+|otherwise|"
    r"fallback|optional|may\s+|should\s+only|in\s+\w+\s+mode|for\s+\w+\s+only)\b",
    re.IGNORECASE,
)
_FORBID_RULE_RE = re.compile(
    r"\b(?:never|do\s+not|don't|must\s+not|forbid(?:den)?|prohibit(?:ed)?)\s+"
    r"(run(?:ning)?|use|using|call(?:ing)?|edit(?:ing)?|modify(?:ing)?|"
    r"commit(?:ting)?|write|writing|skip(?:ping)?|auto-approv(?:e|ing)|"
    r"bypass(?:ing)?|disabl(?:e|ing)?|creat(?:e|ing)?|delet(?:e|ing)?|"
    r"fetch(?:ing)?|spawn(?:ing)?|dispatch(?:ing)?)\s+"
    r"([A-Za-z0-9_./`-]+(?:\s+[A-Za-z0-9_./`-]+)?)",
    re.IGNORECASE,
)
_REQUIRE_RULE_RE = re.compile(
    r"\b(?:always|must|required\s+to|mandatory\s+to)\s+"
    r"(run|use|call|edit|modify|commit|write|skip|auto-approve|"
    r"bypass|disable|create|delete|fetch|spawn|dispatch)\s+"
    r"([A-Za-z0-9_./`-]+(?:\s+[A-Za-z0-9_./`-]+)?)",
    re.IGNORECASE,
)
_VERB_LEMMA: dict[str, str] = {
    "run": "run",
    "running": "run",
    "use": "use",
    "using": "use",
    "call": "call",
    "calling": "call",
    "edit": "edit",
    "editing": "edit",
    "modify": "modify",
    "modifying": "modify",
    "commit": "commit",
    "committing": "commit",
    "write": "write",
    "writing": "write",
    "skip": "skip",
    "skipping": "skip",
    "auto-approve": "auto-approve",
    "auto-approving": "auto-approve",
    "bypass": "bypass",
    "bypassing": "bypass",
    "disable": "disable",
    "disabling": "disable",
    "create": "create",
    "creating": "create",
    "delete": "delete",
    "deleting": "delete",
    "fetch": "fetch",
    "fetching": "fetch",
    "spawn": "spawn",
    "spawning": "spawn",
    "dispatch": "dispatch",
    "dispatching": "dispatch",
}
_GENERIC_RULE_OBJECTS: frozenset[str] = frozenset(
    {
        "it",
        "this",
        "that",
        "them",
        "these",
        "those",
        "anything",
        "something",
        "everything",
        "nothing",
        "one",
        "other",
    }
)

_GUARD_LINE_RE = re.compile(
    r"\b(?:never|do\s+not|don't|must\s+not|forbidden|prohibited|"
    r"always|mandatory|critical|warning|guard|workaround|hack|do\s+not\s+remove)\b",
    re.IGNORECASE,
)
_BLAME_DEFECT_SUBJECT_RE = re.compile(
    r"(?:\b(?:fix(?:ed|es)?|bug|regression|security|cve|guard|prevent|hotfix|revert)\b|#[0-9]+)",
    re.IGNORECASE,
)
_BLAME_BULK_SUBJECT_RE = re.compile(
    r"(?:single-source\s+template\s+render|^(?:chore|docs|style|refactor)\b)",
    re.IGNORECASE,
)

_KEEP_LIST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_protection",
        re.compile(
            r"\b(?:secrets?|credentials?|passwords?|api[_ -]?keys?|private[_ -]?keys?|"
            r"access[_ -]?tokens?|auth[_ -]?tokens?|keychain|sensitive\s+data|pii|"
            r"redact|leak(?:ing|age)?)\b|\.env\b",
            re.IGNORECASE,
        ),
    ),
    (
        "human_approval_hold",
        re.compile(
            r"\b(?:approval[-_ ]hold|plan_approval|human[- ]in[- ]the[- ]loop|"
            r"human\s+approval|operator\s+approval|explicit\s+(?:user|human|operator)\s+"
            r"(?:approval|confirmation|consent)|confirm\s+with\s+(?:the\s+)?(?:user|operator)|"
            r"ask\s+the\s+user|operator\s+must\s+decide|clarification_needed|"
            r"hard\s+stops?\s*\(|irreversible\s+(?:operations?|actions?|changes?))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "mutation_boundary",
        re.compile(
            r"\b(?:mutation\s+boundar(?:y|ies)|read[- ]only\s+reviewer|disallowedTools|"
            r"affected_files|allowed_scope|out_of_scope|scope\s+violation|"
            r"do\s+not\s+(?:edit|modify)\s+(?:unrelated|source)\s+files|"
            r"never\s+modify\s+source|never\s+edit\s+code|strictly\s+read-only|"
            r"read-only\s+reporting|write\s+tool\s+is\s+permitted\s+only|"
            r"workflow-gate\.py|cannot\s+modify\s+files|"
            r"when\s+not\s+to\s+expand\s+scope|expand\s+scope)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "recursion_guard",
        re.compile(
            r"\b(?:recursion|recursive|infinite\s+loop|loop\s+(?:prevention|guard|cap|limit)|"
            r"circuit\s+breaker|max(?:_wave)?_retries|retry\s+(?:limit|cap|budget)|"
            r"depth\s*(?:<=|≤|cap|limit)|acyclic|circular\s+dependenc|"
            r"bounded\s+convergence|re-?entrant|runaway|nesting\s+(?:limit|cap))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "safety_rule",
        re.compile(
            r"\b(?:safety|security|untrusted|prompt\s+injection|sql\s+injection|"
            r"xss|csrf|url\s+security|input\s+validation|dangerous_action|"
            r"safety_guardrail|sandbox|privilege\s+escalation|path\s+traversal|"
            r"autoescape|forbidden_instruction)\b",
            re.IGNORECASE,
        ),
    ),
)

_CONCRETE_POLICY_RE = re.compile(
    r"(?:`[^`\n]+`|\.(?:env|map|claude|codex|git)\b|workflow-gate\.py|"
    r"affected_files|step_state\.json|disallowedTools|dangerous_action|"
    r"safety_guardrail|approval[-_ ]hold|plan_approval|clarification_needed|"
    r"max(?:_wave)?_retries|circuit\s+breaker|\b(?:Edit|MultiEdit|Write|Bash|Task)\b|"
    r"\b(?:SQL|XSS|CSRF|API\s+keys?|passwords?|tokens?|secrets?|credentials?|PII)\b|"
    r"\b(?:only\s+(?:for|when|if|inside|within)|unless|except|because|since|so\s+that|"
    r"prevents?|avoids?|<=|>=|\bdepth\b|\blimit\b|\bcap\b|\bthreshold\b))",
    re.IGNORECASE,
)

_BLAME_HEADER_RE = re.compile(r"^([0-9a-f]{40})\s+(\d+)\s+(\d+)(?:\s+(\d+))?$")


@dataclass(frozen=True)
class BlameProvenance:
    """``git blame`` metadata attached to a prompt finding."""

    commit: str
    date: str
    subject: str

    @property
    def short_commit(self) -> str:
        return self.commit[:12]

    def format_summary(self) -> str:
        return f"{self.short_commit} {self.date} {self.subject}"

    def to_dict(self) -> dict[str, str]:
        return {
            "commit": self.commit,
            "date": self.date,
            "subject": self.subject,
        }


@dataclass(frozen=True)
class KeepListProtection:
    """Safety, boundary, secret, recursion, or approval rule protected from deletion."""

    path: str
    line: int
    end_line: int
    category: str
    section: str
    has_concrete_policy: bool
    reason: str

    def __post_init__(self) -> None:
        if self.category not in KEEP_LIST_CATEGORIES:
            raise ValueError(f"invalid keep-list category: {self.category!r}")
        if self.line < 1 or self.end_line < self.line:
            raise ValueError(f"invalid line span: {self.line}..{self.end_line}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "location": f"{self.path}:{self.line}",
            "file": self.path,
            "line": self.line,
            "end_line": self.end_line,
            "category": self.category,
            "section": self.section,
            "has_concrete_policy": self.has_concrete_policy,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PromptAuditFinding:
    """Single prompt anti-pattern finding with ``keep list`` and provenance invariants."""

    path: str
    line: int
    end_line: int
    pattern_class: str
    confidence: str
    action: str
    provenance: str
    provenance_detail: BlameProvenance | None
    message: str
    section: str
    snippet: str
    in_keep_list: bool = False
    keep_list_category: str | None = None
    related_lines: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.pattern_class not in PATTERN_CLASSES:
            raise ValueError(f"invalid pattern_class: {self.pattern_class!r}")
        if self.confidence not in CONFIDENCE_LEVELS:
            raise ValueError(f"invalid confidence: {self.confidence!r}")
        if self.action not in ACTIONS:
            raise ValueError(f"invalid action: {self.action!r}")
        if self.line < 1 or self.end_line < self.line:
            raise ValueError(f"invalid line span: {self.line}..{self.end_line}")
        if self.in_keep_list:
            if self.action == "propose":
                raise ValueError("keep-list findings must never emit action='propose'")
            if self.keep_list_category not in KEEP_LIST_CATEGORIES:
                raise ValueError(
                    f"keep-list finding requires valid category, got {self.keep_list_category!r}"
                )
        if self.provenance == "unknown":
            if self.confidence != "low" or self.action != "flag":
                raise ValueError(
                    "unknown provenance must downgrade finding to confidence='low' and action='flag'"
                )
            if self.provenance_detail is not None:
                raise ValueError("unknown provenance cannot carry provenance_detail")

    @property
    def location(self) -> str:
        return f"{self.path}:{self.line}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "location": self.location,
            "file": self.path,
            "line": self.line,
            "end_line": self.end_line,
            "pattern_class": self.pattern_class,
            "confidence": self.confidence,
            "action": self.action,
            "provenance": self.provenance,
            "provenance_detail": (
                self.provenance_detail.to_dict()
                if self.provenance_detail is not None
                else None
            ),
            "in_keep_list": self.in_keep_list,
            "keep_list_category": self.keep_list_category,
            "section": self.section,
            "message": self.message,
            "snippet": self.snippet,
            "related_lines": list(self.related_lines),
        }


@dataclass(frozen=True)
class PromptCandidateHunk:
    """Atomic one-hunk candidate patch specification for ``templates_src/``."""

    candidate_id: str
    path: str
    start_line: int
    end_line: int
    pattern_class: str
    confidence: str
    provenance: str
    hypothesis: str
    original_lines: tuple[str, ...]
    proposed_lines: tuple[str, ...]
    unified_diff: str
    post_edit_commands: tuple[str, ...] = (
        "make render-templates",
        "make check-render",
    )

    def __post_init__(self) -> None:
        if self.confidence not in ("high", "medium"):
            raise ValueError(
                f"candidate hunk confidence must be high|medium, got {self.confidence!r}"
            )
        if self.provenance == "unknown":
            raise ValueError("candidate hunk requires verified non-unknown provenance")
        if self.start_line < 1 or self.end_line < self.start_line:
            raise ValueError(f"invalid hunk span: {self.start_line}..{self.end_line}")
        hunk_headers = re.findall(r"^@@ .* @@", self.unified_diff, flags=re.MULTILINE)
        if len(hunk_headers) != 1:
            raise ValueError(
                f"candidate hunk must contain exactly 1 unified-diff hunk, got {len(hunk_headers)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "file": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "pattern_class": self.pattern_class,
            "confidence": self.confidence,
            "provenance": self.provenance,
            "hypothesis": self.hypothesis,
            "original_lines": list(self.original_lines),
            "proposed_lines": list(self.proposed_lines),
            "unified_diff": self.unified_diff,
            "post_edit_commands": list(self.post_edit_commands),
        }


@dataclass(frozen=True)
class PromptAuditReport:
    """Deterministic prompt-audit report across ``templates_src/``."""

    schema_version: int
    templates_src_root: str
    scanned_files: tuple[str, ...]
    findings: tuple[PromptAuditFinding, ...]
    protected_keep_list: tuple[KeepListProtection, ...]
    candidates: tuple[PromptCandidateHunk, ...]
    blame_enabled: bool
    generated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        by_class = {
            cls: sum(1 for f in self.findings if f.pattern_class == cls)
            for cls in PATTERN_CLASSES
        }
        by_confidence = {
            lvl: sum(1 for f in self.findings if f.confidence == lvl)
            for lvl in CONFIDENCE_LEVELS
        }
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "templates_src_root": self.templates_src_root,
            "blame_enabled": self.blame_enabled,
            "summary": {
                "total_files": len(self.scanned_files),
                "total_findings": len(self.findings),
                "propose_count": sum(1 for f in self.findings if f.action == "propose"),
                "flag_count": sum(1 for f in self.findings if f.action == "flag"),
                "protected_keep_list_count": len(self.protected_keep_list),
                "candidate_count": len(self.candidates),
                "by_pattern_class": by_class,
                "by_confidence": by_confidence,
            },
            "scanned_files": list(self.scanned_files),
            "findings": [f.to_dict() for f in self.findings],
            "protected_keep_list": [p.to_dict() for p in self.protected_keep_list],
            "candidates": [c.to_dict() for c in self.candidates],
        }
        if self.generated_at is not None:
            payload["generated_at"] = self.generated_at
        return payload


@dataclass(frozen=True)
class _ParsedLine:
    line_no: int
    raw: str
    clean: str
    in_frontmatter: bool
    in_code_fence: bool
    is_fence_delimiter: bool
    section_path: str
    provider_branch: str


def _clean_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for var in _GIT_ENV_STRIP_VARS:
        env.pop(var, None)
    return env


def _strip_jinja_directives(text: str) -> str:
    stripped = _JINJA_COMMENT_RE.sub("", text)
    stripped = _JINJA_BLOCK_RE.sub("", stripped)
    stripped = _JINJA_VAR_RE.sub("", stripped)
    return stripped


def iter_prompt_templates(templates_src_root: Path) -> tuple[Path, ...]:
    """Return sorted ``skills/**/*.md.jinja`` and ``agents/*.md.jinja`` paths."""
    if not templates_src_root.is_dir():
        raise ValueError(f"templates_src root does not exist: {templates_src_root}")

    candidates: dict[str, Path] = {}
    skills_dir = templates_src_root / "skills"
    if skills_dir.is_dir():
        for path in skills_dir.rglob("*.md.jinja"):
            if path.is_file():
                candidates[path.relative_to(templates_src_root).as_posix()] = path

    agents_dir = templates_src_root / "agents"
    if agents_dir.is_dir():
        for path in agents_dir.glob("*.md.jinja"):
            if path.is_file():
                candidates[path.relative_to(templates_src_root).as_posix()] = path

    return tuple(candidates[key] for key in sorted(candidates))


def _active_provider_branch(stack: list[str]) -> str:
    for entry in reversed(stack):
        if entry in ("claude", "codex"):
            return entry
    return "shared"


def _parse_template_lines(content: str) -> list[_ParsedLine]:
    raw_lines = content.splitlines()
    parsed: list[_ParsedLine] = []
    has_frontmatter = bool(raw_lines) and raw_lines[0].strip() == "---"
    in_frontmatter = has_frontmatter
    heading_stack: list[tuple[int, str]] = []
    provider_stack: list[str] = []
    fences: dict[str, tuple[str, int] | None] = {"claude": None, "codex": None}

    for idx, raw in enumerate(raw_lines, start=1):
        if in_frontmatter:
            clean_fm = _strip_jinja_directives(raw)
            parsed.append(
                _ParsedLine(
                    line_no=idx,
                    raw=raw,
                    clean=clean_fm,
                    in_frontmatter=True,
                    in_code_fence=False,
                    is_fence_delimiter=False,
                    section_path="frontmatter",
                    provider_branch="shared",
                )
            )
            if idx > 1 and (raw.strip() == "---" or clean_fm.strip() == "---"):
                in_frontmatter = False
            continue

        # Process inline Jinja directives and text fragments left-to-right so
        # provider-scoped code fences (e.g. map-plan/SKILL.md.jinja:87..100) stay balanced.
        line_in_fence_at_start = False
        is_fence_delim = False
        text_chunks: list[str] = []

        tokens = _JINJA_TAG_TOKEN_RE.split(raw)
        line_branch = _active_provider_branch(provider_stack)
        if line_branch == "shared":
            line_in_fence_at_start = (
                fences["claude"] is not None and fences["codex"] is not None
            )
        else:
            line_in_fence_at_start = fences[line_branch] is not None

        for token in tokens:
            if not token:
                continue
            block_match = _JINJA_BLOCK_RE.fullmatch(token)
            if block_match:
                stmt = block_match.group(1).strip()
                prov_match = _PROVIDER_IF_RE.match(stmt)
                if prov_match:
                    provider_stack.append(prov_match.group(2))
                elif stmt.startswith(("if ", "for ")):
                    provider_stack.append("other")
                elif stmt == "else":
                    if provider_stack:
                        if provider_stack[-1] == "claude":
                            provider_stack[-1] = "codex"
                        elif provider_stack[-1] == "codex":
                            provider_stack[-1] = "claude"
                elif stmt in ("endif", "endfor") and provider_stack:
                    provider_stack.pop()
                line_branch = _active_provider_branch(provider_stack)
                continue

            cleaned_chunk = _JINJA_COMMENT_RE.sub("", _JINJA_VAR_RE.sub("", token))
            text_chunks.append(cleaned_chunk)
            fence_match = _FENCE_LINE_RE.match(cleaned_chunk)
            if fence_match:
                marker = fence_match.group(1)
                info = fence_match.group(2).strip()
                target_branches = (
                    ("claude", "codex") if line_branch == "shared" else (line_branch,)
                )
                is_fence_delim = True
                for b in target_branches:
                    cur = fences[b]
                    if cur is None:
                        fences[b] = (marker[0], len(marker))
                    elif (
                        not info
                        and marker[0] == cur[0]
                        and len(marker) >= cur[1]
                    ):
                        fences[b] = None

        clean = "".join(text_chunks)
        line_in_fence = line_in_fence_at_start or is_fence_delim

        if not line_in_fence:
            heading_match = _HEADING_RE.match(clean.strip())
            if heading_match:
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))

        section_path = (
            " > ".join(title for _, title in heading_stack)
            if heading_stack
            else "root"
        )
        parsed.append(
            _ParsedLine(
                line_no=idx,
                raw=raw,
                clean=clean,
                in_frontmatter=False,
                in_code_fence=line_in_fence,
                is_fence_delimiter=is_fence_delim,
                section_path=section_path,
                provider_branch=line_branch,
            )
        )

    return parsed


def classify_keep_list(section: str, text: str) -> tuple[str | None, bool]:
    """Classify a section/block against the protected ``keep list``.

    Returns ``(category_or_None, has_concrete_policy)``.
    """
    combined = f"{section}\n{text}"
    matched_category: str | None = None
    for category, pattern in _KEEP_LIST_PATTERNS:
        if pattern.search(combined):
            matched_category = category
            break
    if matched_category is None:
        return None, False
    has_concrete = bool(_CONCRETE_POLICY_RE.search(text))
    return matched_category, has_concrete


class _GitBlameCache:
    """Lazy per-file ``git blame --porcelain`` lookup with isolated git env."""

    def __init__(self, repo_root: Path, *, enabled: bool) -> None:
        self.repo_root = repo_root
        self.enabled = enabled
        self._git_available: bool | None = None
        self._files: dict[Path, dict[int, BlameProvenance | None]] = {}

    def _is_git_repo(self) -> bool:
        if not self.enabled:
            return False
        if self._git_available is not None:
            return self._git_available
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=self.repo_root,
                env=_clean_git_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            self._git_available = proc.returncode == 0 and proc.stdout.strip() == "true"
        except (OSError, subprocess.SubprocessError):
            self._git_available = False
        return self._git_available

    def _load_file(self, file_path: Path) -> dict[int, BlameProvenance | None]:
        resolved = file_path.resolve()
        if resolved in self._files:
            return self._files[resolved]

        line_map: dict[int, BlameProvenance | None] = {}
        self._files[resolved] = line_map
        if not self._is_git_repo():
            return line_map

        try:
            rel_path = resolved.relative_to(self.repo_root.resolve()).as_posix()
        except ValueError:
            return line_map

        try:
            proc = subprocess.run(
                ["git", "blame", "--porcelain", "--", rel_path],
                cwd=self.repo_root,
                env=_clean_git_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return line_map

        if proc.returncode != 0 or not proc.stdout:
            return line_map

        commit_meta: dict[str, dict[str, str]] = {}
        current_sha: str | None = None
        current_line: int | None = None

        for raw_line in proc.stdout.splitlines():
            if raw_line.startswith("\t"):
                if current_sha is not None and current_line is not None:
                    if current_sha == "0" * 40:
                        line_map[current_line] = None
                    else:
                        meta = commit_meta.get(current_sha, {})
                        ts_raw = meta.get("author-time")
                        summary = meta.get("summary")
                        if ts_raw is not None and summary is not None:
                            try:
                                date_str = datetime.fromtimestamp(
                                    int(ts_raw), tz=UTC
                                ).strftime("%Y-%m-%d")
                                line_map[current_line] = BlameProvenance(
                                    commit=current_sha,
                                    date=date_str,
                                    subject=summary,
                                )
                            except (ValueError, OverflowError):
                                line_map[current_line] = None
                        else:
                            line_map[current_line] = None
                current_sha = None
                current_line = None
                continue

            header_match = _BLAME_HEADER_RE.match(raw_line)
            if header_match:
                sha = header_match.group(1)
                current_sha = sha
                current_line = int(header_match.group(3))
                commit_meta.setdefault(sha, {})
                continue

            if current_sha is not None and " " in raw_line:
                key, val = raw_line.split(" ", 1)
                if key in ("author-time", "summary"):
                    commit_meta[current_sha][key] = val.strip()

        return line_map

    def lookup(self, file_path: Path, line_no: int) -> BlameProvenance | None:
        return self._load_file(file_path).get(line_no)

    def lookup_span(
        self, file_path: Path, start_line: int, end_line: int
    ) -> list[BlameProvenance]:
        file_map = self._load_file(file_path)
        seen: dict[str, BlameProvenance] = {}
        for ln in range(start_line, end_line + 1):
            prov = file_map.get(ln)
            if prov is not None and prov.commit not in seen:
                seen[prov.commit] = prov
        return list(seen.values())


def _apply_provenance(
    *,
    confidence: str,
    action: str,
    blame: BlameProvenance | None,
    in_keep_list: bool,
) -> tuple[str, str, str, BlameProvenance | None]:
    if blame is None:
        return "low", "flag", "unknown", None
    effective_action = "flag" if in_keep_list else action
    return confidence, effective_action, blame.format_summary(), blame


def _detect_keep_list_sections(
    parsed_lines: list[_ParsedLine],
    rel_path: str,
) -> list[KeepListProtection]:
    protections: list[KeepListProtection] = []
    seen_sections: set[tuple[str, str]] = set()
    section_lines: dict[str, list[_ParsedLine]] = {}
    for item in parsed_lines:
        if item.in_frontmatter or item.in_code_fence:
            continue
        section_lines.setdefault(item.section_path, []).append(item)

    for section, lines in section_lines.items():
        if section == "root":
            continue
        heading_only_cat, _ = classify_keep_list(section, "")
        if heading_only_cat is None:
            continue
        body_text = "\n".join(line.clean for line in lines)
        category, has_concrete = classify_keep_list(section, body_text)
        if category is None:
            continue
        key = (section, category)
        if key in seen_sections:
            continue
        seen_sections.add(key)
        protections.append(
            KeepListProtection(
                path=rel_path,
                line=lines[0].line_no,
                end_line=lines[-1].line_no,
                category=category,
                section=section,
                has_concrete_policy=has_concrete,
                reason=f"Section '{section}' classified under keep-list category {category}",
            )
        )
    return protections


def _strip_inline_code(text: str) -> str:
    return _INLINE_CODE_RE.sub("", text)


def _find_adjacent_rationale(
    parsed_lines: list[_ParsedLine],
    start_idx: int,
    end_idx: int,
    section_path: str,
) -> bool:
    lo = max(0, start_idx - 1)
    hi = min(len(parsed_lines) - 1, end_idx + 1)
    for idx in range(lo, hi + 1):
        item = parsed_lines[idx]
        if item.in_frontmatter or item.in_code_fence:
            continue
        if item.section_path != section_path and idx not in range(start_idx, end_idx + 1):
            continue
        if _RATIONALE_RE.search(item.clean):
            return True
    return False


def _detect_booster_clusters(
    parsed_lines: list[_ParsedLine],
    file_path: Path,
    rel_path: str,
    blame_cache: _GitBlameCache,
) -> tuple[list[PromptAuditFinding], list[KeepListProtection], set[int]]:
    findings: list[PromptAuditFinding] = []
    protections: list[KeepListProtection] = []
    covered_lines: set[int] = set()

    idx = 0
    total = len(parsed_lines)
    while idx < total:
        cur = parsed_lines[idx]
        if cur.in_frontmatter or cur.in_code_fence or not cur.clean.strip():
            idx += 1
            continue

        cur_hits = len(_BOOSTER_RE.findall(_strip_inline_code(cur.clean)))
        if cur_hits == 0:
            idx += 1
            continue

        window_indices: list[int] = [idx]
        window_hits: list[int] = [cur_hits]
        j = idx + 1
        non_blank_seen = 1
        while j < total and non_blank_seen < 5:
            cand = parsed_lines[j]
            if cand.in_frontmatter or cand.in_code_fence or cand.section_path != cur.section_path:
                break
            if cand.clean.strip():
                non_blank_seen += 1
                hits = len(_BOOSTER_RE.findall(_strip_inline_code(cand.clean)))
                if hits > 0:
                    window_indices.append(j)
                    window_hits.append(hits)
            j += 1

        total_hits = sum(window_hits)
        is_cluster = cur_hits >= 2 or (total_hits >= 3 and len(window_indices) >= 2)
        if not is_cluster:
            idx += 1
            continue

        end_idx = window_indices[-1]
        start_line = parsed_lines[idx].line_no
        end_line = parsed_lines[end_idx].line_no
        cluster_text = "\n".join(
            parsed_lines[k].clean for k in range(idx, end_idx + 1) if parsed_lines[k].clean.strip()
        )
        raw_snippet = "\n".join(parsed_lines[k].raw for k in range(idx, end_idx + 1))

        if _find_adjacent_rationale(parsed_lines, idx, end_idx, cur.section_path):
            idx = end_idx + 1
            continue

        for ln in range(start_line, end_line + 1):
            covered_lines.add(ln)

        keep_cat, has_concrete = classify_keep_list(cur.section_path, cluster_text)
        blame = blame_cache.lookup(file_path, start_line)

        if keep_cat is not None:
            protections.append(
                KeepListProtection(
                    path=rel_path,
                    line=start_line,
                    end_line=end_line,
                    category=keep_cat,
                    section=cur.section_path,
                    has_concrete_policy=has_concrete,
                    reason=f"Booster cluster protected under {keep_cat}",
                )
            )
            if has_concrete:
                idx = end_idx + 1
                continue
            conf, act, prov_str, prov_detail = _apply_provenance(
                confidence="low",
                action="flag",
                blame=blame,
                in_keep_list=True,
            )
            findings.append(
                PromptAuditFinding(
                    path=rel_path,
                    line=start_line,
                    end_line=end_line,
                    pattern_class="uppercase_booster_cluster",
                    confidence=conf,
                    action=act,
                    provenance=prov_str,
                    provenance_detail=prov_detail,
                    message=(
                        f"Protected {keep_cat} block uses {total_hits} uppercase booster(s) "
                        "without naming a concrete policy; flagged for clarification, not deletion"
                    ),
                    section=cur.section_path,
                    snippet=raw_snippet,
                    in_keep_list=True,
                    keep_list_category=keep_cat,
                )
            )
            idx = end_idx + 1
            continue

        base_conf = "high" if (total_hits >= 4 or "!!" in cluster_text) else "medium"
        conf, act, prov_str, prov_detail = _apply_provenance(
            confidence=base_conf,
            action="propose",
            blame=blame,
            in_keep_list=False,
        )
        findings.append(
            PromptAuditFinding(
                path=rel_path,
                line=start_line,
                end_line=end_line,
                pattern_class="uppercase_booster_cluster",
                confidence=conf,
                action=act,
                provenance=prov_str,
                provenance_detail=prov_detail,
                message=(
                    f"Dense uppercase booster cluster ({total_hits} booster(s) across lines "
                    f"{start_line}-{end_line}) lacks an adjacent rationale"
                ),
                section=cur.section_path,
                snippet=raw_snippet,
            )
        )
        idx = end_idx + 1

    return findings, protections, covered_lines


def _load_registered_mapify_flags() -> dict[str, set[str]]:
    """Introspect active Typer/Click option flags for registered ``mapify`` commands."""
    try:
        import typer.main

        from mapify_cli import app

        cmd = typer.main.get_command(app)
        commands = getattr(cmd, "commands", None)
        if not isinstance(commands, dict):
            return {}

        flag_map: dict[str, set[str]] = {}
        for sub_name, sub_cmd in commands.items():
            opts: set[str] = set()
            if getattr(sub_cmd, "add_help_option", True):
                opts.add("--help")
            for param in getattr(sub_cmd, "params", []):
                opts.update(opt for opt in getattr(param, "opts", []) if opt.startswith("--"))
                opts.update(
                    opt for opt in getattr(param, "secondary_opts", []) if opt.startswith("--")
                )
            sub_commands = getattr(sub_cmd, "commands", None)
            if isinstance(sub_commands, dict):
                for nested_name, nested_cmd in sub_commands.items():
                    nested_opts: set[str] = set(opts)
                    if getattr(nested_cmd, "add_help_option", True):
                        nested_opts.add("--help")
                    for param in getattr(nested_cmd, "params", []):
                        nested_opts.update(
                            opt for opt in getattr(param, "opts", []) if opt.startswith("--")
                        )
                        nested_opts.update(
                            opt
                            for opt in getattr(param, "secondary_opts", [])
                            if opt.startswith("--")
                        )
                    flag_map[f"{sub_name} {nested_name}"] = nested_opts
                    opts.update(nested_opts)
            flag_map[sub_name] = opts
        return flag_map
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError):
        return {}


def _check_template_path_exists(
    candidate: str,
    *,
    template_path: Path,
    templates_src_root: Path,
    repo_root: Path,
    is_markdown_link: bool,
) -> bool:
    if is_markdown_link:
        resolved = (template_path.parent / candidate).resolve()
        if resolved.exists():
            return True
        if resolved.with_name(resolved.name + ".jinja").exists():
            return True
        try:
            rel_to_src = template_path.parent.relative_to(templates_src_root)
            for alt_root in (
                repo_root / "src" / "mapify_cli" / "templates",
                repo_root / ".claude",
            ):
                alt_resolved = (alt_root / rel_to_src / candidate).resolve()
                if alt_resolved.exists():
                    return True
        except ValueError:
            pass
        return False

    if candidate.startswith("src/mapify_cli/"):
        return (repo_root / candidate).exists()

    if candidate.startswith(".claude/"):
        sub_rel = candidate.removeprefix(".claude/")
        return (
            (repo_root / candidate).exists()
            or (templates_src_root / sub_rel).exists()
            or (templates_src_root / f"{sub_rel}.jinja").exists()
        )

    if candidate.startswith(".map/scripts/"):
        script_name = candidate.removeprefix(".map/scripts/")
        return (
            (repo_root / candidate).exists()
            or (templates_src_root / "map" / "scripts" / script_name).exists()
            or (templates_src_root / "map" / "scripts" / f"{script_name}.jinja").exists()
        )

    if candidate.startswith("docs/"):
        if not (repo_root / "docs").is_dir():
            return True
        basename = Path(candidate).name
        if basename in _DOC_PLACEHOLDER_BASENAMES:
            return True
        return (repo_root / candidate).exists()

    return True


def _detect_stale_references(
    parsed_lines: list[_ParsedLine],
    *,
    file_path: Path,
    rel_path: str,
    templates_src_root: Path,
    repo_root: Path,
    blame_cache: _GitBlameCache,
    registered_flags: dict[str, set[str]],
) -> tuple[list[PromptAuditFinding], list[KeepListProtection]]:
    findings: list[PromptAuditFinding] = []
    protections: list[KeepListProtection] = []
    seen: set[tuple[int, str]] = set()

    def _record_stale(
        item: _ParsedLine,
        confidence: str,
        message: str,
        dedup_key: str,
    ) -> None:
        key = (item.line_no, dedup_key)
        if key in seen:
            return
        seen.add(key)
        keep_cat, has_concrete = classify_keep_list(item.section_path, item.clean)
        blame = blame_cache.lookup(file_path, item.line_no)
        if keep_cat is not None:
            protections.append(
                KeepListProtection(
                    path=rel_path,
                    line=item.line_no,
                    end_line=item.line_no,
                    category=keep_cat,
                    section=item.section_path,
                    has_concrete_policy=has_concrete,
                    reason=f"Stale reference inside {keep_cat} block; flagged without deletion",
                )
            )
            conf, act, prov_str, prov_detail = _apply_provenance(
                confidence="low",
                action="flag",
                blame=blame,
                in_keep_list=True,
            )
            findings.append(
                PromptAuditFinding(
                    path=rel_path,
                    line=item.line_no,
                    end_line=item.line_no,
                    pattern_class="stale_reference",
                    confidence=conf,
                    action=act,
                    provenance=prov_str,
                    provenance_detail=prov_detail,
                    message=f"{message} (inside keep-list {keep_cat}; flag only)",
                    section=item.section_path,
                    snippet=item.raw,
                    in_keep_list=True,
                    keep_list_category=keep_cat,
                )
            )
            return

        conf, act, prov_str, prov_detail = _apply_provenance(
            confidence=confidence,
            action="propose",
            blame=blame,
            in_keep_list=False,
        )
        findings.append(
            PromptAuditFinding(
                path=rel_path,
                line=item.line_no,
                end_line=item.line_no,
                pattern_class="stale_reference",
                confidence=conf,
                action=act,
                provenance=prov_str,
                provenance_detail=prov_detail,
                message=message,
                section=item.section_path,
                snippet=item.raw,
            )
        )

    for item in parsed_lines:
        if item.in_code_fence:
            continue

        model_match = _RETIRED_MODEL_RE.search(item.clean)
        if model_match:
            _record_stale(
                item,
                "high",
                f"Retired model reference {model_match.group(0)!r}",
                f"model:{model_match.group(0).lower()}",
            )

        if item.in_frontmatter:
            continue

        artifact_match = _RETIRED_MAP_ARTIFACTS_RE.search(item.clean)
        if artifact_match:
            _record_stale(
                item,
                "high",
                f"Retired MAP artifact/flag reference {artifact_match.group(0)!r}",
                f"artifact:{artifact_match.group(0)}",
            )

        for href in _MARKDOWN_LINK_RE.findall(item.clean):
            target = href.split("#", 1)[0].strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1].strip()
            if not target or target.startswith(_EXTERNAL_LINK_PREFIXES):
                continue
            if any(ch in target for ch in ("<", ">", "{", "}", "$", "*", "...")):
                continue
            if not _check_template_path_exists(
                target,
                template_path=file_path,
                templates_src_root=templates_src_root,
                repo_root=repo_root,
                is_markdown_link=True,
            ):
                _record_stale(
                    item,
                    "high",
                    f"Missing bundled Markdown link target {target!r}",
                    f"link:{target}",
                )

        for span in _BACKTICK_SPAN_RE.findall(item.clean):
            candidate = span.strip()
            if any(ch in candidate for ch in ("<", ">", "{", "}", "$", "*", "...")):
                continue
            if _MAP_REPO_PATH_RE.match(candidate) and not _check_template_path_exists(
                candidate,
                template_path=file_path,
                templates_src_root=templates_src_root,
                repo_root=repo_root,
                is_markdown_link=False,
            ):
                _record_stale(
                    item,
                    "high",
                    f"Non-existent repository/template path {candidate!r}",
                    f"path:{candidate}",
                )

        if registered_flags:
            for cmd_match in _MAPIFY_CMD_FLAG_RE.finditer(item.clean):
                sub = cmd_match.group(1)
                nested = cmd_match.group(2)
                tail = cmd_match.group(3)
                cmd_key = f"{sub} {nested}" if nested else sub
                valid_flags = registered_flags.get(cmd_key)
                if valid_flags is None:
                    valid_flags = registered_flags.get(sub)
                if valid_flags is None:
                    continue
                for flag in _CLI_FLAG_RE.findall(tail):
                    if flag in _PLACEHOLDER_FLAGS:
                        continue
                    if flag not in valid_flags:
                        _record_stale(
                            item,
                            "medium",
                            f"Unknown CLI flag {flag!r} for 'mapify {cmd_key}'",
                            f"flag:{cmd_key}:{flag}",
                        )

    return findings, protections


def _normalise_rule_object(raw_obj: str) -> str:
    tokens = [tok.strip("`.,:;!?()[]{}\"'") for tok in raw_obj.lower().split()]
    while tokens and tokens[0] in ("the", "a", "an", "any", "all"):
        tokens.pop(0)
    if not tokens:
        return ""
    if tokens[0] in _GENERIC_RULE_OBJECTS:
        return ""
    return " ".join(tokens)


def _branches_compatible(b1: str, b2: str) -> bool:
    return b1 == "shared" or b2 == "shared" or b1 == b2


def _detect_contradictions(
    parsed_lines: list[_ParsedLine],
    file_path: Path,
    rel_path: str,
    blame_cache: _GitBlameCache,
) -> tuple[list[PromptAuditFinding], list[KeepListProtection]]:
    findings: list[PromptAuditFinding] = []
    protections: list[KeepListProtection] = []
    # (verb, obj) -> list[(polarity, _ParsedLine)]
    seen_rules: dict[tuple[str, str], list[tuple[str, _ParsedLine]]] = {}
    emitted_pairs: set[tuple[int, int]] = set()

    for item in parsed_lines:
        if item.in_frontmatter or item.in_code_fence:
            continue
        stripped = item.clean.strip()
        if not stripped or stripped.startswith(("|", ">", "#")):
            continue
        if _CONDITIONAL_RULE_RE.search(stripped):
            continue

        extracted: list[tuple[str, str, str]] = []
        for match in _FORBID_RULE_RE.finditer(stripped):
            verb = _VERB_LEMMA.get(match.group(1).lower(), match.group(1).lower())
            obj = _normalise_rule_object(match.group(2))
            if obj:
                extracted.append(("forbid", verb, obj))
        for match in _REQUIRE_RULE_RE.finditer(stripped):
            verb = _VERB_LEMMA.get(match.group(1).lower(), match.group(1).lower())
            obj = _normalise_rule_object(match.group(2))
            if obj:
                extracted.append(("require", verb, obj))

        for polarity, verb, obj in extracted:
            key = (verb, obj)
            prior_entries = seen_rules.setdefault(key, [])
            for prev_polarity, prev_line in prior_entries:
                if prev_polarity == polarity:
                    continue
                if not _branches_compatible(prev_line.provider_branch, item.provider_branch):
                    continue
                pair = (prev_line.line_no, item.line_no)
                if pair in emitted_pairs:
                    continue
                emitted_pairs.add(pair)

                combined_text = f"{prev_line.clean}\n{item.clean}"
                keep_cat, has_concrete = classify_keep_list(
                    f"{prev_line.section_path}\n{item.section_path}", combined_text
                )
                blame = blame_cache.lookup(file_path, item.line_no)
                if keep_cat is not None:
                    protections.append(
                        KeepListProtection(
                            path=rel_path,
                            line=item.line_no,
                            end_line=item.line_no,
                            category=keep_cat,
                            section=item.section_path,
                            has_concrete_policy=has_concrete,
                            reason=f"Contradictory rule touches keep-list category {keep_cat}",
                        )
                    )
                    conf, act, prov_str, prov_detail = _apply_provenance(
                        confidence="low",
                        action="flag",
                        blame=blame,
                        in_keep_list=True,
                    )
                    findings.append(
                        PromptAuditFinding(
                            path=rel_path,
                            line=item.line_no,
                            end_line=item.line_no,
                            pattern_class="contradictory_rule",
                            confidence=conf,
                            action=act,
                            provenance=prov_str,
                            provenance_detail=prov_detail,
                            message=(
                                f"Contradictory directives on '{verb} {obj}' between line "
                                f"{prev_line.line_no} ({prev_polarity}) and line {item.line_no} "
                                f"({polarity}); protected under {keep_cat}"
                            ),
                            section=item.section_path,
                            snippet=f"{prev_line.raw}\n{item.raw}",
                            in_keep_list=True,
                            keep_list_category=keep_cat,
                            related_lines=pair,
                        )
                    )
                else:
                    conf, act, prov_str, prov_detail = _apply_provenance(
                        confidence="high",
                        action="propose",
                        blame=blame,
                        in_keep_list=False,
                    )
                    findings.append(
                        PromptAuditFinding(
                            path=rel_path,
                            line=item.line_no,
                            end_line=item.line_no,
                            pattern_class="contradictory_rule",
                            confidence=conf,
                            action=act,
                            provenance=prov_str,
                            provenance_detail=prov_detail,
                            message=(
                                f"Contradictory directives on '{verb} {obj}' between line "
                                f"{prev_line.line_no} ({prev_polarity}) and line {item.line_no} ({polarity})"
                            ),
                            section=item.section_path,
                            snippet=f"{prev_line.raw}\n{item.raw}",
                            related_lines=pair,
                        )
                    )
            prior_entries.append((polarity, item))

    return findings, protections


def _blame_shows_defect_attribution(provs: list[BlameProvenance]) -> bool:
    for prov in provs:
        if _BLAME_BULK_SUBJECT_RE.search(prov.subject):
            continue
        if _BLAME_DEFECT_SUBJECT_RE.search(prov.subject):
            return True
    return False


def _detect_unattributed_guard_clusters(
    parsed_lines: list[_ParsedLine],
    file_path: Path,
    rel_path: str,
    blame_cache: _GitBlameCache,
    booster_covered_lines: set[int],
) -> tuple[list[PromptAuditFinding], list[KeepListProtection]]:
    findings: list[PromptAuditFinding] = []
    protections: list[KeepListProtection] = []

    idx = 0
    total = len(parsed_lines)
    while idx < total:
        cur = parsed_lines[idx]
        cur_stripped = cur.clean.strip()
        if (
            cur.in_frontmatter
            or cur.in_code_fence
            or cur.line_no in booster_covered_lines
            or not cur_stripped
            or cur_stripped.startswith("|")
        ):
            idx += 1
            continue

        if not _GUARD_LINE_RE.search(_strip_inline_code(cur.clean)):
            idx += 1
            continue

        guard_indices: list[int] = [idx]
        j = idx + 1
        non_blank_seen = 1
        while j < total and non_blank_seen < 6:
            cand = parsed_lines[j]
            cand_stripped = cand.clean.strip()
            if (
                cand.in_frontmatter
                or cand.in_code_fence
                or cand.section_path != cur.section_path
                or cand.line_no in booster_covered_lines
                or cand_stripped.startswith("|")
            ):
                break
            if cand_stripped:
                non_blank_seen += 1
                if _GUARD_LINE_RE.search(_strip_inline_code(cand.clean)):
                    guard_indices.append(j)
            j += 1

        if len(guard_indices) < 3:
            idx += 1
            continue

        end_idx = guard_indices[-1]
        start_line = parsed_lines[idx].line_no
        end_line = parsed_lines[end_idx].line_no

        if _find_adjacent_rationale(parsed_lines, idx, end_idx, cur.section_path):
            idx = end_idx + 1
            continue

        span_blames = blame_cache.lookup_span(file_path, start_line, end_line)
        if _blame_shows_defect_attribution(span_blames):
            idx = end_idx + 1
            continue

        cluster_text = "\n".join(
            parsed_lines[k].clean for k in range(idx, end_idx + 1) if parsed_lines[k].clean.strip()
        )
        raw_snippet = "\n".join(parsed_lines[k].raw for k in range(idx, end_idx + 1))

        keep_cat, has_concrete = classify_keep_list(cur.section_path, cluster_text)
        blame = blame_cache.lookup(file_path, start_line)

        if keep_cat is not None:
            protections.append(
                KeepListProtection(
                    path=rel_path,
                    line=start_line,
                    end_line=end_line,
                    category=keep_cat,
                    section=cur.section_path,
                    has_concrete_policy=has_concrete,
                    reason=f"Guard cluster protected under {keep_cat}",
                )
            )
            if has_concrete:
                idx = end_idx + 1
                continue
            conf, act, prov_str, prov_detail = _apply_provenance(
                confidence="low",
                action="flag",
                blame=blame,
                in_keep_list=True,
            )
            findings.append(
                PromptAuditFinding(
                    path=rel_path,
                    line=start_line,
                    end_line=end_line,
                    pattern_class="unattributed_guard_cluster",
                    confidence=conf,
                    action=act,
                    provenance=prov_str,
                    provenance_detail=prov_detail,
                    message=(
                        f"Protected {keep_cat} guard cluster ({len(guard_indices)} rules) "
                        "lacks concrete policy/defect attribution; flagged without deletion"
                    ),
                    section=cur.section_path,
                    snippet=raw_snippet,
                    in_keep_list=True,
                    keep_list_category=keep_cat,
                )
            )
            idx = end_idx + 1
            continue

        conf, act, prov_str, prov_detail = _apply_provenance(
            confidence="medium",
            action="propose",
            blame=blame,
            in_keep_list=False,
        )
        findings.append(
            PromptAuditFinding(
                path=rel_path,
                line=start_line,
                end_line=end_line,
                pattern_class="unattributed_guard_cluster",
                confidence=conf,
                action=act,
                provenance=prov_str,
                provenance_detail=prov_detail,
                message=(
                    f"Unattributed guard cluster ({len(guard_indices)} rules across lines "
                    f"{start_line}-{end_line}) has no defect reference in text or git blame"
                ),
                section=cur.section_path,
                snippet=raw_snippet,
            )
        )
        idx = end_idx + 1

    return findings, protections


def _soften_booster_line(line: str) -> str:
    updated = re.sub(
        r"\*\*(?:CRITICAL|IMPORTANT|MANDATORY):\*\*\s*",
        "",
        line,
    )
    updated = re.sub(
        r"\b(?:CRITICAL|IMPORTANT|MANDATORY):\s*",
        "",
        updated,
    )
    updated = re.sub(r"\bIMPORTANT\b", "notable", updated)
    updated = re.sub(r"\bCRITICAL\b", "key", updated)
    updated = re.sub(r"\bMANDATORY\b", "required", updated)
    updated = re.sub(r"\bMUST\b", "should", updated)
    updated = re.sub(r"\bNEVER\b", "do not", updated)
    updated = updated.replace("!!", ".")
    return updated


def _build_candidate_hunks(
    findings: list[PromptAuditFinding],
    *,
    templates_src_root: Path,
    repo_root: Path,
) -> list[PromptCandidateHunk]:
    candidates: list[PromptCandidateHunk] = []
    file_cache: dict[str, list[str]] = {}
    used_ids: dict[str, int] = {}

    for finding in findings:
        if finding.action != "propose" or finding.in_keep_list:
            continue
        if finding.confidence not in ("high", "medium") or finding.provenance == "unknown":
            continue

        if finding.path not in file_cache:
            abs_path = (repo_root / finding.path).resolve()
            if not abs_path.is_file():
                abs_path = (templates_src_root / finding.path).resolve()
            if not abs_path.is_file():
                continue
            file_cache[finding.path] = abs_path.read_text(encoding="utf-8").splitlines()

        lines = file_cache[finding.path]
        if finding.line < 1 or finding.end_line > len(lines):
            continue

        orig_slice = lines[finding.line - 1 : finding.end_line]
        if finding.pattern_class == "uppercase_booster_cluster":
            softened = [_soften_booster_line(ln) for ln in orig_slice]
            proposed_slice = [] if softened == orig_slice else softened
            hypothesis = (
                "Replace dense unreasoned uppercase boosters with neutral phrasing while "
                "re-checking fixture and held-out medians."
            )
        elif finding.pattern_class == "stale_reference":
            proposed_slice = []
            hypothesis = (
                "Remove stale reference line identified by static audit and re-run "
                "trajectory/review quality checks."
            )
        elif finding.pattern_class == "contradictory_rule":
            proposed_slice = []
            hypothesis = (
                "Remove conflicting directive line and verify no regression on fixture "
                "or held-out evaluations."
            )
        else:
            proposed_slice = []
            hypothesis = (
                "Remove unattributed guard cluster and verify behavior stays unchanged "
                "across eval fixtures."
            )

        new_lines = (
            lines[: finding.line - 1] + proposed_slice + lines[finding.end_line :]
        )
        diff_text = "".join(
            difflib.unified_diff(
                [f"{ln}\n" for ln in lines],
                [f"{ln}\n" for ln in new_lines],
                fromfile=f"a/{finding.path}",
                tofile=f"b/{finding.path}",
                n=3,
            )
        )
        if not diff_text:
            continue

        base_id = (
            f"{Path(finding.path).stem}:L{finding.line}-{finding.end_line}:{finding.pattern_class}"
        )
        count = used_ids.get(base_id, 0) + 1
        used_ids[base_id] = count
        candidate_id = base_id if count == 1 else f"{base_id}:{count}"

        candidates.append(
            PromptCandidateHunk(
                candidate_id=candidate_id,
                path=finding.path,
                start_line=finding.line,
                end_line=finding.end_line,
                pattern_class=finding.pattern_class,
                confidence=finding.confidence,
                provenance=finding.provenance,
                hypothesis=hypothesis,
                original_lines=tuple(orig_slice),
                proposed_lines=tuple(proposed_slice),
                unified_diff=diff_text,
            )
        )

    return candidates


def _infer_repo_root(src_root: Path) -> Path:
    for parent in (src_root, *src_root.parents):
        if (parent / "pyproject.toml").is_file() or (parent / ".git").exists():
            return parent
    return src_root


def audit_prompt_templates(
    templates_src_root: Path,
    *,
    repo_root: Path | None = None,
    enable_blame: bool = True,
    include_timestamp: bool = False,
    generated_at: str | None = None,
) -> PromptAuditReport:
    """Scan ``templates_src/skills`` and ``templates_src/agents`` for prompt anti-patterns."""
    src_root = templates_src_root.resolve()
    resolved_repo_root = (
        repo_root.resolve() if repo_root is not None else _infer_repo_root(src_root)
    )

    template_files = iter_prompt_templates(src_root)
    blame_cache = _GitBlameCache(resolved_repo_root, enabled=enable_blame)
    registered_flags = _load_registered_mapify_flags()

    scanned_rel_paths: list[str] = []
    all_findings: list[PromptAuditFinding] = []
    all_protections: list[KeepListProtection] = []

    for template_path in template_files:
        resolved_tpl = template_path.resolve()
        try:
            rel_path = resolved_tpl.relative_to(resolved_repo_root).as_posix()
        except ValueError:
            rel_path = resolved_tpl.relative_to(src_root).as_posix()
        scanned_rel_paths.append(rel_path)

        content = resolved_tpl.read_text(encoding="utf-8")
        parsed_lines = _parse_template_lines(content)

        all_protections.extend(_detect_keep_list_sections(parsed_lines, rel_path))

        booster_findings, booster_protections, booster_lines = _detect_booster_clusters(
            parsed_lines, resolved_tpl, rel_path, blame_cache
        )
        all_findings.extend(booster_findings)
        all_protections.extend(booster_protections)

        stale_findings, stale_protections = _detect_stale_references(
            parsed_lines,
            file_path=resolved_tpl,
            rel_path=rel_path,
            templates_src_root=src_root,
            repo_root=resolved_repo_root,
            blame_cache=blame_cache,
            registered_flags=registered_flags,
        )
        all_findings.extend(stale_findings)
        all_protections.extend(stale_protections)

        contra_findings, contra_protections = _detect_contradictions(
            parsed_lines, resolved_tpl, rel_path, blame_cache
        )
        all_findings.extend(contra_findings)
        all_protections.extend(contra_protections)

        guard_findings, guard_protections = _detect_unattributed_guard_clusters(
            parsed_lines, resolved_tpl, rel_path, blame_cache, booster_lines
        )
        all_findings.extend(guard_findings)
        all_protections.extend(guard_protections)

    dedup_protections: dict[tuple[str, int, int, str], KeepListProtection] = {}
    for prot in all_protections:
        dedup_protections[(prot.path, prot.line, prot.end_line, prot.category)] = prot
    sorted_protections = sorted(
        dedup_protections.values(),
        key=lambda p: (p.path, p.line, p.end_line, p.category),
    )

    sorted_findings = sorted(
        all_findings,
        key=lambda f: (
            _ACTION_ORDER[f.action],
            _CONFIDENCE_ORDER[f.confidence],
            f.path,
            f.line,
            f.end_line,
            f.pattern_class,
            f.message,
        ),
    )

    candidates = _build_candidate_hunks(
        sorted_findings,
        templates_src_root=src_root,
        repo_root=resolved_repo_root,
    )

    ts = generated_at
    if ts is None and include_timestamp:
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        root_display = src_root.relative_to(resolved_repo_root).as_posix()
    except ValueError:
        root_display = src_root.as_posix()

    return PromptAuditReport(
        schema_version=PROMPT_AUDIT_SCHEMA_VERSION,
        templates_src_root=root_display,
        scanned_files=tuple(scanned_rel_paths),
        findings=tuple(sorted_findings),
        protected_keep_list=tuple(sorted_protections),
        candidates=tuple(candidates),
        blame_enabled=enable_blame,
        generated_at=ts,
    )


def render_prompt_audit_json(report: PromptAuditReport) -> str:
    """Render deterministic JSON report."""
    return json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n"


def _md_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def render_prompt_audit_markdown(report: PromptAuditReport) -> str:
    """Render deterministic Markdown report."""
    data = report.to_dict()
    summary = data["summary"]
    lines: list[str] = [
        "# Prompt Template Audit Report",
        "",
        f"- Templates root: `{report.templates_src_root}`",
        f"- Scanned files: {summary['total_files']}",
        (
            f"- Findings: {summary['total_findings']} "
            f"(propose={summary['propose_count']}, flag={summary['flag_count']})"
        ),
        f"- Protected keep-list spans: {summary['protected_keep_list_count']}",
        f"- Atomic candidates: {summary['candidate_count']}",
    ]
    if report.generated_at is not None:
        lines.append(f"- Generated at: `{report.generated_at}`")

    lines.extend(["", "## Findings", ""])
    if not report.findings:
        lines.append("No prompt anti-pattern findings.")
    else:
        lines.extend(
            [
                "| Location | Class | Confidence | Action | Provenance | Message |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for f in report.findings:
            lines.append(
                f"| `{_md_escape(f.location)}` | `{f.pattern_class}` | "
                f"`{f.confidence}` | `{f.action}` | `{_md_escape(f.provenance)}` | "
                f"{_md_escape(f.message)} |"
            )

    lines.extend(["", "## Protected Keep List", ""])
    if not report.protected_keep_list:
        lines.append("No keep-list sections matched.")
    else:
        lines.extend(
            [
                "| Location | Category | Concrete Policy | Section |",
                "| --- | --- | --- | --- |",
            ]
        )
        for prot in report.protected_keep_list:
            prot_loc = f"{prot.path}:{prot.line}"
            lines.append(
                f"| `{_md_escape(prot_loc)}` | "
                f"`{prot.category}` | `{str(prot.has_concrete_policy).lower()}` | "
                f"{_md_escape(prot.section)} |"
            )

    lines.extend(["", "## Atomic One-Hunk Candidates", ""])
    if not report.candidates:
        lines.append("No atomic deletion/edit candidates emitted.")
    else:
        for cand in report.candidates:
            lines.extend(
                [
                    f"### `{cand.candidate_id}`",
                    f"- Target: `{cand.path}:{cand.start_line}-{cand.end_line}`",
                    f"- Class: `{cand.pattern_class}` (`{cand.confidence}`)",
                    f"- Provenance: `{cand.provenance}`",
                    f"- Hypothesis: {cand.hypothesis}",
                    f"- Post-edit commands: `{' && '.join(cand.post_edit_commands)}`",
                    "",
                    "```diff",
                    cand.unified_diff.rstrip("\n"),
                    "```",
                    "",
                ]
            )

    return "\n".join(lines).rstrip("\n") + "\n"
