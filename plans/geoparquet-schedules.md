---
status: in-progress
depends: [geoparquet]
specs:
  - specs/behaviors/geoparquet.md
  - specs/behaviors/published-artifacts.md
issues: []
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

- [ ] String coordinates parse (decimal, signed, exponent, surrounding
      blanks); null, blank and missing-column coordinates are absent;
      unparseable text is invalid; a stop with no location gets a null geometry
- [ ] Schedule shapes rows keep their order and count, one Point per row
- [ ] Non-spatial schedule tables (and `metadata.json`) are untouched by
      ingest and by the patch
- [ ] Ingest's `stops.parquet`/`shapes.parquet` carry `geometry`, `geo` and
      the stamp in the same upload, byte-identical to the patch's output from
      the digester's file; `metadata.json` is uploaded last
- [ ] The patch's verification refuses a schedule file whose other columns
      would change, and the object is left untouched
- [ ] `dry-run` and `status` count the two schedule tables; a stamped file is
      skipped from the listing alone (idempotent rerun)
- [ ] The 32-task hash sharding covers the schedule files; default `--table`
      set includes them; the job definition needs no change
- [ ] Coverage metadata and `geoparquet_complete` count the schedule tables
      (mixed by digest, no dates); `inventory.json` and `schedules.json`
      shapes unchanged
- [ ] One real schedule version patched locally and verified with DuckDB
      spatial: `typeof(geometry)` is a geometry, `geo` key with bbox, row
      counts match, every original column equal to the source
- [ ] Real read-only `dry-run` and `status` against the public bucket report
      the schedule counts and bytes
- [ ] CI green: ruff, ruff format, mypy strict, `dg check defs`, pytest

## Risks / unknowns

- **BigQuery schedule external tables** autodetect their schema over
  `schedules/*/<table>.parquet`; how they present `geometry` (or whether a
  mix of files with and without it reads cleanly) is BigQuery's choice and
  unconfirmed.
- **Storage tiers**: many schedule files are Nearline or Coldline; rewriting
  them restarts their lifecycle clock and bills early deletion and retrieval,
  as for the realtime files (small: the two files total under 1 GB).

## Notes

## Follow-ups
