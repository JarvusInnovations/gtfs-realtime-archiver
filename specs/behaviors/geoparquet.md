# Behavior: GeoParquet (spatial tables open as spatial data)

## Rule

Every published RT parquet file whose table holds a location is a valid
**GeoParquet 1.1** file: it carries a `geometry` column and the file-level `geo`
metadata that names it. A reader that knows GeoParquet (DuckDB spatial,
GeoPandas, QGIS, GDAL) opens the file as spatial data with no setup. A reader
that does not sees one more binary column and is otherwise unaffected.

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
| `shapes` | LineString | `encoded_polyline` | the string is null, empty, does not decode, or decodes to fewer than two points |

`trip_updates`, `service_alerts` and `trip_modifications` hold no location.
They get no `geometry` column and no `geo` metadata, and stay plain Parquet.

## The geometry column

- Name: `geometry`. Type: Parquet `BYTE_ARRAY` (Arrow `binary`), nullable. It
  is the **last** column of the table, so positional readers of the earlier
  columns are undisturbed.
- Encoding: **WKB**, ISO, little-endian, two dimensions. A Point is 21 bytes.
  WKB is chosen over the GeoArrow encodings 1.1 also allows because every
  GeoParquet reader accepts it, and BigQuery reads it as `BYTES` that
  `ST_GEOGFROMWKB` converts.
- Coordinates are x = longitude, y = latitude, in degrees, as `float64`
  widened from the stored `float32` with no rounding and no reprojection. The
  geometry is therefore exactly the point the scalar columns name, and can
  always be recomputed from them.
- **A geometry is derived only from other columns of the same row.** Nothing
  is read from the raw protobuf for it. That is what lets history be patched
  from the parquet files themselves (§ Bringing history up).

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
5, the precision GTFS Realtime specifies for `Shape.encoded_polyline`. Decoded
points are (latitude, longitude) pairs and are written as (x = longitude,
y = latitude). A string that fails to decode, or decodes to a point outside the
valid ranges, yields a null geometry for that row and is counted (§ Reporting);
it never fails the partition.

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

- `geometry_types` is `["Point"]` for `vehicle_positions` and `stops`, and
  `["LineString"]` for `shapes`.
- `crs` is **omitted**. GeoParquet's default is OGC:CRS84, longitude then
  latitude on WGS 84, which is what GTFS Realtime positions are.
- `bbox` is the extent of the file's non-null geometries. It is omitted when
  every geometry in the file is null.
- No other key of the file's metadata is added, changed or removed. Whatever
  the writer already records (the Arrow schema among it) is kept.

### Not included: a bounding-box covering column

GeoParquet 1.1's optional `covering.bbox` (a per-row struct of four floats)
lets a reader skip row groups by area using column statistics. These files are
written in time order within a feed, so a row group spans the whole service
area and the statistics would prune almost nothing, at the cost of four more
columns on the largest table. It is left out. If files are ever ordered
spatially this is the place to revisit it.

## New days: compaction

The compaction step builds `geometry` for each batch from the batch's own
columns, vectorized, and writes the `geo` metadata when it closes the file
(the `bbox` is accumulated across batches). No new dependency is needed for
points; the polyline decoder is small enough to live in the repo.

The column registry (`schemas.py`) declares `geometry` on the three tables, and
the field-coverage manifest marks it as derived, not as a protobuf field.

## Bringing history up: patch, do not recompact

Existing files are brought up by rewriting each one **from itself**: read the
parquet file, add `geometry` computed from its own columns, write the `geo`
metadata, replace the object. Recompacting from the raw `.pb` snapshots would
produce the same bytes of geometry at many times the cost, because the
geometry depends on nothing the parquet file lacks.

The patch job:

- Works one object at a time over
  `gs://{parquet bucket}/{feed_type}/date=*/base64url=*/data.parquet` for the
  three tables, with an optional date range and feed filter, and a dry run that
  only counts.
- **Skips** a file that already has a `geo` key and a `geometry` column, so it
  is restartable and safe to run over days compaction has already written the
  new way.
- Streams row groups, keeps the file's compression (zstd, level 9), row-group
  boundaries and row order, and appends `geometry` as the last column.
- **Verifies before replacing:** the new file has the same row count, the same
  schema plus exactly one column, and every pre-existing column compares equal
  to the original, value for value, nulls included. A file that fails
  verification is left untouched and reported.
- **Replaces conditionally:** the upload carries an `ifGenerationMatch`
  precondition on the generation it read, so a file re-materialized meanwhile
  by compaction is never overwritten by a stale patch; that file is skipped,
  since compaction wrote it the new way.
- Never creates a file where none exists (a day and feed with zero records has
  no file) and never deletes one.

It is run by an operator, not on a schedule, and its run is recorded: files
seen, patched, skipped as already done, skipped as changed underneath, failed
verification.

## Reporting

Compaction's partition metadata and the patch job's summary both carry, per
table: rows, rows with a geometry, rows with a null geometry, and of those how
many were null because the source was absent versus present but invalid (a
coordinate out of range, a polyline that did not decode). A rise in the
"invalid" count for a feed is a data-quality signal about that feed.

## Consumers

- **DuckDB** (`INSTALL spatial`), **GeoPandas**, **QGIS**, **GDAL**: read
  `geometry` as a geometry natively.
- **BigQuery external tables** (`tf/bigquery.tf`): the column appears as
  `BYTES`; `ST_GEOGFROMWKB(geometry)` gives a `GEOGRAPHY`. The external table
  definitions are updated in the same change so the column is declared.
- **transit-lake dbt** and other schema-tolerant readers: unaffected until they
  choose to select the column. Between the release and the end of the patch
  run, some files have the column and some do not; readers combine them the
  way [published-artifacts.md § Change process](published-artifacts.md)
  already describes for any additive column.

## Size

A WKB point is 21 bytes a row before compression, and consecutive rows of one
vehicle differ in a few low bytes, which zstd handles well. The cost is
**measured, not assumed**: the change is accepted with a before-and-after size
for one real day of the largest `vehicle_positions` feed recorded in the plan.

## Principles

**Inherited:**

- [published-artifacts-evolve-additively](../principles.md#published-artifacts-evolve-additively)
  — one new last column and one new metadata key; nothing else moves.

**Local:**

- **The scalar columns are the record; the geometry is a view of them.** It is
  derived from the same row, never corrected, and always recomputable.
- **Standards over conventions.** The files follow GeoParquet as published, with
  its defaults, so no reader needs to be told anything about them.
