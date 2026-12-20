---
title: Fewer context handoffs in native Codex reviews
status: draft
created: 2026-12-20
upstream_baseline: 02563e857ab94be299c8fd0abae36a9468e54b6f
---

# Fewer context handoffs in native Codex reviews

## Decision

Give developers running `map-review` an opt-in way to send more of a large
resource in each native Codex followup. Keep the existing proof of delivery.
The parent may acknowledge only the exact chunk that the host accepted for
the bound reader. A larger chunk must never turn an uncertain handoff into
credit for source coverage.

This draft replaces the earlier proposal for yielded app-server calls.
[MAP 5.0.0](../CHANGELOG.md) removed that driver. The parent now runs
`serve_review_context`, sends its JSON through `followup_task` to the same
reader, then submits the stored JSON to `ack_review_context`. There is no
app-server wait event to match. The old incident's duplicate counts and
timings do not establish a performance baseline for this flow.

## What we measured

A fresh Codex install reviewed a one-line Python change through the installed
runner. The test harness played the parent and simulated host acceptance.
It used a separate CLI process for each serve and ACK. Both runs used the
same frozen monitor context with separate reader bindings. The table counts
the ranges needed to finish, excluding intentionally repeated recovery calls.

| Source byte limit per call | Prompt ranges | Other required ranges | Distinct ranges | Final state |
| --- | ---: | ---: | ---: | --- |
| 8,192 (documented high-budget setting) | 17 | 4 | 21 | `context_ready` |
| 32,768 (experimental control) | 5 | 4 | 9 | `context_ready` |

The prompt accounted for 132,428 of 135,737 required bytes. The other
resources were the manifest, diff, inventory and one source. The largest
32 KiB control response occupied 35,935 bytes on stdout including its newline.
The change saved 12 serve/ACK pairs on this input. A fixed 32 KiB limit can
still overflow a capture budget when JSON escaping expands the source.

In a separate recovery check on the first range, serving again before ACK
returned identical bytes. Discarding a successful ACK result and reading
status in a fresh process recovered the advanced offset. Repeating that ACK
left state unchanged. This establishes a working recovery control. The probe
did not measure live reader behavior, wall-clock savings or verdict quality.

To reproduce, install with `uv run mapify init <temp> --provider codex --no-git --mcp none`.
Commit the installed project and `code.py` containing `value = 1` on `main`.
Commit `value = 2` on `feature`. Admit a normal Codex round, create the
bundle, build prompts and bind the monitor. For each binding, request the
first missing resource and offset from the returned state until ready.
Use explicit `--delivery chunk` and the table's `--chunk-bytes` values.
Compare reconstructed bytes and per-resource hashes across bindings.
Prompt lengths can vary with installation and revision.

## Product requirements

### 1. Enable the optimization explicitly

Propose `MAP_CODEX_REVIEW_ADAPTIVE_CHUNKS=1` for bound Codex chunk delivery.
Unset, empty and other values preserve the existing workflow. Enabling it
must leave Claude file proofs, other hosts, independent lookups, reviewer
permissions, sharding and review policy unchanged. Do not revive the old
driver, its flags or its trace files.

The parent must know both its capture budget and its ability to relay the
entire JSON verbatim. With the documented 65,536-token capture budget and
a host that supports the message size, request up to 32,768 source bytes
within a 50 KiB serialized response budget. Treat these as separate limits.
Keep the documented 1,024-byte path for a 10,000-token capture budget.
When either capacity is unknown, stay with the existing conservative path.
An explicit smaller caller limit always wins. A byte budget alone cannot
guarantee that a model or tool will accept a message.

### 2. Choose a safe range before saving pending state

Use the frozen resource and the requested byte offset. Fit one contiguous
UTF-8 range within both limits, accounting for the complete CLI JSON,
including escaped content, metadata, hashes and trailing newline. Preserve
the existing 65,536-byte source and 512 KiB response ceilings. Do not
combine resources, prefetch optional material or change the reader schema.

Size candidate ranges without publishing intermediate pending entries.
Publish only the selected tuple. If even one full code point cannot fit,
return an actionable size error and leave the ledger untouched. Preserve
existing empty-resource behavior. Never truncate a JSON response to fit.

### 3. Preserve delivery and recovery guarantees

- Store the issued JSON and pass it verbatim to the bound agent. Only a
  confirmed complete followup permits the parent to submit that JSON for
  ACK. Serving, a reader's claim, a timeout or partial output cannot advance
  the offset. Keep all existing identity, frozen snapshot and byte checks.
- On recovery, use `review_context_status` first. If the range is already
  durable, continue from the reported position without sending it again.
  If acceptance is known and the exact issued response survives, retry the
  ACK alone. If acceptance is uncertain, replay the pending range to the
  same agent before acknowledging. Never infer acceptance from a saved file.
- A pending range takes precedence over other missing work, even after a
  flag or budget change. A retry may shrink at the same offset and must
  never grow. Reject a late ACK for a superseded larger pending range.
  Retain deliberate rereads and explicit replacement-reader redelivery.
- Preserve the finalization token across optional reads. Require every
  required byte before finalization and a fresh final reply with the
  correct receipt. Delivery alone establishes neither inspection nor approval.

### 4. Measure cost without recording source

The test harness should count serve calls, accepted handoffs, durable
advances, source bytes, serialized bytes and elapsed time per reader.
Separate deliberate rereads, uncertain acceptance, truncation retries and
duplicate ACKs. No production trace is required to select a range.

If diagnostic tracing is added, require the feature flag and a separate
explicit trace opt-in. Allow only counters, durations and fixed reason codes.
Exclude paths, content, prompts, identities, tokens and raw host events.
Use a private per-reader directory (0700) and exclusive file (0600), cap
each reader at 64 KiB, and stop recording at the limit. Refuse unsafe paths
or permissions. Clean up on completion, failure and cancellation, and reap
abandoned owned traces on recovery. Missing or damaged telemetry must never
supply delivery evidence or bypass validation.

## Acceptance criteria

| Case | Required result |
| --- | --- |
| Disabled, unsupported host or unknown capacity | Existing delivery protocol and limits remain intact. No trace is created. |
| Healthy high-budget run | On the measured fixture or a pinned equivalent, at most 9 handoffs for the same 21-range control. Reassembled bytes match every resource. No duplicate range is needed to advance. |
| Escaping and boundaries | Exercise ASCII, quotes, control characters, emoji and multibyte page edges. Check actual stdout bytes, no gaps or overlap, and no state write when the envelope cannot fit. |
| Unconfirmed handoff | Drop, truncate or cancel a followup. No ACK or token is issued for the missing bytes. A smaller retry succeeds and the stale larger ACK fails. |
| Lost ACK result | Interrupt before and after the durable write, then restart. Confirm exactly one advance, no resend of committed bytes and safe replay when acceptance is unknown. |
| Identity and integrity | Wrong agent, session, role, ordering, shard, round, changed snapshot, altered content or hash cannot advance pending work. |
| Compatibility | Resume a pre-feature session and switch the flag in both directions mid-delivery. Check optional reads, intentional rereads, early finals, replacement readers and final capture. |
| Live Codex | Run the same review with the flag off and on through a fresh install and a real native reader. Record handoffs, retries, elapsed time and valid final capture. Block rollout on false ACKs, lost bytes, new truncation or a failure to reduce handoffs on the large fixture. |

## Engineering handoff

The [runner source](../src/mapify_cli/templates_src/map/scripts/map_step_runner.py.jinja)
owns selection, serialization, pending state and ACK checks. The
[parent instructions](../src/mapify_cli/templates_src/skills/map-review/review-reference.md.jinja)
own budget selection, forwarding and recovery. Start regression coverage in
[delivery tests](../tests/test_review_context_delivery.py) and exercise
the installed CLI in fresh processes. Verify actual host message limits
before enabling the larger path in a live trial.

Generate templates from Jinja with `make render-templates`. Update the usage,
architecture and quick-start docs with the implemented switch. Run focused
tests at each step, verify render parity and run `make check` once on the final
implementation. Keep the feature off by default pending live results.
This draft introduces no runtime changes.
