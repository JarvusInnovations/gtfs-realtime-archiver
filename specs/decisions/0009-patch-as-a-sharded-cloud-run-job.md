---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0009: Run the history patch as a sharded Cloud Run job, not in Dagster

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation.

Governs: [geoparquet.md § Bringing history up: patch, do not recompact](../behaviors/geoparquet.md#bringing-history-up-patch-do-not-recompact).

## Question

The one-off patch rewrites about 277 GB in 5,854 objects. What runs it?

## Constraints

- About 48 hours of single-threaded work at the measured rate.
- The bytes should not leave Google Cloud: running from outside would add
  internet egress on about 277 GB down and 334 GB up.
- It is run once by an operator, not on a schedule.

## Options

### A: A CLI run as one Cloud Run job with many tasks, sharded by a stable hash of the object name

- **Buys:** Runs in the bucket's region. Any number of tasks in parallel
  without colliding; any task rerun alone. Its own service account with
  object access on the parquet bucket only. Adds nothing to Dagster's run
  history.
- **Costs:** A job and service account in the infrastructure, outside the
  pipeline's usual tooling.

### B: A Dagster job (one op with run config) on the deployed instance

- **Buys:** Reuses the deployed pipeline, which already runs inside Google
  Cloud, with no new infrastructure.
- **Costs:** A one-off patch lands in Dagster's run history.

## Choice

A. The draft spec's patch was first built as a Dagster op; the owner moved it
to a sharded Cloud Run job to keep it out of Dagster's run history, and the op
was removed in the same pull request.

- B lost because a one-off history patch does not belong in the pipeline's run
  history.

Consequences:

- The job's default arguments are a dry run. A release's `tofu apply`
  creates the idle job and its service account.
- Progress is read from the bucket, not from Dagster (see
  [0008](0008-object-stamp-is-the-progress-record.md)).

## Revisit if

- A later bulk rewrite of the bucket is needed often enough that keeping it in
  the pipeline, with its history, is worth more than a clean run history.
