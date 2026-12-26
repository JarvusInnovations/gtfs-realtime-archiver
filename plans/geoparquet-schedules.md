---
status: done
depends: [geoparquet]
specs:
  - specs/behaviors/geoparquet.md
  - specs/behaviors/published-artifacts.md
issues: []
pr: 127
---

# Plan: GeoParquet for the schedule stops and shapes files

## Scope

Extend the shipped GeoParquet feature ([geoparquet.md](geoparquet.md)) to the
two schedule files that hold a location, `stops.parquet` and `shapes.parquet`
under `schedules/base64url=<feed>/_feed_digest=<digest>/`, for new versions and
for the versions already in the bucket.

**In scope:**

- Schedule ingest writes each new version's `stops.parquet` and
  `shapes.parquet` as GeoParquet (a WKB Point per row, last column; `geo`
  footer metadata with bbox; the object stamp in the same upload). Every other
  schedule file and `metadata.json` are untouched.
- Text coordinates: parsed as numbers; null, blank or a missing column is an
  absent coordinate, other unparseable text is invalid; both give a null
  geometry. The existing valid-position rule applies.
- The history patch reaches the existing schedule files: `--table` gains
  `schedule_stops` and `schedule_shapes` (in the default set), found by name
  under `schedules/`, sharded by the same name hash, rewritten from themselves
  with the same verification and generation precondition, stamped.
  `dry-run` gains `--anonymous` so it can be run read-only against the public
  bucket, as `status` already can.
- Progress (`status`) and the coverage check on `bucket_inventory` count the
  two schedule tables beside the three realtime tables, with mixed state
  defined by feed digest (the order a glob lists versions in).
- Spec sections that enumerated the three realtime tables, published-artifacts'
  schedule section, README, sizes measured on one real version.

**Out of scope:** running the patch against the real bucket (an operator step
after release); any change to the Cloud Run job definition (its arguments do
not change); the BigQuery schedule external tables, which autodetect their
schema.

## Implements

- [specs/behaviors/geoparquet.md](../specs/behaviors/geoparquet.md) —
  § Schedule tables, and the sections that now cover the schedule files.
- [specs/behaviors/published-artifacts.md](../specs/behaviors/published-artifacts.md)
  — GTFS Schedule extracts: GeoParquet and the patch's additive exception to
  immutable versions.

## Approach

- `geoparquet.py`: two more `GEOMETRY_SPECS` entries (`schedule_stops`,
  `schedule_shapes`); `point_geometries` parses text coordinate columns through
  `coordinates_float64`; `build_geometry` reads a missing source column as all
  null; `spatial_object()` parses both realtime and schedule object names
  (table, feed, date or none, glob order key) and `listing_prefix()` gives each
  table's one listing; `TableCoverage` takes a separate order key so schedule
  feed-tables are mixed by digest and have no dates.
- `geoparquet_patch.py`: listing and coverage through `spatial_object` /
  `listing_prefix`; work order is newest date first, then schedule files by
  descending name; a date bound leaves schedule files out; `--anonymous` on
  `dry-run`.
- `schedule.py`: `write_schedule_version` explodes the archive with
  gtfs-digester into a temporary directory, then uploads each file
  (`metadata.json` last), passing `stops.parquet` and `shapes.parquet` through
  `patch_parquet_bytes` first, so a new file is byte-identical to a patched
  copy of the digester's file.
- `inventory.py`: every listed name goes through `add_object`; check text and
  description name the schedule files; no published JSON changes.

## Validation

- [x] String coordinates parse (decimal, signed, exponent, surrounding
      blanks); null, blank and missing-column coordinates are absent;
      unparseable text is invalid; a stop with no location gets a null geometry
- [x] Schedule shapes rows keep their order and count, one Point per row
- [x] Non-spatial schedule tables (and `metadata.json`) are untouched by
      ingest and by the patch
- [x] Ingest's `stops.parquet`/`shapes.parquet` carry `geometry`, `geo` and
      the stamp in the same upload, byte-identical to the patch's output from
      the digester's file; `metadata.json` is uploaded last
- [x] The patch's verification refuses a schedule file whose other columns
      would change, and the object is left untouched
- [x] `dry-run` and `status` count the two schedule tables; a stamped file is
      skipped from the listing alone (idempotent rerun)
- [x] The 32-task hash sharding covers the schedule files; default `--table`
      set includes them; the job definition needs no change
- [x] Coverage metadata and `geoparquet_complete` count the schedule tables
      (mixed by digest, no dates); `inventory.json` and `schedules.json`
      shapes unchanged
- [x] One real schedule version patched locally and verified with DuckDB
      spatial: `typeof(geometry)` is a geometry, `geo` key with bbox, row
      counts match, every original column equal to the source
- [x] Real read-only `dry-run` and `status` against the public bucket report
      the schedule counts and bytes
- [x] CI green: ruff, ruff format, mypy strict, `dg check defs`, pytest

## Risks / unknowns

- **BigQuery schedule external tables** autodetect their schema over
  `schedules/*/<table>.parquet`; how they present `geometry` (or whether a
  mix of files with and without it reads cleanly) is BigQuery's choice and
  unconfirmed.
- **Storage tiers**: many schedule files are Nearline or Coldline; rewriting
  them restarts their lifecycle clock and bills early deletion and retrieval,
  as for the realtime files (small: the two files total under 1 GB).

## Notes

**Real files, surveyed read-only** (anonymous footer reads of every listed
file, 2026-12-26): 870 `stops.parquet` and 869 `shapes.parquet`. Every one has
its coordinate columns, all as `string`, one row group, and only the
`ARROW:schema` key. None has `geometry` yet and none is stamped. One version
has no `shapes.parquet`, and one version directory holds only `metadata.json`.
The files are spread across Standard, Nearline and Coldline. The largest
`shapes.parquet` has 987,992 rows.

**Measured on one real version** (the one with the largest `shapes.parquet`),
patched locally with `patch_parquet_bytes`, full verification included:

| File | Rows | Before | After | Change | Null geometry | Local time |
| --- | --- | --- | --- | --- | --- | --- |
| `stops.parquet` | 13,776 | 446,556 B | 557,623 B | +24.9% | 0 | 1.0 s |
| `shapes.parquet` | 987,992 | 6,392,924 B | 9,010,860 B | +41.0% | 0 | 14.9 s |

Peak memory was 0.55 GB. Recompressing at zstd 9 alone gives 404,335 B and
5,678,957 B. The geometry column is 152,947 B and 3,331,567 B compressed.
DuckDB 1.5.5 with `spatial` read both as `GEOMETRY('OGC:CRS84')`. The `geo` key
carried `["Point"]` and a bbox. Row counts matched. A row-by-row
`IS DISTINCT FROM` over every original column found 0 differing rows, and
`ST_Equals(geometry, ST_Point(TRY_CAST(lon), TRY_CAST(lat)))` held on every row.

**The real bucket, read-only, at the anonymous `status` and `dry-run`
(2026-12-26).** `status`: `schedule_stops` 870 total, 0 stamped, 31 feeds,
0 mixed; `schedule_shapes` 869, 0 stamped, 31 feeds, 0 mixed. All realtime
files are already stamped (5,461 / 200 / 216). `dry-run --table schedule_stops
--table schedule_shapes`: 1,739 seen, 1,739 would patch, 0 would stamp, 0
failed, 731,674,863 bytes (49.8 MB stops, 681.9 MB shapes). Over 32 shards the
real names give 48 to 67 files per task (9.4 to 37.9 MB).

**Decisions.**
- *Absent vs invalid for text*: null, blank (GTFS omits a value as an empty
  field, which gtfs-digester keeps as `""`) and a missing column are absent.
  Non-number text becomes NaN, so the existing valid-position rule counts it
  invalid. The number grammar is a strict decimal with optional exponent,
  ASCII digits only. That is narrower than Python `float()`, which also takes
  `1_0`, `inf` and `nan`.
- *Mixed by digest*: a glob over a feed's versions lists them by digest, so the
  existing "earlier stamped, later not" rule uses the digest as the order key.
  The patch works schedule files in descending name order so the first-listed
  version changes last. Schedule tables report no unstamped date span.
- *Date bounds leave schedule files out*, so a one-week realtime canary never
  touches the schedule area.
- *Ingest reuses the patch's rewrite* instead of writing GeoParquet itself, so
  new and patched schedule files are the same bytes and verification runs on
  every new version. The rewrite lives in `geoparquet_patch.py`, which imports
  from `defs.assets`, so `schedule.py` imports it inside the function to avoid
  a cycle.
- *Content types are fixed, not guessed*: CI's MIME table maps `.parquet` to
  `application/vnd.apache.parquet` and the dev host's maps it to nothing. The
  uploads use the types the existing objects carry (`application/octet-stream`;
  `application/json` for `metadata.json`).
- *`dry-run --anonymous`* was added so the real dry-run could be run read-only
  without credentials. `patch` does not take it.

**Run commands** (operator, after release and deploy; none run here):

```bash
gcloud run jobs execute geoparquet-patch --region us-central1 --tasks 32 \
  --args "patch,--table,schedule_stops,--table,schedule_shapes"
uv run python -m dagster_pipeline.geoparquet_patch status --bucket parquet.gtfsrt.io --anonymous
```

Plain `--args patch` would do the same, since every realtime file is already
stamped and is skipped from the listing.

## Follow-ups

- Tracked as: the operator patch run over the schedule files (commands in
  Notes), then `status` at 0 remaining and `geoparquet_complete` green. Needs
  the release deployed first.
- Tracked as: confirm how the BigQuery schedule external tables
  (`gtfs_schedule.stops`, `gtfs_schedule.shapes`, autodetected) present
  `geometry` after the patch (Risks).
