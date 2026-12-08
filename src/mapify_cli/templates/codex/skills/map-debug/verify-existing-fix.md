# Verify an existing fix

Use this route when the user asks whether a PR or commit fixed a specific symptom. Finish with the comparison report. Keep the implementation and release phases for requests to change code.

1. Pin the revisions. For a single-parent fix commit, compare its parent with the commit. For a PR, read the base and head commit IDs from its provider. Use their merge base as the original revision unless the user supplied a specific baseline. If the Git objects are missing locally, fetch the provider's pinned revisions into a temporary repository. Run the installed runner there by its absolute path. Keep the user's checkout on its current branch.
2. Select a trusted standalone probe for the reported symptom. Use the same input on each revision. Exit `42` only after observing that symptom and `0` only after checking the expected consumer result. Use another exit code for a different wrong value or a setup failure. Print the observation. Create any new probe and fixtures in a temporary directory.
3. Call the runner with local Git revisions. The optional `--input` argument supplies a fresh copy of the same file as the probe’s first argument. A probe with embedded inputs can omit the option.

```bash
python3 .map/scripts/map_step_runner.py verify_existing_fix "$PROBE" --base "$BASE" --fixed "$FIXED" --input "$INPUT"
```

For a GitHub PR, read the pinned commit IDs. When both objects are available locally, the last command identifies the original revision.

```bash
PR_REVISIONS=$(gh pr view "$PR_URL" --json baseRefOid,headRefOid,url)
FIXED=$(printf '%s' "$PR_REVISIONS" | jq -r '.headRefOid')
BASE_TIP=$(printf '%s' "$PR_REVISIONS" | jq -r '.baseRefOid')
BASE=$(git merge-base "$BASE_TIP" "$FIXED")
```

If either object is missing, use the PR repository and a temporary directory. Set `RUNNER` to the absolute path of the installed runner and `PROBE` to the absolute path of the trusted probe. Pass `--input` with an absolute fixture path when needed.

```bash
PR_REPO=$(printf '%s' "$PR_REVISIONS" | jq -r '.url | split("/pull/")[0] + ".git"')
(
  set -e
  VERIFY_REPO=$(mktemp -d)
  trap 'rm -rf -- "$VERIFY_REPO"' EXIT
  git -C "$VERIFY_REPO" init -q
  git -C "$VERIFY_REPO" fetch -q --no-tags "$PR_REPO" "${BASE_TIP}:refs/heads/base" "${FIXED}:refs/heads/fix"
  cd "$VERIFY_REPO"
  BASE=$(git merge-base "$BASE_TIP" "$FIXED")
  python3 "$RUNNER" verify_existing_fix "$PROBE" --base "$BASE" --fixed "$FIXED"
)
```

Report the SHA for each resolved revision and the exit code and output for each probe that ran. Give the reason for each missing observation. `confirmed` requires the original symptom on the base and the expected result on the fix. `still_reproduces` means both runs observed the symptom. `baseline_not_reproduced` means both produced the expected result. `inconclusive` keeps each available observation and the reason a comparison failed. Only `confirmed` exits zero.
