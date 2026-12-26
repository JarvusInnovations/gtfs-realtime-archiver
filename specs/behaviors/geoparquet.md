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
New versions are written as GeoParquet by schedule ingest. Existing versions
are brought up by the history patch, which finds them by file name under
`schedules/` and treats each as it treats a realtime file: rewrite from itself,
verify, replace only if the object has not changed, stamp.

Progress and the coverage check count these files too, as `schedule_stops` and
`schedule_shapes`, beside the three realtime tables.

Code: `src/dagster_pipeline/defs/assets/geoparquet.py` (geometry, metadata,
stamp, coverage, and the object names of every spatial table), `compaction.py`
(new days), `schedule.py` (new schedule versions), `geoparquet_patch.py` (the
history patch and its status report, a CLI), `tf/geoparquet_patch.tf` (the
Cloud Run job that runs it), and the coverage check on `bucket_inventory`
(`inventory.py`).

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
  is read from the raw protobuf for it. That is what lets history be patched
  from the parquet files themselves (§ Bringing history up).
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
repo. The upload carries the object stamp (§ Tracking progress).

After the release, compaction always writes GeoParquet with the stamp,
including when it re-materializes an old date. Its daily runs write the newest
dates, which is the safe direction for plain glob readers (§ Mixed state
during the patch).

**Recommended sequence:** release and deploy the compaction change first, then
run the patch. New days then arrive as GeoParquet while the patch works
backwards from the newest dates, so a feed's oldest file is normally the last
to gain `geometry`.

The column registry (`schemas.py`) declares `geometry` on the three realtime
tables, and the field-coverage manifest marks it as derived, not as a protobuf
field. The schedule files have no entry there: their columns are whatever
gtfs-digester writes for each GTFS file.

## New schedule versions: schedule ingest

Schedule ingest explodes a new version with gtfs-digester into a local
directory, then uploads each file, `metadata.json` (the version's commit
marker) last, as gtfs-digester orders its own writes. Before upload,
`stops.parquet` and `shapes.parquet` go through the same rewrite the history
patch uses (§ Bringing history up), verification included, and their uploads
carry the stamp. A newly ingested file and a patched copy of the
gtfs-digester file are therefore the same bytes. Every other file, and
`metadata.json`, is uploaded as gtfs-digester wrote it. The ingest's
materialization metadata carries the geometry counts per table (§ Reporting).

## Bringing history up: patch, do not recompact

Existing files are brought up by rewriting each one **from itself**: read the
parquet file, add `geometry` computed from its own columns, write the `geo`
metadata, replace the object. Recompacting from the raw `.pb` snapshots would
produce the same bytes of geometry at many times the cost, because the
geometry depends on nothing the parquet file lacks. (It also could not reach
files older than the 365-day raw retention.)

The patch (`python -m dagster_pipeline.geoparquet_patch`):

- Has three commands: `dry-run` only counts what it would do; `patch` does
  it; `status` reports coverage and touches nothing (§ Tracking progress).
  The two read-only commands take `--anonymous` (the bucket is public).
- Runs as **one Cloud Run job with many tasks** (`geoparquet-patch` in
  `us-central1`, where the parquet bucket lives), with its own service account
  whose only grant is object read/write on the parquet bucket. It is not a
  Dagster job and starts no Dagster runs, so it adds nothing to Dagster's run
  history. The job's default arguments are a dry run.
- **Shards** by object: each task takes the objects whose name hashes (first 8
  bytes of SHA-256, modulo the task count) to its index, read from
  `CLOUD_RUN_TASK_INDEX` and `CLOUD_RUN_TASK_COUNT`, or from `--shard i/n` when
  run by hand. The hash is stable across processes, so any number of tasks can
  run in parallel without colliding, and any task can be rerun alone.
- Takes **one listing per table at the start** (no re-listing per file) and
  works its own objects **newest date first** across all tables and feeds, so
  all tasks sweep from the newest dates toward the oldest roughly together and
  the oldest files change last. Schedule files, which have no date, come after
  the dated files, in descending name order, so within a feed the version a
  glob lists first (the smallest digest) changes last.
- Works over five tables (`--table`, repeatable; default all five):
  `vehicle_positions`, `stops` and `shapes` at
  `gs://{parquet bucket}/{feed_type}/date=*/base64url=*/data.parquet`, and
  `schedule_stops` and `schedule_shapes`, the `stops.parquet` and
  `shapes.parquet` files at
  `gs://{parquet bucket}/schedules/base64url=*/_feed_digest=*/`, found by file
  name under `schedules/`. Optional filters: one feed (`--feed-url`, the
  schedule URL for a schedule table) and an inclusive date range
  (`--start-date`, `--end-date`, either optional). Schedule files have no date,
  so a date bound leaves them out. A canary is any feed, any week, one task;
  for the schedule tables, one feed's versions.
- The schedule files are sharded by the same name hash as the rest, so the
  same tasks cover them with no change to the job.
- A file that fails verification or is skipped as changed underneath is
  reported and counted, and the task **carries on**. The task exits non-zero at
  the end when any file failed.
- **Skips** a file whose object carries the stamp, from the listing alone, so it
  is restartable and safe to run over days compaction has already written the
  new way. An unstamped file is checked by reading only its footer (two ranged
  reads); one that already has a `geo` key and a `geometry` column is stamped
  in place without being rewritten.
- Pins its reads to the generation it listed, so a file re-materialized while
  it is being read is never read half old, half new.
- Streams row groups, keeps row-group boundaries and row order, writes with
  compaction's settings (zstd level 9; the level is a writer setting the file
  does not record, so "the file's own level" cannot be recovered), and appends
  `geometry` as the last column.
- **Verifies before replacing:** the new file has the same row count and the
  same row groups, the same schema (field metadata included) plus exactly one
  last `geometry` column, the same key-value metadata apart from `geo` and
  `ARROW:schema`, and every pre-existing column compares equal to the original,
  value for value, nulls included, with floats compared bit for bit (so `NaN`
  matches itself). A file that fails verification is left untouched and
  reported.
- **Replaces conditionally:** the upload carries an `ifGenerationMatch`
  precondition on the generation it read, so a file re-materialized meanwhile
  by compaction is never overwritten by a stale patch; that file is skipped,
  since compaction wrote it the new way. The metadata-only stamp of an already
  valid file carries the same precondition.
- Keeps the object's storage class, content type, cache control and custom
  metadata. A rewrite is a new object generation, so the bucket's age-based
  lifecycle clock restarts for it; keeping the class means a Coldline file stays
  Coldline rather than coming back as Standard. Replacing a Nearline or
  Coldline object before its minimum storage duration (30 or 90 days in that
  class) bills the remainder as an early deletion, and reading it bills
  retrieval.
- Never creates a file where none exists (a day and feed with zero records has
  no file) and never deletes one.

It is run by an operator, not on a schedule, from the Cloud Run job so the
bytes never leave Google Cloud. Replaced generations are not lost at once: the
parquet bucket has a 7-day soft-delete policy, so the pre-patch object can be
restored for a week (and is billed for that week). Each task prints a JSON
summary that counts files
seen, patched, stamped in place, would-patch and would-stamp (dry run),
skipped as already done, skipped as changed underneath, and failed
(verification or an unreadable footer), with the failures named. The run log is
for diagnosis; the stamp is the record of progress.

## Mixed state during the patch

A plain glob read without `union_by_name` (DuckDB:
`read_parquet('…/vehicle_positions/date=*/base64url=<feed>/data.parquet', hive_partitioning=true)`)
takes its schema from the first file of the glob, the oldest date. If that file
lacks `geometry` and later files have it, the extra column is ignored and the
read works. If that file **has** `geometry` and any later file lacks it, the
read fails ("schema mismatch in glob"; verified with DuckDB 2.0.1).

A feed-table (one table, one feed) is **mixed** when an older date is stamped
while a newer date is not. A schedule table has versions, not dates: a glob
over one feed's versions
(`schedules/base64url=<feed>/_feed_digest=*/stops.parquet`) lists them by
digest, so a schedule feed-table is mixed when a version with a smaller digest
is stamped while one with a larger digest is not. **Plain-glob readers without `union_by_name` can
fail on a feed while it is mixed. This is accepted for the duration of the
patch run**, in exchange for a patch that runs fully parallel. The recommended
sequence (compaction first, then a newest-first patch) keeps it unlikely: a
feed is mixed only where tasks finish an older date of it before a newer one,
or where a newer file failed or was skipped. Consumers should read across dates
with `union_by_name`. `status` and the daily check report the count of mixed
feed-tables as information; it is not a pass/fail condition, and it is
necessarily 0 once every file is stamped.

## Tracking progress

Progress of the history patch is read from the bucket itself, never from run
logs.

- **The stamp.** Every file written as GeoParquet carries the custom object
  metadata `geoparquet: 1.1.0` on its GCS object (the key is `geoparquet`, the
  value the GeoParquet version the file conforms to; it reads back as the
  `x-goog-meta-geoparquet` header). Compaction sets it when it writes a new day,
  schedule ingest when it writes a new version's `stops.parquet` and
  `shapes.parquet`, and the patch job when it replaces a file. In both cases it is set **in the
  same upload as the content**, so content and stamp cannot disagree. A file
  found already valid but unstamped is stamped by a metadata-only patch under
  the generation precondition, without a rewrite.
- **Status.** `status` does one bucket listing per table (listings carry
  object metadata) and reports, per table (the three realtime tables,
  `schedule_stops` and `schedule_shapes`): total files, stamped, remaining,
  the oldest and newest unstamped dates (none for the schedule tables, which
  have no date), the number of feed-tables, and, as information, the number
  of **mixed** feed-tables (§ Mixed state during the patch). Output is a table or, with `--json`, JSON. It is read-only and needs
  no Dagster:
  `uv run python -m dagster_pipeline.geoparquet_patch status --bucket <parquet bucket> [--json] [--anonymous]`
  (`--anonymous` works because the bucket is public).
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
  fails at ERROR severity while any `vehicle_positions`, `stops` or `shapes`
  file, or any schedule `stops.parquet` or `shapes.parquet`, lacks the stamp,
  with the unstamped count, the oldest unstamped date (empty when only
  schedule files remain) and the per-table coverage in its metadata. Pass/fail is only "every file
  stamped"; the mixed feed-table count and list are in its metadata as
  information. It goes green when the patch is
  complete, and turns red again if anything ever writes an unstamped file.

## Reporting

Compaction's partition metadata, schedule ingest's materialization metadata
(`geometry`, keyed by table) and the patch job's summary all carry, per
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
  choose to select the column. Between the release and the end of the patch
  run, some files have the column and some do not; readers combine them the
  way [published-artifacts.md § Change process](published-artifacts.md)
  already describes for any additive column (`union_by_name` in DuckDB was
  checked on a mix of patched and unpatched files).
- **Plain glob readers** (no `union_by_name`) do not see the column for a feed
  until its oldest file has it, and can fail on a feed while it is mixed during
  the patch run (§ Mixed state during the patch). That is accepted; consumers
  should read with `union_by_name`. The known consumer that reads this way is
  being changed to.
- **gtfsrt.io** (`site/`): its examples are `SELECT *` in DuckDB and
  `read_parquet` in Polars; both read the new column without change.
- **Schedule readers** read a version's `stops.parquet` or `shapes.parquet`
  as before; the scalar columns are unchanged and `geometry` is one more
  column. Reads across a feed's versions combine patched and unpatched files
  the same way as the realtime tables (`union_by_name`; § Mixed state during
  the patch). The BigQuery schedule external tables (`tf/bigquery.tf`,
  `gtfs_schedule.stops` and `gtfs_schedule.shapes`) autodetect their schema
  from the files rather than declaring it, so whether they show `geometry`,
  and as which type, is BigQuery's choice; not yet confirmed against the live
  tables.

## Size

A WKB point is 21 bytes a row before compression, and a LineString 9 bytes plus
16 per point, against an encoded polyline's few characters per point. The cost
was **measured, not assumed**, by patching one real day of each table locally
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
  history is patched from the parquet files, which outlive the raw snapshots.

**Local:**

- **The scalar columns are the record; the geometry is a view of them.** It is
  derived from the same row, never corrected, and always recomputable.
- **Standards over conventions.** The files follow GeoParquet as published, with
  its defaults, so no reader needs to be told anything about them.
- **The bucket is the truth about its own state.** Progress and completeness are
  read from what the objects carry (the stamp), not from logs of the runs that
  wrote them.
