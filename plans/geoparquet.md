---
status: in-progress
depends: []
specs:
  - specs/behaviors/geoparquet.md
  - specs/behaviors/compaction.md
  - specs/behaviors/published-artifacts.md
issues: []
---

# Plan: GeoParquet for vehicle positions, stops and shapes

## Scope

Make `vehicle_positions`, `stops` and `shapes` files valid GeoParquet 1.1, for
new days and for history, and make the progress of the history patch readable
from the bucket itself.

**In scope:**

- `geometry` (WKB, last column, nullable) derived only from the row's own
  columns, plus the `geo` file metadata with `bbox`, written by compaction.
- The column registry (`schemas.py`, `DERIVED_COLUMNS`) and the field-coverage
  manifest (`DERIVED` entries), the BigQuery external table DDL (`BYTES`).
- `geoparquet_patch_job`: one-off, restartable, verify-then-conditionally-replace
  rewrite of existing files from themselves, with `dry_run` / `patch` /
  `status` modes.
- Tracking progress (owner addition during the build): the `geoparquet`
  object-metadata stamp set in the same upload by compaction and the patch job,
  metadata-only stamping of already-valid files, `status` mode and a read-only
  status CLI, per-table coverage on `bucket_inventory`, and the
  `geoparquet_complete` asset check.
- Spec corrections where the 1.1 text or the code disagreed with the draft
  spec; README; size measured on real data.

**Out of scope:** running the patch against the real bucket (an operator step
after release); `tofu apply`; a bbox covering column (the spec says why).

## Implements

- [specs/behaviors/geoparquet.md](../specs/behaviors/geoparquet.md) — whole.
- [specs/behaviors/compaction.md](../specs/behaviors/compaction.md) — column
  registry and tables gain the derived `geometry`.
- [specs/behaviors/published-artifacts.md](../specs/behaviors/published-artifacts.md)
  — the change flagged additive, with the stamp and the in-repo consumer search.

## Approach

- `defs/assets/geoparquet.py` holds everything both writers share: point and
  LineString WKB, the polyline decoder, the valid-position rule, per-table
  `GeometryStats` (absent vs invalid nulls, running bbox), the `geo` JSON,
  writer settings, the stamp and `GeoParquetCoverage`.
- Compaction adds `geometry` per batch after `from_pylist` and the `geo` key
  through `ParquetWriter.add_key_value_metadata` before close; the upload sets
  the stamp as object metadata.
- The patch job lists per table (optionally per date and feed), skips stamped
  objects from the listing, reads only the footer of unstamped ones, rewrites
  row group by row group, verifies, and uploads with `if_generation_match`.
- Coverage on `bucket_inventory` reuses the asset's existing full listing; it
  stays out of `inventory.json`, whose per-feed array has no place for it.

## Validation

- [ ] WKB bytes for known points and a known polyline match shapely; the
      decoder matches the algorithm's documented example
- [ ] Valid-position rule, null handling (absent vs invalid), `geo` content,
      bbox and its omission when all null are tested
- [ ] Compaction writes a file GeoPandas and DuckDB open as geometry, with the
      stamp on the same upload
- [ ] Patch job tests: skip-if-stamped (no read), valid-unstamped stamped in
      place, verification failure leaves the file untouched, generation
      precondition path, dry run, every pre-existing column byte-for-byte equal
- [ ] Status mode and CLI (one listing per table, JSON), coverage metadata and
      the `geoparquet_complete` check (red with count and oldest date, green
      when stamped)
- [ ] Field-coverage manifest and BigQuery DDL parity tests updated;
      `tofu fmt` and `tofu validate` clean (no apply)
- [ ] Size measured on one real day per table, read-only (numbers in Notes)
- [ ] CI suite green: ruff, ruff format, mypy strict, `dg check defs`, pytest

## Risks / unknowns

- **BigQuery** documents GeoParquet for load jobs (GEOGRAPHY by default, BYTES
  with an explicit schema); the external tables' explicit `BYTES` has not been
  confirmed against a live table because nothing was applied.
- **Patch cost and time** are set by the bucket, not by code: see Notes.
- **`shapes` grows a lot in proportion** (WKB vs polyline text); small in bytes.

## Notes

**Measured on real data (read-only, 2026-12-25).** One public file per table
for 2026-12-23 was downloaded from the parquet bucket and patched locally with
`patch_parquet_bytes` (rewrite, then full verification); nothing was written
to any bucket.

| Table (feed) | Rows | Row groups | Before | After | Change | Null geometry | Local time |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `vehicle_positions` (largest VP feed in the inventory, MTA bus) | 6,075,629 | 2,880 | 222,914,153 B | 258,388,157 B | +15.9% | 0 absent, 0 invalid | 122 s |
| `shapes` (larger of the two feeds publishing shapes) | 47,513 | 4,321 | 41,418,127 B | 102,447,292 B | +147.4% | 0 absent, 0 invalid | 88 s |
| `stops` (same feed) | 4,319 | 4,319 | 21,129,751 B | 21,618,145 B | +2.3% | 0 absent, 0 invalid | 37 s |

DuckDB 1.5.5 read all three as `GEOMETRY('OGC:CRS84')` (Point, LineString,
Point) with every row non-null; `LOAD spatial` gave working `ST_X`/`ST_Y`/
`ST_NPoints`; `union_by_name` over the original plus patched `vehicle_positions`
file returned 12,151,258 rows with 6,075,629 geometries. GeoPandas read the
stops file with CRS `OGC:CRS84`. Footers are large (10.7 to 13.0 MB, one row
group per snapshot) and grow 2 to 3% with the new column. Peak memory for the
222 MB file was about 1.1 GB (run workers have 4 GiB).

**Dictionary off for `geometry`.** On the first 400 row groups of the VP file
the geometry column was 5.91 MB with dictionary encoding and 4.75 MB without
(-20%); for shapes the two were equal. The whole VP file went from +19.8% to
+15.9%. Statistics are off for `geometry` too.

**The real bucket, counted read-only** (anonymous listing, 2026-12-25): 5,442
`vehicle_positions` files (2026-01-04..2026-12-24; 96.0 GB Standard, 75.2 GB
Nearline, 91.9 GB Coldline), 198 `stops` (3.8 GB) and 214 `shapes` (9.8 GB)
files since 2026-08-06; 5,854 objects, about 277 GB, none stamped. At the
local rates above the patch is roughly 48 hours of single-threaded work
(about 40 of it `vehicle_positions`), so run it by date range in several
`patch` runs from the deployed instance; it is restartable. Storage grows by
about 57 GB. Bills that follow from the bucket's tiers: retrieval of 75 GB
Nearline and 92 GB Coldline, and early-deletion charges for objects inside
their minimum duration (about 1,283 Coldline objects, 59 GB, and 551 Nearline
objects, 28 GB, judged by creation time). At list prices these are a few
dollars; running it from outside Google Cloud would add internet egress on
~277 GB down and ~334 GB up, which is why the spec says run it from the
deployed instance.

**Spec corrections** are in the spec commit message and summarized in the PR.
The owner's tracking addition (stamp, status, coverage, check) arrived mid-build
and is built in this PR.

## Follow-ups
