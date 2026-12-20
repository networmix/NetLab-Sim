# Development

- Setup: `bash .superset/workspace.sh setup`. Each worktree gets its own venv.
  Setup leaves shared Git hooks alone. Add the `model` extra for time-question
  tests and NetGraph for replay as described in the [README](README.md#development)
  and [reference](docs/reference.md#installed-wheel-checks).
- Superset **Run**: `bash .superset/workspace.sh check` runs lint, types and
  the tests available with the installed dependencies, with coverage (`make check-ci`).
- `make qt` runs the tests without coverage, slow tests or benchmarks;
  `venv/bin/python -m pytest --no-cov --benchmark-enable tests/test_benchmarks.py`
  reports timings.
- `make venv-ft` then `make check-ft` runs the same checks on a free-threaded
  Python; CI runs them on 3.14t. Keep hot paths free of shared mutable
  objects and module-level sentinels: their reference counts serialize
  threads without the GIL.

Confirm suspected defects with source and a reproducer, then pin the fix with
a test that fails on the old code. Design rules live in
`tests/test_invariants.py` (engine) and `tests/runtime/test_invariants_runtime.py`
(network runtime). Performance claims need an old-vs-new comparison
on the same quiet machine. Local checks do not replace CI.

# Documentation

- `README.md` and `docs/reference.md` are the user documentation. Change
  them in the same commit as the behaviour they describe.
- `docs/roadmap.md` holds planned and deferred work and its state. A change
  that delivers or changes an item updates its row in the same commit.
- Docstrings and comments state behaviour. They do not cite plans, reviews
  or milestones that live outside this repository.
- Keep implementation notes about current rules, examples and limits under
  `docs/history/`. Link them from its README.
- Keep tests, fixtures and test data under `tests/`. Keep benchmark drivers
  and raw measurements under `benchmarks/`.
