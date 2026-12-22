# Adversarial Review Reference

Detailed workflow for `map-review --adversarial`. See [SKILL.md](SKILL.md) for context and integration points.

## Overview

Five reviewers run in parallel, each with only its permitted inputs:

| Reviewer | Context | Finds |
|----------|---------|-------|
| **Blind Hunter** | diff only | Typos, dead code, logic errors visible in isolation |
| **Edge Case Hunter** | diff + repo read access | Null handling, boundary conditions, error paths, codebase consistency |
| **Acceptance Auditor** | diff + spec + plan + artifacts | Missed requirements, spec violations, AC gaps, extra/unplanned work |
| **User (`user_experience`)** | diff + repo read access | Regressions in the already-shipped path: extra mandatory steps, confusable flags, an explicit value silently overridden |
| **Maintainer (`maintainer`)** | diff + repo read access | Comment promises contradicted by the change, branch-scoped litter in comments, implementation leaking into user-facing text, undiagnosable errors, copy-paste, split sources of truth, version predicates by number, embedded foreign-language code, settings carried through layers that only pass them on, names that promise more than the body does, mechanisms named after their first application, files placed against the local convention |

With `--quick`: skip Edge Case Hunter (Blind + Acceptance + both roles).

The two role reviewers answer to the five-part output contract (`problem`,
`current_code`, remediation (`proposed_code` OR complete `design_change`),
`why_better`, `cost`). Architectural remediation names the invariant, current
and proposed owners, affected sites, migration and validation scenario; no ready
patch is required. Do not downgrade ownership defects to file moves. A finding that cannot
fill all five appears in `contract_incomplete` and stays in `ledger_findings`.
It is not counted as a proved defect; IMPORTANT/CRITICAL incompleteness still
requires escalation and prevents PROCEED.
Follow [Native collection](review-reference.md#native-collection). In other harnesses, use the active harness’s equivalent of `spawn_agent` and `followup_task`.

Before each Codex dispatch, including retries, both orderings and every shard,
require a source-free start without inherited conversation, automatic project
context or repository access. Require trusted host observations for this reader
throughout delivery. The current integration lacks that channel and is unsupported.
Stop before launch and report INCOMPLETE. Never switch to generic native.

## Step B.adversarial.0: Build adversarial review prompts

```bash
BRANCH=$(python3 .map/scripts/map_utils.py branch)
BRANCH_DIR=".map/$BRANCH"
REVIEWERS=$(python3 -c 'import json,sys; print(",".join(json.load(open(sys.argv[1]))["scheduled_reviewers"]))' "$BRANCH_DIR/review-mode.json") || exit 1
ADV_PROMPTS_JSON=$(python3 .map/scripts/map_step_runner.py build_adversarial_review_prompts --reviewers "$REVIEWERS" ${SHARD:+--shard "$SHARD"}) || exit 1

BLIND_PROMPT=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("blind",{}).get("prompt",""))')
BLIND_DESC=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("blind",{}).get("description",""))')

EDGE_PROMPT=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("edge_case",{}).get("prompt",""))')
EDGE_DESC=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("edge_case",{}).get("description",""))')

ACCEPTANCE_PROMPT=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("acceptance",{}).get("prompt",""))')
ACCEPTANCE_DESC=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("acceptance",{}).get("description",""))')

USER_EXPERIENCE_PROMPT=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("user_experience",{}).get("prompt",""))')
USER_EXPERIENCE_DESC=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("user_experience",{}).get("description",""))')

MAINTAINER_PROMPT=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("maintainer",{}).get("prompt",""))')
MAINTAINER_DESC=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("prompts",{}).get("maintainer",{}).get("description",""))')
SECURITY_PROMPT=$(printf '%s' "$ADV_PROMPTS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("prompts",{}).get("security",{}).get("prompt",""))')
```

## Step B.adversarial.1: Launch the admitted reviewers

```text
# Dispatch only scheduled roles.
# <n> increments on every dispatch in the run.

spawn_agent(agent_type="review-reader", fork_turns="none", task_name="map_review_blind_<n>", message=BLIND_PROMPT)
spawn_agent(agent_type="review-reader", fork_turns="none", task_name="map_review_edge_case_<n>", message=EDGE_PROMPT)  # when scheduled
spawn_agent(agent_type="review-reader", fork_turns="none", task_name="map_review_acceptance_<n>", message=ACCEPTANCE_PROMPT)
spawn_agent(agent_type="review-reader", fork_turns="none", task_name="map_review_user_experience_<n>", message=USER_EXPERIENCE_PROMPT)
spawn_agent(agent_type="review-reader", fork_turns="none", task_name="map_review_maintainer_<n>", message=MAINTAINER_PROMPT)
If security is in admitted roster: spawn_agent(agent_type="review-reader", fork_turns="none", task_name="map_review_security_<n>", message=SECURITY_PROMPT)
```

Codex dispatch rules:

- `<n>` increments on every dispatch in the run (including the Step A.2b truncation retry, the Step B.adversarial.2 re-invoke, and the second `--compare-orderings` collection), so every call gets a unique `task_name`.
- Send only the source-free protocol. Run `bind_review_context` on each returned agent ID, including security. Require `isolation.status` equal to `verified` before any Codex followup. Keep project evidence in runner-served chunks.
- Wait for all dispatched reviewers and map each final JSON back to `BLIND_OUTPUT`, `EDGE_OUTPUT`, `ACCEPTANCE_OUTPUT`, `USER_EXPERIENCE_OUTPUT`, and `MAINTAINER_OUTPUT`.
- If concurrency is unavailable, make the same calls sequentially.
- Never replace independent review with parent-session personas.
- Codex uses `review-reader` for every role. Keep shell access disabled.

## Step B.adversarial.2: Validate reviewer outputs

First apply Step A.2a's `serve_review_context` loop to every response, using the
original role key (`blind`, `edge_case`, `acceptance`, `user_experience` or
`maintainer`, or `security` when scheduled) and continuing the same agent. Context requests are intermediate.
Never aggregate them or count them as malformed final responses. This also applies
to retries and both independent `--compare-orderings` collections.

Only after `status: not_context_request`, require valid JSON matching the adversarial finding schema, opening with `paraphrase={change,existing_system}` (2-5 sentences, at most 1200 characters each). Check each one with `detect_truncated_agent_output --agent <role>` (hunters included: `--agent blind|edge_case|acceptance`). If any final reviewer output is truncated, invalid JSON or lacks a valid paraphrase:
- Log the failure
- Re-invoke that specific reviewer ONCE using `build_json_retry_prompt` for schema guidance. In Codex repeat the launch gate with a fresh source-free reader, run `bind_review_context` and verify before redelivery from zero. Send only generic schema guidance after verification. Never append raw errors, prior replies or source. In generic native use the original prompt plus retry instructions.
- If still invalid, record the reviewer as `parse_error` and continue with remaining reviewers (the aggregator also marks a reviewer without a valid paraphrase as `parse_error`)

Before presenting findings, compare each reviewer's paraphrase with the PR/task intent; a misread is a `paraphrase_mismatch` objection on that reviewer's findings (review-reference.md § Reviewer paraphrase check).

## Step B.adversarial.3: Aggregate findings

Capture each validated report with `capture_review_output --reviewer <role>` before aggregation. Keep the same round, ordering and shard. Use `--from-captures` to read only the reports that match the roster and their recorded hashes. The aggregate marks missing scheduled roles as `not_run` and keeps the other readers’ findings.

```bash
BRANCH=$(python3 .map/scripts/map_utils.py branch) || exit 1
REVIEW_ROUND_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["round_id"])' ".map/$BRANCH/review-mode.json") || exit 1
set -o pipefail
python3 .map/scripts/map_step_runner.py aggregate_adversarial_findings \
  --from-captures "$REVIEW_ROUND_ID" --ordering "${ORDERING_LABEL:-}" ${SHARD:+--shard "$SHARD"} | \
  python3 .map/scripts/map_step_runner.py capture_review_output \
  --reviewer adversarial --round-id "$REVIEW_ROUND_ID" --ordering "${ORDERING_LABEL:-}" ${SHARD:+--shard "$SHARD"} || exit 1
```

## Step B.adversarial.4: Present unified adversarial report

Parse the aggregated JSON and present the report in this structure:

```
# Adversarial Review Report

## Summary
- Total findings: N (C CRITICAL, I IMPORTANT, M MINOR)
- Corroborated (found by 2+ reviewers): K — highest confidence
- Per-reviewer: Blind: B, Edge Case: E, Acceptance: A, User: U, Maintainer: M
- All-clear: [reviewers who reported all_clear=true]
- Dropped for an incomplete output contract: [contract_incomplete entries]

## CRITICAL
[per finding: severity, category, file:line, failure_mode, evidence, reported_by, corroborated flag]

## IMPORTANT
[per finding: same structure]

## MINOR
[per finding: same structure]

## Cross-Reviewer Convergence
[Highlight what multiple reviewers independently found — these are highest-confidence issues]

## Reviewer All-Clear Statements
[Per reviewer who said all_clear: what they checked and why it's clean]
```

When `--show-raw-findings` is set, also show the raw per-reviewer JSON files.

## Step B.adversarial.5: Feed the verdict ledger

This phase does not assign a verdict. The capture block persists the complete
`adversarial_aggregate.v1` report, including `ledger_findings`, `reviewer_status`
and `parse_errors`. Closeout reads the current roster from `review-mode.json`;
`write_review_verdict_ledger --current-run` then computes
`PROCEED`/`REVISE`/`BLOCK` from the decision table in
[review-reference.md § Verdict Ledger](review-reference.md#verdict-ledger).
Corroboration raises confidence in the report; it does not change the verdict.

## Step B.adversarial.6: Skip to Final Verdict

After presenting the adversarial report, skip the normal 4-section interactive walkthrough and go directly to Final Verdict → Handoff Artifacts.

## Flow summary for adversarial

When `ADVERSARIAL_FLAG=true`, the workflow is:
Phase A (all steps) → Phase B: Adversarial Review → Final Verdict → Handoff Artifacts.
Do NOT run the normal Monitor/Predictor/role fan-out or the 4-section walkthrough.

## Examples

See [review-reference.md](review-reference.md#examples) for adversarial examples.

## Troubleshooting

### Reviewer returns invalid JSON

Re-invoke that specific reviewer ONCE. If still invalid, record `parse_error` and continue — two valid reviewers are better than zero.

### All reviewers fail

Stop with CLARIFICATION_NEEDED. The diff may be too large or the context too complex for adversarial review.

### Edge Case Hunter runs out of context

Edge Case Hunter has repo read access. If the repo is very large, limit its scope by pre-computing an impact graph of files importing/imported-by the changes plus relevant tests. Defer full implementation to v2.
