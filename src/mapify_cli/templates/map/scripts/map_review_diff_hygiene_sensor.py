"""Deterministic diff-hygiene sensor for map-review (issue #790)."""

from __future__ import annotations

import ast
import difflib
import io
import re
import sys
import tokenize
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "review_diff_hygiene_sensor.v1"
RESOURCE_ID = "sensor:diff-hygiene"
MAX_SIGNALS_REPORTED = 40
MAX_SUMMARY_SIGNALS = 10

_EXCLUDED_DIR_PARTS = frozenset(
    {".git", ".map", "node_modules", "vendor", "__pycache__", ".venv", "venv", "dist", "build"}
)
_FIXTURE_OR_TEST_DIR_PARTS = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "testdata",
        "fixtures",
        "fixture",
        "__fixtures__",
        "__mocks__",
        "mocks",
        "e2e",
        "spec",
        "specs",
    }
)

_PY_EXTS = frozenset({".py", ".pyi"})
_GO_EXTS = frozenset({".go"})
_TS_EXTS = frozenset({".ts", ".tsx", ".mts", ".cts"})
_JS_TS_EXTS = _TS_EXTS | frozenset({".js", ".jsx", ".mjs", ".cjs"})
_RS_EXTS = frozenset({".rs"})
_OTHER_CODE_EXTS = frozenset({".c", ".cc", ".cpp", ".h", ".hpp", ".java", ".kt", ".rb", ".sh"})

_JSTS_TEST_NAME_RE = re.compile(r"(?:\.|_)(?:test|spec)\.[cm]?[jt]sx?$")
_FIXTURE_FILE_RE = re.compile(r"(?:\.|_)(?:fixtures?|mocks?)\.[A-Za-z0-9]+$", re.IGNORECASE)

_EMPTY_COUNTS: dict[str, int] = {
    "total": 0,
    "test_file_deleted": 0,
    "test_deleted": 0,
    "assertion_ratchet": 0,
    "fatal_to_log_downgrade": 0,
    "suppression_escape": 0,
    "mock_echo": 0,
}

# Suppression patterns.
_PY_SUPPRESSIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("noqa", re.compile(r"#\s*noqa\b", re.IGNORECASE)),
    ("type: ignore", re.compile(r"#\s*type:\s*ignore\b")),
    ("pylint: disable", re.compile(r"#\s*pylint:\s*disable(?:-next|-line)?\b")),
)
_GO_SUPPRESSIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("nolint", re.compile(r"(?://|/\*)\s*nolint\b")),
)
_JSTS_COMMENT_SUPPRESSIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eslint-disable", re.compile(r"\beslint-disable(?:-next-line|-line)?\b")),
    ("@ts-ignore", re.compile(r"@ts-ignore\b")),
    ("@ts-expect-error", re.compile(r"@ts-expect-error\b")),
)
_TS_CODE_SUPPRESSIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (": any", re.compile(r":\s*any\b")),
    ("as any", re.compile(r"\bas\s+any\b")),
)
_RUST_CODE_SUPPRESSIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("#[allow(...)]", re.compile(r"#!?\s*\[\s*allow\s*\([^)]*\)\s*\]")),
)

# Python mock / stdlib / test infrastructure sets for Class 4.
_STDLIB_MODULES: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", frozenset()))
_TEST_INFRA_TOP_MODULES = frozenset(
    {
        "pytest",
        "mock",
        "pytest_mock",
        "unittest",
        "freezegun",
        "responses",
        "respx",
        "httpretty",
        "faker",
        "factory",
        "hypothesis",
        "jsonschema",
        "typing",
        "typing_extensions",
    }
)
_MOCK_CONSTRUCTORS = frozenset(
    {
        "Mock",
        "MagicMock",
        "AsyncMock",
        "NonCallableMock",
        "NonCallableMagicMock",
        "PropertyMock",
        "create_autospec",
    }
)
_BARE_MOCK_ASSERT_METHODS = frozenset(
    {"assert_called", "assert_called_once", "assert_not_called"}
)
_OUTCOME_MOCK_ASSERT_METHODS = frozenset(
    {"assert_called_with", "assert_called_once_with", "assert_any_call", "assert_has_calls"}
)
_STANDARD_PYTEST_FIXTURES = frozenset(
    {
        "self",
        "cls",
        "monkeypatch",
        "mocker",
        "tmp_path",
        "tmp_path_factory",
        "tmpdir",
        "tmpdir_factory",
        "capsys",
        "capfd",
        "capsysbinary",
        "capfdbinary",
        "caplog",
        "request",
        "recwarn",
        "doctest_namespace",
        "pytestconfig",
        "cache",
        "record_property",
        "record_testsuite_property",
    }
)
_LOG_LEVEL_METHODS = frozenset(
    {"debug", "info", "warning", "warn", "error", "critical", "exception", "log"}
)
_PY_ASSERT_HELPER_NAMES = frozenset({"assert_that", "expect", "raises", "warns", "fail"})

# Go / JS-TS / Rust regexes over comment/string-stripped code.
_GO_TEST_DEF_RE = re.compile(r"^[ \t]*func[ \t]+(Test[A-Za-z0-9_]*)[ \t]*\(", re.MULTILINE)
_GO_ASSERT_RE = re.compile(
    r"\b(?:(?:t|b|tb|c)\.(?:Fatal|Fatalf|Error|Errorf|Fail|FailNow)"
    r"|(?:require|assert)\.[A-Za-z0-9_]+"
    r"|Expect)\s*\("
)
_GO_LOG_RE = re.compile(
    r"\b(?:(?:t|b|tb)\.(?:Log|Logf)"
    r"|fmt\.(?:Print|Printf|Println)"
    r"|(?:log|slog)\.(?:Print|Printf|Println|Info|Debug|Warn|Error))\s*\("
)
_GO_MOCK_SETUP_RE = re.compile(
    r"\b(?:gomock\.NewController|NewMock[A-Za-z0-9_]+)\s*\(|\.(?:EXPECT\s*\(\s*\)\s*\.|On\s*\()"
)
_GO_BARE_MOCK_ASSERT_RE = re.compile(
    r"\.(?:AssertExpectations|AssertCalled|AssertNotCalled|AssertNumberOfCalls)\s*\("
)
_GO_CALL_IDENT_RE = re.compile(r"(?:\b([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_GO_NON_PROD_RECEIVERS = frozenset(
    {"t", "b", "tb", "c", "require", "assert", "fmt", "strings", "bytes", "context", "time", "os", "io", "json", "errors", "reflect", "gomock", "log", "slog", "mock"}
)
_GO_KEYWORDS = frozenset({"if", "for", "switch", "select", "func", "return", "defer", "go", "make", "new", "len", "cap", "append", "copy", "close", "delete", "panic", "recover", "min", "max", "clear", "print", "println"})

_JSTS_TEST_CALL_RE = re.compile(r"(?<![.\w$])\b(it|test)(?:\.(only))?\s*\(")
_JSTS_EACH_RE = re.compile(r"(?<![.\w$])\b(it|test)(?:\.only)?\.each\b")
_JSTS_ASSERT_RE = re.compile(r"\bexpect\s*\(|\bassert(?:\.[A-Za-z0-9_]+)?\s*\(|\.[ \t]*should\.")
_JSTS_LOG_RE = re.compile(r"\bconsole\.(?:log|info|warn|error|debug|trace)\s*\(")
_JSTS_MOCK_SETUP_RE = re.compile(
    r"\b(?:jest\.(?:fn|spyOn|mock)|vi\.(?:fn|spyOn|mock)|sinon\.(?:stub|spy|mock))\s*\("
    r"|\.(?:mockReturnValue(?:Once)?|mockResolvedValue(?:Once)?|mockImplementation(?:Once)?)\s*\("
)
_JSTS_BARE_EXPECT_CALL_RE = re.compile(
    r"\bexpect\s*\([^)]+\)\s*\.\s*(?:not\s*\.\s*)?(?:toHaveBeenCalled|toHaveBeenCalledTimes|toBeCalled|toBeCalledTimes)\s*\("
)
_JSTS_EXPECT_THROW_RE = re.compile(r"\bexpect\s*\([^)]+\)\s*\.\s*(?:rejects\s*\.\s*)?toThrow\b")
_JSTS_IMPORT_RE = re.compile(
    r"""(?m)^\s*(?:import\s+(.+?)\s+from\s+['"]([^'"]+)['"]|(?:const|let|var)\s+(.+?)\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\))"""
)
_JSTS_TEST_PACKAGES = frozenset({"jest", "@jest/globals", "vitest", "sinon", "mocha", "chai", "node:test", "node:assert"})

_RUST_TEST_ATTR_RE = re.compile(r"#\[\s*(?:[A-Za-z_][A-Za-z0-9_]*::)?test(?:\s*\([^)]*\))?\s*\]")
_RUST_FN_RE = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\(")
_RUST_ASSERT_RE = re.compile(r"\b(?:debug_)?assert(?:_eq|_ne|_matches)?!\s*[\(\[\{]|#\[\s*should_panic\b")
_RUST_LOG_RE = re.compile(r"\b(?:e?print(?:ln)?!|dbg!)\s*[\(\[\{]")


@dataclass(frozen=True)
class _Span:
    kind: str  # "code" | "comment" | "string"
    text: str
    start_line: int
    start: int
    end: int


@dataclass(frozen=True)
class _TestFunc:
    path: str
    language: str
    qualified_name: str
    short_name: str
    start_line: int
    end_line: int
    body_text: str
    body_fingerprint: str
    assertion_count: int
    log_count: int
    log_lines: tuple[int, ...]
    ast_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None


def detect_language(rel_path: str) -> str:
    """Return canonical language tag for a repository-relative path, or ''."""
    suffix = Path(rel_path).suffix.lower()
    if suffix in _PY_EXTS:
        return "python"
    if suffix in _GO_EXTS:
        return "go"
    if suffix in _JS_TS_EXTS:
        return "jsts"
    if suffix in _RS_EXTS:
        return "rust"
    if suffix in _OTHER_CODE_EXTS:
        return "other"
    return ""


def _has_excluded_part(rel_path: str) -> bool:
    return any(part in _EXCLUDED_DIR_PARTS for part in Path(rel_path).parts)


def is_test_file(rel_path: str) -> bool:
    """True when ``rel_path`` is a recognized test source file."""
    if _has_excluded_part(rel_path):
        return False
    path = Path(rel_path)
    name = path.name
    suffix = path.suffix.lower()
    if suffix == ".py":
        return name != "conftest.py" and (name.startswith("test_") or name.endswith("_test.py"))
    if suffix == ".go":
        return name.endswith("_test.go")
    if suffix in _JS_TS_EXTS:
        return bool(_JSTS_TEST_NAME_RE.search(name)) or "__tests__" in path.parts[:-1]
    if suffix == ".rs":
        return name.endswith("_test.rs") or "tests" in path.parts[:-1]
    return False


def is_test_or_fixture_path(rel_path: str) -> bool:
    """True when ``rel_path`` is a test, conftest, mock, or fixture file."""
    if is_test_file(rel_path):
        return True
    path = Path(rel_path)
    if path.name == "conftest.py" or _FIXTURE_FILE_RE.search(path.name):
        return True
    dir_parts = {part.lower() for part in path.parts[:-1]}
    return bool(dir_parts & _FIXTURE_OR_TEST_DIR_PARTS)


# ---------------------------------------------------------------------------
# Lexers: separate code / comment / string with exact 1-based line numbers
# ---------------------------------------------------------------------------


def _build_line_starts(text: str) -> list[int]:
    starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            starts.append(idx + 1)
    return starts


def _offset_to_line(line_starts: list[int], offset: int) -> int:
    # Binary search over sorted line start offsets.
    lo, hi = 0, len(line_starts) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if line_starts[mid] <= offset:
            lo = mid + 1
        else:
            hi = mid - 1
    return hi + 1


def _python_spans(text: str) -> list[_Span]:
    """Extract Python comment and string spans with tokenize; fallback on syntax errors."""
    if not text:
        return []
    line_starts = _build_line_starts(text)
    spans: list[_Span] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return _python_fallback_spans(text)

    for tok in tokens:
        if tok.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        sline, scol = tok.start
        eline, ecol = tok.end
        if sline - 1 >= len(line_starts) or eline - 1 >= len(line_starts):
            continue
        start = line_starts[sline - 1] + scol
        end = line_starts[eline - 1] + ecol
        kind = "comment" if tok.type == tokenize.COMMENT else "string"
        spans.append(_Span(kind=kind, text=tok.string, start_line=sline, start=start, end=end))
    return spans


def _python_fallback_spans(text: str) -> list[_Span]:
    spans: list[_Span] = []
    n = len(text)
    i = 0
    line = 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch == "#":
            start = i
            start_line = line
            while i < n and text[i] != "\n":
                i += 1
            spans.append(_Span("comment", text[start:i], start_line, start, i))
            continue
        if ch in ("'", '"'):
            start = i
            start_line = line
            triple = text[i : i + 3] in ("'''", '"""')
            quote = text[i : i + 3] if triple else ch
            i += len(quote)
            while i < n:
                if text[i] == "\\":
                    if i + 1 < n and text[i + 1] == "\n":
                        line += 1
                    i += 2
                    continue
                if text[i : i + len(quote)] == quote:
                    i += len(quote)
                    break
                if text[i] == "\n":
                    line += 1
                i += 1
            spans.append(_Span("string", text[start:i], start_line, start, i))
            continue
        i += 1
    return spans


def _c_like_spans(text: str, language: str) -> list[_Span]:
    """Tokenize Go, JS/TS, Rust, or generic C-like files into string and comment spans."""
    spans: list[_Span] = []
    n = len(text)
    i = 0
    line = 1
    prev_sig = ""
    prev_word = ""
    regex_prev_chars = set("=([{:;,!?&|^~+-*%<>")
    regex_prev_words = frozenset(
        {"return", "throw", "case", "typeof", "void", "delete", "in", "instanceof", "new", "else", "do", "await", "yield"}
    )
    template_brace_stack: list[int] = []

    def advance_lines(segment: str) -> int:
        return segment.count("\n")

    def scan_quoted(start_idx: int, quote: str, raw: bool = False) -> int:
        nonlocal line
        j = start_idx + len(quote)
        while j < n:
            c = text[j]
            if not raw and c == "\\":
                if j + 1 < n and text[j + 1] == "\n":
                    line += 1
                j += 2
                continue
            if c == quote:
                j += 1
                break
            if c == "\n":
                line += 1
            j += 1
        return j

    def scan_jsts_template(start_idx: int) -> int:
        nonlocal line, prev_sig, prev_word
        j = start_idx + 1
        seg_start = start_idx
        seg_line = line
        while j < n:
            c = text[j]
            if c == "\\":
                if j + 1 < n and text[j + 1] == "\n":
                    line += 1
                j += 2
                continue
            if c == "`":
                j += 1
                spans.append(_Span("string", text[seg_start:j], seg_line, seg_start, j))
                return j
            if c == "$" and j + 1 < n and text[j + 1] == "{":
                spans.append(_Span("string", text[seg_start : j + 2], seg_line, seg_start, j + 2))
                template_brace_stack.append(1)
                prev_sig = "{"
                prev_word = ""
                return j + 2
            if c == "\n":
                line += 1
            j += 1
        spans.append(_Span("string", text[seg_start:j], seg_line, seg_start, j))
        return j

    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch.isspace():
            i += 1
            continue

        # Template expression resume on `}`.
        if language == "jsts" and template_brace_stack:
            if ch == "{":
                template_brace_stack[-1] += 1
            elif ch == "}":
                template_brace_stack[-1] -= 1
                if template_brace_stack[-1] == 0:
                    template_brace_stack.pop()
                    i = scan_jsts_template(i)
                    prev_sig = "`"
                    prev_word = ""
                    continue

        # Line comment: // or # (for shell/ruby).
        if text.startswith("//", i) or (language == "other" and ch == "#"):
            start = i
            start_line = line
            while i < n and text[i] != "\n":
                i += 1
            spans.append(_Span("comment", text[start:i], start_line, start, i))
            continue

        # Block comment: /* ... */ (nested in Rust).
        if text.startswith("/*", i):
            start = i
            start_line = line
            depth = 1
            i += 2
            while i < n and depth > 0:
                if language == "rust" and text.startswith("/*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    if text[i] == "\n":
                        line += 1
                    i += 1
            spans.append(_Span("comment", text[start:i], start_line, start, i))
            continue

        # Rust raw strings: r#"..."# or br#"..."# or cr#"..."#.
        if language == "rust":
            m_raw = re.match(r"(?:b|c)?r(#*)\"", text[i:])
            if m_raw:
                start = i
                start_line = line
                hashes = m_raw.group(1)
                close_seq = '"' + hashes
                j = i + len(m_raw.group(0))
                end_pos = text.find(close_seq, j)
                if end_pos == -1:
                    end_pos = n
                else:
                    end_pos += len(close_seq)
                line += advance_lines(text[j:end_pos])
                spans.append(_Span("string", text[start:end_pos], start_line, start, end_pos))
                i = end_pos
                prev_sig = '"'
                prev_word = ""
                continue

        # Go raw backtick string.
        if language == "go" and ch == "`":
            start = i
            start_line = line
            end_pos = scan_quoted(i, "`", raw=True)
            spans.append(_Span("string", text[start:end_pos], start_line, start, end_pos))
            i = end_pos
            prev_sig = "`"
            prev_word = ""
            continue

        # JS/TS template literal.
        if language == "jsts" and ch == "`":
            i = scan_jsts_template(i)
            prev_sig = "`"
            prev_word = ""
            continue

        # JS/TS regex literal heuristic.
        if (
            language == "jsts"
            and ch == "/"
            and not text.startswith("//", i)
            and not text.startswith("/*", i)
            and (prev_sig == "" or prev_sig in regex_prev_chars or prev_word in regex_prev_words)
        ):
            start = i
            start_line = line
            j = i + 1
            in_class = False
            while j < n:
                rc = text[j]
                if rc == "\n":
                    break
                if rc == "\\":
                    j += 2
                    continue
                if rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    j += 1
                    while j < n and text[j].isalpha():
                        j += 1
                    break
                j += 1
            spans.append(_Span("string", text[start:j], start_line, start, j))
            i = j
            prev_sig = "/"
            prev_word = ""
            continue

        # Char / string literals.
        if ch == '"':
            start = i
            start_line = line
            end_pos = scan_quoted(i, '"')
            spans.append(_Span("string", text[start:end_pos], start_line, start, end_pos))
            i = end_pos
            prev_sig = '"'
            prev_word = ""
            continue

        if ch == "'":
            if language == "rust":
                # Distinguish Rust char literal ('a', '\n', '\x7f', '\u{...}') from lifetime ('a).
                m_char = re.match(r"'(?:\\(?:x[0-9A-Fa-f]{2}|u\{[0-9A-Fa-f_]+\}|.)|[^'\\\n])'", text[i:])
                if m_char:
                    start = i
                    end_pos = i + len(m_char.group(0))
                    spans.append(_Span("string", text[start:end_pos], line, start, end_pos))
                    i = end_pos
                    prev_sig = "'"
                    prev_word = ""
                    continue
            else:
                start = i
                start_line = line
                end_pos = scan_quoted(i, "'")
                spans.append(_Span("string", text[start:end_pos], start_line, start, end_pos))
                i = end_pos
                prev_sig = "'"
                prev_word = ""
                continue

        # Track identifier / punctuation for JS/TS regex heuristic.
        if ch.isalpha() or ch in ("_", "$"):
            wstart = i
            while i < n and (text[i].isalnum() or text[i] in ("_", "$")):
                i += 1
            prev_word = text[wstart:i]
            prev_sig = prev_word[-1]
            continue

        prev_sig = ch
        prev_word = ""
        i += 1

    return spans


def _spans_for_language(text: str, language: str) -> list[_Span]:
    if language == "python":
        return _python_spans(text)
    if language in ("go", "jsts", "rust", "other"):
        return _c_like_spans(text, language)
    return []


def _code_only_text(text: str, spans: list[_Span]) -> str:
    """Replace all comment and string bytes (except newlines) with spaces, keeping 1:1 line numbers."""
    if not spans:
        return text
    buf = list(text)
    for sp in spans:
        for idx in range(sp.start, min(sp.end, len(buf))):
            if buf[idx] != "\n":
                buf[idx] = " "
    return "".join(buf)


# ---------------------------------------------------------------------------
# Class 1 & 2: Test extraction, assertion/log counting, migration pairing
# ---------------------------------------------------------------------------


def _py_is_assert_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id.startswith("assert") or func.id in _PY_ASSERT_HELPER_NAMES
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr.startswith("assert") or attr in {"fail", "raises", "warns"}:
            return True
        if attr == "validate" and isinstance(func.value, ast.Name) and func.value.id == "jsonschema":
            return True
    return False


def _py_is_log_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "print"
    if isinstance(func, ast.Attribute):
        attr = func.attr
        if attr == "warn" and isinstance(func.value, ast.Name) and func.value.id == "warnings":
            return True
        if (
            attr == "write"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr in {"stdout", "stderr"}
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
        ):
            return True
        if attr in _LOG_LEVEL_METHODS:
            recv = func.value
            if isinstance(recv, ast.Name) and (
                recv.id in {"logging", "log", "logger"} or recv.id.lower().endswith(("log", "logger"))
            ):
                return True
            if isinstance(recv, ast.Attribute) and (
                recv.attr in {"log", "logger"} or recv.attr.lower().endswith(("log", "logger"))
            ):
                return True
    return False


def _py_count_assertions_and_logs(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int, tuple[int, ...]]:
    assertions = 0
    log_lines: list[int] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            assertions += 1
        elif isinstance(node, ast.Call):
            if _py_is_assert_call(node):
                assertions += 1
            elif _py_is_log_call(node):
                log_lines.append(node.lineno)
    log_lines.sort()
    return assertions, len(log_lines), tuple(log_lines)


def _extract_python_tests(path: str, text: str) -> list[_TestFunc]:
    lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _extract_python_tests_regex_fallback(path, lines)

    found: list[_TestFunc] = []

    def visit_suite(stmts: list[ast.stmt], class_stack: list[str]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                visit_suite(stmt.body, [*class_stack, stmt.name])
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
                start = stmt.lineno
                end = stmt.end_lineno or stmt.lineno
                qname = ".".join([*class_stack, stmt.name])
                body_text = "\n".join(lines[start - 1 : end])
                fp = ast.dump(ast.Module(body=stmt.body, type_ignores=[]), include_attributes=False)
                acount, lcount, llines = _py_count_assertions_and_logs(stmt)
                found.append(
                    _TestFunc(
                        path=path,
                        language="python",
                        qualified_name=qname,
                        short_name=stmt.name,
                        start_line=start,
                        end_line=end,
                        body_text=body_text,
                        body_fingerprint=fp,
                        assertion_count=acount,
                        log_count=lcount,
                        log_lines=llines,
                        ast_node=stmt,
                    )
                )

    visit_suite(tree.body, [])
    return found


def _extract_python_tests_regex_fallback(path: str, lines: list[str]) -> list[_TestFunc]:
    found: list[_TestFunc] = []
    def_re = re.compile(r"^([ \t]*)(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
    idx = 0
    while idx < len(lines):
        m = def_re.match(lines[idx])
        if not m:
            idx += 1
            continue
        indent = len(m.group(1))
        name = m.group(2)
        start = idx + 1
        j = idx + 1
        while j < len(lines):
            raw = lines[j]
            if raw.strip() and not raw.lstrip().startswith("#") and (len(raw) - len(raw.lstrip(" \t"))) <= indent:
                break
            j += 1
        end = j
        body = "\n".join(lines[start - 1 : end])
        acount = len(re.findall(r"\bassert\b|pytest\.raises\(", body))
        log_lines = tuple(
            k + 1 for k in range(start - 1, end) if re.search(r"\b(?:print|logging\.\w+)\s*\(", lines[k])
        )
        found.append(
            _TestFunc(
                path=path,
                language="python",
                qualified_name=name,
                short_name=name,
                start_line=start,
                end_line=end,
                body_text=body,
                body_fingerprint=" ".join(body.split()),
                assertion_count=acount,
                log_count=len(log_lines),
                log_lines=log_lines,
            )
        )
        idx = j
    return found


def _match_balanced(code_text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    idx = open_idx
    n = len(code_text)
    while idx < n:
        ch = code_text[idx]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return n - 1


def _log_lines_from_code(code_slice: str, start_line: int, pattern: re.Pattern[str]) -> tuple[int, ...]:
    lines: list[int] = []
    for match in pattern.finditer(code_slice):
        lines.append(start_line + code_slice[: match.start()].count("\n"))
    return tuple(lines)


def _extract_go_tests(path: str, text: str) -> list[_TestFunc]:
    spans = _spans_for_language(text, "go")
    code_only = _code_only_text(text, spans)
    line_starts = _build_line_starts(text)
    raw_lines = text.splitlines()
    found: list[_TestFunc] = []

    for match in _GO_TEST_DEF_RE.finditer(code_only):
        name = match.group(1)
        start_line = _offset_to_line(line_starts, match.start())
        paren_open = code_only.find("(", match.start())
        if paren_open == -1:
            continue
        paren_close = _match_balanced(code_only, paren_open, "(", ")")
        brace_open = code_only.find("{", paren_close + 1)
        if brace_open == -1:
            continue
        brace_close = _match_balanced(code_only, brace_open, "{", "}")
        end_line = _offset_to_line(line_starts, brace_close)
        code_slice = code_only[brace_open : brace_close + 1]
        body_text = "\n".join(raw_lines[start_line - 1 : end_line])
        acount = len(_GO_ASSERT_RE.findall(code_slice))
        llines = _log_lines_from_code(code_slice, _offset_to_line(line_starts, brace_open), _GO_LOG_RE)
        found.append(
            _TestFunc(
                path=path,
                language="go",
                qualified_name=name,
                short_name=name,
                start_line=start_line,
                end_line=end_line,
                body_text=body_text,
                body_fingerprint=" ".join(code_slice.split()),
                assertion_count=acount,
                log_count=len(llines),
                log_lines=llines,
            )
        )
    return found


def _extract_jsts_tests(path: str, text: str) -> list[_TestFunc]:
    spans = _spans_for_language(text, "jsts")
    code_only = _code_only_text(text, spans)
    line_starts = _build_line_starts(text)
    raw_lines = text.splitlines()
    found: list[_TestFunc] = []

    # Skip it.each / test.each prefixes when scanning individual it(...) / test(...) calls.
    each_ranges = [(m.start(), m.end()) for m in _JSTS_EACH_RE.finditer(code_only)]
    string_spans = [sp for sp in spans if sp.kind == "string"]

    def first_arg_label(open_paren: int, close_paren: int) -> str | None:
        inner = code_only[open_paren + 1 : close_paren]
        # Verify callback presence in raw code inside parens so regex.test("str") is excluded.
        if "=>" not in inner and "function" not in inner:
            return None
        for sp in string_spans:
            if open_paren < sp.start < close_paren:
                return sp.text.strip("'\"`")
        return None

    for match in _JSTS_TEST_CALL_RE.finditer(code_only):
        if any(es <= match.start() <= ee for es, ee in each_ranges):
            continue
        paren_open = match.end() - 1
        paren_close = _match_balanced(code_only, paren_open, "(", ")")
        label = first_arg_label(paren_open, paren_close)
        if label is None:
            continue
        start_line = _offset_to_line(line_starts, match.start())
        end_line = _offset_to_line(line_starts, paren_close)
        code_slice = code_only[paren_open : paren_close + 1]
        body_text = "\n".join(raw_lines[start_line - 1 : end_line])
        fn_kind = match.group(1)
        qname = f"{fn_kind}({label!r})"
        acount = len(_JSTS_ASSERT_RE.findall(code_slice))
        llines = _log_lines_from_code(code_slice, start_line, _JSTS_LOG_RE)
        found.append(
            _TestFunc(
                path=path,
                language="jsts",
                qualified_name=qname,
                short_name=qname,
                start_line=start_line,
                end_line=end_line,
                body_text=body_text,
                body_fingerprint=" ".join(code_slice.split()),
                assertion_count=acount,
                log_count=len(llines),
                log_lines=llines,
            )
        )
    return found


def _extract_rust_tests(path: str, text: str) -> list[_TestFunc]:
    spans = _spans_for_language(text, "rust")
    code_only = _code_only_text(text, spans)
    line_starts = _build_line_starts(text)
    raw_lines = text.splitlines()
    found: list[_TestFunc] = []

    for attr_match in _RUST_TEST_ATTR_RE.finditer(code_only):
        fn_match = _RUST_FN_RE.search(code_only, attr_match.end())
        if not fn_match or fn_match.start() - attr_match.end() > 400:
            continue
        # Ensure no intervening item ended before this fn.
        between = code_only[attr_match.end() : fn_match.start()]
        if "{" in between or ";" in between:
            continue
        name = fn_match.group(1)
        paren_open = fn_match.end() - 1
        paren_close = _match_balanced(code_only, paren_open, "(", ")")
        brace_open = code_only.find("{", paren_close + 1)
        if brace_open == -1:
            continue
        brace_close = _match_balanced(code_only, brace_open, "{", "}")
        start_line = _offset_to_line(line_starts, fn_match.start())
        end_line = _offset_to_line(line_starts, brace_close)
        code_slice = code_only[attr_match.start() : brace_close + 1]
        body_text = "\n".join(raw_lines[start_line - 1 : end_line])
        acount = len(_RUST_ASSERT_RE.findall(code_slice))
        llines = _log_lines_from_code(code_slice, _offset_to_line(line_starts, attr_match.start()), _RUST_LOG_RE)
        found.append(
            _TestFunc(
                path=path,
                language="rust",
                qualified_name=name,
                short_name=name,
                start_line=start_line,
                end_line=end_line,
                body_text=body_text,
                body_fingerprint=" ".join(code_only[brace_open : brace_close + 1].split()),
                assertion_count=acount,
                log_count=len(llines),
                log_lines=llines,
            )
        )
    return found


def _extract_tests(path: str, language: str, text: str) -> list[_TestFunc]:
    if not text:
        return []
    if language == "python":
        return _extract_python_tests(path, text)
    if language == "go":
        return _extract_go_tests(path, text)
    if language == "jsts":
        return _extract_jsts_tests(path, text)
    if language == "rust":
        return _extract_rust_tests(path, text)
    return []


def _pair_tests_in_file(
    base_tests: list[_TestFunc], curr_tests: list[_TestFunc]
) -> tuple[list[tuple[_TestFunc, _TestFunc]], list[_TestFunc], list[_TestFunc]]:
    paired: list[tuple[_TestFunc, _TestFunc]] = []
    used_b: set[int] = set()
    used_c: set[int] = set()

    # Pass 1: exact qualified_name.
    c_by_qname: dict[str, list[int]] = {}
    for ci, ct in enumerate(curr_tests):
        c_by_qname.setdefault(ct.qualified_name, []).append(ci)
    for bi, bt in enumerate(base_tests):
        for ci in c_by_qname.get(bt.qualified_name, []):
            if ci not in used_c:
                used_b.add(bi)
                used_c.add(ci)
                paired.append((bt, curr_tests[ci]))
                break

    # Pass 2: unique short_name (e.g. function moved into/out of a test class).
    c_by_short: dict[str, list[int]] = {}
    for ci, ct in enumerate(curr_tests):
        if ci not in used_c:
            c_by_short.setdefault(ct.short_name, []).append(ci)
    for bi, bt in enumerate(base_tests):
        if bi in used_b:
            continue
        candidates = [ci for ci in c_by_short.get(bt.short_name, []) if ci not in used_c]
        if len(candidates) == 1:
            ci = candidates[0]
            used_b.add(bi)
            used_c.add(ci)
            paired.append((bt, curr_tests[ci]))

    # Pass 3: non-trivial identical body fingerprint (test renamed within the same file).
    for bi, bt in enumerate(base_tests):
        if bi in used_b or not _is_nontrivial_fingerprint(bt):
            continue
        matches = [
            ci
            for ci, ct in enumerate(curr_tests)
            if ci not in used_c and ct.body_fingerprint == bt.body_fingerprint
        ]
        if len(matches) == 1:
            ci = matches[0]
            used_b.add(bi)
            used_c.add(ci)
            paired.append((bt, curr_tests[ci]))

    unmatched_b = [bt for bi, bt in enumerate(base_tests) if bi not in used_b]
    unmatched_c = [ct for ci, ct in enumerate(curr_tests) if ci not in used_c]
    return paired, unmatched_b, unmatched_c


def _is_nontrivial_fingerprint(fn: _TestFunc) -> bool:
    return len(fn.body_text.splitlines()) >= 3 or len(fn.body_fingerprint) >= 80


def _first_added_log_line(base_fn: _TestFunc, curr_fn: _TestFunc) -> int:
    if not curr_fn.log_lines:
        return curr_fn.start_line
    base_counts = Counter(base_fn.log_lines)
    # Prefer the first line inside current whose line text wasn't already a log line in base.
    base_raw = {line.strip() for line in base_fn.body_text.splitlines()}
    curr_raw = curr_fn.body_text.splitlines()
    for ln in curr_fn.log_lines:
        rel_idx = ln - curr_fn.start_line
        if 0 <= rel_idx < len(curr_raw) and curr_raw[rel_idx].strip() not in base_raw:
            return ln
    if len(curr_fn.log_lines) > sum(base_counts.values()):
        return curr_fn.log_lines[-1]
    return curr_fn.log_lines[0]


def _ratchet_signals_for_pair(base_fn: _TestFunc, curr_fn: _TestFunc) -> list[dict[str, Any]]:
    if base_fn.body_fingerprint == curr_fn.body_fingerprint:
        return []
    if curr_fn.assertion_count >= base_fn.assertion_count:
        return []

    base_a = base_fn.assertion_count
    curr_a = curr_fn.assertion_count
    base_l = base_fn.log_count
    curr_l = curr_fn.log_count

    if curr_l > base_l:
        log_line = _first_added_log_line(base_fn, curr_fn)
        return [
            {
                "kind": "fatal_to_log_downgrade",
                "category": "test_weakening",
                "path": curr_fn.path,
                "line": log_line,
                "function_line": curr_fn.start_line,
                "symbol": curr_fn.qualified_name,
                "language": curr_fn.language,
                "base_count": base_a,
                "current_count": curr_a,
                "base_log_count": base_l,
                "current_log_count": curr_l,
                "comparison": (
                    f"{curr_fn.qualified_name}: assertions base {base_a} -> current {curr_a}; "
                    f"logs base {base_l} -> current {curr_l}"
                ),
                "reach_evidence": (
                    f"diff_hygiene:fatal_to_log_downgrade:{curr_fn.path}:{log_line} "
                    f"({curr_fn.qualified_name}: assertions base={base_a}->current={curr_a}, "
                    f"logs base={base_l}->current={curr_l})"
                ),
            }
        ]

    suffix = " (all assertions removed)" if curr_a == 0 else ""
    return [
        {
            "kind": "assertion_ratchet",
            "category": "test_weakening",
            "path": curr_fn.path,
            "line": curr_fn.start_line,
            "symbol": curr_fn.qualified_name,
            "language": curr_fn.language,
            "base_count": base_a,
            "current_count": curr_a,
            "all_assertions_removed": curr_a == 0,
            "comparison": f"{curr_fn.qualified_name}: assertions base {base_a} -> current {curr_a}{suffix}",
            "reach_evidence": (
                f"diff_hygiene:assertion_ratchet:{curr_fn.path}:{curr_fn.start_line} "
                f"({curr_fn.qualified_name}: assertions base={base_a}->current={curr_a})"
            ),
        }
    ]


# ---------------------------------------------------------------------------
# Class 3: Suppression escapes (diff-ratchet, non-test modified hunks only)
# ---------------------------------------------------------------------------


def _compute_line_mapping(base_text: str, current_text: str) -> list[dict[str, int]]:
    return [
        {"base_start": m.a + 1, "current_start": m.b + 1, "length": m.size}
        for m in difflib.SequenceMatcher(
            None, base_text.splitlines(), current_text.splitlines(), autojunk=False
        ).get_matching_blocks()
        if m.size
    ]


def _changed_hunks(
    base_text: str,
    current_text: str,
    line_mapping: list[dict[str, int]] | None,
    status: str,
) -> list[tuple[int, int, int, int]]:
    """Return 1-based half-open hunks ``(base_a, base_b, curr_a, curr_b)``."""
    base_lines = base_text.splitlines()
    curr_lines = current_text.splitlines()
    if status == "added" or (not base_lines and curr_lines):
        return [(1, 1, 1, len(curr_lines) + 1)]
    mapping = line_mapping if line_mapping else _compute_line_mapping(base_text, current_text)
    hunks: list[tuple[int, int, int, int]] = []
    base_pos = 1
    curr_pos = 1
    sentinel = {"base_start": len(base_lines) + 1, "current_start": len(curr_lines) + 1, "length": 0}
    for block in [*mapping, sentinel]:
        b_next = int(block["base_start"])
        c_next = int(block["current_start"])
        length = int(block["length"])
        if b_next > base_pos or c_next > curr_pos:
            hunks.append((base_pos, b_next, curr_pos, c_next))
        base_pos = b_next + length
        curr_pos = c_next + length
    return hunks


def _collect_suppressions(text: str, language: str) -> list[tuple[int, str, str]]:
    """Return ``(line_no, directive_kind, matched_text)`` outside all string literals."""
    if not text or not language:
        return []
    spans = _spans_for_language(text, language)
    findings: list[tuple[int, str, str]] = []

    if language == "python":
        for sp in spans:
            if sp.kind != "comment":
                continue
            for dkind, pat in _PY_SUPPRESSIONS:
                m = pat.search(sp.text)
                if m:
                    findings.append((sp.start_line, dkind, m.group(0).strip()))
        return findings

    if language == "go":
        for sp in spans:
            if sp.kind != "comment":
                continue
            for idx, subline in enumerate(sp.text.splitlines()):
                line_no = sp.start_line + idx
                for dkind, pat in _GO_SUPPRESSIONS:
                    m = pat.search(subline)
                    if m:
                        findings.append((line_no, dkind, m.group(0).strip()))
        return findings

    if language == "jsts":
        for sp in spans:
            if sp.kind != "comment":
                continue
            for idx, subline in enumerate(sp.text.splitlines()):
                line_no = sp.start_line + idx
                for dkind, pat in _JSTS_COMMENT_SUPPRESSIONS:
                    m = pat.search(subline)
                    if m:
                        findings.append((line_no, dkind, m.group(0).strip()))
        return findings

    return findings


def _collect_ts_and_rust_code_suppressions(
    text: str, rel_path: str, language: str
) -> list[tuple[int, str, str]]:
    """Scan code-only tokens (strings and comments masked) for TS `: any`/`as any` and Rust `#[allow(...)]`."""
    suffix = Path(rel_path).suffix.lower()
    if language == "jsts" and suffix in _TS_EXTS:
        patterns = _TS_CODE_SUPPRESSIONS
    elif language == "rust":
        patterns = _RUST_CODE_SUPPRESSIONS
    else:
        return []

    spans = _spans_for_language(text, language)
    code_only = _code_only_text(text, spans)
    line_starts = _build_line_starts(code_only)
    findings: list[tuple[int, str, str]] = []
    for dkind, pat in patterns:
        for m in pat.finditer(code_only):
            line_no = _offset_to_line(line_starts, m.start())
            findings.append((line_no, dkind, " ".join(m.group(0).split())))
    return findings


def _scan_suppression_escapes(entry: dict[str, Any]) -> list[dict[str, Any]]:
    path = str(entry.get("path", ""))
    status = str(entry.get("status", ""))
    if status == "deleted" or is_test_or_fixture_path(path):
        return []
    language = detect_language(path)
    if not language:
        return []

    base_text = str(entry.get("base_content", ""))
    curr_text = str(entry.get("current_content", ""))
    hunks = _changed_hunks(base_text, curr_text, entry.get("line_mapping"), status)
    if not hunks:
        return []

    base_directives = _collect_suppressions(base_text, language) + _collect_ts_and_rust_code_suppressions(
        base_text, path, language
    )
    curr_directives = _collect_suppressions(curr_text, language) + _collect_ts_and_rust_code_suppressions(
        curr_text, path, language
    )
    base_lines = base_text.splitlines()
    curr_lines = curr_text.splitlines()

    signals: list[dict[str, Any]] = []
    for b_start, b_end, c_start, c_end in hunks:
        b_hunk = [item for item in base_directives if b_start <= item[0] < b_end]
        c_hunk = [item for item in curr_directives if c_start <= item[0] < c_end]
        if not c_hunk:
            continue

        b_by_kind: dict[str, list[tuple[int, str, str]]] = {}
        for item in b_hunk:
            b_by_kind.setdefault(item[1], []).append(item)
        c_by_kind: dict[str, list[tuple[int, str, str]]] = {}
        for item in c_hunk:
            c_by_kind.setdefault(item[1], []).append(item)

        for dkind, c_items in c_by_kind.items():
            b_items = b_by_kind.get(dkind, [])
            delta = len(c_items) - len(b_items)
            if delta <= 0:
                continue

            # Cancel out directives on lines whose stripped source matches a base hunk line first.
            base_line_pool = Counter(
                base_lines[ln - 1].strip() for ln, _, _ in b_items if 1 <= ln <= len(base_lines)
            )
            novel: list[tuple[int, str, str]] = []
            carried: list[tuple[int, str, str]] = []
            for item in c_items:
                line_txt = curr_lines[item[0] - 1].strip() if 1 <= item[0] <= len(curr_lines) else ""
                if base_line_pool[line_txt] > 0:
                    base_line_pool[line_txt] -= 1
                    carried.append(item)
                else:
                    novel.append(item)

            selected = (novel + carried)[:delta]
            b_cnt = len(b_items)
            c_cnt = len(c_items)
            for line_no, _, matched in selected:
                signals.append(
                    {
                        "kind": "suppression_escape",
                        "category": "suppression_escape",
                        "path": path,
                        "line": line_no,
                        "symbol": dkind,
                        "language": language,
                        "directive": matched,
                        "directive_kind": dkind,
                        "base_count": b_cnt,
                        "current_count": c_cnt,
                        "comparison": f"{dkind}: hunk base {b_cnt} -> current {c_cnt}",
                        "reach_evidence": (
                            f"diff_hygiene:suppression_escape:{path}:{line_no} "
                            f"(added '{matched}': base={b_cnt}->current={c_cnt})"
                        ),
                    }
                )
    return signals


# ---------------------------------------------------------------------------
# Class 4: New mock-echo tests (diff-ratchet on truly newly added tests)
# ---------------------------------------------------------------------------


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _root_name(node: ast.AST) -> str:
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    if isinstance(cur, ast.Subscript):
        return _root_name(cur.value)
    if isinstance(cur, ast.Call):
        return _root_name(cur.func)
    return cur.id if isinstance(cur, ast.Name) else ""


def _is_test_infra_module(module: str, level: int = 0) -> bool:
    if level > 0:
        return False
    if not module:
        return True
    top = module.split(".", 1)[0]
    if module in _STDLIB_MODULES or top in _STDLIB_MODULES:
        return True
    if top in _TEST_INFRA_TOP_MODULES or top in {"tests", "test", "conftest"}:
        return True
    return top.startswith("test_")


def _collect_py_module_context(tree: ast.Module) -> tuple[set[str], dict[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    prod_imports: set[str] = set()
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def scan_imports(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    local = alias.asname or alias.name.split(".", 1)[0]
                    if not _is_test_infra_module(alias.name):
                        prod_imports.add(local)
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                if not _is_test_infra_module(mod, stmt.level):
                    for alias in stmt.names:
                        if alias.name != "*":
                            prod_imports.add(alias.asname or alias.name)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not stmt.name.startswith("test_"):
                helpers[stmt.name] = stmt

    scan_imports(tree.body)
    return prod_imports, helpers


def _py_is_mock_setup_call(node: ast.Call) -> tuple[bool, str | None]:
    """Return ``(is_mock_setup, optional_patched_target_name)``."""
    dotted = _dotted_name(node.func)
    tail = dotted.rsplit(".", 1)[-1] if dotted else ""
    if tail in _MOCK_CONSTRUCTORS:
        return True, None
    if tail == "patch" or dotted in {
        "patch.object",
        "patch.dict",
        "patch.multiple",
        "mock.patch",
        "mock.patch.object",
        "mock.patch.dict",
        "unittest.mock.patch",
        "unittest.mock.patch.object",
        "mocker.patch",
        "mocker.patch.object",
        "mocker.Mock",
        "mocker.MagicMock",
        "mocker.AsyncMock",
        "mocker.stub",
        "mocker.spy",
    }:
        target_str: str | None = None
        if tail == "object" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            obj_name = _dotted_name(node.args[0])
            attr_name = node.args[1].value
            if isinstance(attr_name, str):
                target_str = f"{obj_name}.{attr_name}" if obj_name else attr_name
        elif node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            target_str = node.args[0].value
        return True, target_str
    if dotted in {"monkeypatch.setattr", "monkeypatch.setitem"}:
        target_str = None
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
            obj_name = _dotted_name(node.args[0])
            target_str = f"{obj_name}.{node.args[1].value}" if obj_name else node.args[1].value
        elif node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            target_str = node.args[0].value
        return True, target_str
    return False, None


def _py_helper_calls_prod(
    helper: ast.FunctionDef | ast.AsyncFunctionDef,
    prod_imports: set[str],
) -> bool:
    for node in ast.walk(helper):
        if isinstance(node, ast.Call):
            root = _root_name(node.func)
            if root in prod_imports:
                return True
    return False


def _py_expr_is_call_args_check(expr: ast.AST, mock_vars: set[str]) -> bool:
    """True when assertion inspects recorded mock call arguments (side-effect verification)."""
    for sub in ast.walk(expr):
        if (
            isinstance(sub, ast.Attribute)
            and sub.attr in {"call_args", "call_args_list", "mock_calls"}
            and _root_name(sub.value) in mock_vars
        ):
            return True
    return False


def _py_expr_only_touches_mocks(
    expr: ast.AST,
    mock_vars: set[str],
    mock_result_vars: set[str],
    prod_result_vars: set[str],
) -> bool:
    """True when an assertion expression only checks mocks/mock-results or pure constants."""
    names_used: set[str] = set()
    calls_used: list[ast.Call] = []
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Name):
            names_used.add(sub.id)
        elif isinstance(sub, ast.Call):
            calls_used.append(sub)
    if names_used & prod_result_vars:
        return False
    all_mock_names = mock_vars | mock_result_vars
    # Constant-only expression (e.g. `assert True` or `assert 1 == 1`).
    if not names_used and not calls_used:
        return True
    # Every referenced identifier outside builtins/constants belongs to mock variables or their return values.
    builtin_names = frozenset(
        {
            "True",
            "False",
            "None",
            "len",
            "isinstance",
            "bool",
            "int",
            "str",
            "list",
            "dict",
            "set",
            "tuple",
            "type",
            "any",
            "all",
        }
    )
    meaningful = names_used - builtin_names
    return bool(meaningful and meaningful.issubset(all_mock_names))


def _analyze_py_mock_echo(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    path: str,
    prod_imports: set[str],
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
) -> dict[str, Any] | None:
    local_prod = set(prod_imports)
    mock_vars: set[str] = set()
    mock_result_vars: set[str] = set()
    prod_instance_vars: set[str] = set()
    prod_result_vars: set[str] = set()
    patched_targets: set[str] = set()
    mock_setup_count = 0

    # Local imports inside the test function.
    for node in ast.walk(fn):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_test_infra_module(alias.name):
                    local_prod.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if not _is_test_infra_module(mod, node.level):
                for alias in node.names:
                    if alias.name != "*":
                        local_prod.add(alias.asname or alias.name)

    prod_helpers = {
        hname for hname, hnode in helpers.items() if _py_helper_calls_prod(hnode, local_prod)
    }

    # Parameter fixtures: @patch decorator injects positional parameters (from bottom decorator up),
    # or explicit pytest fixtures.
    patch_decs = 0
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Call):
            is_mock, ptarget = _py_is_mock_setup_call(dec)
            if is_mock:
                mock_setup_count += 1
                patch_decs += 1
                if ptarget:
                    patched_targets.add(ptarget)
    arg_names = [a.arg for a in fn.args.args]
    non_self_args = [a for a in arg_names if a not in _STANDARD_PYTEST_FIXTURES]
    if patch_decs > 0:
        for arg in non_self_args[:patch_decs]:
            mock_vars.add(arg)
    nonstandard_fixtures = {arg for arg in non_self_args if arg not in mock_vars}

    def target_is_patched(dotted: str) -> bool:
        if not dotted:
            return False
        if dotted in patched_targets:
            return True
        return any(pt.endswith(f".{dotted}") or dotted.endswith(f".{pt}") for pt in patched_targets)

    def is_prod_call(call_node: ast.Call) -> bool:
        dotted = _dotted_name(call_node.func)
        root = _root_name(call_node.func)
        if root in mock_vars or target_is_patched(dotted):
            return False
        is_mock, _ = _py_is_mock_setup_call(call_node)
        if is_mock:
            return False
        return root in local_prod or root in prod_helpers or root in prod_instance_vars or root in nonstandard_fixtures

    # Pass 1: collect all mock setups, patched targets, mock_vars, and mock return_value bindings.
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            is_mock, ptarget = _py_is_mock_setup_call(node)
            if is_mock:
                mock_setup_count += 1
                if ptarget:
                    patched_targets.add(ptarget)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    is_mock, ptarget = _py_is_mock_setup_call(item.context_expr)
                    if is_mock and isinstance(item.optional_vars, ast.Name):
                        mock_vars.add(item.optional_vars.id)
                    if ptarget:
                        patched_targets.add(ptarget)
        elif isinstance(node, ast.Assign):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                var_name = node.targets[0].id
                if isinstance(node.value, ast.Call):
                    is_mock, _ = _py_is_mock_setup_call(node.value)
                    if is_mock:
                        mock_vars.add(var_name)
            for tgt in node.targets:
                if (
                    isinstance(tgt, ast.Attribute)
                    and tgt.attr in {"return_value", "side_effect"}
                    and _root_name(tgt.value) in mock_vars
                    and isinstance(node.value, ast.Name)
                ):
                    mock_result_vars.add(node.value.id)

    if mock_setup_count == 0:
        return None

    # Pass 2: trace assignments from mocks vs production calls (order-independent fixpoint over <=3 steps).
    for _ in range(3):
        changed = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                var_name = node.targets[0].id
                if isinstance(node.value, ast.Call):
                    if _root_name(node.value.func) in mock_vars or target_is_patched(_dotted_name(node.value.func)):
                        if var_name not in mock_result_vars:
                            mock_result_vars.add(var_name)
                            changed = True
                    elif is_prod_call(node.value) and var_name not in prod_result_vars:
                        prod_result_vars.add(var_name)
                        prod_instance_vars.add(var_name)
                        changed = True
        if not changed:
            break

    # Count production calls.
    prod_call_count = 0
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and is_prod_call(node):
            prod_call_count += 1

    # Classify assertions.
    bare_mock_assertions = 0
    outcome_assertions = 0

    # Check expected-exception blocks (`with pytest.raises(...)` / `with self.assertRaises*(...)`) enclosing prod calls.
    for node in ast.walk(fn):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            is_raises = False
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    dotted = _dotted_name(item.context_expr.func)
                    tail = dotted.rsplit(".", 1)[-1]
                    if tail in {"raises", "assertRaises", "assertRaisesRegex", "assertRaisesRegexp"}:
                        is_raises = True
            if is_raises:
                for sub in node.body:
                    for inner in ast.walk(sub):
                        if isinstance(inner, ast.Call) and is_prod_call(inner):
                            outcome_assertions += 1

    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            if prod_call_count > 0 and _py_expr_is_call_args_check(node.test, mock_vars):
                outcome_assertions += 1
            elif _py_expr_only_touches_mocks(node.test, mock_vars, mock_result_vars, prod_result_vars):
                bare_mock_assertions += 1
            elif prod_call_count > 0:
                outcome_assertions += 1
        elif isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            root = _root_name(node.func)
            tail = dotted.rsplit(".", 1)[-1] if dotted else ""
            if root in mock_vars and tail in _BARE_MOCK_ASSERT_METHODS:
                bare_mock_assertions += 1
            elif root in mock_vars and tail in _OUTCOME_MOCK_ASSERT_METHODS:
                if prod_call_count > 0:
                    outcome_assertions += 1
                else:
                    bare_mock_assertions += 1
            elif isinstance(node.func, ast.Attribute) and root == "self" and tail.startswith("assert"):
                if tail in {"assertRaises", "assertRaisesRegex", "assertRaisesRegexp"}:
                    continue  # handled above via enclosing with-block
                args_expr = ast.Tuple(elts=[*node.args, *(kw.value for kw in node.keywords)], ctx=ast.Load())
                if prod_call_count > 0 and _py_expr_is_call_args_check(args_expr, mock_vars):
                    outcome_assertions += 1
                elif _py_expr_only_touches_mocks(args_expr, mock_vars, mock_result_vars, prod_result_vars):
                    bare_mock_assertions += 1
                elif prod_call_count > 0:
                    outcome_assertions += 1

    if prod_call_count > 0 and outcome_assertions > 0:
        return None

    if prod_call_count == 0:
        mock_reason = "no_production_call"
    elif bare_mock_assertions > 0:
        mock_reason = "asserts_only_mock_call_fact"
    else:
        mock_reason = "no_outcome_assertion_with_mock"

    return {
        "kind": "mock_echo",
        "category": "mock_echo",
        "path": path,
        "line": fn.lineno,
        "symbol": fn.name,
        "language": "python",
        "mock_reason": mock_reason,
        "base_count": 0,
        "current_count": 1,
        "mock_setup_count": mock_setup_count,
        "prod_call_count": prod_call_count,
        "outcome_assertions": outcome_assertions,
        "comparison": (
            f"{fn.name}: new mock-echo test (mocks={mock_setup_count}, "
            f"prod_calls={prod_call_count}, outcome_assertions={outcome_assertions})"
        ),
        "reach_evidence": (
            f"diff_hygiene:mock_echo:{path}:{fn.lineno} "
            f"({fn.name}: {mock_reason}, prod_calls={prod_call_count}, "
            f"outcome_assertions={outcome_assertions})"
        ),
    }


def _collect_jsts_prod_symbols(text: str) -> set[str]:
    prod: set[str] = set()
    for m in _JSTS_IMPORT_RE.finditer(text):
        spec = m.group(1) or m.group(3) or ""
        pkg = m.group(2) or m.group(4) or ""
        if pkg in _JSTS_TEST_PACKAGES or pkg.startswith(("@jest/", "@testing-library/")):
            continue
        cleaned = re.sub(r"\btype\b", " ", spec)
        for token in re.split(r"[\s,{}:*]+", cleaned):
            if token and token not in {"as", "from", "default"} and token.isidentifier():
                prod.add(token)
    return prod


def _analyze_jsts_mock_echo(test_fn: _TestFunc, file_prod_symbols: set[str]) -> dict[str, Any] | None:
    spans = _spans_for_language(test_fn.body_text, "jsts")
    code_only = _code_only_text(test_fn.body_text, spans)
    if not _JSTS_MOCK_SETUP_RE.search(code_only):
        return None
    mock_vars = set(
        re.findall(
            r"\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:jest|vi|sinon)\.(?:fn|spyOn|stub|mock)\b",
            code_only,
        )
    )
    prod_calls = 0
    for sym in file_prod_symbols:
        if sym in mock_vars:
            continue
        if re.search(rf"\b{re.escape(sym)}(?:\.[A-Za-z0-9_$]+)?\s*\(", code_only):
            prod_calls += 1

    bare_calls = len(_JSTS_BARE_EXPECT_CALL_RE.findall(code_only))
    all_expects = len(_JSTS_ASSERT_RE.findall(code_only))
    throw_expects = len(_JSTS_EXPECT_THROW_RE.findall(code_only))
    # Subtract expectations directly inspecting mock vars (e.g. `expect(mockFn()).toBe(1)` when no prod_calls).
    non_bare_expects = max(0, all_expects - bare_calls)
    outcome_assertions = (non_bare_expects + throw_expects) if prod_calls > 0 else 0

    if prod_calls > 0 and outcome_assertions > 0:
        return None

    mock_reason = (
        "no_production_call"
        if prod_calls == 0
        else ("asserts_only_mock_call_fact" if bare_calls > 0 else "no_outcome_assertion_with_mock")
    )
    return {
        "kind": "mock_echo",
        "category": "mock_echo",
        "path": test_fn.path,
        "line": test_fn.start_line,
        "symbol": test_fn.qualified_name,
        "language": "jsts",
        "mock_reason": mock_reason,
        "base_count": 0,
        "current_count": 1,
        "prod_call_count": prod_calls,
        "outcome_assertions": outcome_assertions,
        "comparison": (
            f"{test_fn.qualified_name}: new mock-echo test "
            f"(prod_calls={prod_calls}, outcome_assertions={outcome_assertions})"
        ),
        "reach_evidence": (
            f"diff_hygiene:mock_echo:{test_fn.path}:{test_fn.start_line} "
            f"({test_fn.qualified_name}: {mock_reason}, prod_calls={prod_calls}, "
            f"outcome_assertions={outcome_assertions})"
        ),
    }


def _analyze_go_mock_echo(test_fn: _TestFunc) -> dict[str, Any] | None:
    spans = _spans_for_language(test_fn.body_text, "go")
    code_only = _code_only_text(test_fn.body_text, spans)
    if not _GO_MOCK_SETUP_RE.search(code_only):
        return None

    # Strip the signature header `func TestXxx(t *testing.T)` before scanning calls.
    brace = code_only.find("{")
    body_code = code_only[brace:] if brace != -1 else code_only
    mock_vars = set(
        re.findall(
            r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:=\s*(?:NewMock[A-Za-z0-9_]+|gomock\.NewController)\b",
            body_code,
        )
    )
    prod_calls = 0
    for recv, fn_name in _GO_CALL_IDENT_RE.findall(body_code):
        if fn_name in _GO_KEYWORDS or fn_name == test_fn.short_name:
            continue
        if recv in _GO_NON_PROD_RECEIVERS or recv in mock_vars:
            continue
        if fn_name.startswith("NewMock") or fn_name in {"EXPECT", "On", "Return", "Times", "AnyTimes", "AssertExpectations"}:
            continue
        prod_calls += 1

    bare_calls = len(_GO_BARE_MOCK_ASSERT_RE.findall(body_code))
    all_asserts = len(_GO_ASSERT_RE.findall(body_code))
    outcome_assertions = max(0, all_asserts - bare_calls) if prod_calls > 0 else 0

    if prod_calls > 0 and outcome_assertions > 0:
        return None

    mock_reason = (
        "no_production_call"
        if prod_calls == 0
        else ("asserts_only_mock_call_fact" if bare_calls > 0 else "no_outcome_assertion_with_mock")
    )
    return {
        "kind": "mock_echo",
        "category": "mock_echo",
        "path": test_fn.path,
        "line": test_fn.start_line,
        "symbol": test_fn.qualified_name,
        "language": "go",
        "mock_reason": mock_reason,
        "base_count": 0,
        "current_count": 1,
        "prod_call_count": prod_calls,
        "outcome_assertions": outcome_assertions,
        "comparison": (
            f"{test_fn.qualified_name}: new mock-echo test "
            f"(prod_calls={prod_calls}, outcome_assertions={outcome_assertions})"
        ),
        "reach_evidence": (
            f"diff_hygiene:mock_echo:{test_fn.path}:{test_fn.start_line} "
            f"({test_fn.qualified_name}: {mock_reason}, prod_calls={prod_calls}, "
            f"outcome_assertions={outcome_assertions})"
        ),
    }


def _scan_new_mock_echo_tests(
    added_tests: list[_TestFunc],
    file_contexts: dict[str, str],
) -> list[dict[str, Any]]:
    py_cache: dict[str, tuple[set[str], dict[str, ast.FunctionDef | ast.AsyncFunctionDef]]] = {}
    jsts_cache: dict[str, set[str]] = {}
    signals: list[dict[str, Any]] = []

    for test_fn in added_tests:
        curr_text = file_contexts.get(test_fn.path, "")
        if test_fn.language == "python" and test_fn.ast_node is not None:
            if test_fn.path not in py_cache:
                try:
                    mod_tree = ast.parse(curr_text)
                    py_cache[test_fn.path] = _collect_py_module_context(mod_tree)
                except SyntaxError:
                    py_cache[test_fn.path] = (set(), {})
            prod_imports, helpers = py_cache[test_fn.path]
            sig = _analyze_py_mock_echo(test_fn.ast_node, test_fn.path, prod_imports, helpers)
            if sig is not None:
                signals.append(sig)
        elif test_fn.language == "jsts":
            if test_fn.path not in jsts_cache:
                jsts_cache[test_fn.path] = _collect_jsts_prod_symbols(curr_text)
            sig = _analyze_jsts_mock_echo(test_fn, jsts_cache[test_fn.path])
            if sig is not None:
                signals.append(sig)
        elif test_fn.language == "go":
            sig = _analyze_go_mock_echo(test_fn)
            if sig is not None:
                signals.append(sig)
    return signals


# ---------------------------------------------------------------------------
# Main analysis entry point + summary formatter
# ---------------------------------------------------------------------------


def _pair_deleted_and_added_test_files(
    deleted_entries: list[dict[str, Any]],
    added_entries: list[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pair moved test files missed by Git rename detection via >=50% line similarity."""
    scored: list[tuple[float, int, int]] = []
    for di, d_entry in enumerate(deleted_entries):
        d_lang = detect_language(str(d_entry.get("path", "")))
        d_lines = str(d_entry.get("base_content", "")).splitlines()
        if not d_lines or not d_lang:
            continue
        for ai, a_entry in enumerate(added_entries):
            a_lang = detect_language(str(a_entry.get("path", "")))
            if a_lang != d_lang:
                continue
            a_lines = str(a_entry.get("current_content", "")).splitlines()
            if not a_lines:
                continue
            if max(len(d_lines), len(a_lines)) > 3 * min(len(d_lines), len(a_lines)):
                continue
            ratio = difflib.SequenceMatcher(None, d_lines, a_lines, autojunk=False).ratio()
            if ratio >= 0.50:
                scored.append((ratio, di, ai))

    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_d: set[int] = set()
    used_a: set[int] = set()
    paired: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for _ratio, di, ai in scored:
        if di not in used_d and ai not in used_a:
            used_d.add(di)
            used_a.add(ai)
            paired.append((deleted_entries[di], added_entries[ai]))

    rem_d = [entry for idx, entry in enumerate(deleted_entries) if idx not in used_d]
    rem_a = [entry for idx, entry in enumerate(added_entries) if idx not in used_a]
    return paired, rem_d, rem_a


def analyze_diff_hygiene(
    repo_root: Path,
    base: str,
    head: str,
    round_id: str,
    attribution_files: list[dict[str, Any]],
    *,
    max_signals: int = MAX_SIGNALS_REPORTED,
) -> dict[str, Any]:
    """Analyze admitted attribution entries deterministically and return frozen sensor report."""
    del repo_root  # all base/current contents arrive through admitted attribution_files
    if not base:
        return {
            "schema_version": SCHEMA_VERSION,
            "resource_id": RESOURCE_ID,
            "round_id": round_id,
            "base": base,
            "head": head,
            "status": "unavailable",
            "advisory": True,
            "reason": "No verified review base; diff-hygiene sensor requires attribution.base",
            "summary": "unavailable: No verified review base; diff-hygiene sensor skipped",
            "signal_count": 0,
            "truncated": False,
            "counts": dict(_EMPTY_COUNTS),
            "signals": [],
        }

    eligible: list[dict[str, Any]] = []
    for entry in attribution_files:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path", ""))
        if not path or _has_excluded_part(path):
            continue
        if entry.get("encoding") != "utf-8" or entry.get("status") in {"renamed_to", "unknown"}:
            continue
        eligible.append(entry)

    # Separate test files into modified/renamed, deleted, and added; pair moved test files.
    test_modified_or_renamed: list[dict[str, Any]] = []
    test_deleted: list[dict[str, Any]] = []
    test_added: list[dict[str, Any]] = []
    file_contexts: dict[str, str] = {}

    for entry in eligible:
        path = str(entry["path"])
        file_contexts[path] = str(entry.get("current_content", ""))
        if not is_test_file(path):
            continue
        status = str(entry.get("status", ""))
        if status == "deleted":
            test_deleted.append(entry)
        elif status == "added":
            test_added.append(entry)
        else:
            test_modified_or_renamed.append(entry)

    paired_moves, unmatched_deleted_files, unmatched_added_files = _pair_deleted_and_added_test_files(
        test_deleted, test_added
    )
    for d_entry, a_entry in paired_moves:
        test_modified_or_renamed.append(
            {
                **a_entry,
                "status": "renamed",
                "renamed_from": str(d_entry["path"]),
                "base_content": str(d_entry.get("base_content", "")),
                "current_content": str(a_entry.get("current_content", "")),
            }
        )

    # Extract tests and pair within modified/renamed files; collect cross-file candidates.
    paired_tests: list[tuple[_TestFunc, _TestFunc]] = []
    removed_tests: list[tuple[_TestFunc, bool]] = []  # (test, from_deleted_file)
    added_tests: list[_TestFunc] = []
    deleted_file_tests: dict[str, list[_TestFunc]] = {}

    for entry in test_modified_or_renamed:
        path = str(entry["path"])
        lang = detect_language(path)
        old_path = str(entry.get("renamed_from") or path)
        base_tests = _extract_tests(old_path, lang, str(entry.get("base_content", "")))
        curr_tests = _extract_tests(path, lang, str(entry.get("current_content", "")))
        local_pairs, local_removed, local_added = _pair_tests_in_file(base_tests, curr_tests)
        paired_tests.extend(local_pairs)
        removed_tests.extend((item, False) for item in local_removed)
        added_tests.extend(local_added)

    for entry in unmatched_deleted_files:
        path = str(entry["path"])
        lang = detect_language(path)
        base_tests = _extract_tests(path, lang, str(entry.get("base_content", "")))
        deleted_file_tests[path] = base_tests
        removed_tests.extend((item, True) for item in base_tests)

    for entry in unmatched_added_files:
        path = str(entry["path"])
        lang = detect_language(path)
        added_tests.extend(_extract_tests(path, lang, str(entry.get("current_content", ""))))

    # Cross-file test migration cancellation across all remaining removed & added tests.
    migrated_removed: set[int] = set()
    migrated_added: set[int] = set()

    def run_migration_pass(key_fn: Any, *, unique_only: bool = False) -> None:
        by_key: dict[tuple[str, str], list[int]] = {}
        for ai, at in enumerate(added_tests):
            if ai in migrated_added:
                continue
            key = key_fn(at)
            if key is not None:
                by_key.setdefault((at.language, key), []).append(ai)
        for ri, (rt, _from_del) in enumerate(removed_tests):
            if ri in migrated_removed:
                continue
            key = key_fn(rt)
            if key is None:
                continue
            cands = [ai for ai in by_key.get((rt.language, key), []) if ai not in migrated_added]
            if not cands or (unique_only and len(cands) != 1):
                continue
            ai = cands[0]
            migrated_removed.add(ri)
            migrated_added.add(ai)
            paired_tests.append((rt, added_tests[ai]))

    run_migration_pass(lambda t: t.qualified_name)
    run_migration_pass(lambda t: t.short_name, unique_only=True)
    run_migration_pass(lambda t: t.body_fingerprint if _is_nontrivial_fingerprint(t) else None, unique_only=True)

    signals: list[dict[str, Any]] = []

    # Deleted test files (ignoring files whose parsed tests were 100% migrated).
    migrated_by_deleted_file: dict[str, set[tuple[str, int]]] = {}
    for ri, (rt, from_del) in enumerate(removed_tests):
        if from_del and ri in migrated_removed:
            migrated_by_deleted_file.setdefault(rt.path, set()).add((rt.qualified_name, rt.start_line))

    for entry in unmatched_deleted_files:
        path = str(entry["path"])
        base_tests = deleted_file_tests.get(path, [])
        migrated_set = migrated_by_deleted_file.get(path, set())
        if base_tests and len(migrated_set) == len(base_tests):
            continue  # pure migration to other test files in the same diff
        remaining = [
            bt.qualified_name
            for bt in base_tests
            if (bt.qualified_name, bt.start_line) not in migrated_set
        ]
        b_cnt = len(remaining) if base_tests else 0
        comp = (
            f"base {b_cnt} tests -> current 0 tests (file deleted)"
            if b_cnt > 0
            else "base test file present -> current deleted"
        )
        signals.append(
            {
                "kind": "test_file_deleted",
                "category": "test_deletion",
                "path": path,
                "line": 1,
                "symbol": Path(path).name,
                "language": detect_language(path),
                "base_count": b_cnt,
                "current_count": 0,
                "deleted_tests": remaining,
                "comparison": comp,
                "reach_evidence": (
                    f"diff_hygiene:test_file_deleted:{path}:1 (base={b_cnt}->current=0)"
                ),
            }
        )

    # Individual deleted tests in modified/renamed test files.
    for ri, (rt, from_del) in enumerate(removed_tests):
        if from_del or ri in migrated_removed:
            continue
        signals.append(
            {
                "kind": "test_deleted",
                "category": "test_deletion",
                "path": rt.path,
                "line": rt.start_line,
                "symbol": rt.qualified_name,
                "language": rt.language,
                "base_count": 1,
                "current_count": 0,
                "base_assertions": rt.assertion_count,
                "current_assertions": 0,
                "comparison": (
                    f"{rt.qualified_name}: base 1 test ({rt.assertion_count} assertions) -> current 0"
                ),
                "reach_evidence": (
                    f"diff_hygiene:test_deleted:{rt.path}:{rt.start_line} "
                    f"({rt.qualified_name}: base=1->current=0)"
                ),
            }
        )

    # Class 2: Assertion ratchet & fatal-to-log downgrade on paired tests (same-file or migrated).
    for bt, ct in paired_tests:
        signals.extend(_ratchet_signals_for_pair(bt, ct))

    # Class 3: Linter/type suppressions in non-test modified hunks.
    for entry in eligible:
        signals.extend(_scan_suppression_escapes(entry))

    # Class 4: Truly newly added mock-echo tests.
    truly_added_tests = [at for ai, at in enumerate(added_tests) if ai not in migrated_added]
    signals.extend(_scan_new_mock_echo_tests(truly_added_tests, file_contexts))

    # Deterministic ordering & stable sequential IDs.
    signals.sort(key=lambda item: (str(item.get("path", "")), int(item.get("line", 0)), str(item.get("kind", "")), str(item.get("symbol", ""))))

    counts = dict(_EMPTY_COUNTS)
    counts["total"] = len(signals)
    for item in signals:
        kind = str(item.get("kind", ""))
        if kind in counts:
            counts[kind] += 1

    bounded = signals[: max(1, max_signals)]
    for idx, item in enumerate(bounded, 1):
        item["id"] = f"DH-{idx:03d}"

    truncated = len(signals) > len(bounded)
    total = len(signals)
    if total == 0:
        status = "clean"
        summary = "clean: no diff-hygiene signals detected"
    else:
        status = "signals_detected"
        parts = [f"{k}={counts[k]}" for k in ("test_file_deleted", "test_deleted", "assertion_ratchet", "fatal_to_log_downgrade", "suppression_escape", "mock_echo") if counts[k]]
        summary = f"signals_detected: {total} advisory diff-hygiene signal(s) ({', '.join(parts)})"

    return {
        "schema_version": SCHEMA_VERSION,
        "resource_id": RESOURCE_ID,
        "round_id": round_id,
        "base": base,
        "head": head,
        "status": status,
        "advisory": True,
        "reason": "",
        "summary": summary,
        "signal_count": total,
        "truncated": truncated,
        "counts": counts,
        "signals": bounded,
    }


def build_prompt_summary(report: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    """Return compact prompt-safe summary referencing the frozen sensor:diff-hygiene resource."""
    signals = report.get("signals") or []
    return {
        "status": report.get("status", "inconclusive"),
        "advisory": True,
        "summary": report.get("summary", ""),
        "reason": report.get("reason", ""),
        "signal_count": int(report.get("signal_count", 0) or 0),
        "counts": report.get("counts", {}),
        "truncated": bool(report.get("truncated", False)),
        "resource_id": RESOURCE_ID,
        "sha256": receipt.get("sha256", ""),
        "signals": [
            {
                "id": item.get("id"),
                "kind": item.get("kind"),
                "path": item.get("path"),
                "line": item.get("line"),
                "symbol": item.get("symbol"),
                "comparison": item.get("comparison"),
                "reach_evidence": item.get("reach_evidence"),
            }
            for item in signals[:MAX_SUMMARY_SIGNALS]
        ],
    }
