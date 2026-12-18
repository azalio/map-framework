# /map-efficient Supporting Reference

This file holds low-frequency MAP Efficient details so `SKILL.md` stays focused on the active state-machine path.

## Features spanning repositories

For a subtask with `repository_checks`, work from the approved coordinator checkout. Run `python3 .map/scripts/map_step_runner.py feature_check <branch> <subtask_id>`. Use each declared checkout as the Actor worktree. Give its Monitor the repository key, working directory, and files listed under `repositories`. From the coordinator run `feature_check <branch> <subtask_id> --repository <key>` for each ready part. Fix failed checks in their checkout. When all local checks pass, run `feature_check <branch> <subtask_id> --joint` and close Monitor when the status is `complete` on the final revisions. Resume with the same status command to see which checks still need work.

## Script Routing (dispatcher reference)

Two CLI scripts back the workflow; calling the wrong one fails with `invalid choice`. Route by purpose, not by name prefix:

- **`python3 .map/scripts/map_orchestrator.py <cmd>`** — state-machine transitions and step-state writes:
  `get_next_step`, `peek_current_step`, `validate_step`, `initialize`, `set_plan_approved`, `set_execution_mode`, `set_tdd_mode`, `skip_step`, `set_subtasks`, `mark_contract_ready`, `resume_from_plan`, `resume_from_test_contract`, `check_circuit_breaker`, `set_waves`, `get_wave_step`, `validate_wave_step`, `advance_wave`, `resume_single_subtask`, `get_plan_progress`, `monitor_failed`, `wave_monitor_failed`, `defer_flaky_subtask`, `reopen_for_fixes`, `mark_workflow_complete`, `archive`, `mark_subtask_complete`, `record_subtask_result`, `backfill_subtask_ids`, `finalize_plan`, `request_repair`, `begin_repair`, `verify_repair`, `finish_repair`, `get_interruption_status`.

- **`python3 .map/scripts/map_step_runner.py <cmd>`** — pure analysis/persistence helpers (no state-machine side effect). The list below names ONLY commands that have a `func_name` dispatch branch in `map_step_runner.py` and are thus invocable from the shell; the module defines additional internal helpers (`save_artifact_manifest`, `save_learning_metrics`, `load_learning_metrics`, `load_blueprint`, `record_repeated_learning_violations`, `record_token_budget_decision`, …) that are used by other dispatch branches but cannot be called directly:
  - `detect_*` family: `detect_truncated_agent_output`, `detect_already_done`, `detect_cross_subtask_regression_risk`, `detect_actor_files_changed_mismatch`, `detect_symbol_blast_radius`
  - `build_*` family: `build_context_block`, `build_json_retry_prompt`, `build_acceptance_coverage_report`, `build_prior_stage_consumption_report`, `build_retry_quarantine`, `build_handoff_bundle`, `build_review_handoff`, `build_review_prompts`, `build_anti_repeat_constraint`
  - `save_*` / `load_*`: `save_research`, `load_research`, `load_artifact_manifest`
  - `refresh_*`: `refresh_blueprint_affected_files`
  - `validate_*` (non-state): `validate_blueprint_contract`, `validate_mutation_boundary`, `validate_retry_quarantine`, `validate_flaky_test_triage`, `validate_run_health_report`, `validate_checkpoint`, `validate_prior_stage_consumption`
  - `record_*` / run evidence collectors (artifacts, not state): `record_test_baseline`, `record_diagnostics_baseline`, `record_scope_baseline`, `record_subtask_baseline`, `record_token_event`, `record_learning_consumption`, `record_workflow_fit`, `record_plan_artifacts`, `record_test_contract_handoff`, `record_failure_signature`, `record_flaky_test_triage`, `run_flaky_test_triage`, `record-review-ordering` (note: this one is dispatched with a hyphen, not an underscore)
  - intra-run failure memory (#253): `record_failure_signature`, `build_anti_repeat_constraint`, `set_anti_repeat_subtask_status`, `collect_anti_repeat_learn_candidates`
  - artifact writers: `write_verification_summary`, `write_run_health_report`, `write_pr_draft`, `write_plan_review`, `write_stage_gate`, `write_learning_handoff`
  - `log_*`: `log_agent_failure`

Rule of thumb: anything that mutates `step_state.json` → orchestrator. Anything that reads the repo, writes a sidecar artifact, or returns a JSON verdict without touching `step_state.json` → step_runner. The two `record_subtask_result` (orchestrator) vs `record_test_baseline` (step_runner) cases are the most common confusion point — orchestrator advances the cursor, step_runner just persists a baseline file.

## Independent Serial Blocker Repair

If an unrelated blocker needs a separately approved repair while a serial
subtask has active work, preserve that work with the interruption protocol.
Do not use `set_subtasks`, `resume_single_subtask`, `resume_from_plan`, archive,
abandon, or hand-edit `step_state.json` to insert a repair. Those are not
lossless suspension APIs.

1. Stop parent Actor/Monitor activity and establish exclusive, quiescent
   ownership of the checkout. Concurrent waves and nested repairs are not
   supported. Define one independent blueprint subtask with exact
   `affected_files`, completed `dependencies`, and nonempty `repair_checks`
   command vectors (the real full gate, not a no-op or weakened check).
2. Run `python3 .map/scripts/map_orchestrator.py request_repair REPAIR_ID`.
   Present the exact returned contract/approval hold to the user. Record their
   decision with `python3 .map/scripts/map_step_runner.py decide_approval_hold
   HOLD_ID approved` only after explicit approval; do not self-approve.
3. Run `python3 .map/scripts/map_orchestrator.py begin_repair REPAIR_ID
   --approval-hold HOLD_ID`. Use the returned `operation_id`,
   `contract_digest`, and `private_checkout`. The parent checkout remains
   paused and untouched. Change the working directory to the private checkout
   for **all** repair commands and agent dispatches; an absolute file path alone
   does not redirect an agent's working directory.
4. Execute the private repair's normal RESEARCH → ACTOR → MONITOR workflow,
   including TDD steps if enabled. Commit the private Actor candidate and
   `record_subtask_result` with its `commit_sha` before closing Monitor. Monitor
   inspects that clean committed HEAD tree and emits a complete `valid:true`,
   `recommendation:"approve"`, `summary`, `issues` envelope with
   `operation_id`, `contract_digest`, and `candidate_tree` (from
   `git rev-parse HEAD^{tree}`). Close `validate_step 2.4` with that envelope
   and continue the normal private workflow to `WORKFLOW_COMPLETE`. A stale
   verdict or parent Monitor approval is not repair evidence.
5. Return to the parent checkout and run
   `python3 .map/scripts/map_orchestrator.py verify_repair OPERATION_ID
   --monitor-file PRIVATE_MONITOR_FILE`. Verification executes the approved
   gates against the private combined working snapshot plus repair and refuses
   drift or writes outside the approved paths.
6. Only after successful verification run
   `python3 .map/scripts/map_orchestrator.py finish_repair OPERATION_ID`.
   The resulting repair commit excludes the paused Actor's work. Resume the
   original subtask at its preserved phase and run its own Monitor; repair
   completion is not a fake pass for the parent.

On restart, query `get_interruption_status` before ordinary resume. Continue
only the reported repair operation; recognized partial finish is recovered
forward by repeating `finish_repair`. Unexpected Git/state/index/file changes
are blockers: stop and show the refusal, without reset, stash, rollback,
manual marker removal, or unfamiliar lock/temp-file deletion. This protocol
supports ordinary process restart, not sudden power-loss or concurrent writers.


### Flaky-test triage sidecar

When a test/check fails inconsistently, have MAP repeat the exact failing command
and record the evidence instead of weakening the test or treating a later pass as
a green gate:

```bash
python3 .map/scripts/map_step_runner.py run_flaky_test_triage \
  --check-id "pytest::test_name" \
  --runs 3 \
  --timeout 120 \
  -- python -m pytest tests/test_file.py::test_name
python3 .map/scripts/map_step_runner.py validate_flaky_test_triage
# Preferred close — the verdict-path route. Monitor emits valid:false plus
# disposition {kind: deferred_nondeterministic, check_id: ...}; close 2.4 with
# the same disposition piped through. The orchestrator routes to deferral ONLY
# when the sidecar + envelope back it (see "Verdict-path route" below).
printf '%s' "$MONITOR_JSON" | python3 .map/scripts/map_orchestrator.py \
  validate_step 2.4 --disposition deferred_nondeterministic \
  --check-id "pytest::test_name" --monitor-envelope -
```

`run_flaky_test_triage` executes argv with `shell=False`; shell syntax is not
interpreted. If a shell is intentionally required, pass it explicitly as argv,
for example `-- bash -lc 'python -m pytest tests/unit && echo done'`.

Manual evidence remains available when the repeated runs were already collected:

```bash
python3 .map/scripts/map_step_runner.py record_flaky_test_triage \
  "pytest::test_name" \
  '[{"run":1,"exit_code":1,"summary":"AssertionError"},{"run":2,"exit_code":0,"summary":"passed"}]' \
  --command "pytest tests/test_file.py::test_name" \
  --reason "Mixed pass/fail outcomes across repeated runs."
python3 .map/scripts/map_step_runner.py validate_flaky_test_triage
```

Mixed pass/fail evidence is classified as `deferred_nondeterministic` and
stored in `.map/<branch>/flaky_test_triage.json` plus the `flaky_test_triage`
manifest stage. This is an explicit recorded defer, not a pass: the artifact
sets `monitor_verdict_policy=not_valid_without_explicit_triage`, and Monitor
must still report the deferred evidence rather than returning a silent green.

**Verdict-path route (preferred).** The third Monitor outcome is wired into the
2.4 close itself: `validate_step 2.4 --disposition deferred_nondeterministic
--check-id <id> --monitor-envelope -`. The deferral is honored ONLY when (a)
the Monitor envelope is `valid:false` with a non-empty `failed_checks` and a
structured `disposition` matching the flags, and (b) the sidecar holds mixed
pass/fail evidence for that `check_id` — so a deterministic failure or a green
check can never be deferred. A deferred run returns `valid:false` +
`deferred:true` (non-green, exit 0, not a hard-stop); it records
`status=deferred_nondeterministic` plus evidence metadata in `step_state.json`
and advances without requeueing Actor. `recommendation` may be omitted or
`needs_investigation`; `revise`/`block` are rejected as contradictory.

**Lower-level command.** `defer_flaky_subtask "$SUBTASK_ID" --check-id <id>`
performs the same close+advance directly (used when there is no Monitor
envelope to verify, e.g. an operator deferral); the verdict-path route above
calls it internally after the envelope/anti-gaming checks.

If a command above ever returns `Unknown function`, grep `map_step_runner.py` for `func_name ==` to confirm the dispatch branch still exists; this list is the source of truth as of the PR that added it but the underlying dispatcher is the ground truth.

## Qualitative Convergence

Use this only when the plan/user/config explicitly opts a high-risk qualitative
gate into convergence. It is for `monitor` and `self_review`; never wrap
deterministic build/test/lint commands in this loop.

Each reviewer pass is recorded as append-only evidence in
`.map/<branch>/qualitative_convergence.json`:

```bash
python3 .map/scripts/map_step_runner.py record_qualitative_convergence \
  "monitor:${SUBTASK_ID}" \
  '{"pass_number":1,"reviewer":"monitor","clean":true,"critical_findings":[],"summary":"No critical findings against VC-1/VC-2","evidence":["src/app.py:42","pytest tests/test_app.py::test_contract"]}' \
  --scope monitor \
  --required-clean-passes 2 \
  --max-passes 4 \
  --risk-ref "concern_type=security"
```

Inspect `gate_status` after every call:

- `needs_more_passes`: run the next independent qualitative pass. Pass N>1 must
  specifically verify the prior pass's findings/regression risk, not rubber-stamp
  the same answer.
- `converged`: the tail streak reached K clean passes. This means "no critical
  findings in K consecutive qualitative passes", not "proven correct"; still run
  all deterministic gates.
- `max_passes_exceeded`: hard stop/escalate. Do not record the subtask as clean
  and do not weaken findings to force convergence.

Validation always re-derives `converged` and `consecutive_clean_passes` from the
pass log. A dirty pass resets the tail streak (`clean, dirty, clean` with K=2 is
not converged), `clean=true` with critical findings is invalid, and every pass —
including clean passes — must carry concrete evidence references.

## Wave Execution

### Execution strategy decision table

`select_execution_strategy` picks between the legacy sequential walker and the wave-loop on every run. The wave-loop engages **only when ALL THREE hold**; otherwise the legacy sequential walker (`get_next_step`) runs:

1. `execution.wave_mode` ∈ {`auto`, `on`}, **AND**
2. `worktree.isolation` ≠ `off`, **AND**
3. at least one color group has ≥2 members.

| `execution.wave_mode` | `worktree.isolation` | Color group ≥2? | Dispatcher selected |
|---|---|---|---|
| any | `off` (opt-out) | any | Legacy sequential walker (`get_next_step`) |
| `off` | any | any | Legacy sequential walker (`get_next_step`) |
| `auto` / `on` | `auto` / `required` | no (all groups size 1) | Legacy sequential walker (`get_next_step`) |
| `auto` / `on` | `auto` / `required` | yes | Wave-loop (`get_wave_step` / `validate_wave_step` / `advance_wave`) |

**Defaults (canonical MapConfig):** `execution.wave_mode=auto`,
`worktree.isolation=auto`, `execution.concurrent_dispatch=true`.
Parallel-ready plans select the wave-loop by default; concurrent dispatch is
selected only for an eligible current wave with ≥2 members. A width-1 current
wave remains sequential even if a later wave is parallel. Follow `get_wave_step`'s
`dispatch_mode`, not the defaults alone.

**Sequential off-ramps and degraded fallback:**
- `MAP_EFFICIENT_SEQUENTIAL_ONLY=1` forces the full legacy sequential path.
- `execution.wave_mode: off`, no parallel color groups, or `worktree.isolation: off`
  select the sequential walker. If disabling isolation, also set
  `execution.concurrent_dispatch: false`: concurrent dispatch with isolation off
  is a configuration contradiction (`DispatchGateError`), not a silent fallback.
- `execution.concurrent_dispatch: false` disables concurrent fan-out; an eligible
  isolated wave can still use the sequential worktree flow (Slice 5a).
- `resolve_worktree_isolation` checks git availability, worktree support, and a
  clean merge target. In `auto` mode a failed check returns `degraded:true` and
  `decision:sequential` with a warning: follow that sequential fallback, never
  dispatch concurrent Actors into the shared tree. In `required` mode the same
  failure aborts. Other structured worktree errors remain hard stops.

### Sequential walker

Use `get_next_step` only when `select_execution_strategy` selects the legacy sequential walker. Execute one phase at a time in `subtask_sequence` order. `dispatch_mode=sequential` alone does not switch cursors: an active wave retains `get_wave_step`, `validate_wave_step`, and `advance_wave`, dispatching one Actor at a time. If `degraded=true` and `isolation_active=false`, execute the wave sequentially without creating or merging worktrees and without `run_concurrent_wave`. Do not switch to the legacy cursor without an explicit supported cursor transition.

### Wave-loop

Use `get_wave_step`, `validate_wave_step`, and `advance_wave` when the wave-loop is active. Do not mix wave APIs with the sequential `get_next_step` cursor for the same wave unless the orchestrator response explicitly tells you to fall back.

When the wave-loop engages with `isolation_active`, create per-member worktrees,
then branch on `dispatch_mode`: `concurrent` uses `run_concurrent_wave` below;
`sequential` uses the Slice 5a flow (one Actor per turn). Both verify member
worktrees via `concurrency_ready` and accept atomically via `merge_wave_worktrees`.
See [Parallel waves](#worktree-isolation) for the sequential worktree protocol.

### Concurrent Actor dispatch — **Slice 5b** (`dispatch_mode == 'concurrent'`) — **default-ON, gate-controlled**

> **IMPORTANT — read before using this section.**
> Concurrent fan-out (`Task(actor)` calls in a single message) is **default-ON, gate-controlled**
> via `execution.concurrent_dispatch=true`. Act on this section **only** when
> `get_wave_step` returns `dispatch_mode == 'concurrent'`. With an explicit
> `execution.concurrent_dispatch: false`, isolated waves dispatch sequentially
> (Slice 5a), one Actor per turn. A sequential fallback is not concurrent fan-out.

**Runtime wiring:** when `get_wave_step` returns `dispatch_mode == 'concurrent'`,
call `run_concurrent_wave` (runner) for a group no wider than `max_actors`.
It rejects oversized groups before any merge or cleanup. Split the work before
creating worktrees: create and accept one batch, then create the next batch
from the preceding batch's post-merge HEAD. Never create all batches from the
same old base and merge them separately. Configure the cap before dispatch
(default 4, maximum 8). Each admitted batch merges atomically via
`merge_wave_worktrees`. Before creating worktrees or dispatching Actors for each
admitted batch, register its membership and base in the parent checkout:

```bash
python3 .map/scripts/map_step_runner.py begin_wave_group "$ST_A" "$ST_B"
```

Then create the batch worktrees and dispatch Actors. For each sub-batch,
emit all N `Task(actor)` calls in **one assistant message** — not one per turn:

```text
# CORRECT (dispatch_mode=='concurrent' only) — N Task calls in one message:
Task(
  subagent_type="actor",
  description="Implement ST-003",
  prompt="..."
)
Task(
  subagent_type="actor",
  description="Implement ST-004",
  prompt="..."
)
```

```text
# INCORRECT — one Task per turn (sequential, defeats the wave):
# Turn 1: Task(actor, ST-003)
# Turn 2: Task(actor, ST-004)   ← serial, not concurrent
```

**Self-audit before dispatch:** "I will emit {n} Task(actor) calls in one message for this wave." Confirm n matches the admitted batch size.

**`max_actors` cap:** Default 4, maximum 8 concurrent actors per wave. Groups larger than `max_actors` are pre-split into sequential batches of `max_actors` before dispatch; create later worktrees only after the preceding batch merged. Do not emit more than `max_actors` Task calls in a single message.

**Recovery on failure:** on actor failure, timeout or Monitor-reject, stop the sibling Actors and call `abort_wave_group`. It saves every candidate as a unique binary patch before safe rollback and removal. Redispatch only after successful cleanup; otherwise preserve candidates and report the recovery error. Retries are bounded by `max_wave_retries` (default 3); escalate on exhaustion. Never merge a successful subset (HC-4).

### Anti-patterns — Slice 5b concurrent dispatch only

If acceptance returns `needs_redispatch: false`, preserve candidates and report
the refusal; do not call `abort_wave_group` or redispatch.
Before aborting a group on actor failure, timeout or Monitor-reject, stop its Actors.
Every completed abort consumes one retry, including direct Actor/Monitor aborts.
Use its returned `attempts_remaining` and `needs_redispatch`; at exhaustion both
`begin_wave_group` and `run_concurrent_wave` refuse further attempts. Escalate
without clearing retry history. Successful acceptance clears that batch history. The runner saves unique binary patches
under `.map/<branch>/worktree_attempts/` for every candidate before removing any
worktree. Capture, rollback or cleanup failure stops recovery with
`needs_redispatch: false`; inspect the returned error and saved patch paths before
retrying. Do not discard candidates manually to bypass a preservation failure.
Merge disables Git autostash and never consumes user stashes. Rollback preserves
unstaged tracked runtime edits; staged runtime must be unstaged first. Active
user Git operations and external HEAD movement are refused without cleanup.

> These apply **only** under Slice 5b concurrent dispatch (`dispatch_mode == 'concurrent'`). In Slice 5a and the legacy sequential walker, one Task per turn **is** the correct behavior — the first three below are NOT anti-patterns there.

- **One Task per turn across N turns** — serial actor loop that happens to use wave state; does not achieve concurrency. (Slice 5b only — this is the expected, correct behavior in 5a.)
- **TodoWrite between actor dispatches** — a TodoWrite call between Task calls serializes the batch; emit all Task calls in one message. (Slice 5b only.)
- **Waiting for one actor result before dispatching the next** — correct for sequential dispatch (5a), wrong for concurrent waves (5b).
- **Mixing `get_next_step` and `get_wave_step` for the same wave** — corrupts the state-machine cursor. (Applies to both 5a and 5b.)

### Actor-boundary prompt template (worktree-isolated subtasks)

When a subtask runs in its own worktree, prefix the Actor prompt with:

```text
You are working inside the isolated worktree for {SUBTASK_ID}.
Worktree path: {WT_PATH}
Frozen base SHA: {BASE_SHA}

HARD CONSTRAINTS:
- Write ONLY inside {WT_PATH}. Never touch the main tree or sibling worktrees.
- Do not commit directly. Your output is merged by merge_subtask_worktree / merge_wave_worktrees.
- On completion, return JSON: {"subtask_id": "{SUBTASK_ID}", "files_changed": [...], "tests_run": [...], "validation_notes": "...", "blocker": null}
```

## Predictor Recovery

Invoke Predictor after repeated Monitor failures, medium/high-risk subtasks, or explicit `escalation_required=true`. Predictor output should guide the next Actor attempt, not replace Monitor validation.

## TDD Details

`--tdd` inserts TEST_WRITER and TEST_FAIL_GATE before ACTOR. Tests must fail for the right reason before implementation starts. For clean-session TDD handoff, prefer `/map-tdd ST-001` then `/map-task ST-001`.

## Impact review

After the last Monitor or wave, read `get_next_step`. For each pending review pass
the complete returned `impact` object, commit diffs and blueprint to the indicated
independent reader. Keep the delivery read-only. The parent saves the returned JSON
verbatim in the branch directory and submits it with the commands below.

1. For `PREDICTOR`, dispatch `predictor` to check external callers, status and
   reason consumers, public contracts, CRDs, RBAC and charts. Include the snapshot
   in its JSON. Run `python3 .map/scripts/map_orchestrator.py record_impact_verdict PREDICTOR --branch "$BRANCH" --verdict-file ".map/$BRANCH/predictor.json"`.
2. For `FINAL_VERIFICATION`, run the proof commands below and dispatch Step 3's
   `final-verifier` once. Require evidence for each junction, including unchanged
   readers. For a supplied impact snapshot run `python3 .map/scripts/map_orchestrator.py record_impact_verdict FINAL_VERIFICATION --branch "$BRANCH" --verdict-file ".map/$BRANCH/final_verification.json"` before `mark_workflow_complete`.
3. On `reopened`, read review_feedback.md and repeat Actor and Monitor for the
   selected subtask. On stale input fetch the new step and review again. Never
   treat an error, missing agent or a blocked change as success.

## Acceptance proof completion (MANDATORY)

For single, batch and wave execution, freeze owned AC proofs after independent TEST_WRITER/RED and before Actor. Use the exact spec IDs and the contract/revision protocol in `../map-plan/plan-reference.md#runner-witnessed-acceptance-proofs`. Never silently re-freeze Actor edits. `implementation_complete` is not accepted completion: when the orchestrator returns `FINAL_VERIFICATION`, finish intended code changes/commit, run `run_acceptance_proofs`, consume `evaluate_acceptance`, generate `write_verification_summary`, then call `mark_workflow_complete`. Existing gates still apply. Do not skip the proof attempt just because explicit completion can allow warn-first `unproven`; list those ACs honestly. Failed/stale or integrity/unresolved-execution errors block; new commits/local changes require fresh proofs.

## Final Verifier Retry Policy

If final-verifier returns REVISE, fix only the missing contract evidence or failing behavior and rerun verification. If the same class of failure repeats, check the circuit breaker before another loop.

## Examples

Standard:
```text
/map-efficient implement approved checkout plan
```

TDD:
```text
/map-efficient --tdd implement token refresh
```

Resume existing plan:
```text
/map-efficient continue current branch plan
```

## Per-subtask commit recipe (full version)

Triggered by Monitor's clean verdict. Stage named files only (no `git add .`),
commit with the subtask id in the subject, then record the result and validate.

```bash
git add <files from Monitor's files_changed>
git commit -m "ST-NNN: <one-line summary>"
SHA=$(git log -1 --format=%H)
python3 .map/scripts/map_orchestrator.py record_subtask_result \
  "$SUBTASK_ID" valid --files "$FILES_CSV" --summary "$ONE_LINE" \
  --commit-sha "$SHA"
RECOMMENDATION=$(jq -r '.recommendation // empty' <<< "$MONITOR_JSON")
python3 .map/scripts/map_orchestrator.py validate_step 2.4 \
  --recommendation "$RECOMMENDATION"
python3 .map/scripts/map_step_runner.py refresh_blueprint_affected_files \
  "$BRANCH" "$SUBTASK_ID"
```

When NOT to commit per-subtask:
- Subtask is part of a wave whose other subtasks haven't closed AND the work
  doesn't independently compile/pass tests — finish the wave first.
- The user explicitly asked for a single bundled commit.
- Pre-commit hooks would block on intermediate state that's only valid after
  the wave completes. Document the deferral in the subtask summary.

Never `--no-verify`. Never amend a published commit.

## Truncated agent response detection (full recipes)

### Monitor truncated-response gate (full)

Before reading `valid`/`recommendation`, confirm Monitor returned a complete
JSON envelope (`valid`, `summary`, `issues`). Pipe the captured response in
(the detector reads stdin):
`printf '%s' "$MONITOR_OUTPUT" | python3 .map/scripts/map_step_runner.py detect_truncated_agent_output --agent monitor`.
A bare call with nothing piped returns `status: "no_input"` (`truncated: false`)
— that means the response was not piped, not that it passed. If truncated, log via
`log_agent_failure --agent monitor --phase post-invoke --failure-label truncated --reasons '<reasons>'`
and re-invoke ONCE using the prompt from
`build_json_retry_prompt --agent monitor --errors '<reasons>'`; if still
malformed, stop with CLARIFICATION_NEEDED.

### Actor truncated-response gate (full)

Before invoking Monitor, validate Actor's response is JSON with required
keys (`files_changed`, `tests_run`):

```bash
printf '%s' "$ACTOR_OUTPUT" | python3 .map/scripts/map_step_runner.py \
    detect_truncated_agent_output --agent actor
```

> **Why JSON (not prose):** Actor and this detector share one contract
> (`AGENT_OUTPUT_SCHEMAS["actor"]`), exactly as Monitor does. The JSON is a
> *post-work manifest*, never a code container — the Actor writes and runs code
> via its tools FIRST, then summarizes. Keeping the four fields short (file
> paths, test commands, a notes string, a blocker) keeps truncation
> machine-checkable without diverting the agent into serialization or escaping
> code/diffs into JSON strings. The `<expected_output>` block in `SKILL.md`
> states this; do not relax the detector to accept prose.

If `truncated: true`:
1. Log via `log_agent_failure --agent actor --phase pre-monitor --failure-label truncated --reasons '<reasons>'`
   and re-invoke Actor ONCE using the prompt from
   `build_json_retry_prompt --agent actor --errors '<reasons>'`.
2. If still malformed, stop with CLARIFICATION_NEEDED.

**Files-changed mismatch check (MANDATORY):** After the JSON envelope is
confirmed intact, run:

```bash
FILES_DECLARED=$(printf '%s' "$ACTOR_OUTPUT" | jq -r '.files_changed | join(",")')
MISMATCH=$(detect_actor_files_changed_mismatch "$BRANCH" "$SUBTASK_ID" \
  --declared "$FILES_DECLARED")
echo "$MISMATCH"
STATUS_MISMATCH=$(printf '%s' "$MISMATCH" | jq -r '.status_mismatch')
```

- `status_mismatch == true` — Actor declared files it did not write (mid-edit
  truncation). Read `recovery_instruction` from the JSON and re-invoke the
  Actor to finish the `declared_not_written` files. Do NOT record the subtask
  until the mismatch clears.
- `status_mismatch == false` — no mismatch; proceed to Monitor.

## Intra-run failure memory (#253, full recipe)

Stops the Actor from re-walking the SAME dead end across retries of ONE subtask.
It complements — never replaces — the truncation gate (`log_agent_failure`,
FORMAT failures only) and CLEAN_RETRY (`retry_quarantine`, a one-shot reset).
Branch-scoped store: `.map/<branch>/anti_repeat.json` (manifest stage
`anti_repeat`).

On EVERY Monitor `valid=false` (and on a post-approval test failure treated as a
Monitor failure), after `monitor_failed`:

```bash
# 1. Record the substantive rejection. source ∈ {monitor_rejection,
#    test_failure, gate_failure}. Exit 0 always — this is a sensor, not a gate.
REC=$(python3 .map/scripts/map_step_runner.py record_failure_signature \
  "$MONITOR_FEEDBACK" "$SUBTASK_ID" --source monitor_rejection)
ARMED=$(printf '%s' "$REC" | jq -r '.armed')
ESCALATE=$(printf '%s' "$REC" | jq -r '.escalation_recommended')

# 2. If armed (same normalized failure >= 2x), prepend the hard constraint to
#    the TOP of the next Actor prompt. Pass --quarantine-active when CLEAN_RETRY
#    is set this iteration, or omit the block as below. RETRY_ISOLATION comes from monitor_failed.
if [ "$ARMED" = "true" ]; then
  if [ "$RETRY_ISOLATION" = "clean_retry_required" ]; then
    # Pass the validated quarantine and the compact diagnostic in SKILL.md.
    BLOCK=""
  else
    BLOCK=$(python3 .map/scripts/map_step_runner.py \
      build_anti_repeat_constraint "$SUBTASK_ID" | jq -r '.constraint')
  fi
fi
```

- **When the constraint arms**, Actor compares the failed changes available in the handoff or diff. Before editing, name a shared assumption and run a check that could disprove it. For example, two fixes might both refresh a target ref after a review stops. Compare the reviewed diff and policy across the two revisions. If only the ref moved and all admitted inputs match, investigate the interruption. If an admitted input changed, start a fresh review. Record the observation in the usual handoff. If the earlier changes or the decisive evidence are missing, say what is unknown.
  The `<intra_run_failure_memory>` block includes the failure sample. The check runs within the existing attempt.
- **Generic rejections never arm.** "tests still fail", "needs more work" carry
  no concrete anchor (file / symbol / exception / assertion); they are recorded
  with `low_specificity:true` and never produce a block, so a vague Monitor note
  cannot brick a subtask.
- **Bounded-effort escalation (#255).** At the 3rd identical failure the record
  sets `escalation_recommended:true`. The constraint armed at the 2nd failure
  was the single bounded recovery *act*; a 3rd identical rejection means it did
  not break the dead end, so STOP — do not retry, do not run the legacy retry-3
  Stuck-Recovery path for this identical loop. Emit ONE deterministic terminal
  outcome:

  ```bash
  if [ "$ESCALATE" = "true" ]; then
    OUT=$(python3 .map/scripts/map_step_runner.py \
      build_escalation_outcome "$SUBTASK_ID" repeated_failure)
    #  Pass --quarantine-active on a CLEAN_RETRY iteration: it returns
    #  status:"deferred" so the one-shot reset runs before any terminal stop.
    STATUS=$(printf '%s' "$OUT" | jq -r '.status')
    #  status:"escalated"-> surface OUT.blocker_summary + OUT.recommended_action
    #    to the user and STOP (outcome:"BLOCKED", .map/<branch>/escalation_*.md).
    #  status:"not_escalated" -> the LATEST failure was a NEW signature; the
    #    Actor moved off the dead end -> resume normal retries.
  fi
  ```

  The stop is re-derived from the store INSIDE `build_escalation_outcome`
  (latest-signature rule), so a spurious call cannot fabricate a terminal stop.
  When `monitor_failed` instead returns `status:"max_retries"`, run
  `build_escalation_outcome "$SUBTASK_ID" max_retries --retry-count <n>
  --max-retries <m>` for the same structured outcome with
  `outcome:"CLARIFICATION_NEEDED"`. The escalation is idempotent (re-running
  after `status:"escalated"` returns the prior outcome without rewriting it) and
  the subtask's anti-repeat status flips to `escalated`, so its armed signs still
  feed `/map-learn` candidates.
- **On a clean close**, if the subtask had armed signs, run
  `set_anti_repeat_subtask_status "$SUBTASK_ID" succeeded` so its signs are
  excluded from the /map-learn candidates `write_learning_handoff` collects
  (a subtask that eventually passed is positive evidence, not a rule to mine).
- **Thresholds** are env-tunable: `MAP_ANTI_REPEAT_ARM_THRESHOLD` (default 2),
  `MAP_ANTI_REPEAT_ESCALATE_THRESHOLD` (default 3).

## Symbol blast-radius gate

Per-subtask Monitor validates only the files the current subtask touched — it
is structurally blind to callers of a changed symbol that live in OTHER files
(other skills, workflows, or utilities). The canonical miss: a shared helper is
renamed or its signature changes, and every caller outside `affected_files`
breaks silently.

Before dispatching Monitor, run the blast-radius detector:

```bash
BLAST=$(python3 .map/scripts/map_step_runner.py \
  detect_symbol_blast_radius "$BRANCH" "$SUBTASK_ID")
echo "$BLAST"   # inspect changed_symbols / external_callers / reason
GATE=$(printf '%s' "$BLAST" | jq -r '.recommended_gate')
```

- `recommended_gate == "validate_callers"` — the subtask changed a
  module-level symbol referenced OUTSIDE its `affected_files`. You MUST:
  1. Append the `external_callers` list to the Monitor `<documents>` context.
  2. Require Monitor to validate the contract of EACH external caller (not
     just the current subtask's files).
  3. Do NOT accept a Monitor pass that ignores the external callers — this is
     the guard that catches a shared-symbol refactor breaking another workflow.
- `recommended_gate == "scoped"` — no external callers affected; proceed to
  Monitor dispatch without modification.

It is read-only and exits 0 always; callers branch on `recommended_gate`.

## Cross-subtask regression gate

Per-subtask Monitor validates only the current subtask's contract and the
files it touched — it is structurally blind to regressions this change induces
on *prior* subtasks' code. The canonical miss (run `new-road-quantum`): ST-009
edited `chunked_review_pipeline.py`, a file seven earlier subtasks shared, and
broke a stub-path test that only surfaced at the final full-suite gate, eight
subtasks later.

For isolated candidates, the post-Monitor test decision uses the current
regression result from `monitor_instruction`, or a rerun with both explicit
roots. Run the recommended suite in the candidate before acceptance; never
replace this decision with a parent-only result. For non-isolated execution
only, ask the deterministic detector whether a scoped run is safe:

```bash
RISK=$(python3 .map/scripts/map_step_runner.py \
  detect_cross_subtask_regression_risk "$BRANCH" "$SUBTASK_ID")
echo "$RISK"   # inspect shared_source_files / prior_owners / reason
GATE=$(printf '%s' "$RISK" | jq -r '.recommended_gate')
```

- `recommended_gate == "full_suite"` — the current diff overlaps a file a
  prior subtask owned, OR the diff couldn't be computed (git error, fail-safe).
  You MUST run the FULL test suite (never a `-k`-filtered subset) before
  commit / `record_subtask_result`. A scoped run cannot catch a cross-subtask
  regression and is exactly how this bug class reaches the final gate.
- `recommended_gate == "scoped"` — no overlap with prior subtasks; a targeted
  run is sufficient. (Overlap on test-only files stays `scoped` — a shared
  test edit can't regress another subtask's production code.)

It is read-only; advisory reports exit 0 and callers branch on `recommended_gate`.
Invalid explicit managed context exits 1 and blocks acceptance.

## Approval-hold preflight

Resolve any pending approval hold BEFORE Step 0's `resume_from_plan`
bootstraps execution state. A ready plan itself needs no approval —
`/map-plan` no longer opens a hold.

```bash
python3 .map/scripts/map_step_runner.py list_approval_holds --state pending
```

Each pending hold's `kind` decides the branch:

- **`plan_approval`** (left by an older `/map-plan`) — not a gate. Do not
  ask the operator; close it and continue into the pre-flight test baseline:
  ```bash
  python3 .map/scripts/map_step_runner.py decide_approval_hold \
    <hold-id> approved --note "plan_approval no longer gates execution"
  ```
- **`dangerous_action` / `safety_guardrail`** (hard stops,
  `HARD_STOP_HOLD_KINDS`) — never decide these from inside the preflight.
  Refuse to proceed: surface the hold's `reason` and `request_summary`, and
  stop. The operator resolves the underlying issue out of band and decides
  the hold via `decide_approval_hold` before retrying.

If the operator already decided a hold manually (CLI) before starting
`/map-efficient`, the preflight finds nothing pending and proceeds.

## Pre-flight test baseline

Snapshot pre-existing failures BEFORE any subtask executes so later
subtasks distinguish "I introduced this regression" from "this was
broken before plan started". Without baseline, repo-wide red doesn't
surface until final-verifier and the operator can't tell whether to
fix or defer.

```bash
python3 .map/scripts/map_step_runner.py record_test_baseline "$BRANCH"
```

It captures the test run internally and prints a single compact JSON report at
the end — read that JSON directly. Do NOT pipe it through `head`/`tail` (per the
repo bash guidelines); the output is one small object, not a stream, so
truncating it only hides fields.

Auto-detects from project markers:
- `Makefile` with `test:` target → `make test`
- `pyproject.toml` / `pytest.ini` → `pytest`
- `go.mod` → `go test ./...`
- `Cargo.toml` → `cargo test`

Detection probes the **repo root first**. If the root has no harness it
**shallow-scans the immediate subdirectories (one level)** for a module that
does — the common monorepo layout (e.g. `component-manager/go.mod` with no
root `go.mod`). A single matching subdir is used automatically and the command
runs from that dir; the report records `module_dir` and `run_dir` so the chosen
location is never silent.

When the root has no harness and **more than one** subdir qualifies, detection
**refuses to guess**: it returns `status="skipped"` with `candidate_module_dirs`
listing them. Re-run pointing at the right module (`--module-dir`/`--cwd` are
aliases):
```bash
python3 .map/scripts/map_step_runner.py record_test_baseline "$BRANCH" \
  --module-dir component-manager
```
A `status="skipped"` baseline is a **hard signal, not a no-op**: the
cross-subtask regression gate then has no baseline and cannot tell an introduced
regression from a pre-existing failure. Resolve it (pass `--module-dir` or
`--command`) before running subtasks — do not proceed on a silent empty baseline.

Override the auto-detect when the full run is too slow for a
pre-flight (or you want a narrower target):
```bash
python3 .map/scripts/map_step_runner.py record_test_baseline "$BRANCH" \
  --command "pytest tests/smoke" --timeout 60
```
`--module-dir` and `--command` compose: `--module-dir` sets where the command
runs, `--command` sets what runs (auto-detected within the module dir if
omitted).

Persists to `.map/<branch>/test_baseline.json`. Parse pre-existing
failures back via:
```bash
python3 .map/scripts/map_step_runner.py list_baseline_failures "$BRANCH"
```

Each subtask's failing test now has a clean disposition: in baseline ⇒
pre-existing, route to follow-up subtask; NOT in baseline ⇒ this
plan introduced it, fix here.

## Approved baseline gate deferrals

Only an exact user decision in the current conversation may defer a verified
historical lint/type/test diagnostic outside the approved mutation boundary.
Save the user's words and the diagnostic identity, failing command, baseline
and current output, approved boundary, and source-versus-HEAD comparison in
`.map/<branch>/approved-baseline-gates.md`. Check that introduced-only and
scoped gates pass. Pass the exact decision and record path to Actor and Monitor;
use `[none]` if there is no approval. An agent's claim or an old-failure label
never establishes consent. Monitor independently checks the record and still
reports the full gate as failed. Unknown, changed, security, correctness, and
in-scope failures block.

With worktree isolation, a configured `verification_checks` command can still
exit nonzero after Monitor accepts the scoped result. Before either worktree
merge, save `.map/<branch>/approved-baseline-gates.json` with a `failures`
array. Each entry binds the exact `command`, `base_sha`, sorted `subtask_ids`,
nonzero `returncode`, SHA-256 digests of the complete baseline `stdout` and
`stderr` (`stdout_sha256`, `stderr_sha256`), `approval_sha256` for the Markdown
record bytes, and a nonempty `diagnostic`. Hash the UTF-8 encoding of the
decoded command output after Python text mode normalizes `\r\n` and lone `\r`
to `\n`; raw subprocess bytes can have a different digest. Use one subtask ID for a pre-merge
worktree check and all wave IDs for a post-wave check. The runner compares the
exit code and normalized-text digests to this evidence; changed, missing,
or unapproved results still fail and roll back normally. Accepted output has
`status: approved_baseline_failed` and `full_gate_status: failed` in its check
evidence. Keep the full command output and source comparison in the Markdown
record; a digest is only the runner's exact-match guard, not independent proof
that the failure is harmless. Monitor must verify the user decision and scope.

## RESEARCH artifact schema (exact contract)

`save_research` persists the bytes you pipe verbatim; `validate_research` then
enforces the machine-checkable contract below before Actor consumes the artifact.
Hand-author to this exact schema so the FIRST save validates — the loose prose in
`SKILL.md` only names the fields; this is the authoritative shape and types.

Top-level object — strict JSON only (no markdown, no ``` code fences, ≤ 64 KiB):

| field | type | rule |
| --- | --- | --- |
| `status` | string | exactly one of `OK`, `PARTIAL_RESULTS`, `NO_RESULTS`, `SEARCH_FAILED` (upper-case enum — NOT free text like `"complete"`/`"high"`) |
| `confidence` | number | float in `[0, 1]` (NOT a word like `"high"`) |
| `search_stats` | object | exactly `files_scanned` (int ≥ 0), `total_matches_found` (int ≥ 0), `results_truncated` (bool) — these exact field names, not `files_examined`/`patterns_searched` |
| `relevant_locations` | array | ≤ 5 entries; each is `{path, lines, relevance}` |

Each `relevant_locations[]` entry:

| field | type | rule |
| --- | --- | --- |
| `path` | string | safe relative repo path (no absolute, `~`, `\`, or `..`); must exist unless the entry is marked absent (`"exists": false`, `"absent": true`, or `"status"` ∈ `absent`/`missing`/`new`/`not_found`) |
| `lines` | array | `[start, end]` — two positive ints, `start ≤ end`, span `end - start + 1 ≤ 200`, `end` within the file's line count (NOT a `"start-end"` string) |
| `relevance` | string | non-empty; explain why the range matters. Never inline `content`/`file_contents`/`raw_code` — cite paths and ranges only |

Copy-pasteable skeleton (a valid artifact — swap in your real values):

```json
{
  "status": "OK",
  "confidence": 0.8,
  "search_stats": {
    "files_scanned": 12,
    "total_matches_found": 4,
    "results_truncated": false
  },
  "relevant_locations": [
    {
      "path": "src/example/module.py",
      "lines": [10, 42],
      "relevance": "why this range matters to the current subtask"
    }
  ]
}
```

`validate_research` echoes this exact skeleton in its `skeleton` field on ANY
failure (invalid JSON, wrong types, or a missing artifact), so the first reject is
self-correcting: copy the `skeleton`, swap your values, re-save. Extra fields beyond
the contract (e.g. `executive_summary`, `search_method`) are allowed and ignored by
the validator; only the fields above are required and type-checked.

## Proactive blueprint refresh (recommended)

Merge a subtask's observed actual diff into its approved `affected_files`
BEFORE its RESEARCH starts, so decomposer's stale path/symbol guesses from
planning time don't hide real edits from research → Actor → Monitor.
The default is additive and must not shrink the approved mutation surface;
`--replace` is the explicit destructive mode for intentional contract rewrite.

```bash
python3 .map/scripts/map_step_runner.py refresh_blueprint_affected_files \
  "$BRANCH" "$SUBTASK_ID" --dry-run   # preview the proposed write
python3 .map/scripts/map_step_runner.py refresh_blueprint_affected_files \
  "$BRANCH" "$SUBTASK_ID"             # merge observed files into affected_files
```

When to call:
- At the start of every subtask's RESEARCH phase (covers planning-time
  path drift for THIS subtask).
- After a clean Monitor close (already documented in the per-subtask
  commit section above — covers reality lock for the just-completed
  subtask).

## Worktree isolation

Per-subtask git worktree isolation (#284) is **default-ON in auto mode**. Configure
`worktree.isolation: auto`, `required`, or `off` in `.map/config.yaml` (`worktree.max_deletions: N`
caps the bulk-deletion guard, 0 = off). When enabled, each subtask's Actor runs
in a dedicated throwaway git worktree (Claude: `.claude/worktrees/map/`;
Codex: the repo's `.git` common dir); the result is squash-merged back into the working
branch ONLY after the configured `verification_checks` pass IN the worktree
(pre-merge gate), and a rejected attempt is discarded so the working branch is
never touched. The step runner owns the lifecycle + every safety guard
(council-reviewed). Dispatch the Actor Task WITHOUT `isolation="worktree"` — the
runner owns isolation; the two mechanisms must never both be active.

**Before ACTOR — create the worktree (no-ops when disabled):**

```bash
WT_JSON=$(python3 .map/scripts/map_step_runner.py create_subtask_worktree "$SUBTASK_ID" --provider claude)
WT_STATUS=$(printf '%s' "$WT_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("status",""))')
WT_PATH=""
if [ "$WT_STATUS" = "success" ]; then
  WT_PATH=$(printf '%s' "$WT_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("worktree_path",""))')
fi
```

`status:"disabled"` (exit 0) → flag off, proceed normally. `status:"error"` →
STOP and surface the structured `kind`/`message` (`DIRTY_MAIN`, `PROTECTED_REF`,
`NESTED_WORKTREE`, `ACTIVE_GIT_OP`, `INVALID_SUBTASK_ID`, …); fix the cause, do
NOT silently fall back to the shared tree. When `WT_PATH` is non-empty, append to
the Actor task prompt: *"All edits and test runs for this subtask MUST happen
inside the git worktree at `$WT_PATH` — never edit the main checkout, and never
run git fetch/pull/push from the worktree."*

**Before MONITOR:** pass the returned `monitor_instruction` verbatim. It names
`metadata_root` (the parent), the Actor path, and absolute runner commands with
`--metadata-root` plus `--worktree`. `build_context_block` called after creation
also includes these commands. The two Actor gates read parent metadata but
inspect the registered candidate diff from its creation SHA. Run source/test
checks in that candidate. Never copy `.map/<branch>` into it or use an
unqualified parent-only gate. This applies to every sequential or parallel
wave member; missing context/registration blocks acceptance.

**Accept (after a clean Monitor + Evaluator pass)** — replaces the per-subtask
`git commit`:

```bash
python3 .map/scripts/map_step_runner.py merge_subtask_worktree "$SUBTASK_ID"
```

It commits the Actor's worktree work, runs `verification_checks` in the worktree
(pre-merge gate), then `git merge --squash` + one runner-authored commit (never
`--no-ff`; the squash commit IS this subtask's commit — pass its `merged_sha` to
`record_subtask_result --commit-sha`) and removes the worktree. Guard failures
return `status:"error"` with a `kind` and leave the working branch untouched:
`VERIFY_FAILED`, `MERGE_CONFLICT`, `BULK_DELETION`, `RUNTIME_STATE_IN_DIFF`,
`BASE_DIVERGED`, `SUBMODULE_CHANGED`, `WORKTREE_HEAD_MOVED` → discard + retry. A
`no_changes:true` success means the Actor edited the main checkout instead of the
worktree — surface it and do NOT record the subtask.

**Reject (Monitor `valid=false` / Evaluator fail)** — atomic discard before retry:

```bash
python3 .map/scripts/map_step_runner.py discard_subtask_worktree "$SUBTASK_ID" --save-patch
```

`--save-patch` keeps the rejected diff under `.map/<branch>/worktree_attempts/`.
The retry creates a fresh worktree off the current HEAD. Inspect state any time
with `worktree_isolation_status`.

### Parallel waves (≥2 worktree-isolated subtasks) — #284 Phase 2

When `get_wave_step` returns `mode:"parallel"` (a wave with ≥2 disjoint-file
subtasks) AND `isolation_active` is true, inspect `dispatch_mode` first. For
`concurrent`, use `run_concurrent_wave` as documented above. Only for
`sequential`, execute the **Slice 5a sequential worktree flow**:

1. **Create** a worktree per wave member: `create_subtask_worktree` for each.
2. **Dispatch Actors sequentially** — one per turn (`HC-3`), each pinned to its
   own `$WT_PATH`. Do NOT dispatch all in one message (that is Slice 5b).
3. **Verify** all member worktrees with `concurrency_ready` (ST-003) before merge.
4. **Accept atomically** via `merge_wave_worktrees` after every subtask passes
   Monitor (+ Evaluator) — never merge one at a time.

Do NOT merge them one at a time: every worktree was cut off the same HEAD, so
the first `merge_subtask_worktree` advances the working branch and the next trips
`BASE_DIVERGED`. Accept the whole wave atomically instead — only after EVERY
subtask in the wave has passed Monitor (+ Evaluator):

```bash
python3 .map/scripts/map_step_runner.py merge_wave_worktrees "$ST_A" "$ST_B" "$ST_C"
```

The coordinator (council-reviewed, conv `c29d6fa9`): derives the wave base from
the sidecar; refuses EXTERNAL HEAD movement but allows the sibling divergence each
in-wave squash-merge creates; runs each worktree's pre-merge `verification_checks`,
then squash-merges every accepted worktree by frozen SHA in sorted id order (one
runner commit per subtask), then runs the post-wave full gate **inside the same
transaction**. It is **all-or-nothing**: any textual conflict, commit failure, or
post-wave-gate failure rolls the WHOLE wave back to the base (`reset --merge` +
`clean -fd`, never `git merge --abort` — squash leaves no `MERGE_HEAD`) and leaves
every worktree intact for retry. If safe rollback fails, stop and recover before
retrying; the runner retains candidates. Pass each subtask's `merged_sha` from the result
to `record_subtask_result --commit-sha`. This **replaces** the separate Per-Wave
Gate when isolation is on — the post-wave gate runs inside `merge_wave_worktrees`.

Failure `kind`s (working branch untouched / rolled back to base, worktrees kept):
`WAVE_MERGE_CONFLICT` (with `attribution` naming the subtasks that touched each
conflicted file — fix `affected_files` or re-decompose), `WAVE_VERIFY_FAILED`
(post-wave gate red), `EXTERNAL_HEAD_MOVED` (a commit landed outside the wave —
run `rebase_wave_group <group_key>`: it recreates unstarted candidates off the new HEAD
and rebases committed candidates in place; it refuses with `CANDIDATE_HAS_WORK` if any
candidate has uncommitted edits, `HEAD_NOT_DESCENDANT` if history was rewritten, or
`CANDIDATE_REBASE_CONFLICT` (candidate left unchanged; re-run converges) — then use
`abort_wave_group`, which preserves patches), `WAVE_BASE_MISMATCH`, `DIRTY_TARGET`,
`MERGE_IN_PROGRESS`, plus the per-worktree preflight `kind`s (`VERIFY_FAILED`,
`BULK_DELETION`, … with `phase:"preflight"`). On any Monitor `valid=false` for a
single wave subtask, `discard_subtask_worktree` THAT subtask and retry it; call
`merge_wave_worktrees` only once the whole wave is green. The `overlaps` field is
advisory telemetry (actual changed-file intersections), not a gate.

## Stale Commit Attribution Recovery

If `last_subtask_commit_sha` resolves but `git diff` fails (for example, the
commit is unavailable after history rewriting), preserve the fail-closed `status="error"`:
unknown committed changes are not an empty diff.

1. Stop and preserve the checkpoint and Actor work. Query `get_interruption_status`
   first; a non-idle result requires its reported recovery. Do not hand-edit
   `step_state.json`, reinitialize with `resume_single_subtask`/`resume_from_plan`,
   or re-snapshot scope/subtask baselines: these can erase attribution or hide
   Actor changes. `record_scope_baseline` cannot repair a failed diff.
2. A valid exact-subtask repair-adjusted tree takes priority over the stored
   commit SHA. Do not override the base with `HEAD` or an explicit validator
   base. If an entry is recorded but its tree object is missing/invalid, stop
   and ask the operator; re-recording a commit cannot repair it.
   If no exact-subtask adjusted-base entry is recorded, proceed to step 3.
3. Only for an ordinary commit baseline, use repository evidence to identify its
   verified rewritten counterpart and prove the boundary includes all current Actor changes.
   Use the orchestrator's `record_subtask_result` with explicit `--commit-sha`
   to re-record the same genuine completed result ID, status, files, and summary;
   do not fabricate a result or record current `HEAD` merely to move the baseline.
   If this is the current subtask's already-recorded commit, its rewritten parent
   must still bound all of that subtask's work: automatic resolution uses that parent.
   The writer replaces the result; this is not a lossless recipe for arbitrary filename lists or enriched result records.
4. Rerun `validate_mutation_boundary` for the current subtask without a base
   override, inspect its result, then rerun the current subtask's Monitor before
   normal closeout. Do not refresh `affected_files` just to conceal a violation.

If the counterpart or full Actor boundary cannot be proven, stop and ask the
operator: existing APIs provide no general lossless rebase-attribution migration.


## Troubleshooting

- Blueprint validation fails: fix the decomposer output before Actor starts.
- `step_state.json` disagrees with artifacts: use orchestrator commands, not manual state edits.
- Monitor loops: preserve each failure in `code-review-N.md`, then invoke Predictor when escalation rules apply.
- Final closeout lacks `run_health_report.json`: rerun the closeout command with explicit `RUN_HEALTH_STATUS`.


## Measuring a speedup

Choose the workload and the expected result at the consumer before measuring. Alternate the baseline and candidate on identical inputs under the same conditions. Record each duration in milliseconds, the observed result (or a digest of its canonical bytes), and the number of operation errors. A reduced request count can explain a speedup.

Actor returns this object as `benchmark` in its normal handoff when the task claims a speedup. The example uses a quantity read by the consumer.

```json
{"expected": 17,
 "baseline": {"workload": "read order 42", "samples": [
   {"elapsed_ms": 90, "result": 17, "errors": 0}, {"elapsed_ms": 92, "result": 17, "errors": 0}]},
 "candidate": {"workload": "read order 42", "samples": [
   {"elapsed_ms": 60, "result": 17, "errors": 0}, {"elapsed_ms": 59, "result": 17, "errors": 0}]}}
```

At Actor close, pass that object to the parent orchestrator on stdin. For a speedup claim with missing measurements, pass `{}`. Use the command for the active execution mode.

```bash
printf '%s' "$ACTOR_OUTPUT" | jq '.benchmark // {}' | python3 .map/scripts/map_orchestrator.py validate_step 2.3 --benchmark
printf '%s' "$ACTOR_OUTPUT" | jq '.benchmark // {}' | python3 .map/scripts/map_orchestrator.py validate_wave_step "$SUBTASK_ID" 2.3 --benchmark
```

Forward the returned `benchmark` to Monitor. Check that the workload, expected result and observations match the project benchmark. At step 2.4 the orchestrator confirms a speedup when both versions return the expected result without errors and every candidate sample is faster than every baseline sample. The report retains the original measurements on a mismatch, a stale attempt or overlapping times. Step 2.4 stays open until the speedup is confirmed. Other Monitor checks still apply.

## Environment Issue Reporting

When an autonomous phase or Actor subtask hits an environment or harness failure outside product code, record it before retrying or stopping:

```bash
python3 .map/scripts/map_step_runner.py report_environment_issue \
  --category "<missing_tool|broken_credential_or_network|missing_or_corrupt_input|harness_tool_defect>" \
  --component "<tool or component>" \
  --summary "<short single-line symptom without secrets>" \
  --phase "<phase>" --subtask-id "$SUBTASK_ID"
```

- **Secret and dump protection:** Never pass API keys, Bearer/OAuth tokens, PEM blocks, `KEY=VALUE` environment dumps, or raw multiline file contents. The runner rejects unsafe payloads before touching `.map/<branch>/environment-issues.json`.
- **Deduplication and non-blocking confirmation:** Repeated reports with the same `(category, component, normalized_summary)` increment `count` in `.map/<branch>/environment-issues.json`. Every call returns the same fixed non-blocking confirmation stating that no interactive operator reply will arrive during this unattended run.
- **Health report integration:** `write_run_health_report` summarizes `.map/<branch>/environment-issues.json` under `resiliency_signals.environment_issues`, and `record_auto_phase` attaches a compact `environment_issues` reference when the autopilot chain stops.
