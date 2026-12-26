---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0011: Write the geometry column without dictionary encoding

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation.

Governs: [geoparquet.md § The geometry column](../behaviors/geoparquet.md#the-geometry-column).

## Question

The geometry column grew `vehicle_positions` files by about 20% with
pyarrow's defaults. Which encoding should the column use, given that existing
columns, row order and row groups must not change?

## Constraints

- WKB must be `BYTE_ARRAY`, so fixed-width byte-stream-split is not
  available.
- Positions rarely repeat within a row group (about 900 rows per group).
- Compaction writes every day, so any extra write cost is paid daily.

Measured on the first 600 row groups of one real file each, geometry bytes as
a share of the original file:

| Geometry encoding | `vehicle_positions` | `shapes` |
| --- | --- | --- |
| dictionary (pyarrow default), zstd 9 | 20.3% | 214.3% |
| DELTA_BYTE_ARRAY, zstd 9 | 19.2% | 213.7% |
| DELTA_BYTE_ARRAY, zstd 19 | 18.0% | 185.8% |
| DELTA_LENGTH_BYTE_ARRAY, zstd 9 | 16.4% | 213.8% |
| plain, no dictionary, zstd 9 | 16.3% | 213.8% |
| plain, no dictionary, zstd 19 | 15.6% | 185.8% |

## Options

### A: Plain encoding, no dictionary, zstd 9 (compaction's level)

- **Buys:** The smallest result at the existing level, at no extra cost. The
  whole real `vehicle_positions` file went from +19.8% to +15.9% growth
  (whole file, not the 600-row-group sample above; see `plans/geoparquet.md`).
- **Costs:** Nothing measured.

### B: DELTA_BYTE_ARRAY

- **Buys:** The owner's prototype took a file from 19.4% to 17.6% growth with
  it.
- **Costs:** Larger than A on `vehicle_positions` (19.2% against 16.3%);
  about equal on `shapes` (213.7% against 213.8%).

### C: A higher zstd level on the geometry column only

- **Buys:** About 0.7 more points off `vehicle_positions` and about 28 off
  `shapes`.
- **Costs:** A higher write cost per file, not measured, paid by compaction
  every day.

## Choice

A. It is the material, free cut: clearly smaller than B on
`vehicle_positions`, the table that dominates the bucket, and about equal on
`shapes`.

- B lost on size where size matters.
- C was proposed, not built: its write cost was not measured and compaction
  would pay it daily. It is left to an owner decision.

Consequences:

- A whole real `shapes` file still grows about 147% (the table above covers
  only the geometry bytes of a sample), because a polyline is compact text
  and WKB is not. `shapes` is a few percent of the bucket.

## Revisit if

- The write cost of a higher zstd level on the geometry column is measured
  and found small, or `shapes` grows into a real share of the bucket (option
  C).
