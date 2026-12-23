---
status: in-progress
depends: []
specs:
  - specs/behaviors/compaction.md
  - specs/architecture.md
issues: [77]
---

# Plan: Missing-partition check on `bucket_inventory`

## Scope

Close the code side of #77: detect, every day, the (feed type, date, feed)
partitions that have contentful raw protobufs and no parquet, and report them
through a Dagster asset check so a gap is noticed without an ad-hoc sweep.

**In scope:**

- The completeness-audit rule in `specs/behaviors/compaction.md` (header-only
  days are not gaps; small error bodies are `suspect`, not `missing`; named
  window and threshold constants) and a pointer from `specs/architecture.md`.
- A raw-side scan in `inventory.py` over a trailing window of complete days,
  emitting `missing_partitions` as `bucket_inventory` materialization metadata.
- A `no_missing_partitions` asset check on `bucket_inventory` (ERROR for
  `missing`, WARN for `suspect`).
- `tests/dagster/test_inventory.py` with fake buckets.
- An operator section on backfilling a missing partition, and correcting the
  wrong `~http://…` partition-key example where the repo repeats it.

**Out of scope** (and where it lands):

- Backfilling the three known gaps found by the full-year sweep (trip_updates
  2026-08-22, 2026-09-05, 2026-09-10). That is an operational action on
  production, tracked on #77.
- Continuous per-run recording (a compaction manifest per partition), fetch-side
  truncation detection, Cloud Monitoring alerting: #92. This check is the
  after-the-fact detector until the manifest exists, and must not pre-empt its
  design.
- Changing `inventory.json`'s published shape. The list is metadata only.
- Auto-launching backfills from the check.

## Implements

- `specs/behaviors/compaction.md` — *Completeness audit (missing partitions)*:
  the contentful threshold, header-only exclusion, `missing` / `suspect`
  classes, the trailing window and compaction grace, listing-only cost, the
  reported fields, and the asset check's severities.
- `specs/architecture.md` — Inventory: `bucket_inventory` also runs the audit.

## Approach

1. **Window.** `missing_partition_window(now, days)` returns the trailing
   `days` UTC dates ending at the newest day whose 02:00 UTC compaction
   schedule fired at least `COMPACTION_GRACE` (24 h) before `now`. At the
   04:00 UTC inventory run on day T that is T-2 back to T-1-days. A test pins
   `COMPACTION_SCHEDULE_HOUR_UTC` to the compaction schedules' cron hour so the
   two cannot drift.
2. **Raw side.** For each (feed type, date, hour), list
   `{feed_type}/date={d}/hour={d}T{HH}:00:00Z/` in the protobuf bucket with
   `match_glob="**.pb"` and `fields="items(name,size),nextPageToken"`,
   aggregating per base64url: total `.pb`, contentful `.pb` (> 20 bytes),
   largest size. The hour prefixes are deterministic (`storage.py`), so no
   discovery listing is needed; a thread pool fans out over the
   3 × days × 24 prefixes. No object is downloaded.
3. **Parquet side.** For each output table and date, list
   `{table}/date={d}/` in the parquet bucket and collect the base64urls that
   have `data.parquet`.
4. **Classify.** Contentful and no partition in any of the asset's output
   tables → `missing` if the largest object is over 1 KB, else `suspect`. Each
   entry carries the decoded URL, `{date}|{url_to_partition_key(url)}`, and
   the asset key(s) to backfill (all four multi-asset members for
   trip_updates).
5. **Asset + check.** `bucket_inventory` takes an optional run config
   (`missing_partition_window_days`, 1–31, default 7), declares a
   `no_missing_partitions` check spec, and yields the materialization plus the
   check result. It runs on both the normal and the empty-bucket path.
6. **Docs.** "Backfilling a missing partition" in the dagster-api skill (the
   home of the backfill command), with the multi-asset caveat; fix the
   partition-key example wherever the `~http://` form appears.

## Validation

- [ ] Spec rule added to `specs/behaviors/compaction.md` with named constants;
      architecture points at it
- [ ] Tests: header-only day not reported; contentful without parquet is
      `missing`; error-body-sized without parquet is `suspect`; parquet present
      (including a sibling multi-asset table for trip_updates) not reported;
      partition key for https and http feeds; trailing window bounds
- [ ] Asset check yields ERROR for `missing`, WARN for `suspect-only`, pass
      when clean (tested by materializing the asset against fakes)
- [ ] `inventory.json` shape unchanged
- [ ] `uv run ruff check src/ tests/`, `uv run ruff format --check src/ tests/`,
      `uv run mypy src/`, `uv run dg check defs`, `uv run pytest tests/` all pass
- [ ] Backfill procedure documented; no `~http://` key example remains in the
      repo's docs
- [ ] A read-only listing against the real raw bucket confirms the
      `match_glob="**.pb"` listing returns only `.pb` objects with sizes

## Risks / unknowns

- **Listing cost.** About half the raw objects are `.meta` sidecars; the glob
  filters them server-side. Cost is still linear in raw objects in the window
  (~300k `.pb`/day fleet-wide), so the window is kept short and capped.
- **Thin margin at 20 bytes.** A real drop at ≤ 20 bytes would hide as
  header-only (fails safe: hides, never invents). Same threshold as the
  reconciliation dashboard.
- **Small real feeds.** A feed whose whole day of real data is under 1 KB per
  snapshot and that lost its partition reads as `suspect`, not `missing`. It
  is still reported (WARN), so nothing goes unseen.

## Notes

## Follow-ups
