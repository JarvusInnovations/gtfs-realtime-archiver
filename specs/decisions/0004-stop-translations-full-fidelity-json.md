---
status: accepted
date: 2026-08-06
supersedes: []
superseded_by:
governs:
  - specs/behaviors/compaction.md
---

# 0004: Stops keep every translation as JSON, with no keep-first scalars

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/compaction.md`, `plans/entity-type-capture.md`
and pull request #99. It was not drafted during the planning conversation.

Governs: [compaction.md § Translations](../behaviors/compaction.md#translations).

## Question

The new `stops` table has six TranslatedString fields. Should it store one
selected translation per field, as `service_alerts` scalars do, or all of
them?

## Constraints

- How to handle multiple languages for `service_alerts` was still open
  (issue #98), and issue #97 asked that its answer apply to stops from day
  one.
- Any selection rule baked in at compaction would be a migration later if the
  #98 answer differed.

## Options

### A: Full-fidelity `*_translations_json` only

- **Buys:** Every translation, in publisher order. Neutral to whatever #98
  decides: keep-first or prefer-English columns can be derived downstream, and
  no migration can be owed.
- **Costs:** No ready-made scalar text column; readers pick a translation
  themselves.

### B: Keep-first scalars (as in `service_alerts`), with or without a JSON companion

- **Buys:** A plain text column ready to display.
- **Costs:** Bakes in "first as published", which is producer whim and not
  guaranteed English, before #98 has decided anything.

## Choice

A. Capturing everything is the superset of any #98 outcome.

- B lost because it fixes a selection rule while that rule was still undecided.

Consequences:

- Display selection (prefer `en`, skip `-html`) is a downstream transform.

## Revisit if

- The #98 decision lands on a selection rule that readers need as a column in
  the parquet files themselves.
