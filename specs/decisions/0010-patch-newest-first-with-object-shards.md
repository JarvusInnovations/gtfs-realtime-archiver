---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0010: Patch newest first in object shards, and accept mixed state during the run

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation. The
strict option below was built first, in the same pull request, and then
loosened.

Governs: [geoparquet.md § Mixed state during the patch](../behaviors/geoparquet.md#mixed-state-during-the-patch).

## Question

In what order should the patch work through history, given that some readers
break when old and new files mix?

## Constraints

- A plain glob read without `union_by_name` takes its schema from the oldest
  file. It ignores a column only newer files have, and fails ("schema mismatch
  in glob", DuckDB 2.0.1) when the oldest file has a column a newer file
  lacks.
- A feed-table (one table, one feed) is "mixed" when an older date is
  stamped while a newer date is not.
- The largest feed holds about 57 GB.

## Options

### A: Strict per-feed ordering

Feed-table shards, newest date first, a re-list before every file, stop on
failure, and compaction deferring re-materializations of old dates.

- **Buys:** A feed is never mixed, so plain glob readers never fail.
- **Costs:** Wall time set by the largest feed: 57 GB in one task, about 9
  hours. A bucket listing for every file.

### B: Object shards, newest first within each task, mixed state accepted

Shards by a hash of the object name, one listing per table per task, each task
newest date first, carry on past failures, compaction always writes
GeoParquet.

- **Buys:** Fully parallel. With 32 tasks the shards are 7.0 to 10.6 GB, about
  1.6 hours for the largest at the measured rate. One listing per table per
  task.
- **Costs:** A feed can be mixed during the run, where a task finishes an
  older date before a newer one or a newer file fails or is skipped. Plain
  glob readers can fail on that feed until the run ends.

## Choice

B. The owner chose speed: about 1.6 hours instead of about 9, and no listing
per file. Mixed state is accepted for the duration of the run and reported
as information, not as a failure. The recommended sequence (deploy
compaction first, then the newest-first patch) keeps mixing unlikely.

- A lost on wall time and listing cost. It was built and then loosened.

Consequences:

- Consumers should read across dates with `union_by_name`, or select named
  columns, rather than rely on a plain glob read. The known consumer that
  reads with a plain glob is moving to `union_by_name`.
- `status` and the daily check count mixed feed-tables as information; the
  count is 0 once every file is stamped.

## Revisit if

- A future bulk rewrite must run while a consumer that cannot use
  `union_by_name` or named columns depends on plain glob reads.
