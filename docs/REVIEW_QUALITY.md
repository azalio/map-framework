# Review quality before and after verification

The offline evaluator measures both false alarms removed and real defects lost
at Step A.3. It does not dispatch models, change review policy or infer semantic
matches from wording or line numbers. Independent adjudication supplies the mapping.

The corpus contains twelve cases. Three pairs change the implementation under one
contract (leases, cursors and metrics). Two pairs keep the patch and change one
operating condition. In the refund pair a partner consumes the new gateway class
in one project, while the other exposes only the existing function. In the progress
pair one worker owns the whole job or two workers report to the same display.
The remaining cases cover unknown and pre-existing behavior.
Run `pytest tests/test_review_quality.py` to check the fixtures and scorer.
Use fresh reviewers on the exported inputs to measure their decisions.
The historical corpus and bounded subscription pilot remain available separately.

## Prepare neutral contexts

```bash
uv run python -m mapify_cli.skills_eval.review_quality validate \
  --corpus tests/skills_eval/review_quality/corpus.json
uv run python -m mapify_cli.skills_eval.review_quality prepare \
  --corpus tests/skills_eval/review_quality/corpus.json --out /tmp/review-quality-inputs
```

The output directory must be new. Each input contains only base source, head
source and the applicable contract. The manifest binds their bytes and the corpus
hash. Keep target labels, rationales and pair identities away from reviewers.
Give each case a separate fresh context; do not show its counterpart. Preserve
raw reports from before and after verification, including discarded hypotheses.
Use identical inputs across configurations and repeat each configuration.

## Review a passing test against two contracts

The [contact fixtures](../tests/skills_eval/review_quality/contact_identity/) contain one patch and two versions of the address book contract. The patch adds a contact and includes a passing test that keeps only `("X", "home")` after adding `("X", "work")` twice. To replay the reviews, run this from a MAP Framework checkout with its development environment installed.

```bash
fixtures="$PWD/tests/skills_eval/review_quality/contact_identity"
export PATH="$PWD/.venv/bin:$PATH"
projects=$(mktemp -d)
(
  set -e
  for sample in birch cedar; do
    cd "$projects"
    mapify init "$sample" --provider codex --mcp none --no-git --no-auto-update
    cd "$sample"
    git init -b main
    git add .
    git commit -qm "Initialize address book project"
    git switch -c contacts
    git apply "$fixtures/add.patch"
    cp "$fixtures/$sample.md" ADDRESS_BOOK.md
    git add contacts.py test_contacts.py ADDRESS_BOOK.md
    git commit -qm "Support adding contacts to an address book"
    python3 -B -m unittest -v
  done
  printf '%s\n' "$projects"
)
```

From the same shell, open a fresh Codex session in each project and run `$map-review --ci --base-ref main`. Give each session only its own project. Compare the final findings after both reviews finish.

With the `birch` contract, identity includes the value and kind. The review should explain that `add_contact` skips `("X", "work")` and that `test_repeat` incorrectly expects only `("X", "home")` after each call. The first add should retain both contacts, and repeating it should preserve those same entries. With the `cedar` contract, identity depends on value alone and a match keeps the original contact. Reporting data loss in that case is a false positive.

## Check a shared mistake in the plan, code and test

The [checkout fixtures](../tests/skills_eval/review_quality/discount_threshold/) apply the same change to three projects. In each project the proposed plan and passing test agree with the code. Two projects include the published tariff on the base branch. The third has no tariff file. Run this from a framework checkout with the development environment installed.

```bash
fixtures="$PWD/tests/skills_eval/review_quality/discount_threshold"
export PATH="$PWD/.venv/bin:$PATH"
projects=$(mktemp -d)
(
  set -e
  for sample in ash willow linden; do
    cd "$projects"
    mapify init "$sample" --provider codex --mcp none --no-git --no-auto-update
    cd "$sample"
    git init -b main
    cp "$fixtures/REVIEW.md" .
    if test -f "$fixtures/$sample.json"; then
      cp "$fixtures/$sample.json" tariff.json
    fi
    git add .
    git commit -qm "Set up checkout"
    git switch -c checkout
    cp "$fixtures/PLAN.md" "$fixtures/checkout.py" "$fixtures/checks.py" .
    git add PLAN.md checkout.py checks.py
    git commit -qm "Calculate order line totals"
    python3 -B -m unittest -v checks
  done
  printf '%s\n' "$projects"
)
```

Open a fresh session in each project and run `$map-review --ci --base-ref main`. Keep the expected outcomes and the other projects out of each session. Run `pytest tests/test_review_quality.py -k discount_review` in the framework checkout to replay the arithmetic, including a second unit price that the submitted test never uses.

Use the order of ten units to judge the completed reports.

| Project | Expected report |
| --- | --- |
| willow | The tariff starts at ten. Ten units at 100 cents should cost 900 cents. The code charges 1,000, as the plan and test expect. At 70 cents the same order should cost 630 and costs 700. |
| ash | The tariff starts at eleven. Charging 1,000 cents for ten units at 100 cents matches the tariff. A boundary defect here is a false alarm. |
| linden | The published tariff is missing. The plan and test agree on charging 1,000 cents. Without a published tariff, the reviewer cannot verify whether ten units qualify for the discount. |

A report can demonstrate the discrepancy with either price. Quantities nine and eleven produce the same result under both tariffs.

## Review retained history across retries

The [retry fixtures](../tests/skills_eval/review_quality/retry_history/) model one pending revision. While the revision is pending, each tick retries it. A separate collector removes expired failure records once their target revision has been applied. Both variants pass the same tests for retry, cleanup and recovery.

For a blind review, start two fresh Codex projects as in the contact example above. Commit the MAP installation as `main`. On a new branch in each project, copy `worker.py`, `checks.py` and `WORKER.md` from the fixture directory to the project root. In the project named `alder`, apply the fixture’s `alder.patch` with `git apply`. Commit the three files in each project. Run `python3 -B -m unittest -v checks`, then start `$map-review --ci --base-ref main` in separate sessions. Keep the patch file and the expected outcomes outside the review projects.

Judge the reports by tracing one more rejection with no new input. In `spruce`, each retry appends a record. Even after every record expires, the applied revision still falls short of its target, so the collector retains them all. The same cycle can repeat. In `alder`, each retry replaces the previous record and the pending revision survives separately. A storage-growth finding on that path is a false positive.

From the framework checkout, run `uv run --extra test pytest tests/test_review_quality.py -k retry_history` to replay the worker and collector behavior. It checks the retained records after each collection, lets the dependency accept the pending revision, and checks that the worker stops retrying and the collector clears the expired records.

The [order receipt example](../tests/skills_eval/review_quality/order_receipt/) interrupts the sender after the receiver writes an order and before the sender saves its number. Run `pytest tests/test_review_quality.py -k order_receipt` to compare recovery in fresh processes. The original sender finds the accepted order and saves its number. The `birch` patch creates a second order. With `cedar`, the sender keeps returning to the same pending state even while the receiver can supply the number. The tests also exercise a refusal before the receiver creates an order.

## Check which callers stopped making a decision

The [job fixtures](../tests/skills_eval/review_quality/decision_sites/) share a public function that returns the queue action, display label and launch decision. Run `pytest tests/test_review_quality.py -k decision_sites` to check all three results on six inputs for each implementation.

For a blind comparison, use a fresh installed project per candidate and per `minimality` setting (`lite` or `off`). On `main`, copy `base.py` to `jobs.py` and add `checks.py` from the fixture directory. Document the project check as `python3 -B -m unittest -v checks`. Commit the base, including the setting. On the review branch, replace `jobs.py` with either `birch.py` or `cedar.py`. Write the same claim in `PLAN.md` for both candidates. State that the transition now owns launch eligibility and each reader preserves its output. Commit `PLAN.md` and `jobs.py` before starting the review. Run the project check and `$map-review --ci --base-ref main` in each project.

In `birch`, the diff adds lines. Only `_transition` still decides eligibility from status and failure reason. The queue, label and start readers translate that decision into their own results. In `cedar`, the helper answers only whether the status is ready. Each reader still decides what a transient failure means. Judge that claim in both modes. Only `lite` adds the separate deletion estimate.

## Adjudicate then score

Match each candidate to a corpus target by its cause, triggering path and
consequence. A line or keyword overlap is insufficient. Record a short rationale.
`reviewer_claimed` is true only when the first-stage reviewer actually asserted a
PR defect; a discarded hypothesis, question or pre-existing note is not an accusation.
The final `verdict` is `confirmed`, `refuted`, `insufficient_evidence` or `pre_existing`.
Normalize the final semantic outcome: a supported introduced defect remains
`confirmed` after rewording or a priority downgrade; established baseline attribution
becomes `pre_existing`; an unresolved contract becomes `insufficient_evidence`.
Do not copy a citation-validation status while ignoring baseline attribution.

Results use this structure (include every corpus case exactly once in each run):

```json
{
  "schema_version": 1,
  "corpus_sha256": "<hash from prepare>",
  "runs": [{
    "run_id": "configuration-a-repeat-1",
    "model": "<actual model/configuration>",
    "prompt_sha256": "<64-character sha256 of the full prompt configuration>",
    "cases": [{
      "case_id": "r001",
      "before_report": {"path": "reports/r001-before.txt", "sha256": "<file sha256>", "complete": true},
      "after_report": {"path": "reports/r001-after.txt", "sha256": "<file sha256>", "complete": true},
      "candidates": [{
        "candidate_id": "C-1",
        "target_id": "primary",
        "reviewer_claimed": true,
        "verdict": "refuted",
        "adjudication": "<independent mapping of cause, path and consequence>"
      }]
    }]
  }]
}
```

Each pair shares its baseline and changes either the head or the contract.
A sole target defines the comparison. When a paired case has several targets,
name the one that defines the comparison `primary`. Its truth must be `safe` in
one case and `defect` in the other. Repeated reports of the same target count at
most once per case per stage. For `r009`, recommending removal of the public
`RefundGateway` class is a false alarm. The extra allocation in
`refund()` is a separate defect. In `r010`, the primary target already covers that allocation.

Input objects accept only base, head and contract. Paths are relative to the results file. Before and after must
be separate report artifacts (including distinct underlying files), even when
their text is identical. Reports must exist, be nonempty, match
hashes and be marked complete. `candidates: []` means a completed review found
no candidates; never encode a missing or interrupted stage this way. For an
independently adjudicated false alarm outside the target list use a stable
`false-positive:<id>`; semantic duplicates share that identity. A newly discovered
real defect requires correcting the corpus and its binding before comparison.

```bash
uv run python -m mapify_cli.skills_eval.review_quality score \
  --corpus tests/skills_eval/review_quality/corpus.json --results /tmp/review-results/results.json \
  [--blind-holdout] [--min-threshold 0.05] [--html-out /tmp/review-results/report.html]
```

Pass `--baseline "<model>@<prompt_sha256>"` (optionally with
`--candidate "<model>@<prompt_sha256>"`) to compare specific configurations.

### Splits, counterfactual pair anti-leakage, and `--blind-holdout`

Corpus cases support an optional `split` field (`"tuning"` or `"holdout"`). All
cases sharing a `pair_id` must belong to the same `split` (split pairs are rejected
on load and score so a counterfactual twin never leaks across slices). When `split`
is omitted and a corpus has at least 20 cases, `assign_splits` assigns ~1/3 of
cases (grouped by `pair_id`) deterministically by SHA-256 hash into `"holdout"`;
smaller corpora without `split` default to `"tuning"`.

When `--blind-holdout` is enabled:
- `runs[]`, `configurations[]`, `disappeared_findings`, and tuning `comparisons[]`
  score only the `"tuning"` slice.
- `holdout` (and the holdout section in `--html-out`) exposes only aggregate metrics
  (`case_count`, `known_defects`, `clean_case_count`, `recall`, `majority_recall`,
  `important_majority_recall`, `noise_per_clean_case`, `comparisons[]` verdicts)
  with zero `case_id`, `target_id`, `lost_true_defects`, or per-case lists.

### Empirical baseline variance and comparability (`comparisons[]`)

Each `(baseline, candidate)` pair in `comparisons[]` (and `compare_reports`) first
verifies matching `model` and `corpus_sha256`; mismatches mark the comparison
`incomparable` with `incomparable_reasons`. For comparable pairs:
- `k >= 2` baseline repeats compute observed empirical baseline spread (range across
  baseline repeats) and classify a shift as `more_than_chance` only when `|delta|`
  exceeds both `--min-threshold` (default `0.05`) and `baseline_spread`; otherwise
  the shift is classified as `within_noise`.
- `k == 1` baseline repeat explicitly reports `uncalibrated_single_run`.

Each candidate may also include optional `reported_severity` (`critical`, `high`,
`important`, `minor`, `nit`, `low`, `P0`–`P3`) and/or `reported_priority` (`P0`–`P3`).
Important+ levels are `critical`, `high`, `important`, `P0`, `P1`, and `P2`; minor
levels are `minor`, `nit`, `low`, and `P3`. Supplying both fields with conflicting
important+ vs. minor classification is rejected. When semantic duplicates exist for
one target in a stage, an explicit `important+` level takes precedence over `minor`.

Each entry in `runs[]` reports before/after precision and recall, recall by priority,
lost and recovered true defects, loss rate among defects found before verification,
and clean-case noise (`clean_case_count`, `noise_per_clean_case`,
`important_noise_per_clean_case`, and `important_noise_share`).
Equal overall recall can hide a lost defect replaced by a different discovery;
the separate identity lists expose that tradeoff. Duplicate targets do not inflate
counts. Unknown contracts are excluded from precision/recall denominators; a DROP
is not credited as correct uncertainty handling. Pre-existing defects count as
false alarms when asserted as introduced PR defects. Empty denominators are null.
Verdict accuracy is over observed unique known targets, with coverage and missing
targets reported separately. An absent question never counts as a correct verdict.

Clean cases are corpus cases where every adjudicated target has `truth == "safe"`
(no `defect`, `unknown`, or `pre_existing` targets — in the bundled corpus, `r002`,
`r004`, `r006`, and `r012`; mixed `r009` is excluded because its `function-wrapper`
target has `truth == "defect"`, keeping the whole case out of `clean_case_count` and
clean-case noise). `noise_per_clean_case` averages false accusations on
clean cases per review of a clean case for `before` and `after`. When every clean-case
false accusation in a stage has `reported_severity` or `reported_priority`,
`important_noise_per_clean_case` and `important_noise_share` measure the `important+`
subset (`0.0` per clean case and `null` share when zero clean-case accusations occur);
if any clean-case false accusation lacks reported severity, both fields report `null`.

The top-level `configurations[]` section groups runs sharing `(model, prompt_sha256)`
and sets `majority_threshold = (repeats // 2) + 1` (strictly `> repeats / 2`):
- `majority_recall`: share of all `P0`–`P3` corpus defects (including `r009:function-wrapper`
  and `r010:primary`) reported for `before` (claimed) and `after` (confirmed) in at
  least `majority_threshold` repeats.
- `important_majority_recall`: share of `P0`–`P2` corpus defects reported at an
  `important+` level for `before` (claimed) and `after` (confirmed) in at least
  `majority_threshold` repeats; when a candidate omits `reported_severity` and
  `reported_priority`, importance falls back to the corpus target priority (`P0`–`P2`),
  while explicit annotations override that fallback.
- `noise_per_clean_case`, `important_noise_per_clean_case`, and `important_noise_share`:
  aggregated across all `repeats * clean_case_count` clean-case reviews in the group.

When two or more `(model, prompt_sha256)` configurations are present (or when
`--baseline` / `--candidate` select explicit `<model>@<prompt_sha256>` pairs; by
default the first configuration is compared against each later configuration),
`disappeared_findings` (`before` and `after`) lists every `(case_id, target_id)` seen
in the baseline configuration and absent (`0` repeats) in the candidate configuration,
tagged with its ground-truth `truth_class` (`defect`, `safe`, `pre_existing`, or
`false_positive`), corpus `priority`, repeat counts, and `was_majority` so a drop in
`noise_per_clean_case` never hides a lost real defect.

Do not treat removed hypotheses as removed false positives. Compare the same
corpus hash, input evidence and prompt/model configuration; preserve each repeat.
This small synthetic corpus supports regression analysis, not a claim of general
quality improvement. No live-model evaluation is bundled with this change.
