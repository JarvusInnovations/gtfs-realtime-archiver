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
import zipfile
from pathlib import Path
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
    GeoParquetCoverage,
    SpatialObject,
    build_geometry,
    coordinates_float64,
    decode_polyline,
    geo_metadata,
    is_valid_position,
    linestring_wkb,
    point_geometries,
    point_wkb,
    polyline_geometries,
    spatial_object,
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
    assert set(GEOMETRY_SPECS) == {
        "vehicle_positions",
        "stops",
        "shapes",
        "schedule_stops",
        "schedule_shapes",
    }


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


# ---- schedule tables (specs/behaviors/geoparquet.md § Schedule tables) ----


def test_text_coordinates_parse_blank_is_absent_and_junk_is_invalid() -> None:
    text = pa.array(
        ["39.9526", " -75.5 ", "+1", ".5", "1e1", "", "  ", None, "north", "1_0", "nan"]
    )
    values = coordinates_float64(text).to_pylist()
    assert values[:5] == [39.9526, -75.5, 1.0, 0.5, 10.0]
    assert values[5:8] == [None, None, None]  # blank or null: absent
    # present but not a GTFS number: NaN, which the position rule rejects
    assert all(math.isnan(v) for v in values[8:])
    # numeric columns are widened exactly, as before
    assert coordinates_float64(pa.array([1.5], pa.float32())).to_pylist() == [1.5]


def test_text_point_geometries_counts() -> None:
    lon = pa.array(["-75.0", "", "-75.0", "abc", "181"])
    lat = pa.array(["40.0", "40.0", None, "40.0", "0"])
    geoms, stats = point_geometries(lon, lat)
    assert geoms.to_pylist() == [point_wkb(-75.0, 40.0), None, None, None, None]
    assert (stats.with_geometry, stats.null_absent, stats.null_invalid) == (1, 2, 2)


def test_missing_coordinate_columns_build_all_null_geometry() -> None:
    table = pa.table({"stop_id": ["a", "b", "c"]})
    geoms, stats = build_geometry(table, GEOMETRY_SPECS["schedule_stops"])
    assert geoms.to_pylist() == [None, None, None]
    assert (stats.null_absent, stats.bbox()) == (3, None)


def test_spatial_object_names() -> None:
    b64 = "aHR0cHM6Ly9leGFtcGxlLmNvbS9ndGZzLnppcA"
    digest = "v1:" + "0" * 64
    base = f"schedules/base64url={b64}/_feed_digest={digest}"
    assert spatial_object(f"{base}/stops.parquet") == SpatialObject(
        "schedule_stops", b64, None, digest
    )
    assert spatial_object(f"{base}/shapes.parquet") == SpatialObject(
        "schedule_shapes", b64, None, digest
    )
    for not_spatial in ("routes.parquet", "stop_times.parquet", "metadata.json"):
        assert spatial_object(f"{base}/{not_spatial}") is None
    assert spatial_object("stops/date=2026-08-06/base64url=abc/data.parquet") == SpatialObject(
        "stops", "abc", "2026-08-06", "2026-08-06"
    )
    assert spatial_object("trip_updates/date=2026-08-06/base64url=abc/data.parquet") is None


def test_schedule_coverage_is_mixed_by_digest_and_has_no_dates() -> None:
    coverage = GeoParquetCoverage()
    base = "schedules/base64url=abc/_feed_digest="
    stamp = {STAMP_KEY: STAMP_VALUE}
    assert coverage.add_object(f"{base}v1:aa/stops.parquet", stamp)
    assert coverage.add_object(f"{base}v1:bb/stops.parquet", None)
    assert coverage.add_object(f"{base}v1:00/shapes.parquet", None)
    assert coverage.add_object(f"{base}v1:bb/shapes.parquet", stamp)
    assert not coverage.add_object(f"{base}v1:bb/routes.parquet", None)
    stops = coverage.by_table["schedule_stops"]
    assert (stops.total, stops.stamped, stops.mixed) == (2, 1, 1)  # aa stamped, bb not
    assert stops.oldest_unstamped is None and stops.newest_unstamped is None
    assert coverage.by_table["schedule_shapes"].mixed == 0  # the unstamped one sorts first
    assert coverage.remaining == 2
    assert coverage.oldest_unstamped is None


# ---- schedule ingest writes GeoParquet -------------------------------------


class _UploadBlob:
    def __init__(self, uploads: list[tuple[str, bytes, str, dict[str, str] | None]], name: str):
        self._uploads = uploads
        self.name = name
        self.metadata: dict[str, str] | None = None

    def upload_from_file(self, fileobj: Any, content_type: str) -> None:
        self._uploads.append((self.name, fileobj.read(), content_type, self.metadata))


class _UploadBucket:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes, str, dict[str, str] | None]] = []

    def blob(self, name: str) -> _UploadBlob:
        return _UploadBlob(self.uploads, name)


def _gtfs_zip() -> bytes:
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\n"
        "a,Agency,https://example.com,America/New_York\n",
        "routes.txt": "route_id,agency_id,route_short_name,route_type\nr1,a,1,3\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon,location_type\n"
        "s1,One,39.9526,-75.1652,0\n"
        "s2,Two,,,3\n"
        "s3,Three,40.1,-75.2,0\n",
        "shapes.txt": "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
        "A,39.1,-75.1,1\n"
        "A,39.2,-75.2,2\n"
        "A,39.3,-75.3,10\n",
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return out.getvalue()


def test_schedule_ingest_writes_geoparquet_stops_and_shapes_only() -> None:
    from gtfs_digester import GTFSArchive, write_exploded

    from dagster_pipeline.defs.assets.schedule import write_schedule_version
    from dagster_pipeline.geoparquet_patch import is_geoparquet, patch_parquet_bytes

    archive = GTFSArchive.from_zip(_gtfs_zip())
    bucket = _UploadBucket()
    metadata, geometry = write_schedule_version(
        archive,
        bucket,
        "abc",
        schedule_url="https://example.com/gtfs.zip",
        date_retrieved="2026-12-26T00:00:00Z",
        source_sha256="0" * 64,
    )
    fp = archive.fingerprint.root_hash
    prefix = f"schedules/base64url=abc/_feed_digest={fp}/"
    names = [name.removeprefix(prefix) for name, *_ in bucket.uploads]
    assert names == [
        "agency.parquet",
        "routes.parquet",
        "shapes.parquet",
        "stops.parquet",
        "metadata.json",  # the commit marker, last
    ]
    uploaded = {
        name.removeprefix(prefix): (data, ct, meta) for name, data, ct, meta in bucket.uploads
    }

    # what gtfs-digester alone writes for this archive
    with tempfile.TemporaryDirectory() as tmp:
        write_exploded(
            archive,
            base_path=tmp,
            schedule_url="https://example.com/gtfs.zip",
            date_retrieved="2026-12-26T00:00:00Z",
            source_sha256="0" * 64,
        )
        digester = {p.name: p.read_bytes() for p in (Path(tmp) / f"_feed_digest={fp}").iterdir()}

    for stem in ("stops", "shapes"):
        data, content_type, meta = uploaded[f"{stem}.parquet"]
        assert meta == {STAMP_KEY: STAMP_VALUE}
        assert content_type == "application/octet-stream"
        assert is_geoparquet(pq.read_metadata(io.BytesIO(data)))
        # the same bytes the history patch makes from the digester's file
        assert data == patch_parquet_bytes(digester[f"{stem}.parquet"], f"schedule_{stem}").data
    for other in ("agency.parquet", "routes.parquet"):
        data, content_type, meta = uploaded[other]
        assert data == digester[other] and meta is None  # untouched
        assert content_type == "application/octet-stream"
    data, content_type, meta = uploaded["metadata.json"]
    assert data == digester["metadata.json"] and content_type == "application/json"
    assert json.loads(data)["_feed_digest"] == metadata._feed_digest == fp

    stops = geopandas.read_parquet(io.BytesIO(uploaded["stops.parquet"][0]))
    assert [None if g is None else (g.x, g.y) for g in stops.geometry] == [
        (-75.1652, 39.9526),
        None,  # a generic node with no location
        (-75.2, 40.1),
    ]
    shapes_df = geopandas.read_parquet(io.BytesIO(uploaded["shapes.parquet"][0]))
    assert list(shapes_df["shape_pt_sequence"]) == ["1", "2", "10"]  # order kept
    assert all(g.geom_type == "Point" for g in shapes_df.geometry)
    assert geometry.as_metadata()["schedule_stops"]["geometry_null_absent"] == 1
    assert geometry.as_metadata()["schedule_shapes"]["geometry_non_null"] == 3
