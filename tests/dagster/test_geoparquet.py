"""GeoParquet geometry (specs/behaviors/geoparquet.md): WKB bytes, the
valid-position rule, null handling, the `geo` metadata, and compaction
writing a file a GeoParquet-aware reader opens as geometry.

WKB is checked against shapely (an independent GEOS-backed encoder) and the
polyline decoder against the worked example in the Encoded Polyline
Algorithm's own documentation.
"""

import io
import json
import math
import struct
import tempfile
from types import SimpleNamespace
from typing import Any

import dagster as dg
import duckdb
import geopandas
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import shapely
from google.transit import gtfs_realtime_pb2

from dagster_pipeline.defs.assets import compaction
from dagster_pipeline.defs.assets.geoparquet import (
    GEOMETRY_SPECS,
    STAMP_KEY,
    STAMP_VALUE,
    GeometryStats,
    decode_polyline,
    geo_metadata,
    is_valid_position,
    linestring_wkb,
    point_geometries,
    point_wkb,
    polyline_geometries,
)
from dagster_pipeline.defs.assets.schemas import (
    SHAPES_SCHEMA,
    STOPS_SCHEMA,
    VEHICLE_POSITIONS_SCHEMA,
)
from dagster_pipeline.defs.resources import GCSResource

# The documented example: (38.5, -120.2), (40.7, -120.95), (43.252, -126.453)
GOOGLE_EXAMPLE_POLYLINE = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
GOOGLE_EXAMPLE_LATLON = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]


def _f32(value: float) -> float:
    """The float64 a float32 column widens to."""
    return float(struct.unpack("<f", struct.pack("<f", value))[0])


# ---- WKB ------------------------------------------------------------------


def test_point_wkb_known_bytes() -> None:
    # 01 = little-endian, 01000000 = Point, then x = 1.0, y = 2.0
    expected = bytes.fromhex("0101000000000000000000f03f0000000000000040")
    assert point_wkb(1.0, 2.0) == expected
    assert len(expected) == 21


@pytest.mark.parametrize(
    ("lon", "lat"),
    [(-75.1652, 39.9526), (0.0, 0.0), (-180.0, -90.0), (180.0, 90.0), (151.2093, -33.8688)],
)
def test_point_wkb_matches_shapely(lon: float, lat: float) -> None:
    """x = longitude, y = latitude, float32 widened with no rounding."""
    x, y = _f32(lon), _f32(lat)
    ours = point_wkb(x, y)
    theirs = shapely.to_wkb(shapely.Point(x, y), byte_order=1, flavor="iso")
    assert ours == theirs
    parsed = shapely.from_wkb(ours)
    assert (parsed.x, parsed.y) == (x, y)


def test_decode_polyline_documented_example() -> None:
    assert decode_polyline(GOOGLE_EXAMPLE_POLYLINE) == GOOGLE_EXAMPLE_LATLON


def test_linestring_wkb_matches_shapely() -> None:
    xy = [(lon, lat) for lat, lon in decode_polyline(GOOGLE_EXAMPLE_POLYLINE)]
    ours = linestring_wkb(xy)
    theirs = shapely.to_wkb(shapely.LineString(xy), byte_order=1, flavor="iso")
    assert ours == theirs
    assert ours[:9] == bytes.fromhex("010200000003000000")
    assert list(shapely.from_wkb(ours).coords) == [
        (-120.2, 38.5),
        (-120.95, 40.7),
        (-126.453, 43.252),
    ]


@pytest.mark.parametrize("bad", ["~", "_p~iF", "_p~iF~ps|", "abc def", "\x7f\x7f"])
def test_decode_polyline_rejects_malformed(bad: str) -> None:
    with pytest.raises(ValueError):
        decode_polyline(bad)


# ---- valid position -------------------------------------------------------


@pytest.mark.parametrize(
    ("lon", "lat", "valid"),
    [
        (0.0, 0.0, True),  # "unknown" in practice, but a position by the rule
        (180.0, 90.0, True),
        (-180.0, -90.0, True),
        (180.0001, 0.0, False),
        (0.0, -90.5, False),
        (math.nan, 0.0, False),
        (0.0, math.inf, False),
        (-math.inf, 0.0, False),
    ],
)
def test_valid_position_rule(lon: float, lat: float, valid: bool) -> None:
    assert is_valid_position(lon, lat) is valid
    geoms, stats = point_geometries(pa.array([lon], pa.float32()), pa.array([lat], pa.float32()))
    assert (geoms[0].as_py() is not None) is valid
    assert stats.null_invalid == (0 if valid else 1)


def test_point_geometries_null_handling_and_bbox() -> None:
    lon = pa.array([-75.0, None, 10.0, 200.0, math.nan, -80.5], pa.float32())
    lat = pa.array([40.0, 41.0, None, 0.0, 1.0, 35.25], pa.float32())
    geoms, stats = point_geometries(lon, lat)
    values = geoms.to_pylist()
    assert values[0] == point_wkb(-75.0, 40.0)
    assert values[1] is None and values[2] is None  # absent
    assert values[3] is None and values[4] is None  # invalid
    assert values[5] == point_wkb(-80.5, 35.25)
    assert (stats.rows, stats.with_geometry, stats.null_absent, stats.null_invalid) == (
        6,
        2,
        2,
        2,
    )
    assert stats.bbox() == [-80.5, 35.25, -75.0, 40.0]
    assert geoms.type == pa.binary()


def test_polyline_geometries_null_handling() -> None:
    one_point = "_p~iF~ps|U"
    lat100 = "_gjaR??_ibE"  # (100, 0), (100, 1): latitude out of range
    assert decode_polyline(lat100) == [(100.0, 0.0), (100.0, 1.0)]
    polylines = pa.array([GOOGLE_EXAMPLE_POLYLINE, None, "", "~", one_point, lat100])
    geoms, stats = polyline_geometries(polylines)
    values = geoms.to_pylist()
    assert shapely.from_wkb(values[0]).equals(
        shapely.LineString([(lon, lat) for lat, lon in GOOGLE_EXAMPLE_LATLON])
    )
    assert values[1:] == [None] * 5
    assert (stats.with_geometry, stats.null_absent, stats.null_invalid) == (1, 1, 4)
    assert stats.bbox() == [-126.453, 38.5, -120.2, 43.252]


# ---- geo metadata ---------------------------------------------------------


def test_geo_metadata_content() -> None:
    stats = GeometryStats(rows=2, with_geometry=2)
    stats.extend_bbox(-80.5, 35.25, -75.0, 40.0)
    meta = geo_metadata(GEOMETRY_SPECS["vehicle_positions"], stats)
    assert meta == {
        "version": "1.1.0",
        "primary_column": "geometry",
        "columns": {
            "geometry": {
                "encoding": "WKB",
                "geometry_types": ["Point"],
                "bbox": [-80.5, 35.25, -75.0, 40.0],
            }
        },
    }
    # crs omitted = OGC:CRS84 default; edges omitted = planar default
    assert "crs" not in meta["columns"]["geometry"]
    line = geo_metadata(GEOMETRY_SPECS["shapes"], stats)
    assert line["columns"]["geometry"]["geometry_types"] == ["LineString"]


def test_geo_metadata_omits_bbox_when_all_null() -> None:
    stats = GeometryStats(rows=3, null_absent=3)
    meta = geo_metadata(GEOMETRY_SPECS["stops"], stats)
    assert "bbox" not in meta["columns"]["geometry"]


def test_geometry_is_last_binary_column_of_spatial_schemas() -> None:
    for schema in (VEHICLE_POSITIONS_SCHEMA, STOPS_SCHEMA, SHAPES_SCHEMA):
        last = schema.field(len(schema) - 1)
        assert (last.name, last.type, last.nullable) == ("geometry", pa.binary(), True)
    assert set(GEOMETRY_SPECS) == {"vehicle_positions", "stops", "shapes"}


# ---- compaction writes GeoParquet ----------------------------------------


# Object metadata each upload carried, keyed by object name
UPLOAD_METADATA: dict[str, dict[str, str] | None] = {}


class _FakeBlob:
    def __init__(self, store: dict[str, bytes], name: str) -> None:
        self._store = store
        self._name = name
        self.metadata: dict[str, str] | None = None

    def download_as_bytes(self) -> bytes:
        return self._store[self._name]

    def download_as_text(self) -> str:
        raise FileNotFoundError(self._name)

    def upload_from_file(self, fileobj: Any, **_kwargs: Any) -> None:
        self._store[self._name] = fileobj.read()
        UPLOAD_METADATA[self._name] = self.metadata


class _FakeBucket:
    def __init__(self, store: dict[str, bytes]) -> None:
        self._store = store

    def blob(self, name: str) -> _FakeBlob:
        return _FakeBlob(self._store, name)

    def list_blobs(self, prefix: str = "", **_kwargs: Any) -> list[SimpleNamespace]:
        # compaction's ordering check lists the feed-table's other dates
        return [
            SimpleNamespace(name=n, metadata=UPLOAD_METADATA.get(n))
            for n in sorted(self._store)
            if n.startswith(prefix)
        ]


class _FakeClient:
    def __init__(self, store: dict[str, bytes]) -> None:
        self._store = store

    def bucket(self, _name: str) -> _FakeBucket:
        return _FakeBucket(self._store)


PARTITION = dg.MultiPartitionKey({"date": "2026-07-01", "feed": "example.com/feed"})


def _run_compaction(
    monkeypatch: pytest.MonkeyPatch,
    store: dict[str, bytes],
    feed_type: str,
    tables: tuple[compaction.TableSpec, ...],
) -> dict[str, tuple[dict[str, int], dict[str, Any]]]:
    monkeypatch.setattr(compaction, "list_pb_files", lambda *_a, **_k: sorted(store))
    monkeypatch.setattr(GCSResource, "get_client", lambda _self: _FakeClient(store))
    gcs = GCSResource(protobuf_bucket="pb", parquet_bucket="pq")
    context = dg.build_asset_context(partition_key=PARTITION)
    return compaction.compact_feed_tables(context, gcs, feed_type, tables)


def _uploaded(store: dict[str, bytes], table: str) -> bytes:
    (name,) = [k for k in store if k.startswith(f"{table}/") and k.endswith("data.parquet")]
    return store[name]


def test_compaction_writes_readable_geoparquet_vehicle_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def snapshot(points: list[tuple[str, float, float]]) -> bytes:
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.header.gtfs_realtime_version = "2.0"
        for entity_id, lat, lon in points:
            e = feed.entity.add()
            e.id = entity_id
            e.vehicle.position.latitude = lat
            e.vehicle.position.longitude = lon
        e = feed.entity.add()  # no position: absent geometry
        e.id = "no-position"
        e.vehicle.vehicle.id = "bus"
        return feed.SerializeToString()

    store = {
        "a.pb": snapshot([("v1", 39.9526, -75.1652), ("bad", 95.0, 0.0)]),
        "b.pb": snapshot([("v2", 40.5, -74.25)]),
    }
    spec = (
        compaction.TableSpec(
            "vehicle_positions", VEHICLE_POSITIONS_SCHEMA, compaction.extract_vehicle_positions
        ),
    )
    results = _run_compaction(monkeypatch, store, "vehicle_positions", spec)
    _value, metadata = results["vehicle_positions"]
    assert metadata["geometry_rows"] == 5
    assert metadata["geometry_non_null"] == 2
    assert metadata["geometry_null_absent"] == 2
    assert metadata["geometry_null_invalid"] == 1

    data = _uploaded(store, "vehicle_positions")
    (vp_name,) = [k for k in store if k.startswith("vehicle_positions/")]
    # The stamp rode the same upload as the content
    assert UPLOAD_METADATA[vp_name] == {STAMP_KEY: STAMP_VALUE}
    pf = pq.ParquetFile(io.BytesIO(data))
    assert pf.schema_arrow.names[-1] == "geometry"
    assert pf.metadata.num_row_groups == 2  # one per .pb, unchanged by geometry
    geo = json.loads(pf.metadata.metadata[b"geo"])
    assert geo["columns"]["geometry"]["geometry_types"] == ["Point"]
    assert geo["columns"]["geometry"]["bbox"] == [
        _f32(-75.1652),
        _f32(39.9526),
        _f32(-74.25),
        _f32(40.5),
    ]
    # No statistics on the WKB column; statistics kept on the others
    rg = pf.metadata.row_group(0)
    names = pf.schema_arrow.names
    assert rg.column(names.index("geometry")).statistics is None
    assert rg.column(names.index("latitude")).statistics is not None

    # A GeoParquet-aware reader opens it as geometry, in OGC:CRS84
    gdf = geopandas.read_parquet(io.BytesIO(data))
    assert gdf.geometry.name == "geometry"
    assert gdf.crs is not None and gdf.crs.to_string() == "OGC:CRS84"
    by_id = dict(zip(gdf["entity_id"], gdf.geometry, strict=True))
    # DuckDB (>= 1.5, no extension needed to read) sees a GEOMETRY column too
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/data.parquet"
        with open(path, "wb") as fh:
            fh.write(data)
        con = duckdb.connect()
        [(geo_type,)] = con.sql(f"SELECT DISTINCT typeof(geometry) FROM '{path}'").fetchall()
        assert geo_type.startswith("GEOMETRY")
        wkt = dict(con.sql(f"SELECT entity_id, geometry::VARCHAR FROM '{path}'").fetchall())
        assert wkt["v1"].startswith("POINT (-75.165")
        assert wkt["no-position"] is None
    assert (by_id["v1"].x, by_id["v1"].y) == (_f32(-75.1652), _f32(39.9526))
    assert by_id["bad"] is None and by_id["no-position"] is None


def test_compaction_writes_geoparquet_shapes_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    e = feed.entity.add()
    e.id = "shape-1"
    e.shape.shape_id = "detour"
    e.shape.encoded_polyline = GOOGLE_EXAMPLE_POLYLINE
    e = feed.entity.add()
    e.id = "shape-bad"
    e.shape.shape_id = "broken"
    e.shape.encoded_polyline = "~"
    e = feed.entity.add()
    e.id = "stop-1"
    e.stop.stop_id = "s1"
    e.stop.stop_lat = 43.07
    e.stop.stop_lon = -89.4
    e = feed.entity.add()
    e.id = "stop-nopos"
    e.stop.stop_id = "s2"
    store = {"a.pb": feed.SerializeToString()}

    results = _run_compaction(monkeypatch, store, "trip_updates", compaction.TRIP_UPDATES_TABLES)
    assert results["shapes"][1]["geometry_null_invalid"] == 1
    assert results["stops"][1]["geometry_null_absent"] == 1
    assert "geometry_rows" not in results["trip_updates"][1]

    shapes = geopandas.read_parquet(io.BytesIO(_uploaded(store, "shapes")))
    line = shapes.set_index("entity_id").geometry["shape-1"]
    assert line.geom_type == "LineString"
    assert list(line.coords) == [(lon, lat) for lat, lon in GOOGLE_EXAMPLE_LATLON]
    assert shapes.set_index("entity_id").geometry["shape-bad"] is None

    stops = geopandas.read_parquet(io.BytesIO(_uploaded(store, "stops")))
    point = stops.set_index("entity_id").geometry["stop-1"]
    assert (point.x, point.y) == (_f32(-89.4), _f32(43.07))

    stops_geo = json.loads(pq.read_metadata(io.BytesIO(_uploaded(store, "stops"))).metadata[b"geo"])
    assert stops_geo["columns"]["geometry"]["bbox"] == [
        _f32(-89.4),
        _f32(43.07),
        _f32(-89.4),
        _f32(43.07),
    ]
    for table in ("shapes", "stops"):
        (name,) = [k for k in store if k.startswith(f"{table}/")]
        assert UPLOAD_METADATA[name] == {STAMP_KEY: STAMP_VALUE}
    # Non-spatial outputs stay plain Parquet
    tu_meta = [k for k in store if k.startswith("trip_updates/")]
    assert not tu_meta  # no trip_update entities -> no file at all


def test_rematerializing_an_old_date_defers_geoparquet_while_newer_is_unstamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordering rule: an old date re-materialized after release while a newer
    date of the same feed-table is still unpatched is written as plain
    Parquet, unstamped, so plain glob readers never see geometry in an older
    file ahead of a newer file without it."""
    b64 = compaction.encode_base64url("https://example.com/feed")
    newer = f"vehicle_positions/date=2026-07-05/base64url={b64}/data.parquet"
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    e = feed.entity.add()
    e.id = "v1"
    e.vehicle.position.latitude = 40.0
    e.vehicle.position.longitude = -75.0
    store = {"a.pb": feed.SerializeToString(), newer: b"pre-release file"}
    monkeypatch.setattr(compaction, "list_pb_files", lambda *_a, **_k: ["a.pb"])
    monkeypatch.setattr(GCSResource, "get_client", lambda _self: _FakeClient(store))
    UPLOAD_METADATA.pop(newer, None)  # the newer file carries no stamp
    gcs = GCSResource(protobuf_bucket="pb", parquet_bucket="pq")
    context = dg.build_asset_context(partition_key=PARTITION)  # date 2026-07-01
    spec = (
        compaction.TableSpec(
            "vehicle_positions", VEHICLE_POSITIONS_SCHEMA, compaction.extract_vehicle_positions
        ),
    )
    results = compaction.compact_feed_tables(context, gcs, "vehicle_positions", spec)
    _value, metadata = results["vehicle_positions"]
    assert metadata["geoparquet_deferred"] is True
    assert "geometry_rows" not in metadata
    name = f"vehicle_positions/date=2026-07-01/base64url={b64}/data.parquet"
    pf = pq.ParquetFile(io.BytesIO(store[name]))
    assert "geometry" not in pf.schema_arrow.names
    assert b"geo" not in (pf.metadata.metadata or {})
    assert UPLOAD_METADATA[name] is None  # unstamped: the patch job owns it

    # once the newer date is stamped, the same re-materialization is GeoParquet
    UPLOAD_METADATA[newer] = {STAMP_KEY: STAMP_VALUE}
    compaction.compact_feed_tables(context, gcs, "vehicle_positions", spec)
    pf = pq.ParquetFile(io.BytesIO(store[name]))
    assert pf.schema_arrow.names[-1] == "geometry"
    assert UPLOAD_METADATA[name] == {STAMP_KEY: STAMP_VALUE}
