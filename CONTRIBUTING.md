# Contributing

Run `make check` before opening a pull request. It runs the linters, the full test suite and the check that generated templates are up to date.

## Running tests

| Command | What it runs |
| --- | --- |
| `make test-fast` | The tests that every pull request must pass |
| `make test-extended` | Only the extended tests |
| `make test` | Both |
| `make test-e2e-sdk` | The `slow` tests; needs an API key |

To run one extended area:

```bash
uv run --extra test --extra ssl pytest tests/ -n auto -m "extended and not slow" --lane-areas wayfind
```

The areas are `review`, `evals`, `memory-sofa`, `wayfind`, `update-install` and `mutation`. An `-m` option replaces the default filter, so keep `not slow` in it.

## Markers

| Marker | Meaning |
| --- | --- |
| `extended` | A pull request runs this test only when its area changes. Set from `tests/lanes.toml`, never by hand |
| `slow` | Needs the real Claude SDK and an API key. Never runs in CI |
| `integration`, `unit` | Labels only. They don't affect what CI runs |

## What CI runs

| Event | Linters and build | Required tests | Extended tests | macOS |
| --- | --- | --- | --- | --- |
| Pull request | yes | Python 3.11 and 3.12 | Python 3.11, areas you changed | no |
| Pull request labelled `ci:extended` | yes | Python 3.11 and 3.12 | Python 3.11 and 3.12, all areas | all tests |
| Push to `main` or `develop`, release | yes | Python 3.11 and 3.12 | Python 3.11 and 3.12, all areas | all tests |

`ci-gate` is the check that decides whether the run passed. It also fails if a job was skipped that should have run.

Add the `ci:extended` label when a change could behave differently on macOS or needs every test before merging. Without it, a failure that only happens on macOS shows up after the merge. Adding or removing any label starts a new run, which replaces the one in progress.

Each test job's summary lists its test count, time and slowest tests.

## Changing the lanes

`tests/lanes.toml` lists the extended test files of each area and the files that trigger it.

- **New test file:** it is required on every pull request unless you add it to an area. Only add it if it is slow and covers a part of the code that few changes touch.
- **New source file:** until the map lists it, changing it runs every area. Add it to the areas whose tests use it, or to `none` if only required tests do.
- **Extended test that uses a new source file:** `tests/test_ci_lane_inputs.py` fails and names the missing input. It follows imports, `pytest_plugins` and paths built from `__file__`.
- **Test that loads code or builds a path at run time:** if the check can't tell what the test reads, it fails until you add the expression to `DYNAMIC_EXCEPTIONS` in that file, with the reason the map is still complete. It can't see what product code or a child process reads, so list those inputs yourself.
- **Test that reads the whole source tree or the docs:** keep it required. Otherwise almost any change would trigger its area.
- **Required job slower than 10 minutes:** add a shard to `required` in `.github/workflows/ci.yml`. Don't move tests just to save time.
