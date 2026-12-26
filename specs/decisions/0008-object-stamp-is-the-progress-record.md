---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0008: The object-metadata stamp is the record of patch progress

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation. The
plan notes the tracking design was the owner's addition during the build.

Governs: [geoparquet.md § Tracking progress](../behaviors/geoparquet.md#tracking-progress).

## Question

The history patch runs over thousands of objects, in many tasks, and can be
stopped and rerun. Where does the truth about which files are done live?

## Constraints

- Compaction and the patch both write GeoParquet files, at different times.
- Runs are restartable and may be partial, so any record outside the bucket
  can disagree with it.
- Bucket listings carry object metadata, and `bucket_inventory` already lists
  the whole parquet bucket daily.

## Options

### A: A `geoparquet: 1.1.0` custom-metadata stamp on each object, set in the same upload as the content

- **Buys:** Content and stamp cannot disagree. Progress is one listing per
  table away, needs no Dagster and no logs. A stamped file is skipped from the
  listing alone, which makes every run restartable. A daily check can go red
  or green from the same listing.
- **Costs:** Each writer must set the stamp; a writer that forgets turns the
  check red. Files found already valid but unstamped need a metadata-only
  patch.

### B: A separate tally (a progress file or table) updated by the runs

- **Buys:** One place to read a total.
- **Costs:** A second record that can drift from the objects it describes, for
  example after a crash between the upload and the tally update.

### C: Run logs as the truth

- **Buys:** Nothing new to build.
- **Costs:** Logs are spread across tasks and reruns, and say what a run did,
  not what the bucket now holds.

## Choice

A. The bucket is the truth about its own state: progress and completeness are
read from what the objects carry, not from logs of the runs that wrote them.

- B lost because a separate tally can disagree with the bucket.
- C lost for the same reason, and because logs are hard to total across
  shards and reruns.

Consequences:

- The run log is for diagnosis only.
- Compaction sets the stamp too, so the check stays meaningful after the
  patch is done and turns red if anything writes an unstamped file.

## Revisit if

- GCS custom metadata stops coming back in listings, or a writer that cannot
  set object metadata needs to write these files.
