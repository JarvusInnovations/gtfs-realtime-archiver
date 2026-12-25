"""GeoParquet 1.1 geometry for the spatial RT tables.

See specs/behaviors/geoparquet.md. vehicle_positions, stops and shapes carry
a last `geometry` column (WKB, nullable) derived ONLY from other columns of
the same row, plus the file-level `geo` metadata key. Because the geometry
depends on nothing the parquet row lacks, compaction (new days) and the
history patch job (existing files) share this module and produce the same
bytes.

Coordinates are x = longitude, y = latitude, float64 widened from the stored
float32 (exact), never rounded or reprojected. The scalar columns stay the
record; a pair that is not a valid position yields a NULL geometry and is
counted, never "fixed".
"""

import json
import math
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

import pyarrow as pa
import pyarrow.compute as pc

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

# Compaction's writer settings, shared with the patch job so a patched file
# and a freshly compacted one are written the same way.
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
# set in the same upload as the content (or by a metadata-only patch of a
# file found already valid). Its value is the GeoParquet version the file
# conforms to. The stamp, not any run log, is the record of patch progress.
STAMP_KEY = "geoparquet"
STAMP_VALUE = GEOPARQUET_VERSION

SPATIAL_OBJECT_PATTERN = re.compile(
    r"^(?P<table>vehicle_positions|stops|shapes)"
    r"/date=(?P<date>\d{4}-\d{2}-\d{2})/base64url=(?P<base64url>[A-Za-z0-9_-]+)/data\.parquet$"
)


def is_stamped(object_metadata: dict[str, str] | None) -> bool:
    """True when the object carries the GeoParquet stamp (any version)."""
    return bool((object_metadata or {}).get(STAMP_KEY))


def stamp_metadata(object_metadata: dict[str, str] | None = None) -> dict[str, str]:
    """The object's custom metadata with the stamp added."""
    return {**(object_metadata or {}), STAMP_KEY: STAMP_VALUE}


def feed_table_glob(table: str, base64url: str) -> str:
    """Server-side match_glob for every date of one feed-table."""
    return f"{table}/date=*/base64url={base64url}/data.parquet"


def newer_unstamped_dates(bucket: Any, table: str, day: str, base64url: str) -> list[str]:
    """Dates newer than `day` of this feed-table whose file lacks the stamp.

    Writing GeoParquet for `day` while any of these exist would leave an
    older file with `geometry` ahead of a newer one without it, which breaks
    plain (non-union_by_name) glob readers (§ Ordering in the spec)."""
    dates = []
    for blob in bucket.list_blobs(
        prefix=f"{table}/date=", match_glob=feed_table_glob(table, base64url)
    ):
        match = SPATIAL_OBJECT_PATTERN.match(blob.name)
        if (
            match
            and match.group("base64url") == base64url
            and match.group("date") > day
            and not is_stamped(blob.metadata)
        ):
            dates.append(match.group("date"))
    return sorted(dates)


@dataclass
class TableCoverage:
    """Stamp coverage for one spatial table, from one bucket listing.

    A feed-table (one table, one feed) is UNSAFE when some date is stamped
    while a newer date is not: a plain glob read takes its schema from the
    oldest file, and fails when that file has `geometry` and a later one
    does not. The count must always be 0."""

    total: int = 0
    stamped: int = 0
    oldest_unstamped: str | None = None
    newest_unstamped: str | None = None
    # base64url -> [oldest stamped date, newest unstamped date]
    _feeds: dict[str, list[str | None]] = field(default_factory=dict, repr=False)

    @property
    def remaining(self) -> int:
        return self.total - self.stamped

    @property
    def feed_tables(self) -> int:
        return len(self._feeds)

    def unsafe_feeds(self) -> list[str]:
        return sorted(
            b64
            for b64, (oldest_stamped, newest_unstamped) in self._feeds.items()
            if oldest_stamped and newest_unstamped and oldest_stamped < newest_unstamped
        )

    @property
    def unsafe(self) -> int:
        return len(self.unsafe_feeds())

    def add(self, day: str, stamped: bool, base64url: str = "") -> None:
        self.total += 1
        feed = self._feeds.setdefault(base64url, [None, None])
        if stamped:
            self.stamped += 1
            if feed[0] is None or day < feed[0]:
                feed[0] = day
            return
        if feed[1] is None or day > feed[1]:
            feed[1] = day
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
            "unsafe_feed_tables": self.unsafe,
        }


@dataclass
class GeoParquetCoverage:
    """Stamp coverage across the three spatial tables."""

    by_table: dict[str, TableCoverage] = field(
        default_factory=lambda: {name: TableCoverage() for name in GEOMETRY_SPECS}
    )

    def add_object(self, name: str, object_metadata: dict[str, str] | None) -> bool:
        """Count one listed object; False when it is not a spatial data file."""
        match = SPATIAL_OBJECT_PATTERN.match(name)
        if not match:
            return False
        self.by_table[match.group("table")].add(
            match.group("date"), is_stamped(object_metadata), match.group("base64url")
        )
        return True

    @property
    def remaining(self) -> int:
        return sum(t.remaining for t in self.by_table.values())

    @property
    def unsafe(self) -> int:
        return sum(t.unsafe for t in self.by_table.values())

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
}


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


def point_geometries(
    lon: pa.Array | pa.ChunkedArray, lat: pa.Array | pa.ChunkedArray
) -> tuple[pa.Array, GeometryStats]:
    """WKB Points from longitude/latitude columns. Validity and the extent
    are computed with Arrow kernels; packing is one struct call per row."""
    lon64 = pc.cast(_as_array(lon), pa.float64())
    lat64 = pc.cast(_as_array(lat), pa.float64())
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
    """The geometry column for `table`, from its own columns only."""
    if spec.geometry_type == "Point":
        lon_name, lat_name = spec.source_columns
        return point_geometries(table.column(lon_name), table.column(lat_name))
    (polyline_name,) = spec.source_columns
    return polyline_geometries(table.column(polyline_name))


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
