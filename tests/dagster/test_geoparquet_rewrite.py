"""Rewriting a parquet file from itself as GeoParquet
(specs/behaviors/geoparquet.md § Rewriting a file from itself): every
pre-existing column kept bit for bit, `geometry` appended, verification
refusing anything else. Schedule ingest uses it on gtfs-digester's
stops.parquet and shapes.parquet.
"""

import io
import json
import math
import struct
from typing import Any

import geopandas
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dagster_pipeline.defs.assets import geoparquet as gp
from dagster_pipeline.defs.assets.geoparquet import point_wkb
from dagster_pipeline.defs.assets.schemas import (
    SHAPES_SCHEMA,
    STOPS_SCHEMA,
    VEHICLE_POSITIONS_SCHEMA,
)

FEED = "https://gtfs.example.com/vehicle_positions"
POLYLINE = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"


def _pre_geometry(schema: pa.Schema) -> pa.Schema:
    """The schema files were written with before this change."""
    return pa.schema([f for f in schema if f.name != "geometry"])


def _old_vp_file(row_groups: list[list[tuple[float | None, float | None]]]) -> bytes:
    """A vehicle_positions file as compaction wrote it before GeoParquet:
    no geometry, one row group per snapshot, zstd 9."""
    schema = _pre_geometry(VEHICLE_POSITIONS_SCHEMA)
    out = io.BytesIO()
    with pq.ParquetWriter(out, schema, compression="zstd", compression_level=9) as writer:
        for g, points in enumerate(row_groups):
            records = [
                {
                    "source_file": f"snap-{g}.pb",
                    "feed_url": FEED,
                    "entity_id": f"v{i}",
                    "fetch_timestamp": None,
                    "latitude": lat,
                    "longitude": lon,
                    "bearing": -0.0 if i == 0 else 90.0,
                    "vehicle_id": None if i % 2 else f"bus-{i}",
                    "feed_timestamp": 1_754_000_000 + g,
                }
                for i, (lon, lat) in enumerate(points)
            ]
            writer.write_table(pa.Table.from_pylist(records, schema=schema))
    return out.getvalue()


def _old_file(table: str, records: list[dict[str, Any]]) -> bytes:
    schema = _pre_geometry({"stops": STOPS_SCHEMA, "shapes": SHAPES_SCHEMA}[table])
    out = io.BytesIO()
    pq.write_table(
        pa.Table.from_pylist(records, schema=schema),
        out,
        compression="zstd",
        compression_level=9,
    )
    return out.getvalue()


def _canonical(value: Any) -> Any:
    """Bitwise identity for floats (NaN == NaN, -0.0 != 0.0), raw otherwise."""
    if isinstance(value, float):
        return struct.pack("<d", value)
    return value


VP_GROUPS: list[list[tuple[float | None, float | None]]] = [
    [(-75.1652, 39.9526), (None, None), (200.0, 10.0)],
    [(math.nan, 40.0), (-74.0, 40.5)],
    [(0.0, 0.0)],
]


# ---- the rewrite itself ----------------------------------------------------


def test_rewrite_preserves_every_column_exactly_and_appends_geometry() -> None:
    original = _old_vp_file(VP_GROUPS)
    rewritten = gp.rewrite_as_geoparquet(original, "vehicle_positions")

    old_pf = pq.ParquetFile(io.BytesIO(original))
    new_pf = pq.ParquetFile(io.BytesIO(rewritten.data))
    old_t, new_t = old_pf.read(), new_pf.read()
    assert new_t.column_names == [*old_t.column_names, "geometry"]
    assert new_t.schema.remove(len(new_t.schema) - 1).equals(old_t.schema)
    assert new_pf.metadata.num_row_groups == old_pf.metadata.num_row_groups == 3
    assert [new_pf.metadata.row_group(i).num_rows for i in range(3)] == [3, 2, 1]
    for name in old_t.column_names:
        old_values = [_canonical(v) for v in old_t.column(name).to_pylist()]
        new_values = [_canonical(v) for v in new_t.column(name).to_pylist()]
        assert old_values == new_values, name
        assert old_t.column(name).type == new_t.column(name).type

    geometry = new_t.column("geometry").to_pylist()
    assert geometry[0] == point_wkb(
        struct.unpack("<f", struct.pack("<f", -75.1652))[0],
        struct.unpack("<f", struct.pack("<f", 39.9526))[0],
    )
    assert geometry[1:4] == [None, None, None]  # absent, out of range, NaN
    assert geometry[5] == point_wkb(0.0, 0.0)
    assert (rewritten.stats.null_absent, rewritten.stats.null_invalid) == (1, 2)

    geo = json.loads(new_pf.metadata.metadata[b"geo"])
    assert geo["version"] == "1.1.0"
    assert geo["columns"]["geometry"]["bbox"][0] == pytest.approx(-75.1652, abs=1e-5)
    gdf = geopandas.read_parquet(io.BytesIO(rewritten.data))
    assert gdf.geometry.iloc[4].x == -74.0


def test_rewrite_shapes_and_stops() -> None:
    shapes = _old_file(
        "shapes",
        [
            {"source_file": "a", "feed_url": FEED, "entity_id": "s1", "encoded_polyline": POLYLINE},
            {"source_file": "a", "feed_url": FEED, "entity_id": "s2", "encoded_polyline": None},
        ],
    )
    out = gp.rewrite_as_geoparquet(shapes, "shapes")
    gdf = geopandas.read_parquet(io.BytesIO(out.data))
    assert gdf.geometry.iloc[0].geom_type == "LineString"
    assert gdf.geometry.iloc[1] is None
    stops = _old_file(
        "stops",
        [
            {
                "source_file": "a",
                "feed_url": FEED,
                "entity_id": "x",
                "stop_lat": 1.5,
                "stop_lon": 2.5,
            }
        ],
    )
    out = gp.rewrite_as_geoparquet(stops, "stops")
    geo = json.loads(pq.read_metadata(io.BytesIO(out.data)).metadata[b"geo"])
    assert geo["columns"]["geometry"] == {
        "encoding": "WKB",
        "geometry_types": ["Point"],
        "bbox": [2.5, 1.5, 2.5, 1.5],
    }


def test_verify_detects_a_changed_value() -> None:
    original = _old_vp_file(VP_GROUPS)
    rewritten = gp.rewrite_as_geoparquet(original, "vehicle_positions")
    table = pq.read_table(io.BytesIO(rewritten.data))
    idx = table.column_names.index("entity_id")
    tampered = table.set_column(
        idx, table.schema.field(idx), pa.array(["X", *table.column(idx).to_pylist()[1:]])
    )
    buf = io.BytesIO()
    pq.write_table(tampered, buf, row_group_size=3)
    with pytest.raises(gp.RewriteVerificationError):
        gp.verify_rewrite(
            pq.ParquetFile(io.BytesIO(original)), pq.ParquetFile(io.BytesIO(buf.getvalue()))
        )


def test_verify_treats_nan_bitwise() -> None:
    """NaN in a coordinate column must not fail verification (Arrow's
    default equality calls NaN != NaN)."""
    original = _old_vp_file([[(math.nan, math.nan)]])
    gp.rewrite_as_geoparquet(original, "vehicle_positions")  # raises if not identical


# ---- schedule files (specs/behaviors/geoparquet.md § Schedule tables) ------


def _schedule_file(columns: dict[str, list[str | None]]) -> bytes:
    """A schedule file as gtfs-digester writes it: every column text, one
    row group, zstd at the default level."""
    out = io.BytesIO()
    table = pa.table({name: pa.array(values, pa.string()) for name, values in columns.items()})
    pq.write_table(table, out, compression="zstd")
    return out.getvalue()


STOPS_COLUMNS: dict[str, list[str | None]] = {
    "stop_id": ["s1", "s2", "s3", "s4", "s5", "node"],
    "stop_name": ["One", "Two", "Three", "Four", "Five", ""],
    "stop_lat": ["39.9526", " 40.5 ", "", None, "north", ""],
    "stop_lon": ["-75.1652", "-74.0", "-75.0", "-75.0", "-75.0", ""],
    "location_type": ["0", "0", "0", "0", "0", "3"],  # a generic node: no location
}

SHAPES_COLUMNS: dict[str, list[str | None]] = {
    "shape_id": ["A", "A", "A", "B", "B"],
    "shape_pt_lat": ["39.1", "39.2", "39.3", "91", "40.0"],
    "shape_pt_lon": ["-75.1", "-75.2", "-75.3", "-75.0", "1e1"],
    "shape_pt_sequence": ["1", "2", "10", "1", "2"],
}


def test_schedule_stops_text_coordinates_null_and_no_location() -> None:
    original = _schedule_file(STOPS_COLUMNS)
    rewritten = gp.rewrite_as_geoparquet(original, "schedule_stops")
    old_t = pq.read_table(io.BytesIO(original))
    new_t = pq.read_table(io.BytesIO(rewritten.data))
    assert new_t.column_names == [*old_t.column_names, "geometry"]
    for name in old_t.column_names:
        assert new_t.column(name).equals(old_t.column(name)), name
    geometry = new_t.column("geometry").to_pylist()
    assert geometry[0] == point_wkb(-75.1652, 39.9526)  # parsed from text, exact decimal
    assert geometry[1] == point_wkb(-74.0, 40.5)  # surrounding blanks ignored
    assert geometry[2:] == [None] * 4
    # blank, null and the generic node's blanks are absent; "north" is invalid
    assert (rewritten.stats.with_geometry, rewritten.stats.null_absent) == (2, 3)
    assert rewritten.stats.null_invalid == 1
    geo = json.loads(pq.read_metadata(io.BytesIO(rewritten.data)).metadata[b"geo"])
    assert geo["columns"]["geometry"] == {
        "encoding": "WKB",
        "geometry_types": ["Point"],
        "bbox": [-75.1652, 39.9526, -74.0, 40.5],
    }


def test_schedule_stops_without_coordinate_columns_are_null_geometry() -> None:
    original = _schedule_file({"stop_id": ["s1", "s2"], "stop_name": ["a", "b"]})
    rewritten = gp.rewrite_as_geoparquet(original, "schedule_stops")
    new_t = pq.read_table(io.BytesIO(rewritten.data))
    assert new_t.column("geometry").to_pylist() == [None, None]
    assert (rewritten.stats.null_absent, rewritten.stats.null_invalid) == (2, 0)
    geo = json.loads(pq.read_metadata(io.BytesIO(rewritten.data)).metadata[b"geo"])
    assert "bbox" not in geo["columns"]["geometry"]  # every geometry null


def test_schedule_shapes_one_point_per_row_order_and_count_kept() -> None:
    original = _schedule_file(SHAPES_COLUMNS)
    rewritten = gp.rewrite_as_geoparquet(original, "schedule_shapes")
    new_t = pq.read_table(io.BytesIO(rewritten.data))
    assert new_t.num_rows == 5
    assert new_t.column("shape_id").to_pylist() == SHAPES_COLUMNS["shape_id"]
    assert new_t.column("shape_pt_sequence").to_pylist() == SHAPES_COLUMNS["shape_pt_sequence"]
    gdf = geopandas.read_parquet(io.BytesIO(rewritten.data))
    assert list(gdf.geometry.geom_type[:3]) == ["Point"] * 3
    assert [(p.x, p.y) for p in gdf.geometry[:3]] == [(-75.1, 39.1), (-75.2, 39.2), (-75.3, 39.3)]
    assert gdf.geometry.iloc[3] is None  # latitude 91: not a valid position
    assert (gdf.geometry.iloc[4].x, gdf.geometry.iloc[4].y) == (10.0, 40.0)  # "1e1" parses
    assert (rewritten.stats.with_geometry, rewritten.stats.null_invalid) == (4, 1)


def test_schedule_verify_refuses_changed_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rewrite that also "normalized" the text coordinates is refused."""
    real_with_geometry = gp.with_geometry

    def normalizing(table: pa.Table, spec: Any) -> tuple[pa.Table, Any]:
        out, stats = real_with_geometry(table, spec)
        idx = out.column_names.index("stop_lat")
        lat = pa.array([v + "00" if v else v for v in out.column(idx).to_pylist()], pa.string())
        return out.set_column(idx, out.schema.field(idx), lat), stats

    monkeypatch.setattr(gp, "with_geometry", normalizing)
    with pytest.raises(gp.RewriteVerificationError, match="stop_lat differs"):
        gp.rewrite_as_geoparquet(_schedule_file(STOPS_COLUMNS), "schedule_stops")
