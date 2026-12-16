# A template test reads the repo's own sources.yml, so a configured derivative fails CI

- **Date:** 2026-12-01
- **From:** knowledge-graph-ai-implement-dev
- **Area:** portability
- **Priority (suggested):** P2

## Symptom

A new KG repo made from the template, with `sources.yml` filled in as the setup
guidance recommends (`self_ingest: true`), fails `pytest` on its first pull request:

```
FAILED tests/test_source_results.py::test_source_results - AssertionError:
FAIL self_ingest: false: status is skipped: got 'success', want 'skipped'
```

Both test jobs (default and custom namespace) fail. The pull request that shows it
first is usually the orchestrator's workflow sync, which changes no Python and no
`sources.yml`, so the failure looks unrelated to the change under review.

## Root cause

`tests/test_source_results.py` reads the repo's real `sources.yml` into
`_sources_orig`. Tests 1 to 3 run the refresh against that file, and Test 1 asserts
the template defaults (`self_ingest: false`). Tests 4 and 5 write their own fixture
`sources.yml`, then the mid-test restores write `_sources_orig` back, so the later
tests also run against whatever the repo carries.
In the template that is the default file, so the base passes; in every configured
derivative it is not.

## Suggested base change

At the start of the test, write a template-shaped `sources.yml` (as Tests 4 and 5
already do for theirs) and use that content as `_sources_orig`; `snapshot_sources_backup` already restores the
real file afterwards. The derivative applied exactly this and the full suite passes
(211 passed). More generally: no test outside a deliberate "check this repo's own
manifest" test should read the repo's real `sources.yml`, since derivatives are
expected to change it.
