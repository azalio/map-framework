# MAP Framework (mapify-cli) — Agent Instructions

## What this repo is

- **Purpose:** `mapify` is a Python 3.11+ CLI that installs the MAP Framework into a target project (it writes `.claude/` skill-backed slash surfaces/config and `.map/` workflow artifacts).
- **Runtime code:** `src/mapify_cli/`
- **Bundled templates (what users get from `mapify init`):** `src/mapify_cli/templates/`
- **Dev templates/config used in this repo:** `.claude/` (keep it in sync with `src/mapify_cli/templates/`)

## Critical invariant: template single-source render

All shipped templates are generated from `src/mapify_cli/templates_src/**/*.jinja` via `make render-templates`. Never edit the generated trees directly — edit the `.jinja` source and re-render.

Generated trees (do NOT edit directly):
- `src/mapify_cli/templates/**`
- `.claude/**`
- `.codex/**`
- `.agents/skills/**`

To propagate any change to shipped templates:
- `make render-templates`

Verification:
- Run `make check-render` (renders and asserts no diff — enforces generated trees match source).
- Run `pytest tests/test_template_render.py -v` (byte-identity golden render tests).

## Skill catalog invariant

When changing shipped skills, keep `.claude/skills/skill-rules.json` and `src/mapify_cli/templates/skills/skill-rules.json` explicit about `skillClass`:
- `task` for manual slash workflows that may call agents, run checks, or write artifacts.
- `reference` for guidance-only skills with no manual invocation, hooks, or runtime effects.
- `hybrid` only when reference guidance ships hooks/scripts or artifact side effects; list `runtimeEffects`.

Validation:
- Run `pytest tests/test_skills.py tests/test_template_render.py -v`.
- Run `uv run mapify init <new-temp-path> --no-git --mcp none` and inspect generated `.claude/skills/skill-rules.json` for shipped metadata changes.

## How to work in this repo

- Prefer deterministic tooling over “manual review”: run `make check` (or `make lint` / `make test`) after changes.
- Tests are split into lanes by `tests/lanes.toml`. `make test-fast` runs what every pull request must pass, `make test-extended` the rest, and `make test` both. Markers: `extended` (set from the lane map, never by hand), `slow` (needs the real Claude SDK, never runs in CI), and `integration` and `unit` (labels only). A new test file is required unless the map lists it. When an extended test starts using a new source file, add that file to its area’s inputs; see `CONTRIBUTING.md`.
- When changing scripts, hooks, CLIs, or generated provider surfaces, test both negative/no-op paths and positive paths with realistic inputs. A hook returning `{}` proves only the silent path; also build minimal state/artifacts that should trigger its intended output or side effect.
- When changing what a planning agent should consider, inspect the prompt it actually receives on each provider. Run the same request with and without one explicit constraint to check that the plan changes for the right reason.
- Before changing a reviewer prompt for a missed defect, give fresh sessions a case with the defect and a control. Vary only the contract clause or implementation detail that determines the outcome. For a background retry, check what the next cycle changes without a new request. Compare the final reports for the missed defect and a false alarm in the control.
- When a runner counts a failed test as evidence, run it against a passing baseline, a real assertion failure and a setup failure. Strengthen a test that misses a known boundary and check that it catches the same fault on the next run.
- When retiring an installed component, test a fresh install and an upgrade from the old layout. Check the provider’s active configuration after the upgrade. In a linked worktree, verify which checkout supplies the hook registration and which checkout the command uses to find its script. Preserve independently owned programs. Derive removal of the shipped file from its ownership, without interpreting user shell commands.
- When changing user-facing behavior, also update relevant docs:
  - `README.md` (quick-start)
  - `docs/USAGE.md` (workflows and CLI usage)
  - `docs/ARCHITECTURE.md` (system design / agents)
- For releases, follow `RELEASING.md` and update `CHANGELOG.md`.

### Review state changes before opening a PR

When deciding whether a review can resume, distinguish changes to the material reviewers examined from changes to the code that delivered it. Trace the prompt that each reviewer receives, including instructions added by the provider. Change one of those instructions and a delivery-only function separately, then check whether the same round resumes.

Trace persisted data from every writer through parsing and recovery to the next operation that consumes it. For each assumption that could lose progress or select the wrong next step, write a test that breaks it. Check these cases when they apply:

- When changing delivery limits, measure the complete serialized response with escape-heavy input. Compare two reader sessions on the same frozen resources and verify the reconstructed bytes and durable offsets before reporting fewer handoffs. Raise the limit before a pending retry and after ACK. Check that the retry cannot grow and an adaptive reread stops at the acknowledged boundary.
- When removing an implicit state write, check which callers used it to start work. Test both an idle query and an explicit start through the installed entry points.
- Feed the normal reader and the recovery reader the same ambiguous input, such as duplicate JSON keys. Verify that both reject it and preserve the original bytes.
- Give recovery a complete JSON object with a wrong field type, such as a string where the next step expects a list. Verify refusal before any write. For valid recovery, run the next real operation and assert its result.
- When a read fails, distinguish a missing path, a wrong address for an admitted file, and a changed snapshot. Retry any suggested address in the same reviewer session and verify the returned content. Check that a changed snapshot still reports the error.
- Test automatic recovery with one caller invocation. Interrupt the real transport after progress is saved and let the original caller finish the operation. Also fail one reader and verify that the published verdict retains the other readers' findings and distinguishes required from advisory roles.
- Keep transport bookkeeping inside the runner. Test the operation the reviewer asks for (for example, rereading a source line) with a multi-page Unicode file. Interrupt midway and verify that the next request returns the remaining text and preserves required delivery progress.
- When changing how persisted records are matched, check that previously published IDs still resolve and that replaying the same user feedback does not create a duplicate.
- For workflow summaries, compare the reported count with what the next step receives from the same input. When a command selects a mode, run the consuming hook in a fresh process without that command’s environment override.
- When a review reader needs verified access, check its initial message and automatic provider context before testing delivery. After failed verification, renew the same thread and replay its rejected response. Verify that only a fresh finalization token works and that acknowledged bytes survive.
- When testing a review verdict, pass each fixture through the installed skill’s response validator before capture. Check the final stage gate in a fresh process. Vary one missing piece of evidence at a time so the test identifies which condition changed the verdict.
- Test handoffs through the installed workflow. Make the producer and consumer pass their own checks while they disagree on a field, path or result. Verify the workflow catches the mismatch and accepts the corrected pair.
- When a workflow plans work before a report exists, run the report producer before testing the plan. Use a report larger than the remaining budget. Check what each role receives, including shared prompt text and optional reads.
- When a check publishes a report, run the check, write and rewrite the report, then read the result in a fresh process. Verify that the same proof is reused, that changing a real input invalidates it, and that workflows which read the report still detect edits to it.
- Damage an auxiliary file, deliver two more events, and verify that accounting resumes. Check that recoverable counters survive and that the primary workflow state stays intact.

Run these cases against the old code to confirm they expose the defect, then against the fix before requesting review.

## Safety expectations

- Don't add or expose secrets. Avoid reading/writing `.env*` and credential/key files.

## MAP Workflow Rules

- If **Monitor** returns `valid=false`, treat it as a **hard stop**: fix the issues before proceeding.
  - Do NOT dismiss Monitor feedback as "out of scope" / "separate task".
  - If you're unsure whether fixing it is in scope: ask the user explicitly and wait for a decision.

## Fix every surfaced error — no exceptions

- Every error surfaced by ANY tool during a workflow must be fixed before the workflow can complete. This includes:
  - `make lint`, `make check`, `make test`, `pytest`, `ruff`, `mypy`
  - **IDE / type-checker diagnostics surfaced in the conversation** (Pyright, Pylance, language-server diagnostics)
  - Hook output and tool-result diagnostics
- "Pre-existing" is NOT a valid reason to skip. If the diagnostic surfaces in the current run, it is current.
- "Not in the CI gate" is NOT a valid reason to skip. The error is real if any tool reported it.
- "Static-analysis noise" is NOT a category. Either the type system is correct and the code is wrong, or the annotation needs fixing — pick one and fix it.
- Only legitimate skip: the user explicitly approves deferral in the current conversation. Document the deferral in writing.
- **Any error encountered while operating the MAP Framework itself must be fixed immediately, in the same change.** This covers the framework's own runtime — a hook that crashes or false-positives, a `.map/scripts/` runner or gate that errors or mis-reports, a `mapify` CLI traceback, a render/validator/blueprint failure, a broken `Task`/agent dispatch. When you hit one mid-task: STOP, find the root cause, and fix it before continuing the original work. Do NOT work around it, do NOT defer it as "unrelated", do NOT note-and-move-on past a broken tool. If the fix is genuinely out of scope or risky, stop and ask the user — never silently continue past a malfunctioning framework component. (Errors raised by an external plugin/hook NOT shipped by this repo are out of scope here; say so and route them to the user.)

## Bash Command Guidelines

**CRITICAL:** Avoid output buffering issues that cause commands to hang.

### ❌ DO NOT use these patterns:
```bash
command | head -n X    # Causes buffering, output hangs
command | tail -n X    # Causes buffering, output hangs
command | less         # Interactive, causes issues
command | more         # Interactive, causes issues
```

### ✅ DO use these patterns instead:
```bash
# Use command-specific flags
git log -n 10                  # Not: git log | head -10
git log --max-count=10

# Let commands complete fully
pytest                         # Don't truncate
make test                      # Don't truncate

# Read files directly
head -n 10 logfile.txt         # Direct file read is OK
cat file.txt                   # Then process in memory
```

### Why this matters:
When you pipe through `head/tail/less/more`, the source command keeps running but output buffers indefinitely. This makes commands appear "hung" when they're actually waiting for the pipe to complete.

**Exception:** Filtering pipes are OK (grep, awk, sed) because they process all input.

### Never pipe a captured variable through `echo`

zsh's builtin `echo` interprets backslash escapes, so piping `echo "$JSON"` into `jq`
turns the `\n` inside JSON string values into raw control bytes and jq aborts — inside
`$(...)` the failure is swallowed and the variable lands empty. Use
`printf '%s' "$VAR" | jq` (or `printf '%s\n'` when a `while read` loop consumes it).
Enforced by `tests/test_shell_json_pipes.py`.

### Git commands: do NOT use `-C` when already in the repo

When the working directory is already this repository, run git commands **without** the `-C` flag:

```bash
# ✅ Correct (working directory is already the repo):
git status
git diff
git log -n 5

# ❌ Wrong (redundant -C triggers permission prompts):
git -C /path/to/map-framework status
git -C /path/to/map-framework diff
```

**Full guidelines:** `.claude/references/bash-guidelines.md`

## Progressive disclosure pointers

- Architecture deep dive: `docs/ARCHITECTURE.md`
- Usage/workflows: `docs/USAGE.md`
- Release process: `RELEASING.md`

<!-- retro:projects:begin -->
## Проверка и отчёт о готовности

Замер 2026-11-30: 54 эпизода трения за 30 дней, 22 из них — «не проверено / не работает».

- «Опубликован», «проверен», «готово» — только после `make check` (lint + test + render), установки через `mapify init` в целевой репозиторий и проверки render parity. Иначе пиши «собрано локально».
- «Что предлагаю в PR» → создай ветку, коммит и PR; предложение живёт в PR, а не в ответе.
- Падение hook / gate / `mapify` — сначала воспроизведи на текущей версии в temp-репозитории, потом правь; после правки прогони тот же сценарий.
- В ответе о готовности — команда и её вывод, а не пересказ.

### Уроки после ревью

- Для проверок с общим лимитом дай первой группе больше кандидатов, чем осталось попыток. Повтори сценарий со сбоем до первой попытки. Сверь фактические запуски по группам с отчётом и проверь, что у всех групп один срок завершения.

- Для повторного запуска в том же раунде сначала запиши промежуточный результат. Проверь, что исходные материалы не изменились, а следующий раунд уже видит новые данные. Для сквозного поля проверь и неизменённого читателя в другой ветке кода.

- Разбирай свою работу и записывай в AGENTS.md выводы, применимые к следующим задачам по map-framework. Пересказ единичной проверки — не урок: правило должно менять поведение в будущих задачах, а не описывать один прогон.
<!-- retro:projects:end -->
