---
status: accepted
date: 2026-12-25
supersedes: []
superseded_by:
governs:
  - specs/behaviors/geoparquet.md
---

# 0005: Encode the geometry column as WKB

Decided by the project owner. This record was written after the fact, on
2026-12-25, from `specs/behaviors/geoparquet.md`, `plans/geoparquet.md` and
pull request #122. It was not drafted during the planning conversation.

Governs: [geoparquet.md § The geometry column](../behaviors/geoparquet.md#the-geometry-column).

## Question

GeoParquet 1.1 allows the geometry column to be WKB or one of the GeoArrow
encodings. Which one should the published files use?

## Constraints

- The files are a published contract read by many tools: DuckDB, GeoPandas,
  QGIS, GDAL and BigQuery external tables.
- The files should follow GeoParquet as published, with its defaults, so no
  reader needs to be told anything about them.

## Options

### A: WKB, two dimensions, little-endian

- **Buys:** Every GeoParquet reader accepts it. BigQuery reads it as `BYTES`
  and `ST_GEOGFROMWKB` turns it into a `GEOGRAPHY`.
- **Costs:** A binary blob per row: 21 bytes for a point, 9 plus 16 per point
  for a LineString. Column statistics over it prune nothing.

### B: A GeoArrow encoding (native coordinate structs)

- **Buys:** Coordinates as typed columns, which allows fixed-width encodings
  and statistics on x and y.
- **Costs:** Not every GeoParquet reader accepts it, and BigQuery's path is
  less direct.

## Choice

A, because every GeoParquet reader accepts it and BigQuery can convert it.
The files are a contract for many readers, so reach beats compactness.

- B lost on reader support.

Consequences:

- WKB must be `BYTE_ARRAY`, which rules out fixed-width byte-stream-split
  encoding for the column (see
  [0011](0011-geometry-without-dictionary-encoding.md)).

## Revisit if

- GeoArrow encodings become accepted by every reader in the consumer list,
  BigQuery included, and the size of the geometry column becomes a real cost.
