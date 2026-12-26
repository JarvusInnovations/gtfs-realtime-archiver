---
status: accepted
date: 2026-08-06
supersedes: []
superseded_by:
governs:
  - specs/behaviors/compaction.md
---

# 0002: Use per-field presence for `license_plate` in both tables

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/compaction.md`, `plans/rt-field-extraction.md`
and pull request #94. It was not drafted during the planning conversation.

Governs: [compaction.md § Presence semantics](../behaviors/compaction.md#presence-semantics).

## Question

`trip_updates` gained `license_plate` under the newer per-field presence
convention (unset reads NULL). `vehicle_positions` already had it under the
older parent-presence convention (unset on a present descriptor reads `""`).
Should the two tables agree, and at what cost?

## Constraints

- Partitions already written can be rewritten only while their raw protobufs
  are still kept.
- The same proto field (`VehicleDescriptor.license_plate`) appears in both
  tables, and readers join and union across them.

## Options

### A: Per-field presence in both tables, from v0.9.3 on

- **Buys:** One meaning for the column in both tables, for good.
- **Costs:** A historical inconsistency: `vehicle_positions` partitions written
  before v0.9.3 hold `""` where newer ones hold NULL. Readers that span the
  boundary normalize with `NULLIF(license_plate, '')`.

### B: Leave `vehicle_positions` as it was; use per-field presence only in `trip_updates`

- **Buys:** No change to any existing column's meaning.
- **Costs:** A permanent asymmetry: the same field means different things in
  two tables, forever.

## Choice

A. The owner chose a documented historical inconsistency over a permanent
cross-table asymmetry. The inconsistency is bounded to partitions written
before v0.9.3, and shrinks as those still within raw retention are
re-materialized; the asymmetry would never shrink.

- B lost because every future reader would have to remember the split.

Consequences:

- Reads that span v0.9.3 need `NULLIF(license_plate, '')`. Partitions whose
  raw had already expired keep `""`.

## Revisit if

- A consumer depends on `""` in `vehicle_positions` and cannot normalize.
