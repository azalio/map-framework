"""Deterministic Chesterton's fence and verification-config weakening sensor."""

from __future__ import annotations

import ast
import configparser
import io
import json
import re
import shlex
import tokenize
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath
from typing import Any

SENSOR_SCHEMA = "review_config_fence_signals.v1"
FENCE_MARKERS: tuple[str, ...] = ("WORKAROUND", "HACK", "SAFETY", "INVARIANT")

_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(WORKAROUND|HACK|SAFETY|INVARIANT)(?![A-Za-z0-9_])"
)
_PREVIEW_LIMIT = 240
_WARNING_LIMIT = 500

_TEST_DIR_SEGMENTS = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "testdata",
        "fixtures",
        "__fixtures__",
    }
)
_TEST_JS_RE = re.compile(r"\.(?:test|spec)\.(?:[cm]?[jt]s|jsx|tsx)$")

_PYTHON_EXTS = frozenset({".py", ".pyi"})
_GO_EXTS = frozenset({".go"})
_C_STYLE_EXTS = frozenset(
    {
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".mts",
        ".cts",
        ".rs",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".java",
        ".kt",
        ".kts",
        ".cs",
        ".swift",
        ".scala",
        ".php",
    }
)
_HASH_STYLE_EXTS = frozenset({".sh", ".bash", ".zsh", ".rb", ".pl", ".r"})
_DASH_STYLE_EXTS = frozenset({".sql", ".lua"})

_ESLINTRC_NAMES = frozenset(
    {
        ".eslintrc",
        ".eslintrc.json",
        ".eslintrc.yml",
        ".eslintrc.yaml",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".eslintrc.mjs",
    }
)
_ESLINT_FLAT_NAMES = frozenset(
    {
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        "eslint.config.ts",
        "eslint.config.mts",
        "eslint.config.cts",
    }
)
_PRECOMMIT_NAMES = frozenset({".pre-commit-config.yaml", ".pre-commit-config.yml"})
_GOLANGCI_NAMES = frozenset(
    {".golangci.yml", ".golangci.yaml", "golangci.yml", "golangci.yaml"}
)
_RUFF_NAMES = frozenset({"ruff.toml", ".ruff.toml"})
_MYPY_INI_NAMES = frozenset({"mypy.ini", ".mypy.ini"})
_MAKE_NAMES = frozenset({"makefile", "gnumakefile"})
_DEDICATED_CONFIG_NAMES = (
    _ESLINTRC_NAMES
    | _ESLINT_FLAT_NAMES
    | _PRECOMMIT_NAMES
    | _GOLANGCI_NAMES
    | _RUFF_NAMES
    | _MYPY_INI_NAMES
    | {"pyrightconfig.json", "pytest.ini", "tsconfig.json"}
)

_PYRIGHT_MODE_RANK = {"off": 0, "basic": 1, "standard": 2, "strict": 3}
_PYRIGHT_DIAG_RANK = {
    "none": 0,
    "false": 0,
    "information": 1,
    "warning": 2,
    "error": 3,
    "true": 3,
}
_ESLINT_SEV_RANK = {"off": 0, "0": 0, "warn": 1, "warning": 1, "1": 1, "error": 2, "2": 2}
_GOLANGCI_DEFAULT_RANK = {"none": 0, "standard": 1, "all": 2}

_MYPY_STRICT_BOOLS: tuple[tuple[str, bool], ...] = (
    ("strict", False),
    ("disallow_untyped_defs", False),
    ("disallow_incomplete_defs", False),
    ("disallow_untyped_calls", False),
    ("disallow_untyped_decorators", False),
    ("disallow_any_generics", False),
    ("disallow_subclassing_any", False),
    ("check_untyped_defs", False),
    ("warn_return_any", False),
    ("warn_unused_ignores", False),
    ("warn_redundant_casts", False),
    ("warn_unused_configs", False),
    ("warn_unreachable", False),
    ("no_implicit_optional", False),
    ("strict_equality", False),
    ("no_implicit_reexport", False),
    ("strict_optional", True),
)
_MYPY_RELAX_BOOLS: tuple[str, ...] = (
    "ignore_errors",
    "ignore_missing_imports",
    "allow_untyped_defs",
    "allow_untyped_calls",
    "allow_redefinition",
)

_TS_STRICT_FAMILY: tuple[str, ...] = (
    "noImplicitAny",
    "strictNullChecks",
    "strictFunctionTypes",
    "strictBindCallApply",
    "strictPropertyInitialization",
    "noImplicitThis",
    "useUnknownInCatchVariables",
    "alwaysStrict",
)
_TS_STRICT_OTHER: tuple[str, ...] = (
    "noUnusedLocals",
    "noUnusedParameters",
    "exactOptionalPropertyTypes",
    "noImplicitReturns",
    "noFallthroughCasesInSwitch",
    "noUncheckedIndexedAccess",
    "noImplicitOverride",
    "noPropertyAccessFromIndexSignature",
    "noEmitOnError",
    "isolatedModules",
    "verbatimModuleSyntax",
    "checkJs",
)
_TS_RELAX_BOOLS: tuple[str, ...] = (
    "skipLibCheck",
    "skipDefaultLibCheck",
    "suppressImplicitAnyIndexErrors",
)

_VERIFY_TARGET_TOKENS = frozenset(
    {
        "check",
        "lint",
        "test",
        "tests",
        "typecheck",
        "type-check",
        "mypy",
        "pyright",
        "ruff",
        "flake8",
        "eslint",
        "tsc",
        "vet",
        "golangci",
        "verify",
        "ci",
        "validate",
        "check-render",
        "format-check",
        "security",
        "audit",
        "coverage",
        "test-unit",
        "test-cov",
        "test-e2e",
        "test-integration",
    }
)
_VERIFY_CMD_RE = re.compile(
    r"\b(?:pytest|ruff|mypy|pyright|flake8|pylint|bandit|eslint|tsc|golangci-lint|"
    r"go\s+(?:test|vet)|cargo\s+(?:test|clippy)|npm\s+test|pnpm\s+test|yarn\s+test|"
    r"pre-commit|check-render|lint-hooks\.py)\b",
    re.IGNORECASE,
)


def is_test_path(path: str) -> bool:
    """Return True for test, spec, and fixture paths."""
    parts = PurePosixPath(path).parts
    if any(part.lower() in _TEST_DIR_SEGMENTS for part in parts[:-1]):
        return True
    name = parts[-1].lower() if parts else ""
    if (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", "_test.rs", "_spec.rb"))
        or name == "conftest.py"
        or bool(_TEST_JS_RE.search(name))
    ):
        return True
    return name.endswith(("test.java", "tests.java", "test.kt"))


def is_verification_config_path(path: str) -> bool:
    """Return True when ``path`` is a recognized linter, typechecker, test, or CI config."""
    posix = PurePosixPath(path)
    parts = [part.lower() for part in posix.parts]
    if not parts:
        return False
    name = parts[-1]
    if name in {
        "pyproject.toml",
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        ".mypy.ini",
        "pyrightconfig.json",
        "pytest.ini",
        ".golangci.yml",
        ".golangci.yaml",
        "golangci.yml",
        "golangci.yaml",
        "tsconfig.json",
        ".pre-commit-config.yaml",
        ".pre-commit-config.yml",
        "makefile",
        "gnumakefile",
    }:
        return True
    if name.startswith("tsconfig.") and name.endswith(".json"):
        return True
    if name in _ESLINTRC_NAMES or name in _ESLINT_FLAT_NAMES:
        return True
    if len(parts) >= 3 and parts[0] == ".github" and parts[1] == "workflows":
        return name.endswith((".yml", ".yaml"))
    return False


def _truncate_text(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 3)].rstrip() + "..."


def _format_list(items: Iterable[str]) -> str:
    ordered = sorted(dict.fromkeys(str(item) for item in items))
    if not ordered:
        return "[]"
    out: list[str] = []
    total = 0
    for idx, item in enumerate(ordered):
        piece = repr(item)
        if out and total + len(piece) + 4 > _PREVIEW_LIMIT - 20:
            rem = len(ordered) - idx
            out.append(f"... (+{rem} more)")
            break
        out.append(piece)
        total += len(piece) + 2
    return "[" + ", ".join(out) + "]"


def _weakening(
    path: str, tool: str, kind: str, setting: str, base: str, current: str
) -> dict[str, str]:
    return {
        "path": path,
        "tool": tool,
        "kind": kind,
        "setting": setting,
        "base": _truncate_text(base),
        "current": _truncate_text(current),
    }


def _strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments and trailing commas outside JSON strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escaped = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    no_comments = "".join(out)
    # Remove trailing commas outside strings before } or ].
    cleaned: list[str] = []
    i = 0
    n = len(no_comments)
    in_str = False
    escaped = False
    while i < n:
        ch = no_comments[i]
        if in_str:
            cleaned.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            cleaned.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < n and no_comments[j] in " \t\r\n":
                j += 1
            if j < n and no_comments[j] in "}]":
                i += 1
                continue
            cleaned.append(ch)
            i += 1
        else:
            cleaned.append(ch)
            i += 1
    return "".join(cleaned)


def _load_jsonc(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_strip_jsonc(text))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1]
    low = val.lower()
    if low in {"true", "yes", "on"}:
        return True
    if low in {"false", "no", "off"}:
        return False
    if low in {"null", "~"}:
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",")]
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _strip_yaml_comment(line: str) -> str:
    quote: str | None = None
    for idx, ch in enumerate(line):
        if quote is not None:
            if ch == quote and (quote == "'" or idx == 0 or line[idx - 1] != "\\"):
                quote = None
        elif ch in {"'", '"'}:
            quote = ch
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _fallback_yaml_load(text: str) -> Any:
    """Minimal indentation-based YAML loader used only when PyYAML is unavailable."""
    raw_lines = text.splitlines()
    tokens: list[tuple[int, str]] = []
    idx = 0
    while idx < len(raw_lines):
        stripped = _strip_yaml_comment(raw_lines[idx]).rstrip()
        idx += 1
        if not stripped.strip() or stripped.strip() in {"---", "..."}:
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        content = stripped.strip()
        if content.endswith((": |", ": |-", ": >", ": >-")):
            key_part = content.split(":", 1)[0].strip()
            block_lines: list[str] = []
            block_indent: int | None = None
            while idx < len(raw_lines):
                nxt = raw_lines[idx]
                if not nxt.strip():
                    block_lines.append("")
                    idx += 1
                    continue
                cur_indent = len(nxt) - len(nxt.lstrip(" "))
                if cur_indent <= indent:
                    break
                if block_indent is None:
                    block_indent = cur_indent
                block_lines.append(nxt[block_indent:])
                idx += 1
            tokens.append((indent, f"{key_part}: {json.dumps(chr(10).join(block_lines))}"))
            continue
        tokens.append((indent, content))
    if not tokens:
        return {}

    def parse_block(pos: int, base_indent: int) -> tuple[Any, int]:
        if pos >= len(tokens):
            return {}, pos
        if tokens[pos][1].startswith("- "):
            seq: list[Any] = []
            while pos < len(tokens) and tokens[pos][0] == base_indent and tokens[pos][1].startswith("- "):
                item_str = tokens[pos][1][2:].strip()
                pos += 1
                if ":" in item_str and not item_str.startswith(("'", '"', "{", "[")):
                    k, v = item_str.split(":", 1)
                    obj: dict[str, Any] = {}
                    val_str = v.strip()
                    if val_str:
                        obj[_parse_yaml_scalar(k)] = _parse_yaml_scalar(val_str)
                    elif pos < len(tokens) and tokens[pos][0] > base_indent:
                        nested, pos = parse_block(pos, tokens[pos][0])
                        obj[_parse_yaml_scalar(k)] = nested
                    else:
                        obj[_parse_yaml_scalar(k)] = None
                    if pos < len(tokens) and tokens[pos][0] > base_indent:
                        more, pos = parse_block(pos, tokens[pos][0])
                        if isinstance(more, dict):
                            obj.update(more)
                    seq.append(obj)
                elif item_str:
                    seq.append(_parse_yaml_scalar(item_str))
                elif pos < len(tokens) and tokens[pos][0] > base_indent:
                    nested, pos = parse_block(pos, tokens[pos][0])
                    seq.append(nested)
            return seq, pos
        mapping: dict[str, Any] = {}
        while pos < len(tokens) and tokens[pos][0] == base_indent and not tokens[pos][1].startswith("- "):
            line = tokens[pos][1]
            pos += 1
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            key = str(_parse_yaml_scalar(k))
            val_str = v.strip()
            if val_str:
                if val_str.startswith('"') and val_str.endswith('"') and "\\" in val_str:
                    try:
                        mapping[key] = json.loads(val_str)
                    except ValueError:
                        mapping[key] = _parse_yaml_scalar(val_str)
                else:
                    mapping[key] = _parse_yaml_scalar(val_str)
            elif pos < len(tokens) and tokens[pos][0] > base_indent:
                nested, pos = parse_block(pos, tokens[pos][0])
                mapping[key] = nested
            else:
                mapping[key] = None
        return mapping, pos

    parsed, _ = parse_block(0, tokens[0][0])
    return parsed


def _as_mapping(value: Any) -> Mapping[Any, Any]:
    return value if isinstance(value, Mapping) else {}


def _load_yaml(text: str) -> dict[Any, Any] | None:
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        try:
            data = _fallback_yaml_load(text)
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else ({} if data is None else None)


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if isinstance(item, (str, int, float))]
    return []


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "yes", "on", "1"}:
            return True
        if low in {"false", "no", "off", "0"}:
            return False
    return None


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _str_dict(value: Any) -> dict[str, set[str]]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, set[str]] = {}
    for key, val in value.items():
        if isinstance(key, str):
            out[key] = set(_as_str_list(val))
    return out


# ---------------------------------------------------------------------------
# Verification config weakening analysis
# ---------------------------------------------------------------------------


def _ruff_effective(raw: Mapping[str, Any]) -> dict[str, Any]:
    lint = raw.get("lint")
    lint_map: Mapping[str, Any] = lint if isinstance(lint, Mapping) else {}

    def merged_list(key: str) -> set[str]:
        return set(_as_str_list(raw.get(key))) | set(_as_str_list(lint_map.get(key)))

    def merged_pfi() -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for source in (
            raw.get("per-file-ignores"),
            raw.get("extend-per-file-ignores"),
            lint_map.get("per-file-ignores"),
            lint_map.get("extend-per-file-ignores"),
        ):
            for pat, rules in _str_dict(source).items():
                out.setdefault(pat, set()).update(rules)
        return out

    def nested_num(section: str, key: str) -> float | None:
        for parent in (lint_map, raw):
            sub = parent.get(section)
            if isinstance(sub, Mapping) and key in sub:
                num = _as_number(sub.get(key))
                if num is not None:
                    return num
        return None

    return {
        "ignore": merged_list("ignore") | merged_list("extend-ignore"),
        "exclude": merged_list("exclude") | merged_list("extend-exclude"),
        "select": merged_list("select") | merged_list("extend-select"),
        "per_file_ignores": merged_pfi(),
        "limits": {
            "mccabe.max-complexity": nested_num("mccabe", "max-complexity"),
            "pylint.max-args": nested_num("pylint", "max-args"),
            "pylint.max-branches": nested_num("pylint", "max-branches"),
            "pylint.max-statements": nested_num("pylint", "max-statements"),
            "pylint.max-returns": nested_num("pylint", "max-returns"),
        },
    }


def _diff_ruff(
    path: str, base_raw: Mapping[str, Any], cur_raw: Mapping[str, Any]
) -> list[dict[str, str]]:
    b = _ruff_effective(base_raw)
    c = _ruff_effective(cur_raw)
    findings: list[dict[str, str]] = []
    for key, kind, setting in (
        ("ignore", "ignore_added", "ruff.ignore"),
        ("exclude", "exclude_added", "ruff.exclude"),
    ):
        added = c[key] - b[key]
        if added:
            findings.append(
                _weakening(path, "ruff", kind, setting, _format_list(b[key]), _format_list(c[key]))
            )
    if "ALL" not in c["select"]:
        removed_sel = b["select"] - c["select"]
        if removed_sel:
            findings.append(
                _weakening(
                    path,
                    "ruff",
                    "rule_removed",
                    "ruff.select",
                    _format_list(b["select"]),
                    _format_list(c["select"]),
                )
            )
    for pat, cur_rules in sorted(c["per_file_ignores"].items()):
        base_rules = b["per_file_ignores"].get(pat, set())
        if cur_rules - base_rules or (pat not in b["per_file_ignores"] and cur_rules):
            findings.append(
                _weakening(
                    path,
                    "ruff",
                    "per_file_ignore_added",
                    f"ruff.per-file-ignores[{pat}]",
                    _format_list(base_rules),
                    _format_list(cur_rules),
                )
            )
    for key, b_val in b["limits"].items():
        c_val = c["limits"][key]
        if b_val is not None and (c_val is None or c_val > b_val):
            findings.append(
                _weakening(
                    path,
                    "ruff",
                    "threshold_weakened",
                    f"ruff.{key}",
                    str(b_val),
                    "unset" if c_val is None else str(c_val),
                )
            )
    return findings


def _diff_mypy_section(
    path: str, prefix: str, b_sec: Mapping[str, Any], c_sec: Mapping[str, Any]
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for flag, default_val in _MYPY_STRICT_BOOLS:
        b_eff = default_val if flag not in b_sec else _as_bool(b_sec[flag])
        c_eff = default_val if flag not in c_sec else _as_bool(c_sec[flag])
        if b_eff is True and c_eff is False:
            findings.append(
                _weakening(path, "mypy", "strict_flag_disabled", f"{prefix}.{flag}", "true", "false")
            )
    for flag in _MYPY_RELAX_BOOLS:
        b_eff = _as_bool(b_sec.get(flag, False))
        c_eff = _as_bool(c_sec.get(flag, False))
        if b_eff is False and c_eff is True:
            findings.append(
                _weakening(path, "mypy", "relax_flag_enabled", f"{prefix}.{flag}", "false", "true")
            )
    b_dis = set(_as_str_list(b_sec.get("disable_error_code")))
    c_dis = set(_as_str_list(c_sec.get("disable_error_code")))
    if c_dis - b_dis:
        findings.append(
            _weakening(
                path,
                "mypy",
                "ignore_added",
                f"{prefix}.disable_error_code",
                _format_list(b_dis),
                _format_list(c_dis),
            )
        )
    b_en = set(_as_str_list(b_sec.get("enable_error_code")))
    c_en = set(_as_str_list(c_sec.get("enable_error_code")))
    if b_en - c_en:
        findings.append(
            _weakening(
                path,
                "mypy",
                "rule_removed",
                f"{prefix}.enable_error_code",
                _format_list(b_en),
                _format_list(c_en),
            )
        )
    b_exc = set(_as_str_list(b_sec.get("exclude")))
    c_exc = set(_as_str_list(c_sec.get("exclude")))
    if c_exc - b_exc:
        findings.append(
            _weakening(
                path,
                "mypy",
                "exclude_added",
                f"{prefix}.exclude",
                _format_list(b_exc),
                _format_list(c_exc),
            )
        )
    return findings


def _diff_mypy_toml(
    path: str, base_mypy: Mapping[str, Any], cur_mypy: Mapping[str, Any]
) -> list[dict[str, str]]:
    findings = _diff_mypy_section(path, "mypy", base_mypy, cur_mypy)
    base_ov: dict[str, Mapping[str, Any]] = {}
    for item in base_mypy.get("overrides", []) if isinstance(base_mypy.get("overrides"), list) else []:
        if isinstance(item, Mapping):
            mods = ",".join(sorted(_as_str_list(item.get("module"))))
            if mods:
                base_ov[mods] = item
    for item in cur_mypy.get("overrides", []) if isinstance(cur_mypy.get("overrides"), list) else []:
        if not isinstance(item, Mapping):
            continue
        mods = ",".join(sorted(_as_str_list(item.get("module"))))
        if not mods:
            continue
        prev = base_ov.get(mods, {})
        findings.extend(_diff_mypy_section(path, f"mypy.overrides[{mods}]", prev, item))
    return findings


def _mypy_ini_parse(text: str) -> dict[str, dict[str, Any]]:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    out: dict[str, dict[str, Any]] = {}
    for sec in parser.sections():
        row: dict[str, Any] = {}
        for k, v in parser.items(sec):
            if k in {"disable_error_code", "enable_error_code", "exclude"}:
                row[k] = [p.strip() for p in re.split(r"[\s,]+", v) if p.strip()]
            else:
                b = _as_bool(v)
                row[k] = b if b is not None else v.strip()
        out[sec] = row
    return out


def _diff_mypy_ini(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    try:
        b_secs = _mypy_ini_parse(base_text)
        c_secs = _mypy_ini_parse(current_text)
    except (configparser.Error, ValueError):
        return []
    findings = _diff_mypy_section(path, "mypy", b_secs.get("mypy", {}), c_secs.get("mypy", {}))
    for sec, c_sec in sorted(c_secs.items()):
        if sec.startswith("mypy-"):
            findings.extend(_diff_mypy_section(path, sec, b_secs.get(sec, {}), c_sec))
    return findings


def _diff_pyright(
    path: str, base_cfg: Mapping[str, Any], cur_cfg: Mapping[str, Any]
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    b_mode = str(base_cfg.get("typeCheckingMode", "standard")).lower()
    c_mode = str(cur_cfg.get("typeCheckingMode", "standard")).lower()
    if (
        b_mode in _PYRIGHT_MODE_RANK
        and c_mode in _PYRIGHT_MODE_RANK
        and _PYRIGHT_MODE_RANK[c_mode] < _PYRIGHT_MODE_RANK[b_mode]
    ):
        findings.append(
            _weakening(path, "pyright", "strict_flag_disabled", "pyright.typeCheckingMode", b_mode, c_mode)
        )
    for key, kind in (("exclude", "exclude_added"), ("ignore", "ignore_added")):
        b_set = set(_as_str_list(base_cfg.get(key)))
        c_set = set(_as_str_list(cur_cfg.get(key)))
        if c_set - b_set:
            findings.append(
                _weakening(path, "pyright", kind, f"pyright.{key}", _format_list(b_set), _format_list(c_set))
            )
    b_strict = set(_as_str_list(base_cfg.get("strict")))
    c_strict = set(_as_str_list(cur_cfg.get("strict")))
    if b_strict - c_strict:
        findings.append(
            _weakening(
                path,
                "pyright",
                "scope_narrowed",
                "pyright.strict",
                _format_list(b_strict),
                _format_list(c_strict),
            )
        )
    all_keys = sorted({k for k in (*base_cfg, *cur_cfg) if isinstance(k, str) and k.startswith("report")})
    for key in all_keys:
        b_raw = base_cfg.get(key)
        c_raw = cur_cfg.get(key)
        b_key = str(b_raw).lower() if b_raw is not None else ""
        c_key = str(c_raw).lower() if c_raw is not None else ""
        c_rank = _PYRIGHT_DIAG_RANK.get(c_key)
        if b_raw is None and c_rank == 0:
            findings.append(_weakening(path, "pyright", "rule_weakened", f"pyright.{key}", "unset", c_key))
        elif b_raw is not None and c_raw is not None:
            b_rank = _PYRIGHT_DIAG_RANK.get(b_key)
            if b_rank is not None and c_rank is not None and c_rank < b_rank:
                findings.append(_weakening(path, "pyright", "rule_weakened", f"pyright.{key}", b_key, c_key))
    return findings


def _diff_coverage_toml(
    path: str, base_cov: Mapping[str, Any], cur_cov: Mapping[str, Any]
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    b_rep = _as_mapping(base_cov.get("report"))
    c_rep = _as_mapping(cur_cov.get("report"))
    b_run = _as_mapping(base_cov.get("run"))
    c_run = _as_mapping(cur_cov.get("run"))
    b_fail = _as_number(b_rep.get("fail_under"))
    c_fail = _as_number(c_rep.get("fail_under"))
    if b_fail is not None:
        if c_fail is None:
            findings.append(
                _weakening(path, "coverage", "threshold_removed", "coverage.report.fail_under", str(b_fail), "unset")
            )
        elif c_fail < b_fail:
            findings.append(
                _weakening(path, "coverage", "threshold_lowered", "coverage.report.fail_under", str(b_fail), str(c_fail))
            )
    if _as_bool(b_run.get("branch")) is True and _as_bool(c_run.get("branch")) is False:
        findings.append(
            _weakening(path, "coverage", "strict_flag_disabled", "coverage.run.branch", "true", "false")
        )
    for sec_name, b_sec, c_sec, key in (
        ("run", b_run, c_run, "omit"),
        ("report", b_rep, c_rep, "exclude_lines"),
        ("report", b_rep, c_rep, "exclude_also"),
    ):
        b_set = set(_as_str_list(b_sec.get(key)))
        c_set = set(_as_str_list(c_sec.get(key)))
        if c_set - b_set:
            findings.append(
                _weakening(
                    path,
                    "coverage",
                    "exclude_added",
                    f"coverage.{sec_name}.{key}",
                    _format_list(b_set),
                    _format_list(c_set),
                )
            )
    return findings


def _extract_cov_fail_under(text: str) -> float | None:
    m = re.search(r"--cov-fail-under(?:\s*=|\s+)([0-9]+(?:\.[0-9]+)?)", text)
    return float(m.group(1)) if m else None


def _extract_pytest_ignores(addopts: str) -> set[str]:
    try:
        tokens = shlex.split(addopts)
    except ValueError:
        tokens = addopts.split()
    out: set[str] = set()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith(("--ignore=", "--ignore-glob=")):
            out.add(tok.split("=", 1)[1])
        elif tok in {"--ignore", "--ignore-glob"} and i + 1 < len(tokens):
            out.add(tokens[i + 1])
            i += 1
        i += 1
    return out


def _diff_pytest(
    path: str, b_sec: Mapping[str, Any], c_sec: Mapping[str, Any]
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    b_add = " ".join(_as_str_list(b_sec.get("addopts"))) if isinstance(b_sec.get("addopts"), list) else str(b_sec.get("addopts") or "")
    c_add = " ".join(_as_str_list(c_sec.get("addopts"))) if isinstance(c_sec.get("addopts"), list) else str(c_sec.get("addopts") or "")
    b_cov = _extract_cov_fail_under(b_add)
    c_cov = _extract_cov_fail_under(c_add)
    if b_cov is not None and (c_cov is None or c_cov < b_cov):
        findings.append(
            _weakening(
                path,
                "pytest",
                "threshold_removed" if c_cov is None else "threshold_lowered",
                "pytest.addopts.--cov-fail-under",
                str(b_cov),
                "unset" if c_cov is None else str(c_cov),
            )
        )
    for flag in ("--strict-markers", "--strict-config"):
        if flag in b_add.split() and flag not in c_add.split():
            findings.append(
                _weakening(path, "pytest", "strict_flag_disabled", f"pytest.addopts.{flag}", "present", "removed")
            )
    if re.search(r"(?:^|\s)-W\s*error(?:\s|$)", b_add) and not re.search(r"(?:^|\s)-W\s*error(?:\s|$)", c_add):
        findings.append(
            _weakening(path, "pytest", "strict_flag_disabled", "pytest.addopts.-W", "error", "removed")
        )
    b_ign = _extract_pytest_ignores(b_add)
    c_ign = _extract_pytest_ignores(c_add)
    if c_ign - b_ign:
        findings.append(
            _weakening(path, "pytest", "ignore_added", "pytest.addopts.--ignore", _format_list(b_ign), _format_list(c_ign))
        )
    b_fw = set(_as_str_list(b_sec.get("filterwarnings")))
    c_fw = set(_as_str_list(c_sec.get("filterwarnings")))
    if "error" in b_fw and "error" not in c_fw:
        findings.append(
            _weakening(path, "pytest", "strict_flag_disabled", "pytest.filterwarnings", "error", _format_list(c_fw))
        )
    new_ignores = {item for item in (c_fw - b_fw) if item.startswith("ignore")}
    if new_ignores:
        findings.append(
            _weakening(path, "pytest", "ignore_added", "pytest.filterwarnings", _format_list(b_fw), _format_list(c_fw))
        )
    b_no = set(_as_str_list(b_sec.get("norecursedirs")))
    c_no = set(_as_str_list(c_sec.get("norecursedirs")))
    if c_no - b_no:
        findings.append(
            _weakening(path, "pytest", "exclude_added", "pytest.norecursedirs", _format_list(b_no), _format_list(c_no))
        )
    b_tp = set(_as_str_list(b_sec.get("testpaths")))
    c_tp = set(_as_str_list(c_sec.get("testpaths")))
    if b_tp - c_tp:
        findings.append(
            _weakening(path, "pytest", "scope_narrowed", "pytest.testpaths", _format_list(b_tp), _format_list(c_tp))
        )
    return findings


def _diff_pytest_ini(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    def parse_sec(text: str) -> dict[str, Any]:
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(text)
        if not parser.has_section("pytest"):
            return {}
        out: dict[str, Any] = {}
        for k, v in parser.items("pytest"):
            if k in {"filterwarnings", "testpaths", "norecursedirs"}:
                out[k] = [line.strip() for line in v.splitlines() if line.strip()] if "\n" in v else v.split()
            else:
                out[k] = v
        return out

    try:
        return _diff_pytest(path, parse_sec(base_text), parse_sec(current_text))
    except (configparser.Error, ValueError):
        return []


def _diff_pyproject_toml(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    try:
        b_doc = tomllib.loads(base_text)
        c_doc = tomllib.loads(current_text)
    except tomllib.TOMLDecodeError:
        return []
    b_tool = _as_mapping(b_doc.get("tool"))
    c_tool = _as_mapping(c_doc.get("tool"))
    findings: list[dict[str, str]] = []
    if isinstance(b_tool.get("ruff"), Mapping) or isinstance(c_tool.get("ruff"), Mapping):
        findings.extend(_diff_ruff(path, _as_mapping(b_tool.get("ruff")), _as_mapping(c_tool.get("ruff"))))
    if isinstance(b_tool.get("mypy"), Mapping) or isinstance(c_tool.get("mypy"), Mapping):
        findings.extend(_diff_mypy_toml(path, _as_mapping(b_tool.get("mypy")), _as_mapping(c_tool.get("mypy"))))
    if isinstance(b_tool.get("pyright"), Mapping) or isinstance(c_tool.get("pyright"), Mapping):
        findings.extend(_diff_pyright(path, _as_mapping(b_tool.get("pyright")), _as_mapping(c_tool.get("pyright"))))
    if isinstance(b_tool.get("coverage"), Mapping) or isinstance(c_tool.get("coverage"), Mapping):
        findings.extend(_diff_coverage_toml(path, _as_mapping(b_tool.get("coverage")), _as_mapping(c_tool.get("coverage"))))
    b_pt = _as_mapping(_as_mapping(b_tool.get("pytest")).get("ini_options"))
    c_pt = _as_mapping(_as_mapping(c_tool.get("pytest")).get("ini_options"))
    if b_pt or c_pt:
        findings.extend(_diff_pytest(path, b_pt, c_pt))
    return findings


def _diff_ruff_toml(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    try:
        return _diff_ruff(path, tomllib.loads(base_text), tomllib.loads(current_text))
    except tomllib.TOMLDecodeError:
        return []


def _diff_golangci(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    b_doc = _load_yaml(base_text)
    c_doc = _load_yaml(current_text)
    if b_doc is None or c_doc is None:
        return []
    findings: list[dict[str, str]] = []
    b_linters = _as_mapping(b_doc.get("linters"))
    c_linters = _as_mapping(c_doc.get("linters"))
    b_issues = _as_mapping(b_doc.get("issues"))
    c_issues = _as_mapping(c_doc.get("issues"))
    b_run = _as_mapping(b_doc.get("run"))
    c_run = _as_mapping(c_doc.get("run"))

    b_dis = set(_as_str_list(b_linters.get("disable")))
    c_dis = set(_as_str_list(c_linters.get("disable")))
    if c_dis - b_dis:
        findings.append(_weakening(path, "golangci-lint", "ignore_added", "linters.disable", _format_list(b_dis), _format_list(c_dis)))
    if _as_bool(b_linters.get("disable-all", False)) is False and _as_bool(c_linters.get("disable-all", False)) is True:
        findings.append(_weakening(path, "golangci-lint", "relax_flag_enabled", "linters.disable-all", "false", "true"))
    b_def = str(b_linters.get("default", "")).lower()
    c_def = str(c_linters.get("default", "")).lower()
    if b_def in _GOLANGCI_DEFAULT_RANK and c_def in _GOLANGCI_DEFAULT_RANK and _GOLANGCI_DEFAULT_RANK[c_def] < _GOLANGCI_DEFAULT_RANK[b_def]:
        findings.append(_weakening(path, "golangci-lint", "strict_flag_disabled", "linters.default", b_def, c_def))
    b_en = set(_as_str_list(b_linters.get("enable")))
    c_en = set(_as_str_list(c_linters.get("enable")))
    if b_en - c_en:
        findings.append(_weakening(path, "golangci-lint", "rule_removed", "linters.enable", _format_list(b_en), _format_list(c_en)))

    for label, b_sec, c_sec, key in (
        ("issues.exclude", b_issues, c_issues, "exclude"),
        ("issues.exclude-dirs", b_issues, c_issues, "exclude-dirs"),
        ("issues.exclude-files", b_issues, c_issues, "exclude-files"),
        ("run.skip-dirs", b_run, c_run, "skip-dirs"),
        ("run.skip-files", b_run, c_run, "skip-files"),
    ):
        bs = set(_as_str_list(b_sec.get(key)))
        cs = set(_as_str_list(c_sec.get(key)))
        if cs - bs:
            findings.append(_weakening(path, "golangci-lint", "exclude_added", label, _format_list(bs), _format_list(cs)))
    if _as_bool(b_issues.get("exclude-use-default", False)) is False and _as_bool(c_issues.get("exclude-use-default", False)) is True:
        findings.append(_weakening(path, "golangci-lint", "relax_flag_enabled", "issues.exclude-use-default", "false", "true"))

    b_ex_rules = {json.dumps(r, sort_keys=True) for r in (b_issues.get("exclude-rules") or []) if isinstance(r, Mapping)}
    c_ex_rules = {json.dumps(r, sort_keys=True) for r in (c_issues.get("exclude-rules") or []) if isinstance(r, Mapping)}
    if c_ex_rules - b_ex_rules:
        findings.append(
            _weakening(path, "golangci-lint", "exclude_added", "issues.exclude-rules", f"{len(b_ex_rules)} rules", f"{len(c_ex_rules)} rules")
        )
    # golangci-lint v2 exclusions
    b_v2_exc = _as_mapping(b_linters.get("exclusions"))
    c_v2_exc = _as_mapping(c_linters.get("exclusions"))
    b_v2_p = set(_as_str_list(b_v2_exc.get("paths")))
    c_v2_p = set(_as_str_list(c_v2_exc.get("paths")))
    if c_v2_p - b_v2_p:
        findings.append(_weakening(path, "golangci-lint", "exclude_added", "linters.exclusions.paths", _format_list(b_v2_p), _format_list(c_v2_p)))
    b_v2_r = {json.dumps(r, sort_keys=True) for r in (b_v2_exc.get("rules") or []) if isinstance(r, Mapping)}
    c_v2_r = {json.dumps(r, sort_keys=True) for r in (c_v2_exc.get("rules") or []) if isinstance(r, Mapping)}
    if c_v2_r - b_v2_r:
        findings.append(
            _weakening(path, "golangci-lint", "exclude_added", "linters.exclusions.rules", f"{len(b_v2_r)} rules", f"{len(c_v2_r)} rules")
        )

    def linter_cfg(doc: Mapping[str, Any], name: str) -> Mapping[str, Any]:
        for container in (doc.get("linters-settings"), doc.get("linters", {}).get("settings") if isinstance(doc.get("linters"), Mapping) else None):
            if isinstance(container, Mapping) and isinstance(container.get(name), Mapping):
                return container[name]
        return {}

    for lname, key in (
        ("gocyclo", "min-complexity"),
        ("gocognit", "min-complexity"),
        ("cyclop", "max-complexity"),
        ("funlen", "lines"),
        ("funlen", "statements"),
        ("nestif", "min-complexity"),
        ("lll", "line-length"),
    ):
        bv = _as_number(linter_cfg(b_doc, lname).get(key))
        cv = _as_number(linter_cfg(c_doc, lname).get(key))
        if bv is not None and (cv is None or cv > bv):
            findings.append(
                _weakening(path, "golangci-lint", "threshold_weakened", f"{lname}.{key}", str(bv), "unset" if cv is None else str(cv))
            )
    b_err = linter_cfg(b_doc, "errcheck")
    c_err = linter_cfg(c_doc, "errcheck")
    for ek in ("exclude-functions", "ignore"):
        bs = set(_as_str_list(b_err.get(ek)))
        cs = set(_as_str_list(c_err.get(ek)))
        if cs - bs:
            findings.append(_weakening(path, "golangci-lint", "exclude_added", f"errcheck.{ek}", _format_list(bs), _format_list(cs)))
    for ek in ("check-type-assertions", "check-blank"):
        if _as_bool(b_err.get(ek)) is True and _as_bool(c_err.get(ek)) is False:
            findings.append(_weakening(path, "golangci-lint", "strict_flag_disabled", f"errcheck.{ek}", "true", "false"))
    return findings


def _diff_tsconfig(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    b_doc = _load_jsonc(base_text)
    c_doc = _load_jsonc(current_text)
    if b_doc is None or c_doc is None:
        return []
    findings: list[dict[str, str]] = []
    b_co = _as_mapping(b_doc.get("compilerOptions"))
    c_co = _as_mapping(c_doc.get("compilerOptions"))
    b_strict = _as_bool(b_co.get("strict", False)) is True
    c_strict = _as_bool(c_co.get("strict", False)) is True
    if b_strict and not c_strict:
        findings.append(_weakening(path, "typescript", "strict_flag_disabled", "compilerOptions.strict", "true", "false"))
    for flag in _TS_STRICT_FAMILY:
        b_eff = _as_bool(b_co[flag]) if flag in b_co else b_strict
        c_eff = _as_bool(c_co[flag]) if flag in c_co else c_strict
        if b_eff is True and c_eff is False:
            findings.append(_weakening(path, "typescript", "strict_flag_disabled", f"compilerOptions.{flag}", "true", "false"))
    for flag in _TS_STRICT_OTHER:
        b_eff = _as_bool(b_co.get(flag, False))
        c_eff = _as_bool(c_co.get(flag, False))
        if b_eff is True and c_eff is False:
            findings.append(_weakening(path, "typescript", "strict_flag_disabled", f"compilerOptions.{flag}", "true", "false"))
    for flag in _TS_RELAX_BOOLS:
        b_eff = _as_bool(b_co.get(flag, False))
        c_eff = _as_bool(c_co.get(flag, False))
        if b_eff is False and c_eff is True:
            findings.append(_weakening(path, "typescript", "relax_flag_enabled", f"compilerOptions.{flag}", "false", "true"))
    b_exc = set(_as_str_list(b_doc.get("exclude")))
    c_exc = set(_as_str_list(c_doc.get("exclude")))
    if c_exc - b_exc:
        findings.append(_weakening(path, "typescript", "exclude_added", "tsconfig.exclude", _format_list(b_exc), _format_list(c_exc)))
    for scope_key in ("include", "files"):
        bs = set(_as_str_list(b_doc.get(scope_key)))
        cs = set(_as_str_list(c_doc.get(scope_key)))
        if bs - cs:
            findings.append(_weakening(path, "typescript", "scope_narrowed", f"tsconfig.{scope_key}", _format_list(bs), _format_list(cs)))
    return findings


def _eslint_rule_sev(val: Any) -> int | None:
    if isinstance(val, list) and val:
        val = val[0]
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val in {0, 1, 2}:
        return val
    if isinstance(val, str):
        return _ESLINT_SEV_RANK.get(val.strip().lower())
    return None


def _eslint_complexity_max(val: Any) -> float | None:
    if isinstance(val, list) and len(val) >= 2:
        if isinstance(val[1], Mapping):
            return _as_number(val[1].get("max"))
        return _as_number(val[1])
    return None


def _diff_eslint_data(path: str, b_doc: Mapping[str, Any], c_doc: Mapping[str, Any]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    b_ign = set(_as_str_list(b_doc.get("ignorePatterns"))) | set(_as_str_list(b_doc.get("ignores")))
    c_ign = set(_as_str_list(c_doc.get("ignorePatterns"))) | set(_as_str_list(c_doc.get("ignores")))
    if c_ign - b_ign:
        findings.append(_weakening(path, "eslint", "ignore_added", "eslint.ignorePatterns", _format_list(b_ign), _format_list(c_ign)))
    b_ext = set(_as_str_list(b_doc.get("extends")))
    c_ext = set(_as_str_list(c_doc.get("extends")))
    if b_ext - c_ext:
        findings.append(_weakening(path, "eslint", "rule_removed", "eslint.extends", _format_list(b_ext), _format_list(c_ext)))
    b_rules = _as_mapping(b_doc.get("rules"))
    c_rules = _as_mapping(c_doc.get("rules"))
    for rname, c_val in sorted(c_rules.items()):
        if not isinstance(rname, str):
            continue
        c_sev = _eslint_rule_sev(c_val)
        b_val = b_rules.get(rname)
        b_sev = _eslint_rule_sev(b_val) if rname in b_rules else None
        if rname not in b_rules and c_sev == 0:
            findings.append(_weakening(path, "eslint", "rule_weakened", f"eslint.rules.{rname}", "unset", "off"))
        elif b_sev is not None and c_sev is not None and c_sev < b_sev:
            findings.append(_weakening(path, "eslint", "rule_weakened", f"eslint.rules.{rname}", str(b_sev), str(c_sev)))
    b_cx = _eslint_complexity_max(b_rules.get("complexity"))
    c_cx = _eslint_complexity_max(c_rules.get("complexity"))
    if b_cx is not None and c_cx is not None and c_cx > b_cx:
        findings.append(_weakening(path, "eslint", "threshold_weakened", "eslint.rules.complexity.max", str(b_cx), str(c_cx)))
    return findings


def _extract_eslint_js_signals(text: str) -> dict[str, Any]:
    ignores: set[str] = set()
    for m in re.finditer(r"""\b(?:ignores|ignorePatterns)\s*:\s*\[([^\]]*)\]""", text, re.DOTALL):
        for s in re.findall(r"""(['"])((?:\\.|(?!\1).)*)\1""", m.group(1)):
            ignores.add(s[1])
    rules: dict[str, Any] = {}
    for m in re.finditer(
        r"""(['"])([@a-zA-Z0-9_/-]+)\1\s*:\s*(off|warn|error|0|1|2|['"](?:off|warn|error)['"])""",
        text,
    ):
        rules[m.group(2)] = m.group(3).strip("'\"")
    cx = re.search(r"""['"]?complexity['"]?\s*:\s*\[\s*['"]?(?:warn|error|1|2)['"]?\s*,\s*([0-9]+)""", text)
    if cx:
        rules["complexity"] = ["error", int(cx.group(1))]
    return {"ignores": sorted(ignores), "rules": rules}


def _diff_eslint(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    name = PurePosixPath(path).name.lower()
    if name.endswith((".yml", ".yaml")):
        b_doc, c_doc = _load_yaml(base_text), _load_yaml(current_text)
        return _diff_eslint_data(path, b_doc, c_doc) if b_doc is not None and c_doc is not None else []
    if name in {".eslintrc", ".eslintrc.json"}:
        b_doc, c_doc = _load_jsonc(base_text), _load_jsonc(current_text)
        return _diff_eslint_data(path, b_doc, c_doc) if b_doc is not None and c_doc is not None else []
    return _diff_eslint_data(path, _extract_eslint_js_signals(base_text), _extract_eslint_js_signals(current_text))


def _precommit_hooks(doc: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    hooks: dict[tuple[str, str], dict[str, Any]] = {}
    repos = doc.get("repos")
    if not isinstance(repos, list):
        return hooks
    for repo in repos:
        if not isinstance(repo, Mapping):
            continue
        rname = str(repo.get("repo", ""))
        for h in repo.get("hooks") or []:
            if not isinstance(h, Mapping) or not h.get("id"):
                continue
            hooks[(rname, str(h["id"]))] = {
                "exclude": str(h.get("exclude", "") or ""),
                "args": _as_str_list(h.get("args")),
            }
    return hooks


def _diff_precommit(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    b_doc, c_doc = _load_yaml(base_text), _load_yaml(current_text)
    if b_doc is None or c_doc is None:
        return []
    findings: list[dict[str, str]] = []
    b_exc = str(b_doc.get("exclude", "") or "")
    c_exc = str(c_doc.get("exclude", "") or "")
    if c_exc and c_exc != b_exc and (not b_exc or len(c_exc) > len(b_exc)):
        findings.append(_weakening(path, "pre-commit", "exclude_added", "pre-commit.exclude", b_exc or "unset", c_exc))
    b_hooks = _precommit_hooks(b_doc)
    c_hooks = _precommit_hooks(c_doc)
    for key in sorted(set(b_hooks) - set(c_hooks)):
        findings.append(_weakening(path, "pre-commit", "verification_step_removed", f"pre-commit.hook.{key[1]}", f"{key[0]}:{key[1]}", "removed"))
    for key, bh in sorted(b_hooks.items()):
        if key not in c_hooks:
            continue
        ch = c_hooks[key]
        if ch["exclude"] and ch["exclude"] != bh["exclude"] and (not bh["exclude"] or len(ch["exclude"]) > len(bh["exclude"])):
            findings.append(_weakening(path, "pre-commit", "exclude_added", f"pre-commit.{key[1]}.exclude", bh["exclude"] or "unset", ch["exclude"]))
        b_flags = {a for a in bh["args"] if a.startswith(("--ignore", "--exclude", "--skip"))}
        c_flags = {a for a in ch["args"] if a.startswith(("--ignore", "--exclude", "--skip"))}
        if c_flags - b_flags:
            findings.append(_weakening(path, "pre-commit", "ignore_added", f"pre-commit.{key[1]}.args", _format_list(b_flags), _format_list(c_flags)))
    return findings


def _parse_makefile(text: str) -> dict[str, tuple[list[str], list[str]]]:
    logical: list[str] = []
    buf = ""
    for line in text.splitlines():
        if line.endswith("\\"):
            buf += line[:-1] + " "
        else:
            logical.append(buf + line)
            buf = ""
    if buf:
        logical.append(buf)
    targets: dict[str, tuple[list[str], list[str]]] = {}
    current: str | None = None
    for line in logical:
        if line.startswith("\t"):
            if current is not None:
                cmd = line.lstrip("\t ").strip()
                if cmd and not cmd.startswith("#"):
                    targets[current][1].append(cmd)
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" in line and not re.match(r"^[A-Za-z0-9_.-]+\s*(?:\+|=|:=|\?=|::=)", line):
            head, _, tail = line.partition(":")
            tname = head.strip()
            if tname and not tname.startswith("."):
                prereqs = [p for p in tail.split("#", 1)[0].split() if p]
                targets[tname] = (prereqs, [])
                current = tname
                continue
        current = None
    return targets


def _is_verify_target(name: str, cmds: list[str]) -> bool:
    low = name.lower()
    if low in _VERIFY_TARGET_TOKENS or any(low.startswith(p) for p in ("test", "lint", "check")):
        return True
    return any(_VERIFY_CMD_RE.search(cmd) for cmd in cmds)


def _norm_cmd(cmd: str) -> str:
    return " ".join(cmd.lstrip("@-+ ").split())


def _diff_makefile(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    b_t = _parse_makefile(base_text)
    c_t = _parse_makefile(current_text)
    findings: list[dict[str, str]] = []
    for name, (b_pre, b_cmds) in sorted(b_t.items()):
        if not _is_verify_target(name, b_cmds):
            continue
        if name not in c_t:
            findings.append(_weakening(path, "make", "verification_step_removed", f"Makefile.{name}", "present", "removed"))
            continue
        c_pre, c_cmds = c_t[name]
        removed_pre = [p for p in b_pre if p not in c_pre and p.lower() in _VERIFY_TARGET_TOKENS]
        if removed_pre:
            findings.append(_weakening(path, "make", "verification_step_removed", f"Makefile.{name}.prereqs", _format_list(b_pre), _format_list(c_pre)))
        c_norm = {_norm_cmd(c) for c in c_cmds}
        for cmd in b_cmds:
            if not _VERIFY_CMD_RE.search(cmd):
                continue
            nc = _norm_cmd(cmd)
            if nc not in c_norm and not any(nc in cn for cn in c_norm):
                # Check if same command acquired ignore-errors prefix '-' or '|| true'
                swallowed = [cn for cn in c_cmds if nc in _norm_cmd(cn) and (cn.lstrip("@").startswith("-") or re.search(r"\|\|\s*(?:true|:)\b", cn))]
                if not swallowed:
                    findings.append(_weakening(path, "make", "verification_step_removed", f"Makefile.{name}.recipe", cmd, "removed"))
        for cmd in c_cmds:
            if not _VERIFY_CMD_RE.search(cmd):
                continue
            if (cmd.lstrip("@").startswith("-") or re.search(r"\|\|\s*(?:true|:)\b", cmd)) and _norm_cmd(cmd) not in {_norm_cmd(x) for x in b_cmds if x.lstrip("@").startswith("-") or re.search(r"\|\|\s*(?:true|:)\b", x)}:
                findings.append(_weakening(path, "make", "relax_flag_enabled", f"Makefile.{name}.ignore_error", "fail-on-error", cmd))
        b_cov = _extract_cov_fail_under("\n".join(b_cmds))
        c_cov = _extract_cov_fail_under("\n".join(c_cmds))
        if b_cov is not None and (c_cov is None or c_cov < b_cov):
            findings.append(_weakening(path, "make", "threshold_lowered" if c_cov is not None else "threshold_removed", f"Makefile.{name}.--cov-fail-under", str(b_cov), "unset" if c_cov is None else str(c_cov)))
    return findings


def _diff_github_workflow(path: str, base_text: str, current_text: str) -> list[dict[str, str]]:
    b_doc, c_doc = _load_yaml(base_text), _load_yaml(current_text)
    if b_doc is None or c_doc is None:
        return []
    findings: list[dict[str, str]] = []
    # Check pull_request trigger removal and paths-ignore additions.
    b_on = b_doc["on"] if "on" in b_doc else b_doc.get(True)
    c_on = c_doc["on"] if "on" in c_doc else c_doc.get(True)
    if isinstance(b_on, list) and "pull_request" in b_on:
        cur_triggers = c_on if isinstance(c_on, (list, Mapping)) else ([c_on] if isinstance(c_on, str) else [])
        if "pull_request" not in cur_triggers:
            findings.append(_weakening(path, "github-actions", "verification_step_removed", "workflow.on.pull_request", "present", "removed"))
    elif isinstance(b_on, Mapping) and "pull_request" in b_on:
        if isinstance(c_on, (Mapping, list)) and "pull_request" not in c_on:
            findings.append(_weakening(path, "github-actions", "verification_step_removed", "workflow.on.pull_request", "present", "removed"))
        elif isinstance(c_on, Mapping) and isinstance(b_on.get("pull_request"), Mapping) and isinstance(c_on.get("pull_request"), Mapping):
            bp = set(_as_str_list(b_on["pull_request"].get("paths-ignore")))
            cp = set(_as_str_list(c_on["pull_request"].get("paths-ignore")))
            if cp - bp:
                findings.append(_weakening(path, "github-actions", "exclude_added", "workflow.on.pull_request.paths-ignore", _format_list(bp), _format_list(cp)))

    b_jobs = _as_mapping(b_doc.get("jobs"))
    c_jobs = _as_mapping(c_doc.get("jobs"))
    for jid, b_job in sorted(b_jobs.items()):
        if not isinstance(b_job, Mapping):
            continue
        c_job_raw = c_jobs.get(jid)
        if not isinstance(c_job_raw, Mapping):
            findings.append(_weakening(path, "github-actions", "verification_step_removed", f"jobs.{jid}", "present", "removed"))
            continue
        c_job = c_job_raw
        if _as_bool(b_job.get("continue-on-error", False)) is False and _as_bool(c_job.get("continue-on-error", False)) is True:
            findings.append(_weakening(path, "github-actions", "relax_flag_enabled", f"jobs.{jid}.continue-on-error", "false", "true"))
        if str(c_job.get("if", "")).strip().lower() in {"false", "${{ false }}"} and str(b_job.get("if", "")).strip().lower() not in {"false", "${{ false }}"}:
            findings.append(_weakening(path, "github-actions", "relax_flag_enabled", f"jobs.{jid}.if", str(b_job.get("if", "always")), str(c_job.get("if"))))
        b_steps = [s for s in (b_job.get("steps") or []) if isinstance(s, Mapping)]
        c_steps = [s for s in (c_job.get("steps") or []) if isinstance(s, Mapping)]
        c_ids = {str(s["id"]): s for s in c_steps if s.get("id")}
        c_names = {str(s["name"]): s for s in c_steps if s.get("name")}
        c_runs = {" ".join(str(s["run"]).split()): s for s in c_steps if s.get("run")}
        for idx, bs in enumerate(b_steps):
            label = str(bs.get("id") or bs.get("name") or f"step[{idx}]")
            cs = (
                c_ids.get(str(bs["id"])) if bs.get("id")
                else c_names.get(str(bs["name"])) if bs.get("name")
                else c_runs.get(" ".join(str(bs.get("run", "")).split()))
            )
            b_run = str(bs.get("run", ""))
            if cs is None:
                if b_run and (" ".join(b_run.split()) not in c_runs):
                    findings.append(_weakening(path, "github-actions", "verification_step_removed", f"jobs.{jid}.steps.{label}", b_run, "removed"))
                continue
            if _as_bool(bs.get("continue-on-error", False)) is False and _as_bool(cs.get("continue-on-error", False)) is True:
                findings.append(_weakening(path, "github-actions", "relax_flag_enabled", f"jobs.{jid}.steps.{label}.continue-on-error", "false", "true"))
            if str(cs.get("if", "")).strip().lower() in {"false", "${{ false }}"} and str(bs.get("if", "")).strip().lower() not in {"false", "${{ false }}"}:
                findings.append(_weakening(path, "github-actions", "relax_flag_enabled", f"jobs.{jid}.steps.{label}.if", str(bs.get("if", "always")), str(cs.get("if"))))
            c_run = str(cs.get("run", ""))
            if c_run and re.search(r"\|\|\s*(?:true|:)\b", c_run) and not re.search(r"\|\|\s*(?:true|:)\b", b_run):
                findings.append(_weakening(path, "github-actions", "relax_flag_enabled", f"jobs.{jid}.steps.{label}.run", b_run, c_run))
            b_cov = _extract_cov_fail_under(b_run)
            c_cov = _extract_cov_fail_under(c_run)
            if b_cov is not None and (c_cov is None or c_cov < b_cov):
                findings.append(_weakening(path, "github-actions", "threshold_lowered" if c_cov is not None else "threshold_removed", f"jobs.{jid}.steps.{label}.--cov-fail-under", str(b_cov), "unset" if c_cov is None else str(c_cov)))
    return findings


def analyze_config_weakenings(
    path: str,
    base_text: str,
    current_text: str,
    *,
    base_exists: bool = True,
    current_exists: bool = True,
) -> list[dict[str, str]]:
    """Return structured weakening diffs ``base -> current`` for verification configs."""
    if not is_verification_config_path(path) or not base_exists:
        return []
    posix = PurePosixPath(path)
    name = posix.name.lower()
    parts = [part.lower() for part in posix.parts]
    if not current_exists:
        if name in _DEDICATED_CONFIG_NAMES or (len(parts) >= 3 and parts[0] == ".github" and parts[1] == "workflows"):
            return [_weakening(path, name, "config_deleted", path, "present", "deleted")]
        if name == "pyproject.toml" and _diff_pyproject_toml(path, base_text, ""):
            return [_weakening(path, "pyproject", "config_deleted", path, "present", "deleted")]
        return []
    if name == "pyproject.toml":
        return _diff_pyproject_toml(path, base_text, current_text)
    if name in _RUFF_NAMES:
        return _diff_ruff_toml(path, base_text, current_text)
    if name in _MYPY_INI_NAMES:
        return _diff_mypy_ini(path, base_text, current_text)
    if name == "pyrightconfig.json":
        b_doc, c_doc = _load_jsonc(base_text), _load_jsonc(current_text)
        return _diff_pyright(path, b_doc, c_doc) if b_doc is not None and c_doc is not None else []
    if name == "pytest.ini":
        return _diff_pytest_ini(path, base_text, current_text)
    if name in _GOLANGCI_NAMES:
        return _diff_golangci(path, base_text, current_text)
    if name == "tsconfig.json" or (name.startswith("tsconfig.") and name.endswith(".json")):
        return _diff_tsconfig(path, base_text, current_text)
    if name in _ESLINTRC_NAMES or name in _ESLINT_FLAT_NAMES:
        return _diff_eslint(path, base_text, current_text)
    if name in _PRECOMMIT_NAMES:
        return _diff_precommit(path, base_text, current_text)
    if name in _MAKE_NAMES:
        return _diff_makefile(path, base_text, current_text)
    if len(parts) >= 3 and parts[0] == ".github" and parts[1] == "workflows":
        return _diff_github_workflow(path, base_text, current_text)
    return []


# ---------------------------------------------------------------------------
# Chesterton's fence comment-removal sensor
# ---------------------------------------------------------------------------


def _marker_blocks_from_lines(
    comments: list[tuple[int, int, str]],
) -> list[dict[str, Any]]:
    """Group adjacent comment lines into contiguous blocks and extract fence markers."""
    if not comments:
        return []
    sorted_items = sorted(comments, key=lambda item: (item[0], item[1]))
    blocks: list[list[tuple[int, int, str]]] = []
    for line, end_line, text in sorted_items:
        if blocks and line <= blocks[-1][-1][1] + 1:
            blocks[-1].append((line, end_line, text))
        else:
            blocks.append([(line, end_line, text)])
    marked: list[dict[str, Any]] = []
    for block in blocks:
        joined = "\n".join(item[2].strip() for item in block)
        matches = _MARKER_RE.findall(joined)
        if not matches:
            continue
        marked.append(
            {
                "start_line": block[0][0],
                "end_line": block[-1][1],
                "marker": matches[0],
                "warning_text": _truncate_text(joined, _WARNING_LIMIT),
            }
        )
    return marked


def _python_comments(src: str) -> list[tuple[int, int, str]]:
    comments: list[tuple[int, int, str]] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (tokenize.TokenError, IndentationError):
        return comments
    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            comments.append((tok.start[0], tok.end[0], tok.string))
    return comments


def _python_index(
    src: str,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str, str], list[int]]] | None:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    comments = _python_comments(src)
    blocks = _marker_blocks_from_lines(comments)

    targets: list[dict[str, Any]] = []
    counts: dict[tuple[str, str, str], list[int]] = {}

    def walk_body(stmts: list[ast.stmt], scope: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                def_start = min([stmt.lineno, *(d.lineno for d in stmt.decorator_list)])
                def_end = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                qual = f"{scope}.{stmt.name}" if scope else stmt.name
                norm = ast.dump(stmt, include_attributes=False)
                entry = {
                    "kind": "def",
                    "scope": scope,
                    "symbol": qual,
                    "norm": norm,
                    "attach_start": def_start,
                    "attach_end": stmt.lineno,
                    "start": def_start,
                    "lineno": stmt.lineno,
                    "end": def_end,
                }
                targets.append(entry)
                counts.setdefault((scope, "def", norm), []).append(stmt.lineno)
                walk_body(stmt.body, qual)
            else:
                end_line = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                norm = ast.dump(stmt, include_attributes=False)
                entry = {
                    "kind": "stmt",
                    "scope": scope,
                    "symbol": scope or "<module>",
                    "norm": norm,
                    "attach_start": stmt.lineno,
                    "attach_end": stmt.lineno,
                    "start": stmt.lineno,
                    "lineno": stmt.lineno,
                    "end": end_line,
                }
                targets.append(entry)
                counts.setdefault((scope, "stmt", norm), []).append(stmt.lineno)
                for attr in ("body", "orelse", "finalbody"):
                    child = getattr(stmt, attr, None)
                    if isinstance(child, list):
                        walk_body([s for s in child if isinstance(s, ast.stmt)], scope)
                handlers = getattr(stmt, "handlers", None)
                if isinstance(handlers, list):
                    for h in handlers:
                        if isinstance(h, ast.ExceptHandler):
                            walk_body(h.body, scope)

    walk_body(tree.body, "")

    def attach_target(block: dict[str, Any]) -> dict[str, Any] | None:
        # Inline or header comment on a target's first/header line.
        inline = [
            t
            for t in targets
            if t["attach_start"] <= block["start_line"] <= t["attach_end"]
            or t["start"] == block["start_line"]
        ]
        if inline:
            return max(inline, key=lambda t: (t["start"], 1 if t["kind"] == "stmt" else 0))
        # Immediately preceding comment block before a statement or def (blank lines allowed).
        following = [t for t in targets if t["start"] > block["end_line"]]
        if following:
            first_start = min(t["start"] for t in following)
            # Only attach if there are no intervening non-comment lines with statements before first_start.
            lines = src.splitlines()
            intervening_code = any(
                lines[ln - 1].strip() and not lines[ln - 1].lstrip().startswith("#")
                for ln in range(block["end_line"] + 1, first_start)
                if 1 <= ln <= len(lines)
            )
            if not intervening_code:
                at_start = [t for t in following if t["start"] == first_start]
                return max(at_start, key=lambda t: 1 if t["kind"] == "def" else 0)
        return None

    guarded: list[dict[str, Any]] = []
    for block in blocks:
        target = attach_target(block)
        if target is not None:
            guarded.append({**block, "target": target})
    return guarded, counts


def _strip_comments_with_ranges(
    src: str, style: str
) -> tuple[list[tuple[int, int, str]], list[tuple[str, int, int]]]:
    """Lex ``src`` into (comments, code_tokens) without confusing strings with comments."""
    comments: list[tuple[int, int, str]] = []
    tokens: list[tuple[str, int, int]] = []
    i = 0
    n = len(src)
    line = 1

    def count_newlines(seg: str) -> int:
        return seg.count("\n")

    while i < n:
        ch = src[i]
        if ch in " \t\r\n":
            if ch == "\n":
                line += 1
            i += 1
            continue
        # Go / JS / TS template / raw strings
        if style in {"go", "c"} and ch == "`":
            start_i = i
            start_line = line
            i += 1
            while i < n and src[i] != "`":
                if src[i] == "\\" and style == "c" and i + 1 < n:
                    if src[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                if src[i] == "\n":
                    line += 1
                i += 1
            if i < n:
                i += 1
            tokens.append((src[start_i:i], start_line, line))
            continue
        if ch in {'"', "'"}:
            quote = ch
            start_i = i
            start_line = line
            i += 1
            while i < n:
                if src[i] == "\\" and i + 1 < n:
                    if src[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                if src[i] == quote:
                    i += 1
                    break
                if src[i] == "\n":
                    line += 1
                    if style in {"go", "c", "dash"}:
                        i += 1
                        break
                i += 1
            tokens.append((src[start_i:i], start_line, line))
            continue
        if style in {"go", "c"} and ch == "/" and i + 1 < n:
            nxt = src[i + 1]
            if nxt == "/":
                start_i = i
                i += 2
                while i < n and src[i] != "\n":
                    i += 1
                comments.append((line, line, src[start_i:i]))
                continue
            if nxt == "*":
                start_i = i
                start_line = line
                i += 2
                while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                    if src[i] == "\n":
                        line += 1
                    i += 1
                if i + 1 < n:
                    i += 2
                comments.append((start_line, line, src[start_i:i]))
                continue
        if style == "hash" and ch == "#":
            start_i = i
            i += 1
            while i < n and src[i] != "\n":
                i += 1
            comments.append((line, line, src[start_i:i]))
            continue
        if style == "dash" and ch == "-" and i + 1 < n and src[i + 1] == "-":
            start_i = i
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            comments.append((line, line, src[start_i:i]))
            continue
        if style == "dash" and ch == "/" and i + 1 < n and src[i + 1] == "*":
            start_i = i
            start_line = line
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    line += 1
                i += 1
            if i + 1 < n:
                i += 2
            comments.append((start_line, line, src[start_i:i]))
            continue
        # Identifiers / numbers / punctuation
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+(?:\.[0-9]+)?", src[i:])
        if m:
            tok = m.group(0)
            tokens.append((tok, line, line))
            i += len(tok)
        else:
            tokens.append((ch, line, line))
            line += count_newlines(ch)
            i += 1
    return comments, tokens


def _go_functions(tokens: list[tuple[str, int, int]]) -> list[dict[str, Any]]:
    funcs: list[dict[str, Any]] = []
    i = 0
    n = len(tokens)
    while i < n:
        if tokens[i][0] == "func":
            start_idx = i
            start_line = tokens[i][1]
            j = i + 1
            symbol = "<anon>"
            if j < n and tokens[j][0] == "(":
                depth = 1
                recv_tokens: list[str] = []
                j += 1
                while j < n and depth > 0:
                    if tokens[j][0] == "(":
                        depth += 1
                    elif tokens[j][0] == ")":
                        depth -= 1
                    else:
                        recv_tokens.append(tokens[j][0])
                    j += 1
                recv = recv_tokens[-1] if recv_tokens else ""
                if j < n and re.match(r"^[A-Za-z_]", tokens[j][0]):
                    symbol = f"{recv}.{tokens[j][0]}" if recv else tokens[j][0]
            elif j < n and re.match(r"^[A-Za-z_]", tokens[j][0]):
                symbol = tokens[j][0]
            while j < n and tokens[j][0] != "{" and tokens[j][0] != ";":
                j += 1
            if j < n and tokens[j][0] == "{":
                depth = 1
                j += 1
                while j < n and depth > 0:
                    if tokens[j][0] == "{":
                        depth += 1
                    elif tokens[j][0] == "}":
                        depth -= 1
                    j += 1
                norm = " ".join(tok[0] for tok in tokens[start_idx:j])
                funcs.append(
                    {
                        "kind": "func",
                        "symbol": symbol,
                        "start": start_line,
                        "end": tokens[j - 1][2],
                        "norm": norm,
                    }
                )
                i = j
                continue
        i += 1
    return funcs


def _following_block_norm(
    tokens: list[tuple[str, int, int]], start_idx: int
) -> tuple[str, int]:
    """Extract normalized comment-free block or statement starting at ``tokens[start_idx]``."""
    n = len(tokens)
    if start_idx >= n:
        return "", 0
    start_line = tokens[start_idx][1]
    j = start_idx
    depth_paren = 0
    depth_brack = 0
    while j < n:
        tok = tokens[j][0]
        if tok == "(":
            depth_paren += 1
        elif tok == ")":
            depth_paren = max(0, depth_paren - 1)
        elif tok == "[":
            depth_brack += 1
        elif tok == "]":
            depth_brack = max(0, depth_brack - 1)
        elif tok == "{" and depth_paren == 0 and depth_brack == 0:
            depth_brace = 1
            j += 1
            while j < n and depth_brace > 0:
                if tokens[j][0] == "{":
                    depth_brace += 1
                elif tokens[j][0] == "}":
                    depth_brace -= 1
                j += 1
            return " ".join(t[0] for t in tokens[start_idx:j]), start_line
        elif tok == ";" and depth_paren == 0 and depth_brack == 0:
            j += 1
            return " ".join(t[0] for t in tokens[start_idx:j]), start_line
        elif (
            j > start_idx
            and depth_paren == 0
            and depth_brack == 0
            and tokens[j][1] > tokens[j - 1][2]
            and tokens[j - 1][0] not in {",", "=", "+", "-", "*", "/", ":", ".", "(", "["}
            and tok not in {".", ",", ")", "]", ";", ":"}
        ):
            break
        j += 1
    return " ".join(t[0] for t in tokens[start_idx:j]), start_line


def _generic_index(
    src: str, style: str
) -> tuple[list[dict[str, Any]], Counter[tuple[str, str, str]]]:
    comments, tokens = _strip_comments_with_ranges(src, style)
    blocks = _marker_blocks_from_lines(comments)
    targets: list[dict[str, Any]] = _go_functions(tokens) if style == "go" else []
    counts: Counter[tuple[str, str, str]] = Counter(
        (t["kind"], t["symbol"], t["norm"]) for t in targets
    )

    # Also index every statement/block following any token line boundary for non-func or inline comments.
    line_first_tok: dict[int, int] = {}
    for idx, tok in enumerate(tokens):
        line_first_tok.setdefault(tok[1], idx)

    guarded: list[dict[str, Any]] = []
    for block in blocks:
        # 1. Check inline/header match on Go func or directly preceding a Go func.
        inline_func = [t for t in targets if t["start"] == block["start_line"]]
        target: dict[str, Any] | None = inline_func[0] if inline_func else None
        if target is None and targets:
            following_funcs = [t for t in targets if t["start"] > block["end_line"]]
            if following_funcs:
                cand = min(following_funcs, key=lambda t: t["start"])
                has_code_between = any(
                    block["end_line"] < tok[1] < cand["start"] for tok in tokens
                )
                if not has_code_between:
                    target = cand
        if target is None:
            # 2. Inline on same line as a non-func statement or immediately preceding statement/block.
            tok_idx = line_first_tok.get(block["start_line"])
            if tok_idx is None:
                tok_idx = next(
                    (idx for idx, tok in enumerate(tokens) if tok[1] > block["end_line"]),
                    None,
                )
            if tok_idx is not None:
                norm, st_line = _following_block_norm(tokens, tok_idx)
                if norm:
                    target = {
                        "kind": "block",
                        "symbol": "",
                        "start": st_line,
                        "norm": norm,
                    }
                    counts[("block", "", norm)] += 1
        if target is not None:
            guarded.append({**block, "target": target})
    return guarded, counts


def _language_style(path: str) -> str | None:
    ext = PurePosixPath(path).suffix.lower()
    if ext in _PYTHON_EXTS:
        return "python"
    if ext in _GO_EXTS:
        return "go"
    if ext in _C_STYLE_EXTS:
        return "c"
    if ext in _HASH_STYLE_EXTS:
        return "hash"
    if ext in _DASH_STYLE_EXTS:
        return "dash"
    return None


def _build_fence_signal(
    path: str, line: int, base_line: int, marker: str, warning_text: str, symbol: str
) -> dict[str, Any]:
    return {
        "signal": "chestertons_fence_stripped",
        "path": path,
        "line": line,
        "location": f"{path}:{line}",
        "base_line": base_line,
        "marker": marker,
        "warning_text": warning_text,
        "symbol": symbol,
    }


def analyze_stripped_fences(
    path: str, base_text: str, current_text: str
) -> list[dict[str, Any]]:
    """Detect stripped ``WORKAROUND|HACK|SAFETY|INVARIANT`` comments over unchanged code."""
    if is_test_path(path) or not base_text or not current_text:
        return []
    style = _language_style(path)
    if style is None or not _MARKER_RE.search(base_text):
        return []

    if style == "python":
        base_idx = _python_index(base_text)
        cur_idx = _python_index(current_text)
        if base_idx is not None and cur_idx is not None:
            base_guarded, _ = base_idx
            cur_guarded, cur_counts = cur_idx
            base_keys: Counter[tuple[str, str, str]] = Counter(
                (g["target"]["scope"], g["target"]["kind"], g["target"]["norm"])
                for g in base_guarded
            )
            cur_guarded_counts: Counter[tuple[str, str, str]] = Counter(
                (g["target"]["scope"], g["target"]["kind"], g["target"]["norm"])
                for g in cur_guarded
            )
            signals: list[dict[str, Any]] = []
            seen: Counter[tuple[str, str, str]] = Counter()
            for g in base_guarded:
                t = g["target"]
                key = (t["scope"], t["kind"], t["norm"])
                cur_lines = cur_counts.get(key)
                if not cur_lines:
                    continue
                seen[key] += 1
                # If the current code still carries at least as many matching guarded warnings, keep quiet.
                if seen[key] <= cur_guarded_counts.get(key, 0) and base_keys[key] == cur_guarded_counts.get(key, 0):
                    continue
                if cur_guarded_counts.get(key, 0) >= base_keys[key]:
                    continue
                # Find a matching current construct whose warning is gone.
                cur_guarded_lines = {
                    cg["target"]["lineno"]
                    for cg in cur_guarded
                    if (cg["target"]["scope"], cg["target"]["kind"], cg["target"]["norm"]) == key
                }
                unguarded_lines = [ln for ln in cur_lines if ln not in cur_guarded_lines]
                cur_line = unguarded_lines[0] if unguarded_lines else cur_lines[0]
                if not unguarded_lines and seen[key] <= cur_guarded_counts.get(key, 0):
                    continue
                signals.append(
                    _build_fence_signal(
                        path,
                        cur_line,
                        g["start_line"],
                        g["marker"],
                        g["warning_text"],
                        t["symbol"],
                    )
                )
            return signals
        # SyntaxError fallback: comment-stripped block comparison with hash style
        style = "hash"

    base_guarded, _ = _generic_index(base_text, style)
    cur_guarded, cur_counts = _generic_index(current_text, style)
    _, cur_tokens = _strip_comments_with_ranges(current_text, style)
    cur_funcs = _go_functions(cur_tokens) if style == "go" else []
    cur_block_lines: dict[tuple[str, str, str], list[int]] = {}
    if style == "go":
        for fn in cur_funcs:
            cur_block_lines.setdefault((fn["kind"], fn["symbol"], fn["norm"]), []).append(fn["start"])
    for idx in range(len(cur_tokens)):
        norm, st_line = _following_block_norm(cur_tokens, idx)
        if norm:
            cur_block_lines.setdefault(("block", "", norm), []).append(st_line)

    base_keys_g: Counter[tuple[str, str, str]] = Counter(
        (g["target"]["kind"], g["target"]["symbol"], g["target"]["norm"]) for g in base_guarded
    )
    cur_guarded_g: Counter[tuple[str, str, str]] = Counter(
        (g["target"]["kind"], g["target"]["symbol"], g["target"]["norm"]) for g in cur_guarded
    )
    signals = []
    seen_g: Counter[tuple[str, str, str]] = Counter()
    for g in base_guarded:
        t = g["target"]
        key = (t["kind"], t["symbol"], t["norm"])
        if cur_counts.get(key, 0) == 0 and not cur_block_lines.get(key):
            continue
        seen_g[key] += 1
        if cur_guarded_g.get(key, 0) >= base_keys_g[key]:
            continue
        cur_guarded_lines = {
            cg["target"]["start"]
            for cg in cur_guarded
            if (cg["target"]["kind"], cg["target"]["symbol"], cg["target"]["norm"]) == key
        }
        candidates = cur_block_lines.get(key) or [
            cg["target"]["start"]
            for cg in cur_guarded
            if (cg["target"]["kind"], cg["target"]["symbol"], cg["target"]["norm"]) == key
        ]
        unguarded = [ln for ln in candidates if ln not in cur_guarded_lines]
        if not unguarded and seen_g[key] <= cur_guarded_g.get(key, 0):
            continue
        cur_line = unguarded[0] if unguarded else (candidates[0] if candidates else g["start_line"])
        signals.append(
            _build_fence_signal(
                path,
                cur_line,
                g["start_line"],
                g["marker"],
                g["warning_text"],
                t["symbol"],
            )
        )
    return signals


# ---------------------------------------------------------------------------
# Attribution aggregation and per-role delivery filtering
# ---------------------------------------------------------------------------


def analyze_attribution(
    attribution: Mapping[str, Any],
    *,
    extra_config_weakenings: Iterable[Mapping[str, str]] = (),
) -> dict[str, Any]:
    """Compute deterministic Chesterton's fence and config-weakening signals for an attribution."""
    base = str(attribution.get("base", "") or "")
    head = str(attribution.get("head", "") or "")
    fences: list[dict[str, Any]] = []
    weakenings: list[dict[str, str]] = [
        {
            "path": str(item.get("path", "")),
            "tool": str(item.get("tool", "")),
            "kind": str(item.get("kind", "")),
            "setting": str(item.get("setting", "")),
            "base": str(item.get("base", "")),
            "current": str(item.get("current", "")),
        }
        for item in extra_config_weakenings
        if isinstance(item, Mapping)
    ]
    if base:
        for entry in attribution.get("files", []):
            if not isinstance(entry, Mapping) or entry.get("encoding") != "utf-8":
                continue
            status = str(entry.get("status", ""))
            if status == "renamed_to":
                continue
            path = str(entry.get("path", ""))
            base_text = str(entry.get("base_content", ""))
            current_text = str(entry.get("current_content", ""))
            if status not in {"added", "deleted"} and entry.get("baseline_known", True):
                fences.extend(analyze_stripped_fences(path, base_text, current_text))
            if is_verification_config_path(path):
                weakenings.extend(
                    analyze_config_weakenings(
                        path,
                        base_text,
                        current_text,
                        base_exists=status != "added",
                        current_exists=status != "deleted",
                    )
                )

    dedup_fences: dict[tuple[str, int, str, str], dict[str, Any]] = {}
    for item in fences:
        key = (item["path"], int(item["line"]), item["marker"], item["warning_text"])
        dedup_fences[key] = item

    dedup_weak: dict[tuple[str, str, str, str, str, str], dict[str, str]] = {}
    for item in weakenings:
        key = (
            item["path"],
            item["tool"],
            item["kind"],
            item["setting"],
            item["base"],
            item["current"],
        )
        dedup_weak[key] = item

    return {
        "schema": SENSOR_SCHEMA,
        "base": base,
        "head": head,
        "chestertons_fence_stripped": [dedup_fences[k] for k in sorted(dedup_fences)],
        "config_weakenings": [dedup_weak[k] for k in sorted(dedup_weak)],
    }


def filter_signals_for_reviewer(
    signals: Mapping[str, Any],
    reviewer: str,
    *,
    strict_gates: bool = False,
    allowed_paths: set[str] | None = None,
) -> dict[str, Any] | None:
    """Return the role-scoped frozen signal resource payload, or ``None`` when empty/not applicable."""
    if not isinstance(signals, Mapping):
        return None

    def keep(items: Any) -> list[dict[str, Any]]:
        if not isinstance(items, list):
            return []
        return [
            dict(item)
            for item in items
            if isinstance(item, Mapping)
            and (allowed_paths is None or str(item.get("path", "")) in allowed_paths)
        ]

    fences = keep(signals.get("chestertons_fence_stripped"))
    weakenings = keep(signals.get("config_weakenings"))
    base_payload: dict[str, Any] = {
        "schema": str(signals.get("schema", SENSOR_SCHEMA)),
        "base": str(signals.get("base", "")),
        "head": str(signals.get("head", "")),
    }
    if reviewer in {"monitor", "maintainer"}:
        if not fences and not weakenings:
            return None
        return {
            **base_payload,
            "chestertons_fence_stripped": fences,
            "config_weakenings": weakenings,
        }
    if reviewer == "security" and strict_gates:
        if not weakenings:
            return None
        return {
            **base_payload,
            "config_weakenings": weakenings,
        }
    return None
