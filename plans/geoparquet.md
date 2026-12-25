---
status: done
depends: []
specs:
  - specs/behaviors/geoparquet.md
  - specs/behaviors/compaction.md
  - specs/behaviors/published-artifacts.md
issues: []
pr: 122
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
- The history patch (`python -m dagster_pipeline.geoparquet_patch`): one-off,
  restartable, verify-then-conditionally-replace rewrite of existing files from
  themselves, with `status` / `dry-run` / `patch` commands, run as ONE Cloud
  Run job with many tasks sharded by a stable hash of the FEED-TABLE
  (`(table, base64url)`; `CLOUD_RUN_TASK_INDEX`/`COUNT`, or `--shard i/n`),
  patching each feed-table strictly newest date first and stopping it at the
  first failure; the job, its service
  account (object access on the parquet bucket only) and no schedule in
  `tf/geoparquet_patch.tf` (owner addition; not applied). Not a Dagster job.
- Tracking progress (owner addition during the build): the `geoparquet`
  object-metadata stamp set in the same upload by compaction and the patch job,
  metadata-only stamping of already-valid files, a read-only `status` command
  (JSON with `--json`), per-table coverage on `bucket_inventory`, and the
  `geoparquet_complete` asset check.
- The ordering rule (owner addition after a consumer-safety finding): plain
  glob readers take the oldest file's schema, so a feed-table gains `geometry`
  newest date first; compaction defers GeoParquet when re-materializing an old
  date whose feed-table still has a newer unstamped file; `status` and the check
  count unsafe feed-tables.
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
- The patch lists per table (optionally per date and feed), skips stamped
  objects from the listing, reads only the footer of unstamped ones, rewrites
  row group by row group, verifies, and uploads with `if_generation_match`.
- Coverage on `bucket_inventory` reuses the asset's existing full listing; it
  stays out of `inventory.json`, whose per-feed array has no place for it.

## Validation

- [x] WKB bytes for known points and a known polyline match shapely; the
      decoder matches the algorithm's documented example
- [x] Valid-position rule, null handling (absent vs invalid), `geo` content,
      bbox and its omission when all null are tested
- [x] Compaction writes a file GeoPandas and DuckDB open as geometry, with the
      stamp on the same upload
- [x] Patch job tests: skip-if-stamped (no read), valid-unstamped stamped in
      place, verification failure leaves the file untouched, generation
      precondition path, dry run, every pre-existing column byte-for-byte equal
- [x] Sharding by feed-table: shards partition feed-tables disjointly and
      stably, every date of a feed-table lands in one shard, env and `--shard`
      both work, every object is patched exactly once across tasks, a rerun
      task is a no-op, a failing file makes the task exit non-zero
- [x] Ordering: dates patched newest first with a re-list before each; a newer
      unstamped file written meanwhile is patched before anything older; a
      verification failure or a changed-underneath file stops the feed-table
      and leaves every older date untouched (bucket never unsafe); compaction
      re-materializing an old date with a newer unstamped date writes plain,
      unstamped Parquet, and GeoParquet once the newer date is stamped
- [x] `status` command (one listing per table, JSON, unsafe feed-table
      count), coverage metadata and the `geoparquet_complete` check (red with
      count, oldest date and any unsafe feed-tables named first, green
      when stamped)
- [x] Field-coverage manifest and BigQuery DDL parity tests updated; the
      Cloud Run job in tofu; `tofu fmt` and `tofu validate` clean (no apply)
- [x] Size measured on one real day per table, read-only (numbers in Notes)
- [x] CI suite green: ruff, ruff format, mypy strict, `dg check defs`, pytest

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
(about 40 of it `vehicle_positions`). Sharding by feed-table makes the
largest feed the floor on wall time: its 299 files, 57.0 GB, are patched in
order by one task, about 8.7 hours at our measured 0.55 s/MB (about 6 hours
at the prototype's 0.385 s/MB without verification), and two large feeds can
hash to the same task (the largest pair would be about 13.7 hours). With
object sharding it would have been about 1.5 hours per task across 32 tasks.
The feed sizes, from one listing on 2026-12-25: 22 `vehicle_positions` feeds
(largest 57.0, 32.7, 24.6, 22.1 GB), 4 `shapes` (6.7, 2.1, 1.0 GB, tiny), 3
`stops` (2.7, 1.0 GB, tiny); 0 unsafe feed-tables. It is restartable. Storage grows by
about 57 GB. Bills that follow from the bucket's tiers: retrieval of 75 GB
Nearline and 92 GB Coldline, and early-deletion charges for objects inside
their minimum duration (about 1,283 Coldline objects, 59 GB, and 551 Nearline
objects, 28 GB, judged by creation time). At list prices these are a few
dollars; running it from outside Google Cloud would add internet egress on
~277 GB down and ~334 GB up, which is why it runs as a Cloud Run job in the
bucket's region.

**Owner's prototype measurements** (recorded for comparison; the units
match ours once GB is read as GiB): the three tables hold 5,442 + 214 + 198 =
5,854 files, 245 + 9.2 + 3.5 ≈ 258 GiB (trip_updates, untouched, 1,493 GiB);
`vehicle_positions` files have about 900 rows per row group; rewriting 34 MB,
154 MB and 226 MB VP files at zstd 9 took 28 s, 68 s and 87 s on one core and
grew them 9.6%, 19.4% and 19.7%; DELTA_BYTE_ARRAY on geometry only took 19.4%
to 17.6%. Ours agree: the same 5,854 objects and 276.6 GB (= 257.6 GiB); our
226 MB-class file took 122 s because it includes the full re-read verification.

**Cutting the growth (geometry column only; existing columns, row order and
row groups untouched).** Measured on the first 600 row groups of each real file,
geometry bytes as a share of the original file:

| Geometry encoding | VP | shapes |
| --- | --- | --- |
| dictionary (pyarrow default), zstd 9 | 20.3% | 214.3% |
| DELTA_BYTE_ARRAY, zstd 9 | 19.2% | 213.7% |
| DELTA_BYTE_ARRAY, zstd 19 | 18.0% | 185.8% |
| DELTA_LENGTH_BYTE_ARRAY, zstd 9 | 16.4% | 213.8% |
| **plain, no dictionary, zstd 9 (built)** | **16.3%** | **213.8%** |
| plain, no dictionary, zstd 19 | 15.6% | 185.8% |

Turning dictionary encoding off for `geometry` is the material, free cut and is
built: it beats the prototype's DELTA_BYTE_ARRAY result (17.6%) and took the
whole real VP file from +19.8% to +15.9%. A higher zstd level on the geometry
column only (pyarrow takes a per-column level) would take VP about 0.7 points
further and shapes about 28 points, at a higher write cost per file that was not
measured; proposed, not built, since compaction would pay it daily. Little more
is available within GeoParquet: WKB must be `BYTE_ARRAY` (so no fixed-width
byte-stream-split), and the remaining cost is the two float64 coordinates per
row in ~900-row row groups.

**Soft delete.** The parquet bucket has a 7-day soft-delete policy, so every
generation the patch replaces is kept, restorable and billed, for a week. That
is the rollback window for a bad patch, and roughly the bucket's patched bytes
(~277 GB) are billed twice for that week.

**Run commands** (operator; none of these have been run):

```bash
# 1. Status, read-only, from anywhere
uv run python -m dagster_pipeline.geoparquet_patch status --bucket parquet.gtfsrt.io --anonymous --json

# 2. Canary: one feed, its most recent week, one task (newest first; there
#    is no end date, because every newer date must be patched first anyway)
gcloud run jobs execute geoparquet-patch --region us-central1 --tasks 1 \
  --args "patch,--table,vehicle_positions,--feed-url,<feed url>,--start-date,<a week ago>"

# 3. Full run: 16 tasks (bounded by 29 feed-tables); rerun any task safely
gcloud run jobs execute geoparquet-patch --region us-central1 --tasks 16 --args patch
```

The tofu has the job's defaults (16 tasks, 16 in parallel, 1 vCPU / 4 GiB,
24-hour task timeout to cover the largest feed, one retry, default args
`dry-run`). Note that the
release's `deploy.yaml` runs a full `tofu apply`, so releasing this PR creates
the job and its service account; they stay idle until executed.

**Spec corrections** are in the spec commit message and summarized in the PR.
The owner's tracking addition (stamp, status, coverage, check) arrived mid-build
and is built in this PR.

**Ordering (owner's consumer-safety finding, DuckDB 2.0.1).** A plain glob
read without `union_by_name` takes the oldest file's schema; it ignores a
column only newer files have, and fails ("schema mismatch in glob") when the
oldest has a column a newer file lacks. Built: feed-table sharding,
newest-first with a re-list before every file, stop on failure or change,
`--end-date` removed (a newest bound cannot be honoured safely), unsafe counts
in `status` and the check. For compaction I chose deferral over the suggested
"write GeoParquet and flag it": re-materializing an old date while a newer date
of its feed-table is unstamped writes plain, unstamped Parquet, so the hazard is
never created, and the patch brings the file up in order later. Cost: one
glob-filtered listing per spatial table per compaction run.

**Build notes.** The draft spec's patch job was first built as a Dagster op;
the owner then moved it to a sharded Cloud Run job to keep it out of Dagster's
run history, and the op was removed in the same PR. A staging slip put the
module move into the tf commit (620054c); the next commit completes it. The
BigQuery `BYTES` declaration is unconfirmed against a live external table
(Risks). External consumer repos named by the published-artifacts change
process (transit-lake, gtfsrt-sandbox) were not searched in this build; the
change is additive, which the process says needs no coordination.

## Follow-ups

- Tracked as: the operator patch run (canary, then the full run, then the
  `geoparquet_complete` check going green) — commands in Notes; needs the
  release deployed first so the job exists.
- Tracked as: owner decision on a higher zstd level for the geometry column
  only (Notes, "Cutting the growth"); not built.
- Tracked as: confirm `geometry` reads as `BYTES` on the live BigQuery
  external tables after the release apply.
