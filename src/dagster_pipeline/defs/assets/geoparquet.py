"""GeoParquet 1.1 geometry for the spatial tables, realtime and schedule.

See specs/behaviors/geoparquet.md. The realtime vehicle_positions, stops and
shapes files and the schedule stops.parquet and shapes.parquet files carry a
last `geometry` column (WKB, nullable) derived ONLY from other columns of the
same row, plus the file-level `geo` metadata key. Because the geometry
depends on nothing the parquet row lacks, a file can also be rewritten as
GeoParquet from itself (rewrite_as_geoparquet), which schedule ingest does
to gtfs-digester's stops.parquet and shapes.parquet.

Coordinates are x = longitude, y = latitude, never rounded or reprojected:
float64 widened from the stored float32 (exact) in the realtime tables, and
parsed from GTFS text in the schedule tables. The scalar columns stay the
record; a pair that is not a valid position yields a NULL geometry and is
counted, never "fixed".
"""

import io
import json
import math
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

GEOMETRY_COLUMN = "geometry"
GEOPARQUET_VERSION = "1.1.0"
GEO_METADATA_KEY = b"geo"

# Encoded Polyline Algorithm precision: the algorithm GTFS Realtime
# references for Shape.encoded_polyline encodes degrees * 1e5.
POLYLINE_PRECISION = 5

# WKB headers: byte order 1 = little-endian (NDR); geometry type codes are
# the 2D OGC Simple Features / ISO codes (1 = Point, 2 = LineString).
_WKB_POINT = struct.Struct("<BIdd")
_WKB_LINESTRING_HEADER = struct.Struct("<BII")
_WKB_LITTLE_ENDIAN = 1
_WKB_POINT_TYPE = 1
_WKB_LINESTRING_TYPE = 2

# Compaction's writer settings, shared with rewrite_as_geoparquet so a
# rewritten file and a freshly compacted one are written the same way.
PARQUET_COMPRESSION = "zstd"
PARQUET_COMPRESSION_LEVEL = 9


def parquet_writer_kwargs(schema: pa.Schema) -> dict[str, Any]:
    """Keyword arguments for pq.ParquetWriter, as compaction writes.

    Column statistics are kept for every column except `geometry`: min/max
    over WKB bytes is meaningless for pruning, and for LineStrings each
    row group's statistic would repeat whole polylines in the footer.
    Dictionary encoding is also off for `geometry`: positions rarely repeat
    within a row group, and on a real vehicle_positions day the plain
    encoding was about 20% smaller than the attempted dictionary.
    """
    kwargs: dict[str, Any] = {
        "compression": PARQUET_COMPRESSION,
        "compression_level": PARQUET_COMPRESSION_LEVEL,
    }
    if GEOMETRY_COLUMN in schema.names:
        others = [n for n in schema.names if n != GEOMETRY_COLUMN]
        kwargs["write_statistics"] = others
        kwargs["use_dictionary"] = others
    return kwargs


# ---- the object stamp (specs/behaviors/geoparquet.md § Tracking progress) --

# Custom metadata on the GCS object of every file written as GeoParquet,
# set in the same upload as the content. Its value is the GeoParquet version
# the file conforms to. The stamp, not any run log, is what coverage counts.
STAMP_KEY = "geoparquet"
STAMP_VALUE = GEOPARQUET_VERSION

SPATIAL_OBJECT_PATTERN = re.compile(
    r"^(?P<table>vehicle_positions|stops|shapes)"
    r"/date=(?P<date>\d{4}-\d{2}-\d{2})/base64url=(?P<base64url>[A-Za-z0-9_-]+)/data\.parquet$"
)

# Schedule files have a feed and a version digest, no date
# (schedules/base64url=<feed>/_feed_digest=<digest>/<table>.parquet).
SCHEDULE_OBJECT_PATTERN = re.compile(
    r"^schedules/base64url=(?P<base64url>[A-Za-z0-9_-]+)"
    r"/_feed_digest=(?P<feed_digest>[^/]+)/(?P<file>stops|shapes)\.parquet$"
)
SCHEDULE_PREFIX = "schedules/base64url="
# Schedule file stem -> table name used by status and coverage
SCHEDULE_TABLES = {"stops": "schedule_stops", "shapes": "schedule_shapes"}


class SpatialObject(NamedTuple):
    """One spatial parquet object, parsed from its name.

    `date` is the realtime partition date, None for a schedule file."""

    table: str
    base64url: str
    date: str | None


def spatial_object(name: str) -> SpatialObject | None:
    """Parse a spatial data file's object name; None for any other object."""
    match = SPATIAL_OBJECT_PATTERN.match(name)
    if match:
        day = match.group("date")
        return SpatialObject(match.group("table"), match.group("base64url"), day)
    match = SCHEDULE_OBJECT_PATTERN.match(name)
    if match:
        return SpatialObject(SCHEDULE_TABLES[match.group("file")], match.group("base64url"), None)
    return None


def listing_prefix(table_name: str) -> str:
    """The object prefix one listing of `table_name` takes."""
    if table_name in SCHEDULE_TABLES.values():
        return SCHEDULE_PREFIX
    return f"{table_name}/date="


def is_stamped(object_metadata: dict[str, str] | None) -> bool:
    """True when the object carries the GeoParquet stamp (any version)."""
    return bool((object_metadata or {}).get(STAMP_KEY))


def stamp_metadata(object_metadata: dict[str, str] | None = None) -> dict[str, str]:
    """The object's custom metadata with the stamp added."""
    return {**(object_metadata or {}), STAMP_KEY: STAMP_VALUE}


@dataclass
class TableCoverage:
    """Stamp coverage for one spatial table, from one bucket listing.

    Every spatial file is expected to carry the stamp; an unstamped one is a
    writer regression. Schedule files have no date, so their unstamped date
    span stays None."""

    total: int = 0
    stamped: int = 0
    oldest_unstamped: str | None = None
    newest_unstamped: str | None = None
    _feeds: set[str] = field(default_factory=set, repr=False)

    @property
    def remaining(self) -> int:
        return self.total - self.stamped

    @property
    def feed_tables(self) -> int:
        return len(self._feeds)

    def add(self, day: str | None, stamped: bool, base64url: str = "") -> None:
        """Count one file; `day` is None for a file with no date."""
        self.total += 1
        self._feeds.add(base64url)
        if stamped:
            self.stamped += 1
            return
        if day is None:
            return
        if self.oldest_unstamped is None or day < self.oldest_unstamped:
            self.oldest_unstamped = day
        if self.newest_unstamped is None or day > self.newest_unstamped:
            self.newest_unstamped = day

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "stamped": self.stamped,
            "remaining": self.remaining,
            "oldest_unstamped_date": self.oldest_unstamped,
            "newest_unstamped_date": self.newest_unstamped,
            "feed_tables": self.feed_tables,
        }


@dataclass
class GeoParquetCoverage:
    """Stamp coverage across the spatial tables: the three realtime tables
    and the schedule stops and shapes files."""

    by_table: dict[str, TableCoverage] = field(
        default_factory=lambda: {name: TableCoverage() for name in GEOMETRY_SPECS}
    )

    def add_object(self, name: str, object_metadata: dict[str, str] | None) -> bool:
        """Count one listed object; False when it is not a spatial data file."""
        obj = spatial_object(name)
        if obj is None:
            return False
        self.by_table[obj.table].add(obj.date, is_stamped(object_metadata), obj.base64url)
        return True

    @property
    def remaining(self) -> int:
        return sum(t.remaining for t in self.by_table.values())

    @property
    def oldest_unstamped(self) -> str | None:
        dates = [t.oldest_unstamped for t in self.by_table.values() if t.oldest_unstamped]
        return min(dates) if dates else None

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return {name: cov.as_dict() for name, cov in self.by_table.items()}


@dataclass
class GeometryStats:
    """Per-table geometry counts and running extent.

    null_absent: the source column(s) were NULL. null_invalid: the source was
    present but is not a geometry (coordinate out of range or non-finite, a
    polyline that does not decode, decodes outside the valid ranges, or has
    fewer than two points). A rise in null_invalid is a data-quality signal
    about the feed.
    """

    rows: int = 0
    with_geometry: int = 0
    null_absent: int = 0
    null_invalid: int = 0
    xmin: float = math.inf
    ymin: float = math.inf
    xmax: float = -math.inf
    ymax: float = -math.inf

    @property
    def null_geometry(self) -> int:
        return self.null_absent + self.null_invalid

    def extend_bbox(self, xmin: float, ymin: float, xmax: float, ymax: float) -> None:
        self.xmin = min(self.xmin, xmin)
        self.ymin = min(self.ymin, ymin)
        self.xmax = max(self.xmax, xmax)
        self.ymax = max(self.ymax, ymax)

    def merge(self, other: "GeometryStats") -> None:
        self.rows += other.rows
        self.with_geometry += other.with_geometry
        self.null_absent += other.null_absent
        self.null_invalid += other.null_invalid
        if other.with_geometry:
            self.extend_bbox(other.xmin, other.ymin, other.xmax, other.ymax)

    def bbox(self) -> list[float] | None:
        """[xmin, ymin, xmax, ymax] of the non-null geometries, or None when
        every geometry is NULL."""
        if not self.with_geometry:
            return None
        return [self.xmin, self.ymin, self.xmax, self.ymax]

    def as_metadata(self) -> dict[str, int]:
        return {
            "geometry_rows": self.rows,
            "geometry_non_null": self.with_geometry,
            "geometry_null": self.null_geometry,
            "geometry_null_absent": self.null_absent,
            "geometry_null_invalid": self.null_invalid,
        }


GeometryType = Literal["Point", "LineString"]


class GeometrySpec(NamedTuple):
    """How one table's geometry is built from its own columns."""

    geometry_type: GeometryType
    source_columns: tuple[str, ...]  # (lon, lat) for Point; (polyline,) for LineString


GEOMETRY_SPECS: dict[str, GeometrySpec] = {
    "vehicle_positions": GeometrySpec("Point", ("longitude", "latitude")),
    "stops": GeometrySpec("Point", ("stop_lon", "stop_lat")),
    "shapes": GeometrySpec("LineString", ("encoded_polyline",)),
    # Schedule files (SCHEDULE_TABLES): one point per row, coordinates as
    # GTFS text. A shapes.txt row is one point of a shape.
    "schedule_stops": GeometrySpec("Point", ("stop_lon", "stop_lat")),
    "schedule_shapes": GeometrySpec("Point", ("shape_pt_lon", "shape_pt_lat")),
}

# A GTFS decimal coordinate: optional sign, digits with an optional
# fraction, optional exponent. ASCII digits only.
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def is_valid_position(lon: float, lat: float) -> bool:
    """Both finite, longitude in [-180, 180], latitude in [-90, 90]. (0, 0)
    is a valid position: deciding it means "unknown" is a semantic judgment
    this layer does not make."""
    return math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90


def point_wkb(lon: float, lat: float) -> bytes:
    """21-byte little-endian 2D WKB Point (x = lon, y = lat)."""
    return _WKB_POINT.pack(_WKB_LITTLE_ENDIAN, _WKB_POINT_TYPE, lon, lat)


def linestring_wkb(coords: Sequence[tuple[float, float]]) -> bytes:
    """Little-endian 2D WKB LineString from (x, y) pairs."""
    flat = [value for xy in coords for value in xy]
    return _WKB_LINESTRING_HEADER.pack(
        _WKB_LITTLE_ENDIAN, _WKB_LINESTRING_TYPE, len(coords)
    ) + struct.pack(f"<{len(flat)}d", *flat)


def decode_polyline(encoded: str, precision: int = POLYLINE_PRECISION) -> list[tuple[float, float]]:
    """Decode an Encoded Polyline Algorithm string to (lat, lon) pairs.

    Raises ValueError on a character outside the algorithm's alphabet
    (ASCII 63-126), a value truncated mid-chunk, or an over-long chunk run.
    """
    factor = 10**precision
    coords: list[tuple[float, float]] = []
    index = 0
    length = len(encoded)
    lat = 0
    lon = 0
    while index < length:
        deltas = [0, 0]
        for axis in (0, 1):
            result = 0
            shift = 0
            while True:
                if index >= length:
                    raise ValueError("polyline truncated mid-value")
                chunk = ord(encoded[index]) - 63
                index += 1
                if chunk < 0 or chunk > 63:
                    raise ValueError(f"invalid polyline character at {index - 1}")
                result |= (chunk & 0x1F) << shift
                shift += 5
                if chunk < 0x20:
                    break
                if shift > 35:  # a 32-bit signed delta needs at most 7 chunks
                    raise ValueError("polyline value too long")
            deltas[axis] = ~(result >> 1) if result & 1 else result >> 1
        lat += deltas[0]
        lon += deltas[1]
        coords.append((lat / factor, lon / factor))
    return coords


def _as_array(column: pa.Array | pa.ChunkedArray) -> pa.Array:
    if isinstance(column, pa.ChunkedArray):
        return column.combine_chunks()
    return column


def _parse_coordinate(text: str | None) -> float | None:
    """None when absent (null or blank, as GTFS omits a value); NaN when
    present but not a number, so the valid-position rule counts it invalid."""
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    return float(text) if _NUMBER.fullmatch(text) else math.nan


def coordinates_float64(column: pa.Array | pa.ChunkedArray) -> pa.Array:
    """A coordinate column as float64. Numbers are widened exactly; text is
    parsed, a blank or null value becoming null and an unparseable one NaN."""
    array = _as_array(column)
    if pa.types.is_string(array.type) or pa.types.is_large_string(array.type):
        return pa.array([_parse_coordinate(v) for v in array.to_pylist()], pa.float64())
    return pc.cast(array, pa.float64())


def point_geometries(
    lon: pa.Array | pa.ChunkedArray, lat: pa.Array | pa.ChunkedArray
) -> tuple[pa.Array, GeometryStats]:
    """WKB Points from longitude/latitude columns. Validity and the extent
    are computed with Arrow kernels; packing is one struct call per row.
    Text columns (GTFS schedule files) are parsed first (coordinates_float64)."""
    lon64 = coordinates_float64(lon)
    lat64 = coordinates_float64(lat)
    absent = pc.or_kleene(pc.is_null(lon64), pc.is_null(lat64))
    valid = pc.fill_null(
        pc.and_kleene(
            pc.and_kleene(pc.is_finite(lon64), pc.is_finite(lat64)),
            pc.and_kleene(
                pc.and_kleene(pc.greater_equal(lon64, -180.0), pc.less_equal(lon64, 180.0)),
                pc.and_kleene(pc.greater_equal(lat64, -90.0), pc.less_equal(lat64, 90.0)),
            ),
        ),
        False,
    )
    stats = GeometryStats(rows=len(lon64))
    stats.with_geometry = pc.sum(valid).as_py() or 0
    stats.null_absent = pc.sum(absent).as_py() or 0
    stats.null_invalid = stats.rows - stats.with_geometry - stats.null_absent
    if stats.with_geometry:
        xs = pc.min_max(pc.filter(lon64, valid)).as_py()
        ys = pc.min_max(pc.filter(lat64, valid)).as_py()
        stats.extend_bbox(xs["min"], ys["min"], xs["max"], ys["max"])

    pack = _WKB_POINT.pack
    values = [
        pack(_WKB_LITTLE_ENDIAN, _WKB_POINT_TYPE, x, y) if ok else None
        for x, y, ok in zip(lon64.to_pylist(), lat64.to_pylist(), valid.to_pylist(), strict=True)
    ]
    return pa.array(values, type=pa.binary()), stats


def polyline_geometries(polylines: pa.Array | pa.ChunkedArray) -> tuple[pa.Array, GeometryStats]:
    """WKB LineStrings from an encoded_polyline column. NULL → absent; a
    string that is empty, does not decode, has fewer than two points, or
    has a point outside the valid ranges → invalid."""
    strings = _as_array(polylines).to_pylist()
    stats = GeometryStats(rows=len(strings))
    values: list[bytes | None] = []
    for encoded in strings:
        if encoded is None:
            stats.null_absent += 1
            values.append(None)
            continue
        try:
            latlon = decode_polyline(encoded)
        except ValueError:
            latlon = []
        xy = [(lon_, lat_) for lat_, lon_ in latlon]
        if len(xy) < 2 or not all(is_valid_position(x, y) for x, y in xy):
            stats.null_invalid += 1
            values.append(None)
            continue
        stats.with_geometry += 1
        stats.extend_bbox(
            min(x for x, _ in xy),
            min(y for _, y in xy),
            max(x for x, _ in xy),
            max(y for _, y in xy),
        )
        values.append(linestring_wkb(xy))
    return pa.array(values, type=pa.binary()), stats


def build_geometry(table: pa.Table, spec: GeometrySpec) -> tuple[pa.Array, GeometryStats]:
    """The geometry column for `table`, from its own columns only. A source
    column the file does not have (a GTFS file may omit an optional column)
    reads as all null, so every geometry is null and counted absent."""

    def source(name: str) -> pa.Array | pa.ChunkedArray:
        if name in table.column_names:
            return table.column(name)
        return pa.nulls(table.num_rows, pa.string())

    if spec.geometry_type == "Point":
        lon_name, lat_name = spec.source_columns
        return point_geometries(source(lon_name), source(lat_name))
    (polyline_name,) = spec.source_columns
    return polyline_geometries(source(polyline_name))


def with_geometry(table: pa.Table, spec: GeometrySpec) -> tuple[pa.Table, GeometryStats]:
    """Set (or append, as the last column) `geometry` on a table."""
    geometry, stats = build_geometry(table, spec)
    geo_field = pa.field(GEOMETRY_COLUMN, pa.binary())
    if GEOMETRY_COLUMN in table.column_names:
        index = table.column_names.index(GEOMETRY_COLUMN)
        return table.set_column(index, geo_field, geometry), stats
    return table.append_column(geo_field, geometry), stats


def geo_metadata(spec: GeometrySpec, stats: GeometryStats) -> dict[str, Any]:
    """The GeoParquet 1.1 `geo` metadata object. `crs` is omitted (the
    default, OGC:CRS84); `edges` is omitted (the default, planar);
    `bbox` is omitted when every geometry in the file is NULL."""
    column: dict[str, Any] = {
        "encoding": "WKB",
        "geometry_types": [spec.geometry_type],
    }
    bbox = stats.bbox()
    if bbox is not None:
        column["bbox"] = bbox
    return {
        "version": GEOPARQUET_VERSION,
        "primary_column": GEOMETRY_COLUMN,
        "columns": {GEOMETRY_COLUMN: column},
    }


def geo_metadata_json(spec: GeometrySpec, stats: GeometryStats) -> str:
    return json.dumps(geo_metadata(spec, stats), separators=(",", ":"))


@dataclass
class TableGeometryStats:
    """GeometryStats keyed by table, for run summaries."""

    by_table: dict[str, GeometryStats] = field(default_factory=dict)

    def add(self, table_name: str, stats: GeometryStats) -> None:
        self.by_table.setdefault(table_name, GeometryStats()).merge(stats)

    def as_metadata(self) -> dict[str, dict[str, int]]:
        return {name: s.as_metadata() for name, s in sorted(self.by_table.items())}


# ---- rewriting a file from itself (§ Rewriting a file from itself) --------

ARROW_SCHEMA_KEY = b"ARROW:schema"


class RewriteVerificationError(Exception):
    """The rewritten file is not the original plus exactly one column."""


@dataclass
class RewrittenFile:
    data: bytes
    stats: GeometryStats


def _float_bits(array: pa.Array) -> pa.Array:
    """Reinterpret floats as same-width ints so comparison is bitwise:
    NaN equals itself, -0.0 differs from 0.0."""
    if pa.types.is_float32(array.type):
        return array.view(pa.int32())
    if pa.types.is_float64(array.type):
        return array.view(pa.int64())
    return array


def _columns_identical(a: pa.ChunkedArray | pa.Array, b: pa.ChunkedArray | pa.Array) -> bool:
    a_arr = a.combine_chunks() if isinstance(a, pa.ChunkedArray) else a
    b_arr = b.combine_chunks() if isinstance(b, pa.ChunkedArray) else b
    if a_arr.type != b_arr.type or a_arr.null_count != b_arr.null_count:
        return False
    return bool(_float_bits(a_arr).equals(_float_bits(b_arr)))


def verify_rewrite(original: pq.ParquetFile, rewritten: pq.ParquetFile) -> None:
    """Same row count, same row groups, the original schema plus exactly one
    last `geometry` column, every pre-existing column equal value for value
    (bitwise for floats, nulls included), and a `geo` key."""
    old_meta, new_meta = original.metadata, rewritten.metadata
    if new_meta.num_rows != old_meta.num_rows:
        raise RewriteVerificationError(
            f"row count {new_meta.num_rows} != original {old_meta.num_rows}"
        )
    if new_meta.num_row_groups != old_meta.num_row_groups:
        raise RewriteVerificationError(
            f"row groups {new_meta.num_row_groups} != original {old_meta.num_row_groups}"
        )
    old_schema, new_schema = original.schema_arrow, rewritten.schema_arrow
    if len(new_schema) != len(old_schema) + 1:
        raise RewriteVerificationError("rewritten schema is not the original plus one column")
    last = new_schema.field(len(new_schema) - 1)
    if last.name != GEOMETRY_COLUMN or last.type != pa.binary():
        raise RewriteVerificationError(f"last column is {last.name}: {last.type}, not geometry")
    for i, old_field in enumerate(old_schema):
        if not new_schema.field(i).equals(old_field, check_metadata=True):
            raise RewriteVerificationError(f"field {old_field.name} changed")
    if GEO_METADATA_KEY not in (new_meta.metadata or {}):
        raise RewriteVerificationError("rewritten file has no geo key")
    old_kv = {k: v for k, v in (old_meta.metadata or {}).items() if k != ARROW_SCHEMA_KEY}
    new_kv = {
        k: v
        for k, v in (new_meta.metadata or {}).items()
        if k not in (ARROW_SCHEMA_KEY, GEO_METADATA_KEY)
    }
    if old_kv != new_kv:
        raise RewriteVerificationError("file key-value metadata other than geo changed")
    for rg in range(old_meta.num_row_groups):
        old_rg = original.read_row_group(rg)
        new_rg = rewritten.read_row_group(rg)
        if new_rg.num_rows != old_rg.num_rows:
            raise RewriteVerificationError(f"row group {rg} row count changed")
        for name in old_schema.names:
            if not _columns_identical(old_rg.column(name), new_rg.column(name)):
                raise RewriteVerificationError(f"row group {rg} column {name} differs")


def rewrite_as_geoparquet(data: bytes, table_name: str) -> RewrittenFile:
    """Rewrite one parquet file from itself as GeoParquet and verify it.

    Streams row groups, keeps row-group boundaries and row order, writes
    with compaction's settings, appends `geometry` last and adds `geo`.
    Raises RewriteVerificationError if the result is not the original plus
    exactly one column.
    """
    spec = GEOMETRY_SPECS[table_name]
    original = pq.ParquetFile(io.BytesIO(data))
    old_kv = original.metadata.metadata or {}
    schema = original.schema_arrow.append(pa.field(GEOMETRY_COLUMN, pa.binary()))
    # Carry every key-value pair except ARROW:schema, which the writer
    # regenerates to describe the new column.
    schema = schema.with_metadata({k: v for k, v in old_kv.items() if k != ARROW_SCHEMA_KEY})

    stats = GeometryStats()
    out = io.BytesIO()
    with pq.ParquetWriter(out, schema, **parquet_writer_kwargs(schema)) as writer:
        for rg in range(original.metadata.num_row_groups):
            group = original.read_row_group(rg)
            group, group_stats = with_geometry(group, spec)
            stats.merge(group_stats)
            writer.write_table(group, row_group_size=max(group.num_rows, 1))
        writer.add_key_value_metadata({GEO_METADATA_KEY.decode(): geo_metadata_json(spec, stats)})
    rewritten = out.getvalue()
    verify_rewrite(original, pq.ParquetFile(io.BytesIO(rewritten)))
    return RewrittenFile(rewritten, stats)
