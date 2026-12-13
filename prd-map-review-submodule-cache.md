---
title: Safe snapshot caching for MAP reviews in repositories with submodules
status: draft
created: 2026-12-09
updated: 2026-12-09
target_repository: https://github.com/azalio/map-framework
upstream_baseline: cdf8eed534e8880b6f69ffec27af32ed3193fb14
---

# PRD: Safe snapshot caching for repositories with submodules

## 1. Purpose and scope

Allow MAP operators to review large repositories containing Git submodules without repeatedly paying for a full repository snapshot during context delivery. Cached observations must retain the freshness and policy guarantees required for trustworthy review evidence.

This document defines an upstream MAP Framework change. It does not authorize edits to Qanola application code or the installed MAP runtime. It is independently implementable alongside the [acknowledgment PRD](prd-map-review-yielded-context-acknowledgments.md) and [timeout PRD](prd-map-review-progress-aware-timeouts.md).

The target users are developers running MAP reviews and maintainers investigating slow or incomplete reviews. Their job is to obtain a complete review of the admitted changes without exchanging evidence integrity for speed. Consumer personas and UI journeys are omitted because this is an internal CLI capability.

## 2. Problem and verified evidence

During a review of `feat/QAN-1900_app-walkthrough` at Qanola commit `7d321dcc0c995e15ad7f336917c10d1c0cd53a83`, the repository contained 26 submodule index entries. The admitted review covered 82 changed files, while the snapshot inventory contained 10,850 paths.

The installed runner returned `None` from `_review_target_signature()`, making the target uncacheable. Profiling one `_review_target_compute()` invocation measured 10.674 seconds and approximately 450 subprocess executions. This is a single diagnostic measurement, not a latency percentile or a universal hardware baseline.

The relevant behavior remains in upstream `main` at the pinned baseline:

- [The signature rejects every repository containing a submodule index entry](https://github.com/azalio/map-framework/blob/cdf8eed534e8880b6f69ffec27af32ed3193fb14/.map/scripts/map_step_runner.py#L9278-L9308).
- [A missing signature forces a complete target recomputation](https://github.com/azalio/map-framework/blob/cdf8eed534e8880b6f69ffec27af32ed3193fb14/.map/scripts/map_step_runner.py#L9341-L9359).
- [The cache tests deliberately treat submodule targets as uncacheable](https://github.com/azalio/map-framework/blob/cdf8eed534e8880b6f69ffec27af32ed3193fb14/tests/test_review_target_cache.py#L52-L63).

The current conservative fallback protects against stale submodule observations. Removing its guard without replacing that protection is not an acceptable fix.

## 3. Goals, boundaries, and vocabulary

**Goal:** unchanged, supported submodule repositories reuse a warmed snapshot throughout context delivery, while every relevant change still invalidates the observation before evidence is served or accepted.

**Non-goals:** changing the review roster, narrowing required coverage, changing stacked-branch scope, weakening capability probes or approval gates, improving model inference speed, modifying submodule contents, or replacing Git.

- **Admitted snapshot:** the source, Git state, policy, and review scope bound to an admitted round.
- **Freshness observation:** the evidence that live inputs still match the admitted snapshot.
- **Cache hit:** reuse of a computed target after a valid freshness observation.
- **Unverifiable state:** a state whose freshness cannot be established; it must not produce a trusted cache hit.

## 4. Functional requirements

### FR-CACHE-001: Reuse unchanged observations

An operator reviewing an unchanged repository with initialized submodules shall benefit from snapshot caching through the public runner delivery path.

- After warm-up, repeated status, serve, acknowledgment, and capture operations must not invoke full target recomputation solely because submodules exist.
- Reused and freshly computed targets must be semantically identical, including source digests, scope, trusted policy, and approval-relevant fields.
- The behavior must work across runner process restarts when the persisted cache remains verifiable.
- A dirty repository must not be reclassified as clean or approval-ready to obtain a cache hit.

### FR-CACHE-002: Detect relevant submodule changes

Before a cached target can support evidence delivery or acceptance, the freshness observation shall account for every submodule state that the authoritative fresh computation observes.

- Detect changes to a parent index gitlink, a checked-out submodule revision, staged or unstaged submodule changes, and relevant untracked files.
- Cover nested submodules and transitions between initialized, uninitialized, removed, replaced, and inaccessible checkouts.
- An inaccessible or unsupported state may fall back to fresh computation, or remain unverifiable if that computation also cannot establish freshness. It must not be silently omitted from the observation.
- Concurrent changes during observation or computation must cause a retry, invalidation, or explicit unverified result; they must not publish a mixed snapshot as a valid hit.

### FR-CACHE-003: Preserve existing invalidation rules

The cache shall continue to detect relevant changes outside submodules.

- Preserve checks for HEAD, the index, working-tree contents and modes, symlinks, Git configuration, attributes and excludes, review policy, and default or explicitly selected base refs.
- Preserve protection against racy file updates and existing clock-skew cases.
- An explicit parent ref continues to select code scope; trusted policy continues to come from the authoritative default branch.
- Corrupt entries, incompatible cache versions, changed runner semantics, and missing observation inputs must not be accepted as hits.

### FR-CACHE-004: Explain cache behavior

Operators shall be able to distinguish cache reuse, normal invalidation, and a conservative fallback.

- Diagnostics identify hits, misses, invalidation reasons, full recomputation count, and elapsed snapshot-validation time.
- Fallback reasons distinguish submodule state that cannot be observed from ordinary source or policy changes.
- Diagnostics must not expose source contents, credentials, or change a review verdict.

## 5. Acceptance and validation

All criteria are pending implementation and verification.

- **AC-CACHE-001 — Stable repository:** a real temporary Git repository with 26 initialized submodules and a representative large file inventory is admitted and warmed. Repeated public status/serve/acknowledgment operations cause zero additional full target computations while inputs remain unchanged. The final target equals an independently fresh computation.
- **AC-CACHE-002 — Mutation matrix:** change each state named in FR-CACHE-002 and FR-CACHE-003 independently. No prior cache entry is accepted for a changed observation. Restore the fixture between cases and record whether it invalidated, fell back, or became unverifiable.
- **AC-CACHE-003 — Races and failures:** mutate a submodule during observation; remove a checkout; deny access; corrupt a cache entry; and interrupt cache publication. No case returns a trusted stale or partially written target. Recovery preserves the admitted round or reports the actual mismatch.
- **AC-CACHE-004 — Restart and worktrees:** repeat stable and mutation cases in a fresh process and a linked worktree. Cache identity does not cross incompatible repository or worktree observations.
- **AC-CACHE-005 — Real delivery path:** run an admitted review reader through verified context delivery in a submodule repository. Preserve source, acknowledgment, capability, and completion receipts. A helper-level cache test alone does not establish this criterion.
- **AC-CACHE-006 — Shipped artifacts:** regression tests exercise the source template and validate parity with generated templates and installed script output through MAP's existing generation checks. Record the runner's completed test summary; skipped or undiscovered cases are not a pass.

Use native Python tests and real Git fixtures for cache semantics. Use controlled concurrency for races. Benchmarks must record repository shape, initialized submodule count, process lifetime, warm-up, filesystem, hardware, and full computation count.

## 6. Success metrics and safeguards

- **SM-CACHE-001:** zero full recomputations during an unchanged warmed delivery sequence on supported submodule fixtures. Validates FR-CACHE-001.
- **SM-CACHE-002 [PROPOSED TARGET]:** at least a 90% reduction in median snapshot-validation time per delivery operation versus the current runner on the same benchmark environment. Report p95 and subprocess counts as well; do not infer this result from cache-hit counters alone.
- **SM-CACHE-C1:** zero stale trusted cache hits in the mutation and race matrix. Any such hit blocks release regardless of speed.
- **SM-CACHE-C2:** required review coverage, denied-access handling, and capability enforcement remain unchanged. Faster completion obtained by skipping evidence does not count as success.

The behavioral acceptance criteria are mandatory. The numeric speed target is a draft proposal for maintainer confirmation, not a user-approved service-level objective.

## 7. Engineering and release handoff

The likely ownership boundary is snapshot observation and caching in `src/mapify_cli/templates_src/map/scripts/map_step_runner.py.jinja`, its generated counterparts, and `tests/test_review_target_cache.py`. Exact implementation remains an engineering decision.

A submodule-aware freshness signature is the leading option. Conservative fallback remains necessary for states that cannot be observed. An immutable review checkout is another possible design, but it does not by itself remove the requirement to detect changes to the admitted source and policy.

Ship through MAP's normal template generation and upgrade path. Existing installations must not require hand-edited ledger data or a deleted cache directory to recover. Rollback may restore conservative recomputation without changing review correctness.

Completion requires the acceptance evidence, benchmark results, generated-file parity, and a completed representative review. Passing tests alone must not be reported as proof that the original live review now completes.

## 8. Assumptions and open decisions

- **A-CACHE-001 [ASSUMPTION]:** this is an upstream MAP fix; Qanola is the reproducing consumer. No upstream issue or assignee has been created.
- **O-CACHE-001:** MAP maintainers confirm the supported nested-submodule states and select the freshness-observation design before implementation. Unsupported states must remain explicit conservative fallbacks.
- **O-CACHE-002:** MAP maintainers confirm the benchmark environment and proposed latency target before treating SM-CACHE-002 as a release gate.
- **O-CACHE-003:** MAP maintainers select a test lane for the opt-in live reader check before claiming AC-CACHE-005.
