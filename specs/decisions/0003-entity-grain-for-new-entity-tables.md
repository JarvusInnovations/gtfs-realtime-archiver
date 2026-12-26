---
status: accepted
date: 2026-08-06
supersedes: []
superseded_by:
governs:
  - specs/behaviors/compaction.md
---

# 0003: New entity tables are one row per entity, repeated structures as JSON

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/compaction.md`, `plans/entity-type-capture.md`
and pull request #99. It was not drafted during the planning conversation.

Governs: [compaction.md § Tables and grain](../behaviors/compaction.md#tables-and-grain).

## Question

`trip_modifications`, `shapes` and `stops` were new tables. Should they follow
the original tables' grain (one row per innermost repeated element), or keep
one row per entity?

## Constraints

- The original three tables' grain was set early without stated reasons, and
  its cost had become visible: schema choices frozen at compaction, where
  changing them is expensive.
- A transform layer downstream (dbt) can change shape cheaply.
- The new tables had no compatibility baggage.
- Join keys must still work: `entity_id` is what
  `modified_trip_modifications_id` on trip-update and vehicle-position rows
  points at.

## Options

### A: One row per FeedEntity; repeated structures JSON-encoded whole

- **Buys:** Captures the message whole with no shape decision baked in;
  unnesting is left to the transform layer, where it is cheap to change.
- **Costs:** Readers use JSON functions to reach nested values (for example
  `service_alert_id` inside `modifications_json`) until a transform unnests
  them.

### B: Extend the original denormalized grain (one row per innermost element)

- **Buys:** Matches the existing tables; nested values are plain columns.
- **Costs:** Freezes a shape decision at compaction for each new table, the
  cost the original grain had already shown.

## Choice

A. New tables with no compatibility baggage get the conservative shape:
capture the message whole and derive downstream.

- B lost because it repeats, for three more tables, a grain whose cost was
  already visible and whose reasons were never written down.

Consequences:

- The original three tables and the new three use different grains, by
  design.
- Nested values in `trip_modifications` are reached through JSON until a
  transform layer unnests them.

## Revisit if

- A transform layer that unnests these tables never materializes and readers
  keep hand-writing the same JSON extraction.
