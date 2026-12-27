# Behavior: GeoParquet (spatial tables open as spatial data)

## Rule

Every published parquet file whose table holds a location, realtime or
schedule, is a valid
**GeoParquet 1.1** file: it carries a `geometry` column and the file-level `geo`
metadata that names it. A reader that knows GeoParquet (DuckDB, GeoPandas,
QGIS, GDAL) opens the file as spatial data with no setup. A reader that does
not sees one more binary column and is otherwise unaffected.

This is an **additive** change to a published contract
([published-artifacts.md](published-artifacts.md),
[principle](../principles.md#published-artifacts-evolve-additively)): no path,
existing column, type or value changes. The scalar coordinate columns stay,
and stay authoritative.

## Applies to

| Table | Geometry | Built from | Null when |
| --- | --- | --- | --- |
| `vehicle_positions` | Point | `longitude`, `latitude` | either is null, or the pair is not a valid position (below) |
| `stops` | Point | `stop_lon`, `stop_lat` | either is null, or the pair is not valid |
| `shapes` | LineString | `encoded_polyline` | the string is null, empty, does not decode, decodes to fewer than two points, or has a point that is not valid |

`trip_updates`, `service_alerts` and `trip_modifications` hold no location.
They get no `geometry` column and no `geo` metadata, and stay plain Parquet.

### Schedule tables

The schedule area (`schedules/base64url=<feed>/_feed_digest=<digest>/`) holds
one parquet file per GTFS table per schedule version. Two of those tables hold
a location, and the same rule applies to them:

| File | Geometry | Built from | Null when |
| --- | --- | --- | --- |
| `stops.parquet` | Point | `stop_lon`, `stop_lat` | either is null or absent, or the pair is not a valid position |
| `shapes.parquet` | Point | `shape_pt_lon`, `shape_pt_lat` | either is null or absent, or the pair is not a valid position |

- **One geometry per row.** A row of GTFS `shapes.txt` is one point of a
  shape, so its geometry is that point. The table keeps its grain: a line per
  `shape_id` is a query over these rows ordered by `shape_pt_sequence`, not a
  different table. This differs from the realtime `shapes` table above, whose
  rows are whole shapes and carry a LineString.
- **Coordinates are read as GTFS gives them.** The columns may arrive as text.
  A value that does not parse as a number is treated as null. A stop with no
  coordinates (a generic node or boarding area may omit them) gets a null
  geometry.
- **Every other schedule table stays plain Parquet.** None holds a location.
- **`metadata.json` is unchanged.** The `geo` metadata is in each parquet
  file's footer, as for the realtime tables.

Schedule files are written once per version and never rewritten by compaction.
Schedule ingest writes every new version's `stops.parquet` and
`shapes.parquet` as GeoParquet (§ New schedule versions).

The status report and the coverage check count these files too, as
`schedule_stops` and `schedule_shapes`, beside the three realtime tables.

Code: `src/dagster_pipeline/defs/assets/geoparquet.py` (geometry, metadata,
the rewrite from itself, stamp, coverage, and the object names of every
spatial table), `compaction.py` (new days), `schedule.py` (new schedule
versions), `geoparquet_status.py` (the read-only status report, a CLI), and
the coverage check on `bucket_inventory` (`inventory.py`).

## The geometry column

- Name: `geometry`. Type: Parquet `BYTE_ARRAY` (Arrow `binary`), nullable. It
  is the **last** column of the table, so positional readers of the earlier
  columns are undisturbed.
- Encoding: **WKB**, two dimensions, little-endian. This is the OGC Simple
  Features WKB GeoParquet names, which for 2D geometries is byte-for-byte the
  ISO (SQL/MM) WKB too. A Point is 21 bytes. WKB is chosen over the GeoArrow
  encodings 1.1 also allows because every GeoParquet reader accepts it, and
  BigQuery reads it as `BYTES` that `ST_GEOGFROMWKB` converts.
- Coordinates are x = longitude, y = latitude, in degrees, as `float64`, with
  no rounding and no reprojection: widened from the stored `float32` in the
  realtime tables, and parsed from the decimal text in the schedule files (the
  nearest `float64`, as any reader parsing the text gets). The geometry is
  therefore exactly the point the scalar columns name, and can always be
  recomputed from them.
- **A geometry is derived only from other columns of the same row.** Nothing
  is read from the raw protobuf for it. That is what lets a file be rewritten
  as GeoParquet from itself (§ Rewriting a file from itself).
- Written without column statistics and without dictionary encoding. Min/max
  over WKB bytes cannot prune anything, and for LineStrings each row group's
  statistic would repeat whole polylines in the footer. Positions rarely
  repeat within a row group; on a real `vehicle_positions` day the plain
  encoding was about 20% smaller than the dictionary attempt. Every other
  column keeps compaction's existing settings. Not DELTA_BYTE_ARRAY, because
  plain encoding measured smaller on `vehicle_positions` (16.3% against 19.2%
  of the file, in `plans/geoparquet.md`).

### Valid position

A pair is a position when both values are finite, longitude is within
[-180, 180] and latitude within [-90, 90]. Anything else yields a null
geometry. The scalar columns keep whatever the feed sent
([compaction.md § Complete-capture policy](compaction.md)): the geometry
column never "fixes" a value, it only declines to draw one.

`(0, 0)` is a valid position by this rule and gets a geometry. Feeds do send it
for "unknown", and consumers already filter it on the scalar columns; deciding
it is not a position would be a semantic judgment this layer does not make.

### Shapes

`encoded_polyline` is decoded with the Encoded Polyline Algorithm at precision
5 (degrees × 10⁵). GTFS Realtime states no precision of its own: the
`Shape.encoded_polyline` comment points at Google's algorithm page, and that
algorithm is defined at 10⁵. GTFS Realtime also requires at least two points.
Decoded points are (latitude, longitude) pairs and are written as
(x = longitude, y = latitude). A string that is empty, fails to decode
(a character outside the algorithm's alphabet, a value cut off mid-chunk), has
fewer than two points, or has a point outside the valid ranges yields a null
geometry for that row and is counted as invalid (§ Reporting); it never fails
the partition.

## The `geo` metadata

One key, `geo`, in the Parquet file's key-value metadata, holding UTF-8 JSON:

```json
{
  "version": "1.1.0",
  "primary_column": "geometry",
  "columns": {
    "geometry": {
      "encoding": "WKB",
      "geometry_types": ["Point"],
      "bbox": [xmin, ymin, xmax, ymax]
    }
  }
}
```

- `geometry_types` is `["Point"]` for `vehicle_positions`, `stops` and both
  schedule files, and `["LineString"]` for the realtime `shapes`.
- `crs` is **omitted**. Per GeoParquet 1.1, a missing `crs` means coordinates
  are longitude, latitude on the WGS84 datum, and the default is OGC:CRS84 for
  CRS-aware readers. That is what GTFS Realtime positions are ("degrees North/
  East, in the WGS-84 coordinate system").
- `edges` is **omitted**, so readers take the default, `planar`. A shape's
  segments are straight lines in longitude/latitude, as the polyline draws them.
- `bbox` is the extent of the file's non-null geometries, computed as the plain
  minimum and maximum of every coordinate. GeoParquet takes the bbox format
  from RFC 7946 § 5, which also allows a west > east box for data crossing the
  antimeridian; these files never write that form. A plain min/max box always
  contains every geometry, and no feed archived today crosses the
  antimeridian. `bbox` is omitted when every geometry in the file is null (it
  is optional in GeoParquet).
- No other key of the file's metadata is added or removed, and none changes
  except `ARROW:schema`, the Arrow writer's serialized schema, which is
  necessarily rewritten to describe the one new column.

### Not included: a bounding-box covering column

GeoParquet 1.1's optional `covering.bbox` (a per-row struct of four floats)
lets a reader skip row groups by area using column statistics. These files are
written in time order within a feed, so a row group spans the whole service
area and the statistics would prune almost nothing, at the cost of four more
columns on the largest table. It is left out. If files are ever ordered
spatially this is the place to revisit it.

## New days: compaction

The compaction step builds `geometry` for each batch from the batch's own
columns and writes the `geo` metadata when it closes the file (the `bbox` is
accumulated across batches). Validity and the extent are computed with Arrow
compute kernels; each WKB value is one `struct.pack` call. No new runtime
dependency is needed: the point encoder and the polyline decoder live in the
repo. The upload carries the object stamp (§ The stamp).

Compaction always writes GeoParquet with the stamp, for every date it
materializes, old or new. It never reads or checks the files already in the
bucket to decide how to write.

The column registry (`schemas.py`) declares `geometry` on the three realtime
tables, and the field-coverage manifest marks it as derived, not as a protobuf
field. The schedule files have no entry there: their columns are whatever
gtfs-digester writes for each GTFS file.

## New schedule versions: schedule ingest

Schedule ingest explodes a new version with gtfs-digester into a local
directory, then uploads each file, `metadata.json` (the version's commit
marker) last, as gtfs-digester orders its own writes. Before upload,
`stops.parquet` and `shapes.parquet` are rewritten from themselves
(§ Rewriting a file from itself), verification included, and their uploads
carry the stamp. Every other file, and `metadata.json`, is uploaded as
gtfs-digester wrote it. The ingest's materialization metadata carries the
geometry counts per table (§ Reporting).

## Rewriting a file from itself

A gtfs-digester schedule file becomes GeoParquet by being rewritten **from
itself**: read the parquet file, add `geometry` computed from its own columns,
write the `geo` metadata. The rewrite (`rewrite_as_geoparquet` in
`geoparquet.py`):

- Streams row groups, keeps row-group boundaries and row order, writes with
  compaction's settings (zstd level 9), and appends `geometry` as the last
  column.
- Carries every key of the file's key-value metadata except `ARROW:schema`,
  which the writer regenerates to describe the new column.
- **Verifies before it returns:** the new file has the same row count and the
  same row groups, the same schema (field metadata included) plus exactly one
  last `geometry` column, the same key-value metadata apart from `geo` and
  `ARROW:schema`, and every pre-existing column compares equal to the original,
  value for value, nulls included, with floats compared bit for bit (so `NaN`
  matches itself). A file that fails verification is an error: schedule ingest
  fails before it uploads that file or the version's `metadata.json`, so the
  version is never committed.

## History

Files written before GeoParquet was introduced were converted once, in place,
by a one-off backfill that rewrote each from itself with the verification
above and stamped it. It finished with every file of the five spatial tables
stamped and none remaining, and the backfill command and the Cloud Run job
that ran it were then removed. Every spatial file in the bucket is GeoParquet,
and every file of a feed-table has `geometry`. No backfill runs, and nothing
in the pipeline treats a file without `geometry` as an expected state: the
coverage check (§ The stamp) reports one as a failure.

## The stamp

Whether a file is GeoParquet is read from the bucket itself, never from run
logs.

- **The stamp.** Every file written as GeoParquet carries the custom object
  metadata `geoparquet: 1.1.0` on its GCS object (the key is `geoparquet`, the
  value the GeoParquet version the file conforms to; it reads back as the
  `x-goog-meta-geoparquet` header). Compaction sets it when it writes a day,
  and schedule ingest when it writes a new version's `stops.parquet` and
  `shapes.parquet`. In both cases it is set **in the same upload as the
  content**, so content and stamp cannot disagree.
- **Status.** A read-only command does one bucket listing per table (listings
  carry object metadata) and reports, per table (the three realtime tables,
  `schedule_stops` and `schedule_shapes`): total files, stamped, remaining,
  the oldest and newest unstamped dates (none for the schedule tables, which
  have no date), and the number of feed-tables (one table, one feed). Output
  is a table or, with `--json`, JSON. It needs no Dagster and, with
  `--anonymous`, no credentials (the bucket is public):
  `uv run python -m dagster_pipeline.geoparquet_status --bucket <parquet bucket> [--json] [--anonymous]`
- **Daily coverage.** `bucket_inventory` already lists the whole parquet
  bucket once a day. It counts the stamp from that same listing and records
  per-table coverage, the two schedule tables included, as materialization
  metadata (`geoparquet_coverage`). It is not added to `inventory.json`: that
  artifact is an array of per-feed objects over the three primary tables only
  (it leaves out `stops` and `shapes`), so per-table coverage has no place in
  its published shape. Nor is it added to `schedules.json`, an array of
  per-feed version lists whose entries come from `metadata.json`; coverage is
  per table, not per version, and has no place there either.
- **Red/green.** The `geoparquet_complete` asset check on `bucket_inventory`
  fails at ERROR severity when any `vehicle_positions`, `stops` or `shapes`
  file, or any schedule `stops.parquet` or `shapes.parquet`, lacks the stamp,
  with the unstamped count, the oldest unstamped date (empty when only
  schedule files are unstamped) and the per-table coverage in its metadata.
  Pass/fail is only "every file stamped". It is green today; red means
  something wrote a spatial file without the stamp, a regression in a writer.

## Reporting

Compaction's partition metadata and schedule ingest's materialization
metadata (`geometry`, keyed by table) both carry, per
table: rows (`geometry_rows`), rows with a geometry (`geometry_non_null`),
rows with a null geometry (`geometry_null`), and of those how many were null
because the source was absent (`geometry_null_absent`) versus present but
invalid (`geometry_null_invalid`: a coordinate out of range or not finite, a
polyline that did not decode). In the schedule files a coordinate is absent
when it is null, blank, or its column is missing from the file, and invalid
when it is text that does not parse as a number. A rise in the invalid count
for a feed is a data-quality signal about that feed.

## Consumers

- **DuckDB** 1.5 and later reads `geometry` as `GEOMETRY('OGC:CRS84')` with no
  extension loaded; the `spatial` extension adds the `ST_` functions.
  **GeoPandas**, **QGIS** and **GDAL** read it as geometry natively.
- **BigQuery external tables** (`tf/bigquery.tf`): the column is declared
  `BYTES`; `ST_GEOGFROMWKB(geometry)` gives a `GEOGRAPHY`. BigQuery documents
  that for a GeoParquet *load* the described column becomes `GEOGRAPHY` by
  default and an explicit schema can keep the raw WKB as `BYTES`; these tables
  declare their schema explicitly, so `BYTES` is what they ask for. Not yet
  confirmed against a live external table (the change is not applied).
- **transit-lake dbt** and other schema-tolerant readers: unaffected until they
  choose to select the column.
- **Plain glob readers** (no `union_by_name`) see `geometry` on every feed,
  since every spatial file has it (§ History). Reading across dates with
  `union_by_name` stays the advice for any future additive column
  ([published-artifacts.md § Change process](published-artifacts.md)).
- **gtfsrt.io** (`site/`): its examples are `SELECT *` in DuckDB and
  `read_parquet` in Polars; both read the new column without change.
- **Schedule readers** read a version's `stops.parquet` or `shapes.parquet`
  as before; the scalar columns are unchanged and `geometry` is one more
  column, present in every version. The BigQuery schedule external tables (`tf/bigquery.tf`,
  `gtfs_schedule.stops` and `gtfs_schedule.shapes`) autodetect their schema
  from the files rather than declaring it, so whether they show `geometry`,
  and as which type, is BigQuery's choice; not yet confirmed against the live
  tables.

## Size

A WKB point is 21 bytes a row before compression, and a LineString 9 bytes plus
16 per point, against an encoded polyline's few characters per point. The cost
was **measured, not assumed**, by rewriting one real day of each table locally
(2026-12-23, the largest `vehicle_positions` feed in the inventory, and the
larger of the two feeds that publish `shapes` and `stops`):

| Table | Rows | Before | After | Change |
| --- | --- | --- | --- | --- |
| `vehicle_positions` | 6,075,629 | 222.9 MB | 258.4 MB | +15.9% |
| `shapes` | 47,513 | 41.4 MB | 102.4 MB | +147.4% |
| `stops` | 4,319 | 21.1 MB | 21.6 MB | +2.3% |

Every row of the three files had a valid geometry (no absent or invalid
nulls). The `shapes` increase is large in proportion because the polyline is a
compact text encoding and WKB is not; it is small in bytes, since `shapes`
holds a few percent of the bucket. Details are in `plans/geoparquet.md`.

The schedule files were measured the same way, on one real version (the
version with the largest `shapes.parquet` in the bucket, 2026-12-26):

| File | Rows | Before | After | Change |
| --- | --- | --- | --- | --- |
| `stops.parquet` | 13,776 | 446,556 B | 557,623 B | +24.9% |
| `shapes.parquet` | 987,992 | 6,392,924 B | 9,010,860 B | +41.0% |

Every row had a valid geometry. Both files hold their coordinates as text and
were one row group. The change has two parts: the rewrite recompresses the
existing columns at compaction's zstd level 9 (gtfs-digester writes zstd at
the default level), which alone takes the files to 404,335 B and 5,678,957 B
(about -10%), and the `geometry` column adds 152,947 B and 3,331,567 B
compressed. All 870 `stops.parquet` and 869
`shapes.parquet` files in the bucket total about 0.73 GB; details are in
`plans/geoparquet-schedules.md`.

## Principles

**Inherited:**

- [published-artifacts-evolve-additively](../principles.md#published-artifacts-evolve-additively)
  — one new last column, one new file metadata key and one new object metadata
  key; nothing else moves.
- [derived-data-outlives-raw](../principles.md#derived-data-outlives-raw) —
  a file is rewritten as GeoParquet from itself, never recompacted from the
  raw snapshots, which it outlives.

**Local:**

- **The scalar columns are the record; the geometry is a view of them.** It is
  derived from the same row, never corrected, and always recomputable.
- **Standards over conventions.** The files follow GeoParquet as published, with
  its defaults, so no reader needs to be told anything about them.
- **The bucket is the truth about its own state.** Completeness is
  read from what the objects carry (the stamp), not from logs of the runs that
  wrote them.
