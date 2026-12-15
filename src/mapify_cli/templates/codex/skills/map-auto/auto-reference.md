# $map-auto Supporting Reference

This file holds low-frequency `$map-auto` details so `SKILL.md` stays focused on the active route -> holds -> phase-ledger loop.

## CLI Reference

Four runner subcommands support the autopilot; `SKILL.md` drives the route -> holds -> phase-ledger loop with the first three, and `report_environment_issue` records out-of-band environment or harness defects.

```bash
python3 .map/scripts/map_step_runner.py route_task <task> [--low-risk-scope FILES LINES] [--branch B] [--dry-run] [--timeout-seconds S]
python3 .map/scripts/map_step_runner.py auto_decide_holds [--branch B]
python3 .map/scripts/map_step_runner.py record_auto_phase <phase> <status> [--branch B] \
  [--evidence-refs a,b,c] [--reason "..."]
python3 .map/scripts/map_step_runner.py report_environment_issue \
  --category <missing_tool|broken_credential_or_network|missing_or_corrupt_input|harness_tool_defect> \
  --component "<component>" --summary "<symptom>" [--phase "<phase>"] [--subtask-id "<ST-NNN>"] [--branch B]
```

- `route_task <task>` -- `<task>` is the free-text task description (quote it). `--branch` defaults to the current branch. `--dry-run` recommends a route without marking the chain `in_progress` (see Dry-run usage below). `--timeout-seconds S` binds an explicit wall-clock budget in `auto-route.json` (also read from `step_state.json`, `MAP_RUN_TIMEOUT_SECONDS`, or `.map/config.yaml` `run_timeout_seconds`). All subcommands and orchestrator steps report monotonically non-decreasing `elapsed_seconds` (plus `timeout_seconds` when configured, never a remaining-context-window countdown during compaction).
- `--low-risk-scope FILES LINES` supplies two nonnegative estimates for a low-risk task. Include tests. Existing work and recorded workflow recommendations take precedence. With automatic scaling enabled, a fresh task within both trivial limits can use `map-fast`. Omit the flag for uncertain or risky work.
- `auto_decide_holds` -- no positional arguments; only `--branch` (defaults to current branch).
- `record_auto_phase <phase> <status>` -- `<phase>` is the workflow name (`map-resume`, `map-fast`, `map-plan`, `map-efficient`, `map-check`, `map-review`); `<status>` is the phase's own outcome word (`completed`, `timed_out`, `capped`, `failed`, `aborted`, or any other phase-specific status, which leaves `chain_status` at `in_progress`). A `completed` status closes the chain (`chain_status: "completed"`) only on the LAST phase of the selected route -- `map-review` for multi-phase `map-plan`/`map-efficient` routes, or the single phase of `map-resume`/`map-check`/`map-fast`; `timed_out` and `capped` close the chain with `stop_reason` while preserving `step_state.json` for `$map-resume`. `--evidence-refs` takes a comma-separated list of ids (auto-approved hold ids from the surrounding `auto_decide_holds` calls); `--reason` is a free-text note stored on the ledger entry.
- `report_environment_issue` -- records a single-line, secret-free symptom to `.map/<branch>/environment-issues.json`, deduplicates repeats by `(category, component, normalized_summary)` with `count`, and returns a fixed non-blocking confirmation (no interactive reply arrives during an unattended run). Rejects suspected secrets (API keys, Bearer/OAuth tokens, PEM blocks, `KEY=VALUE` env dumps) and raw multiline file dumps before writing to disk. When `record_auto_phase` stops the chain, it attaches a compact `environment_issues` reference in `auto-route.json` and `artifact_manifest.json`.

## Chain Walkthrough Example

A `map-efficient` route, condensed (real output trimmed to the fields that matter):

```bash
$ python3 .map/scripts/map_step_runner.py route_task "add retry to the sync job"
{"status": "success", "selected_route": "map-efficient", "chain_status": "in_progress", ...}

$ python3 .map/scripts/map_step_runner.py auto_decide_holds
{"status": "ok", "auto_approved": [{"id": "hold-1", "kind": "plan_approval", ...}], "hard_stops": []}

# -- drive $map-efficient unmodified, in full, per its own SKILL.md --

$ python3 .map/scripts/map_step_runner.py auto_decide_holds
{"status": "ok", "auto_approved": [], "hard_stops": []}

$ python3 .map/scripts/map_step_runner.py record_auto_phase "map-efficient" "completed" \
  --evidence-refs "hold-1" --reason "all subtasks closed, make check green"
{"status": "success", "chain_status": "in_progress", "phase": "map-efficient", "attempt": 1, ...}

# -- map-efficient is not the last phase of this route: the chain stays
#    in_progress and continues to map-check, then map-review, each following the
#    same poll -> drive -> poll -> record loop. Only map-review completing closes
#    the route (chain_status: "completed") --
```

The run ends there: a committed feature branch, `phases[]` in `auto-route.json` holding one entry per phase attempt, and no PR/merge/CI step of any kind.

## Failure-Mode Table

| Failure mode | Trigger | Response |
|---|---|---|
| Hard-stop hold | `dangerous_action` or `safety_guardrail` hold pending (at route time or discovered mid-phase) | STOP the autopilot; surface the hold's reason; wait for an explicit human decision; resume via `$map-resume` once it is decided. Never auto-approved by any `$map-auto` code path (INV-2). |
| Repeated phase failure (HC-2) | A third `record_auto_phase` call for the SAME phase name | Refused outright -- no entry appended; the chain is marked capped (`chain_status: "capped"`, with `stop_reason` in `auto-route.json`) while preserving `step_state.json`. Recover via `$map-resume`; a fresh `route_task` on the capped branch re-routes and preserves the prior route in `route_history[]`. |
| Time budget exhausted | Phase hits timeout (`record_auto_phase <phase> timed_out` or `TimeoutExpired`) | Closes `auto-route.json` with `chain_status: "timed_out"` and `stop_reason` while preserving `step_state.json`. Re-run `route_task` to route back through `$map-resume`. |
| `goal_mismatch` | `check_plan_resume` reports the branch already hosts a plan for a DIFFERENT goal | `route_task` refuses to route: `status: "blocked"`, `chain_status: "blocked"`, `block_reason` names the mismatch. The prior spec/task_plan/blueprint artifacts are left untouched -- resolving the mismatch (archive, rename, or confirm intent) is the operator's call. |
| In-progress re-route | `route_task` called while the branch's `auto-route.json` already has `chain_status: "in_progress"` | The runner returns `refused` and a recovery command. It leaves the running chain unchanged. |
| `blueprint_unavailable` | `step_state.json` exists but `blueprint.json`'s subtask-id universe can't be read | Routes to `map-resume` rather than guessing "complete" -- recorded as `evidence: [{"signal": "step_state.json", "value": "blueprint_unavailable", ...}]`. |
| Environment / harness failure | Missing CLI tool, broken credentials/proxy, corrupt fixture, or `.map/scripts/` defect during an unattended run | Call `report_environment_issue` with one of the 4 structured categories and a short single-line summary (never pass secrets, env dumps, or multiline file contents). Continue only with unaffected work or stop and record the phase outcome via `record_auto_phase`, which links `.map/<branch>/environment-issues.json`. |

## Recovery Procedures

- **Interrupted `map-fast` without a checkpoint.** Check that the previous run has stopped. Inspect `git status` and `git diff` and keep partial edits. The operator can then run the branch-specific `record_auto_phase map-fast aborted` command from `next_command` and invoke `$map-auto` again. Never abort a running session automatically.
- **Existing checkpoint.** Use `$map-resume` to recover from `step_state.json`.
- **New `route_task` from a terminal chain** -- `chain_status` values `aborted`, `blocked`, `completed`, `timed_out`, `capped`, and `recommended_only` may all be re-routed; only `in_progress` refuses. A re-route overwrites `auto-route.json` but preserves the superseded route in `route_history[]`, so a fresh `route_task "<task>"` call is the ONLY way to move a terminal chain forward -- never hand-edit `chain_status` in the artifact.

## Dry-run Usage

`route_task "<task>" --dry-run` is the whole dry-run surface (Decision 8) -- there is no separate preview command for holds or phases, because neither runs until a real (non-dry-run) `route_task` call marks the chain `in_progress`.

```bash
python3 .map/scripts/map_step_runner.py route_task "add retry to the sync job" --dry-run
```

- Sets `executed: false` and `chain_status: "recommended_only"` -- the run is a recommendation, not a commitment.
- Performs no filesystem writes beyond `.map/<branch>/auto-route.json` and its `auto_route` manifest stage entry -- no `record_workflow_fit`, no `create_approval_hold`, nothing else on disk changes (AC-3).
- A pending hard-stop hold still surfaces: `blocked_by[]` is populated and `chain_status` becomes `"blocked"` even under `--dry-run` -- "blocked" always outranks "recommended_only".
- Re-running `route_task` (with or without `--dry-run`) after a dry-run is always allowed -- `recommended_only` is not a terminal `chain_status`.

## Troubleshooting

- **Issue:** `record_auto_phase` reports `status: "error"`. **Fix:** No `auto-route.json` exists for this branch yet -- run `route_task` first.
- **Issue:** Need to inspect the ledger without another CLI call. **Fix:** Read `.map/<branch>/auto-route.json` directly (read-only) -- `phases[]`, `chain_status`, `elapsed_seconds`, `stop_reason`/`abort_reason`/`block_reason`, and `route_history[]` are all plain fields; never hand-edit the file.
- **Issue:** A phase's own Monitor keeps rejecting past what looks like a real fix. **Fix:** That is the chained workflow's own retry/escalation, not `$map-auto`'s -- let it run its course; `$map-auto` only records the outcome once that workflow itself stops.
- **Issue:** `report_environment_issue` exits 1 with `unsafe_payload_rejected`. **Fix:** Remove secrets, tokens, `KEY=VALUE` env pairs, and multiline file dumps; pass only a short single-line symptom under `--summary`.
