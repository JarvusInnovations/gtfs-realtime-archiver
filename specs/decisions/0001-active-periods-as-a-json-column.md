---
status: accepted
date: 2026-08-06
supersedes: []
superseded_by:
governs:
  - specs/behaviors/compaction.md
---

# 0001: Keep an alert's full active-period list as one JSON column

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/compaction.md`, `plans/rt-field-extraction.md`
and pull request #94. It was not drafted during the planning conversation.

Governs: [compaction.md § JSON column conventions](../behaviors/compaction.md#json-column-conventions).

## Question

A service alert can carry many active periods. How should `service_alerts`
keep the whole list, not only the first period?

## Constraints

- The fleet census behind issue #91 found 172 alerts with more than one
  period, and one with 251.
- `service_alerts` is already one row per informed entity, so any per-alert
  value is repeated on every informed-entity row.
- `active_period_start`/`end` already hold the first period, and readers
  depend on them.
- BigQuery's native JSON type is not available for parquet external tables.

## Options

### A: A JSON string column, `active_periods_json`

- **Buys:** The whole list with no extra rows. Works the same in BigQuery
  external tables and DuckDB. The first-period columns stay as they are.
- **Costs:** Readers parse JSON for "is this alert active at time T". The list
  is still repeated on every informed-entity row (in memory it can reach about
  100 MB for the worst alert; on disk dictionary encoding collapses it).

### B: A nested `list<struct<start, end>>` column

- **Buys:** Lands in BigQuery as a REPEATED RECORD, so "active at time T"
  uses native `UNNEST` with no JSON parsing.
- **Costs:** More complex for readers. The same repetition across
  informed-entity rows as A.

### C: A separate `alert_active_periods` table keyed by `source_file` and `entity_id`

- **Buys:** The only shape that avoids repeating periods × informed entities.
- **Costs:** A new table, a join for every active-period question, and more
  contract surface.

### D: One row per period

- **Buys:** Plain scalar columns.
- **Costs:** Multiplies rows (up to 251 times for one alert) on a table that
  already multiplies by informed entity.

## Choice

A. A JSON column keeps every period without multiplying rows, fits the
existing JSON conventions, and leaves the first-period columns untouched.

- B lost on reader complexity for a gain only in query ergonomics.
- C lost because a new table and a join are more than the problem needed.
- D lost because it multiplies rows on a table that already fans out.

Consequences:

- Readers need the documented "active at time T" recipe, including its NULL
  rules.
- The list is materialized per informed-entity row in memory during
  compaction.

## Revisit if

- A first-class nested type becomes worth the reader complexity (option B).
- The repetition across informed-entity rows becomes a real memory or storage
  problem (option C).
