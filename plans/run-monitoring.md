---
status: in-progress
depends: []
specs:
  - specs/architecture.md
issues: []
---

# Plan: Mark runs failed when their worker is gone

## Scope

A run whose container dies cannot report its own failure, and open-source
Dagster does not look for such runs unless `run_monitoring` is enabled. The run
stays "started" forever, holds one of the 10 concurrency slots, and keeps its
backfill from completing. One backfill has been looping this way for days, most
likely for this reason.

**In scope:** the `run_monitoring` block in `deploy/dagster.yaml`.

**Out of scope:** clearing the run behind the existing backfill, which is an
operator action (see Notes); changing how the launcher reports worker health;
alerts on failed runs (issue #136).

## Implements

- [specs/architecture.md](../specs/architecture.md): § Orchestration model, Run
  monitoring.

## Approach

1. Enable `run_monitoring`, with 10 minutes to start and 24 hours to finish. The
   launcher cannot resume runs, so resuming stays off, which is the default.
2. Check every 10 minutes, not every 2. The launcher reports a transient API
   error as an unknown worker status, and the monitor fails the run on that.

## Validation

- [x] The instance config with the new block passes Dagster's own validation
- [x] Each worker status of the pinned launcher, run through the monitoring
      loop, gives the result listed in Notes
- [x] `ruff check`, `mypy` and `pytest` pass
- [ ] Before merge: a running execution has `reconciling: true` in the Cloud Run
      v2 API
- [ ] Post-deploy: healthy runs longer than 10 minutes are not marked failed,
      and the monitoring daemon shows no errors

## Risks / unknowns

- **Healthy runs could be marked failed if a running execution is not
  `reconciling`.** The launcher treats only that field as "running". Google's
  reference does not say which value a running execution has.
- **A transient API error marks a healthy run failed.** The worker is not
  stopped, and the run turns to success when it finishes.
- **A deleted execution is never cleaned up.** See Notes.

## Notes

- Results for a started run, with `dagster` 1.12.8, `dagster-contrib-gcp` 0.0.9
  and a stubbed Cloud Run client:

  | Cloud Run answer | Result |
  | --- | --- |
  | `reconciling: true` | left alone |
  | running, `reconciling: false` | marked failed |
  | execution failed | marked failed |
  | execution succeeded | left alone until the 24-hour limit |
  | 503 or 504 | marked failed |
  | 404 or 403 | error logged at every check, run left as it is |
  | no execution ID tag on the run | marked failed |

- A 404 is caught for that run only, so the loop goes on to the others. The
  monitoring daemon shows as unhealthy while it lasts, and the 24-hour limit is
  never reached for that run.
- Cloud Run keeps the last 1,000 completed executions of a job, so an old run's
  execution may be gone. Such a run has to be terminated by hand, with the force
  option.
