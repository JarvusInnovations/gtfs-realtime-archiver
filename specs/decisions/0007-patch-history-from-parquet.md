---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0007: Bring history up by patching each parquet file from itself

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation.

Governs: [geoparquet.md § Bringing history up: patch, do not recompact](../behaviors/geoparquet.md#bringing-history-up-patch-do-not-recompact).

## Question

Existing `vehicle_positions`, `stops` and `shapes` files predate GeoParquet.
How should they gain the `geometry` column and `geo` metadata?

## Constraints

- The geometry is derived only from other columns of the same row; nothing in
  it needs the raw protobuf.
- Raw `.pb` snapshots are kept for 365 days; parquet files outlive them.
- The history is 5,854 objects, about 277 GB, across three storage classes.
- Existing columns are a published contract and must not change by a single
  value.

## Options

### A: Rewrite each parquet file from itself

- **Buys:** Same geometry bytes as recompacting, at a fraction of the cost.
  Reaches every file, including those older than raw retention. Every original
  column can be verified bit for bit against the file it came from.
- **Costs:** A new one-off tool with its own verification and conditional
  replace. Rewritten objects restart their lifecycle clock, and Nearline or
  Coldline objects bill retrieval and early deletion.

### B: Recompact from the raw protobuf snapshots

- **Buys:** Reuses the compaction code path that already writes GeoParquet.
- **Costs:** Many times the work, since it re-downloads and re-parses every
  snapshot to produce the same geometry. It cannot reach files older than the
  365-day raw retention.

## Choice

A. The geometry depends on nothing the parquet file lacks, so going back to
raw buys nothing and costs a great deal. Only A reaches the full history.

- B lost on cost, and on reach past raw retention.

Consequences:

- A patch tool that verifies before it replaces, and that must be run by an
  operator.
- Retrieval and early-deletion charges on cold objects (a few dollars at list
  prices, per the plan's count).

## Revisit if

- A future column needs data the parquet files do not hold. That column would
  need raw, and this reasoning would not apply to it.
