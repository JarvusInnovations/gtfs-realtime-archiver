---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0006: Do not add a bounding-box covering column

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation.

Governs: [geoparquet.md § Not included: a bounding-box covering column](../behaviors/geoparquet.md#not-included-a-bounding-box-covering-column).

## Question

GeoParquet 1.1 offers an optional `covering.bbox`: a per-row struct of four
floats whose column statistics let a reader skip row groups by area. Should
the files carry one?

## Constraints

- Rows are written in time order within a feed, so each row group spans the
  feed's whole service area.
- `vehicle_positions` is the largest table, and each added column is paid on
  every one of its rows.

## Options

### A: No covering column

- **Buys:** No extra columns or bytes.
- **Costs:** Readers cannot skip row groups by area; a spatial filter reads
  every row group.

### B: Add `covering.bbox`

- **Buys:** Spatial row-group pruning for readers that use it.
- **Costs:** Four more columns on the largest table. With time-ordered row
  groups, each group's box covers the whole service area, so the statistics
  would prune almost nothing.

## Choice

A. The pruning B offers depends on spatial ordering these files do not have,
so B would cost four columns for almost no benefit.

- B lost because its statistics cannot prune time-ordered row groups.

Consequences:

- Spatial queries over these files scan by time and feed, not by area.

## Revisit if

- Files are ever ordered spatially (within a file or within row groups). Then
  the covering column's statistics would prune, and this is worth reopening.
