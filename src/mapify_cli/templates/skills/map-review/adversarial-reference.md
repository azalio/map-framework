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

## Step B.adversarial.0: Build adversarial review prompts

```bash
BRANCH=$(python3 .map/scripts/map_utils.py branch)
BRANCH_DIR=".map/$BRANCH"
QUICK_ARG=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("--quick" if "edge_case" not in d["scheduled_reviewers"] else "")' "$BRANCH_DIR/review-mode.json") || exit 1

ADV_PROMPTS_JSON=$(python3 .map/scripts/map_step_runner.py build_adversarial_review_prompts $QUICK_ARG ${SHARD:+--shard "$SHARD"})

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
```

## Step B.adversarial.1: Launch all five in parallel (fan-out)

```text
# Launch all five reviewers in parallel — they are fully independent
# with no shared context. Wait for all to complete before aggregation.

Task(subagent_type="review-reader", description=BLIND_DESC, prompt=BLIND_PROMPT)
# Save output as BLIND_OUTPUT
Task(subagent_type="review-reader", description=EDGE_DESC, prompt=EDGE_PROMPT)
# Save output as EDGE_OUTPUT  (skip if --quick)
Task(subagent_type="review-reader", description=ACCEPTANCE_DESC, prompt=ACCEPTANCE_PROMPT)
# Save output as ACCEPTANCE_OUTPUT
Task(subagent_type="review-reader", description=USER_EXPERIENCE_DESC, prompt=USER_EXPERIENCE_PROMPT)
# Save output as USER_EXPERIENCE_OUTPUT
Task(subagent_type="review-reader", description=MAINTAINER_DESC, prompt=MAINTAINER_PROMPT)
# Save output as MAINTAINER_OUTPUT
```

## Step B.adversarial.2: Validate reviewer outputs

First apply Step A.2a's `serve_review_context` loop to every response, using the
original role key (`blind`, `edge_case`, `acceptance`, `user_experience` or
`maintainer`) and continuing the same agent. Context requests are intermediate;
never aggregate them or count them as malformed final responses. This also applies
to retries and both independent `--compare-orderings` collections.

Only after `status: not_context_request`, require valid JSON matching the adversarial finding schema, opening with `paraphrase={change,existing_system}` (2-5 sentences, at most 1200 characters each). Check each one with `detect_truncated_agent_output --agent <role>` (hunters included: `--agent blind|edge_case|acceptance`). If any final reviewer output is truncated, invalid JSON or lacks a valid paraphrase:
- Log the failure
- Re-invoke that specific reviewer ONCE with the same prompt plus `build_json_retry_prompt --agent <role> --errors '<reasons>'`
- If still invalid, record the reviewer as `parse_error` and continue with remaining reviewers (the aggregator also marks a reviewer without a valid paraphrase as `parse_error`)

Before presenting findings, compare each reviewer's paraphrase with the PR/task intent; a misread is a `paraphrase_mismatch` objection on that reviewer's findings (review-reference.md § Reviewer paraphrase check).

## Step B.adversarial.3: Aggregate findings

Write each reviewer's raw JSON output to a temp file, then aggregate:

```bash
BRANCH=$(python3 .map/scripts/map_utils.py branch)
BRANCH_DIR=".map/$BRANCH"
RUN_MODE="$BRANCH_DIR/review-mode.json"
QUICK_FLAG=$(python3 -c 'import json,sys; print("true" if "edge_case" not in json.load(open(sys.argv[1]))["scheduled_reviewers"] else "false")' "$RUN_MODE") || exit 1
# In compare-orderings set ORDERING_LABEL=default or reverse in this call.
if [ -n "${ORDERING_LABEL:-}" ]; then BRANCH_DIR="$BRANCH_DIR/review-collections/$ORDERING_LABEL"; fi
mkdir -p "$BRANCH_DIR"
cat > "$BRANCH_DIR/adversarial-blind.json" <<'BLIND_EOF'
<paste the Blind JSON envelope verbatim>
BLIND_EOF
cat > "$BRANCH_DIR/adversarial-acceptance.json" <<'ACCEPTANCE_EOF'
<paste the Acceptance JSON envelope verbatim>
ACCEPTANCE_EOF
cat > "$BRANCH_DIR/adversarial-user-experience.json" <<'USER_EOF'
<paste the User Experience JSON envelope verbatim>
USER_EOF
cat > "$BRANCH_DIR/adversarial-maintainer.json" <<'MAINTAINER_EOF'
<paste the Maintainer JSON envelope verbatim>
MAINTAINER_EOF
rm -f "$BRANCH_DIR/adversarial-edge.json"
ADV_ARGS=(--blind "$BRANCH_DIR/adversarial-blind.json" --acceptance "$BRANCH_DIR/adversarial-acceptance.json"
  --user-experience "$BRANCH_DIR/adversarial-user-experience.json" --maintainer "$BRANCH_DIR/adversarial-maintainer.json")
if [ "$QUICK_FLAG" != "true" ]; then
  cat > "$BRANCH_DIR/adversarial-edge.json" <<'EDGE_EOF'
<paste the Edge Case JSON envelope verbatim>
EDGE_EOF
  ADV_ARGS+=(--edge-case "$BRANCH_DIR/adversarial-edge.json")
fi
REVIEW_ROUND_ID="${REVIEW_ROUND_ID:-$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["round_id"])' "$RUN_MODE")}"
set -o pipefail
python3 .map/scripts/map_step_runner.py aggregate_adversarial_findings \
  "${ADV_ARGS[@]}" | python3 .map/scripts/map_step_runner.py capture_review_output \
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
Do NOT run the normal Monitor/Predictor/Evaluator fan-out or the 4-section walkthrough.

## Examples

See [review-reference.md](review-reference.md#examples) for adversarial examples.

## Troubleshooting

### Reviewer returns invalid JSON

Re-invoke that specific reviewer ONCE. If still invalid, record `parse_error` and continue — two valid reviewers are better than zero.

### All reviewers fail

Stop with CLARIFICATION_NEEDED. The diff may be too large or the context too complex for adversarial review.

### Edge Case Hunter runs out of context

Edge Case Hunter has repo read access. If the repo is very large, limit its scope by pre-computing an impact graph of files importing/imported-by the changes plus relevant tests. Defer full implementation to v2.
