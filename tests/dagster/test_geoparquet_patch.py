"""The GeoParquet history patch (specs/behaviors/geoparquet.md
§ Bringing history up, § Tracking progress).

Storage is an in-memory fake with object generations, so the
ifGenerationMatch path, the stamp and the skip rules are exercised without
any bucket.
"""

import hashlib
import io
import json
import math
import struct
from dataclasses import dataclass, field
from typing import Any

import geopandas
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed

from dagster_pipeline import geoparquet_patch as gp
from dagster_pipeline.defs.assets.compaction import encode_base64url
from dagster_pipeline.defs.assets.geoparquet import STAMP_KEY, STAMP_VALUE, point_wkb
from dagster_pipeline.defs.assets.schemas import (
    SHAPES_SCHEMA,
    STOPS_SCHEMA,
    VEHICLE_POSITIONS_SCHEMA,
)

BUCKET = "parquet-bucket"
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


def test_patch_preserves_every_column_exactly_and_appends_geometry() -> None:
    original = _old_vp_file(VP_GROUPS)
    patched = gp.patch_parquet_bytes(original, "vehicle_positions")

    old_pf = pq.ParquetFile(io.BytesIO(original))
    new_pf = pq.ParquetFile(io.BytesIO(patched.data))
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
    assert (patched.stats.null_absent, patched.stats.null_invalid) == (1, 2)

    geo = json.loads(new_pf.metadata.metadata[b"geo"])
    assert geo["version"] == "1.1.0"
    assert geo["columns"]["geometry"]["bbox"][0] == pytest.approx(-75.1652, abs=1e-5)
    gdf = geopandas.read_parquet(io.BytesIO(patched.data))
    assert gdf.geometry.iloc[4].x == -74.0


def test_patch_shapes_and_stops() -> None:
    shapes = _old_file(
        "shapes",
        [
            {"source_file": "a", "feed_url": FEED, "entity_id": "s1", "encoded_polyline": POLYLINE},
            {"source_file": "a", "feed_url": FEED, "entity_id": "s2", "encoded_polyline": None},
        ],
    )
    out = gp.patch_parquet_bytes(shapes, "shapes")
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
    out = gp.patch_parquet_bytes(stops, "stops")
    geo = json.loads(pq.read_metadata(io.BytesIO(out.data)).metadata[b"geo"])
    assert geo["columns"]["geometry"] == {
        "encoding": "WKB",
        "geometry_types": ["Point"],
        "bbox": [2.5, 1.5, 2.5, 1.5],
    }


def test_verify_detects_a_changed_value() -> None:
    original = _old_vp_file(VP_GROUPS)
    patched = gp.patch_parquet_bytes(original, "vehicle_positions")
    table = pq.read_table(io.BytesIO(patched.data))
    idx = table.column_names.index("entity_id")
    tampered = table.set_column(
        idx, table.schema.field(idx), pa.array(["X", *table.column(idx).to_pylist()[1:]])
    )
    buf = io.BytesIO()
    pq.write_table(tampered, buf, row_group_size=3)
    with pytest.raises(gp.PatchVerificationError):
        gp.verify_patch(
            pq.ParquetFile(io.BytesIO(original)), pq.ParquetFile(io.BytesIO(buf.getvalue()))
        )


def test_verify_treats_nan_bitwise() -> None:
    """NaN in a coordinate column must not fail verification (Arrow's
    default equality calls NaN != NaN)."""
    original = _old_vp_file([[(math.nan, math.nan)]])
    gp.patch_parquet_bytes(original, "vehicle_positions")  # raises if not identical


def test_footer_only_read_matches_full_metadata() -> None:
    data = _old_vp_file(VP_GROUPS)
    store = FakeStore()
    store.put("vehicle_positions/date=2026-07-01/base64url=x/data.parquet", data)
    blob = store.bucket.blob("vehicle_positions/date=2026-07-01/base64url=x/data.parquet")
    meta = gp.read_footer_metadata(blob, len(data))
    assert meta.num_rows == 6
    assert meta.num_row_groups == 3
    assert not gp.is_geoparquet(meta)
    assert all(call["start"] is not None for call in store.downloads)


# ---- fake storage -----------------------------------------------------------


@dataclass
class FakeObject:
    data: bytes
    generation: int
    metadata: dict[str, str] | None = None
    storage_class: str = "STANDARD"
    content_type: str = "application/octet-stream"


@dataclass
class Listed:
    name: str
    generation: int
    size: int
    metadata: dict[str, str] | None
    storage_class: str
    content_type: str
    cache_control: str | None = None


class FakeBlob:
    def __init__(self, store: "FakeStore", name: str, generation: int | None = None) -> None:
        self.store = store
        self.name = name
        self.pinned = generation
        self.metadata: dict[str, str] | None = None
        self.storage_class: str | None = None
        self.cache_control: str | None = None

    def _current(self) -> FakeObject:
        obj = self.store.objects.get(self.name)
        if obj is None or (self.pinned is not None and obj.generation != self.pinned):
            raise NotFound(self.name)
        return obj

    def download_as_bytes(self, start: int | None = None, end: int | None = None) -> bytes:
        self.store.downloads.append({"name": self.name, "start": start, "end": end})
        data = self._current().data
        if start is None:
            return data
        return data[start : (end + 1 if end is not None else None)]

    def upload_from_file(
        self, fileobj: Any, content_type: str, if_generation_match: int | None = None
    ) -> None:
        current = self.store.objects.get(self.name)
        if if_generation_match is not None and (
            current is None or current.generation != if_generation_match
        ):
            raise PreconditionFailed(self.name)
        self.store.uploads.append(self.name)
        self.store.objects[self.name] = FakeObject(
            fileobj.read(),
            self.store.next_generation(),
            self.metadata,
            self.storage_class or "STANDARD",
            content_type,
        )

    def patch(self, if_generation_match: int | None = None) -> None:
        current = self.store.objects.get(self.name)
        if current is None or (
            if_generation_match is not None and current.generation != if_generation_match
        ):
            raise PreconditionFailed(self.name)
        self.store.metadata_patches.append(self.name)
        current.metadata = self.metadata  # same generation: metadata only


class FakeBucket:
    def __init__(self, store: "FakeStore") -> None:
        self.store = store

    def blob(self, name: str, generation: int | None = None) -> FakeBlob:
        return FakeBlob(self.store, name, generation)


@dataclass
class FakeStore:
    objects: dict[str, FakeObject] = field(default_factory=dict)
    downloads: list[dict[str, Any]] = field(default_factory=list)
    uploads: list[str] = field(default_factory=list)
    metadata_patches: list[str] = field(default_factory=list)
    list_prefixes: list[str] = field(default_factory=list)
    _generation: int = 100

    def next_generation(self) -> int:
        self._generation += 1
        return self._generation

    def put(self, name: str, data: bytes, **kwargs: Any) -> None:
        self.objects[name] = FakeObject(data, self.next_generation(), **kwargs)

    @property
    def bucket(self) -> FakeBucket:
        return FakeBucket(self)

    # client interface
    def list_blobs(self, _bucket: str, prefix: str = "") -> list[Listed]:
        self.list_prefixes.append(prefix)
        return [
            Listed(n, o.generation, len(o.data), o.metadata, o.storage_class, o.content_type)
            for n, o in sorted(self.objects.items())
            if n.startswith(prefix)
        ]


class FakeClient:
    def __init__(self, store: FakeStore) -> None:
        self.store = store

    def list_blobs(self, bucket: str, prefix: str = "") -> list[Listed]:
        return self.store.list_blobs(bucket, prefix)

    def bucket(self, _name: str) -> FakeBucket:
        return self.store.bucket


def _vp_name(day: str, feed: str = FEED) -> str:
    return f"vehicle_positions/date={day}/base64url={encode_base64url(feed)}/data.parquet"


def _run(store: FakeStore, **kwargs: Any) -> gp.PatchSummary:
    return gp.patch_bucket(FakeClient(store), BUCKET, **kwargs)


# ---- the job over storage ---------------------------------------------------


def test_patch_replaces_with_stamp_in_same_upload_and_keeps_tier() -> None:
    store = FakeStore()
    name = _vp_name("2026-07-01")
    original = _old_vp_file(VP_GROUPS)
    store.put(name, original, storage_class="COLDLINE", metadata={"owner": "x"})
    summary = _run(store, dry_run=False)
    assert (summary.seen, summary.patched, summary.failed) == (1, 1, 0)
    obj = store.objects[name]
    assert obj.metadata == {"owner": "x", STAMP_KEY: STAMP_VALUE}
    assert obj.storage_class == "COLDLINE"
    assert gp.is_geoparquet(pq.read_metadata(io.BytesIO(obj.data)))
    assert summary.geometry.as_metadata()["vehicle_positions"]["geometry_non_null"] == 3


def test_stamped_file_is_skipped_from_the_listing_alone() -> None:
    store = FakeStore()
    store.put(_vp_name("2026-07-01"), b"not even parquet", metadata={STAMP_KEY: STAMP_VALUE})
    summary = _run(store, dry_run=False)
    assert summary.skipped_done == 1
    assert store.downloads == []  # no footer read, no download
    assert store.uploads == []


def test_valid_unstamped_file_is_stamped_without_rewrite() -> None:
    store = FakeStore()
    name = _vp_name("2026-07-01")
    geo_bytes = gp.patch_parquet_bytes(_old_vp_file(VP_GROUPS), "vehicle_positions").data
    store.put(name, geo_bytes)
    generation = store.objects[name].generation
    summary = _run(store, dry_run=False)
    assert summary.stamped_only == 1
    assert store.uploads == []
    assert store.metadata_patches == [name]
    assert store.objects[name].generation == generation
    assert store.objects[name].data == geo_bytes
    assert store.objects[name].metadata == {STAMP_KEY: STAMP_VALUE}
    assert all(call["start"] is not None for call in store.downloads)  # footer only


def test_rerun_after_patch_is_a_no_op() -> None:
    store = FakeStore()
    store.put(_vp_name("2026-07-01"), _old_vp_file(VP_GROUPS))
    _run(store, dry_run=False)
    store.downloads.clear()
    summary = _run(store, dry_run=False)
    assert (summary.patched, summary.skipped_done) == (0, 1)
    assert store.downloads == []


def test_verification_failure_leaves_file_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    name = _vp_name("2026-07-01")
    original = _old_vp_file(VP_GROUPS)
    store.put(name, original)
    before = store.objects[name]

    def failing_verify(*_a: Any, **_k: Any) -> None:
        raise gp.PatchVerificationError("column entity_id differs")

    monkeypatch.setattr(gp, "verify_patch", failing_verify)
    summary = _run(store, dry_run=False)
    assert summary.failed == 1
    assert "entity_id differs" in summary.failures[0]
    assert store.uploads == []
    assert store.objects[name] is before
    assert store.objects[name].data == original
    assert store.objects[name].metadata is None


def test_generation_moved_meanwhile_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compaction re-materializes the file while the patch is rebuilding it:
    the conditional upload fails and compaction's file stays."""
    store = FakeStore()
    name = _vp_name("2026-07-01")
    store.put(name, _old_vp_file(VP_GROUPS))
    compaction_bytes = b"compaction wrote this, stamped"
    real_patch = gp.patch_parquet_bytes

    def patch_while_compaction_rewrites(data: bytes, table: str) -> gp.PatchedFile:
        result = real_patch(data, table)
        store.put(name, compaction_bytes, metadata={STAMP_KEY: STAMP_VALUE})
        return result

    monkeypatch.setattr(gp, "patch_parquet_bytes", patch_while_compaction_rewrites)
    summary = _run(store, dry_run=False)
    assert (summary.skipped_changed, summary.patched) == (1, 0)
    assert store.uploads == []
    assert store.objects[name].data == compaction_bytes


def test_upload_carries_the_generation_precondition() -> None:
    store = FakeStore()
    name = _vp_name("2026-07-01")
    store.put(name, _old_vp_file(VP_GROUPS))
    read_generation = store.objects[name].generation
    seen: dict[str, Any] = {}
    original_upload = FakeBlob.upload_from_file

    def spy(
        self: FakeBlob, fileobj: Any, content_type: str, if_generation_match: Any = None
    ) -> None:
        seen["if_generation_match"] = if_generation_match
        seen["metadata"] = self.metadata
        original_upload(self, fileobj, content_type, if_generation_match)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(FakeBlob, "upload_from_file", spy)
        _run(store, dry_run=False)
    assert seen == {"if_generation_match": read_generation, "metadata": {STAMP_KEY: STAMP_VALUE}}


def test_dry_run_counts_and_writes_nothing() -> None:
    store = FakeStore()
    store.put(_vp_name("2026-07-01"), _old_vp_file(VP_GROUPS))
    store.put(
        _vp_name("2026-07-02"),
        gp.patch_parquet_bytes(_old_vp_file(VP_GROUPS), "vehicle_positions").data,
    )
    store.put(_vp_name("2026-07-03"), b"x", metadata={STAMP_KEY: STAMP_VALUE})
    summary = _run(store, dry_run=True)
    assert (summary.would_patch, summary.would_stamp, summary.skipped_done) == (1, 1, 1)
    assert store.uploads == [] and store.metadata_patches == []
    assert all(call["start"] is not None for call in store.downloads)


def test_date_range_and_feed_filter_from_one_listing() -> None:
    store = FakeStore()
    other = "https://other.example.com/vp"
    for day in ("2026-06-30", "2026-07-01", "2026-07-02", "2026-07-03"):
        store.put(_vp_name(day), b"x", metadata={STAMP_KEY: STAMP_VALUE})
        store.put(_vp_name(day, other), b"x", metadata={STAMP_KEY: STAMP_VALUE})
    summary = _run(
        store,
        tables=["vehicle_positions"],
        start_date="2026-07-01",
        end_date="2026-07-02",
        feed_url=FEED,
    )
    assert summary.seen == 2
    assert store.list_prefixes == ["vehicle_positions/date="]  # one listing per table
    only_start = _run(store, tables=["vehicle_positions"], start_date="2026-07-02")
    assert only_start.seen == 4  # 07-02 and 07-03, both feeds
    with pytest.raises(ValueError, match="before start_date"):
        _run(store, start_date="2026-07-03", end_date="2026-07-01")


def test_each_task_goes_newest_date_first_across_tables_and_feeds() -> None:
    store = FakeStore()
    other = "https://other.example.com/vp"
    for day in ("2026-07-01", "2026-07-03", "2026-07-02"):
        store.put(_vp_name(day), _old_vp_file([[(-75.0, 40.0)]]))
        store.put(_vp_name(day, other), _old_vp_file([[(-75.0, 40.0)]]))
    stops = "stops/date=2026-07-02/base64url=abc/data.parquet"
    store.put(
        stops,
        _old_file(
            "stops",
            [
                {
                    "source_file": "a",
                    "feed_url": FEED,
                    "entity_id": "x",
                    "stop_lat": 1.0,
                    "stop_lon": 2.0,
                }
            ],
        ),
    )
    _run(store, dry_run=False)
    dates = [name.split("/date=")[1][:10] for name in store.uploads]
    assert dates == sorted(dates, reverse=True)  # oldest files change last
    assert len(store.uploads) == 7
    assert store.list_prefixes == [
        "vehicle_positions/date=",
        "stops/date=",
        "shapes/date=",
        "schedules/base64url=",
        "schedules/base64url=",
    ]


def test_a_failure_is_counted_and_the_task_carries_on(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    names = [_vp_name(f"2026-07-0{d}") for d in range(1, 5)]
    for name in names:
        store.put(name, _old_vp_file([[(-75.0, 40.0)]]))
    real_patch = gp.patch_parquet_bytes
    calls: list[int] = []

    def fail_second(data: bytes, table: str) -> gp.PatchedFile:
        calls.append(1)
        if len(calls) == 2:
            raise gp.PatchVerificationError("differs")
        return real_patch(data, table)

    monkeypatch.setattr(gp, "patch_parquet_bytes", fail_second)
    summary = _run(store, dry_run=False)
    assert (summary.failed, summary.patched) == (1, 3)
    assert names[2] not in store.uploads  # 07-03, the second newest, left untouched
    assert set(store.uploads) == {names[0], names[1], names[3]}


def test_non_spatial_table_is_refused() -> None:
    with pytest.raises(ValueError, match="holds no location"):
        _run(FakeStore(), tables=["trip_updates"])


def test_missing_object_before_read_is_changed_underneath() -> None:
    store = FakeStore()
    name = _vp_name("2026-07-01")
    store.put(name, _old_vp_file(VP_GROUPS))
    listed = store.list_blobs(BUCKET, "vehicle_positions/")[0]
    del store.objects[name]
    summary = gp.PatchSummary(dry_run=False)
    gp.patch_object(store.bucket, listed, "vehicle_positions", summary, lambda _m: None)
    assert summary.skipped_changed == 1
    assert name not in store.objects  # never created


# ---- status mode --------------------------------------------------------


def _status_store() -> FakeStore:
    store = FakeStore()
    store.put(_vp_name("2026-07-01"), b"x")
    store.put(_vp_name("2026-07-05"), b"x")
    store.put(_vp_name("2026-07-03"), b"x", metadata={STAMP_KEY: STAMP_VALUE})
    store.put("stops/date=2026-08-06/base64url=abc/data.parquet", b"x")
    store.put("trip_updates/date=2026-07-01/base64url=abc/data.parquet", b"x")
    return store


def test_status_counts_from_one_listing_per_table() -> None:
    store = _status_store()
    coverage = gp.coverage_status(FakeClient(store), BUCKET)
    assert store.list_prefixes == [
        "vehicle_positions/date=",
        "stops/date=",
        "shapes/date=",
        "schedules/base64url=",
        "schedules/base64url=",
    ]
    assert coverage.as_dict() == {
        "vehicle_positions": {
            "total": 3,
            "stamped": 1,
            "remaining": 2,
            "oldest_unstamped_date": "2026-07-01",
            "newest_unstamped_date": "2026-07-05",
            "feed_tables": 1,
            # 2026-07-03 is stamped while the newer 2026-07-05 is not
            "mixed_feed_tables": 1,
        },
        "stops": {
            "total": 1,
            "stamped": 0,
            "remaining": 1,
            "oldest_unstamped_date": "2026-08-06",
            "newest_unstamped_date": "2026-08-06",
            "feed_tables": 1,
            "mixed_feed_tables": 0,
        },
        **{
            table: {
                "total": 0,
                "stamped": 0,
                "remaining": 0,
                "oldest_unstamped_date": None,
                "newest_unstamped_date": None,
                "feed_tables": 0,
                "mixed_feed_tables": 0,
            }
            for table in ("shapes", "schedule_stops", "schedule_shapes")
        },
    }
    assert store.downloads == []
    text = gp.format_status(coverage)
    assert "2026-07-01..2026-07-05" in text


def test_status_cli_json(capsys: pytest.CaptureFixture[str]) -> None:
    store = _status_store()
    assert gp.main(["status", "--bucket", BUCKET, "--json"], client=FakeClient(store)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["vehicle_positions"]["remaining"] == 2
    assert out["stops"]["oldest_unstamped_date"] == "2026-08-06"


def test_status_cli_anonymous_client(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _status_store()
    from google.cloud import storage

    monkeypatch.setattr(
        storage.Client, "create_anonymous_client", staticmethod(lambda: FakeClient(store))
    )
    assert gp.main(["status", "--bucket", BUCKET, "--anonymous"]) == 0
    assert "2026-07-01..2026-07-05" in capsys.readouterr().out


# ---- sharding and the CLI -----------------------------------------------


def test_shards_partition_the_listing_disjointly_and_stably() -> None:
    names = [
        _vp_name(f"2026-07-{d:02d}", f"https://f{f}.example.com/vp")
        for d in range(1, 29)
        for f in range(5)
    ]
    owners = [[n for n in names if gp.Shard(i, 7).owns(n)] for i in range(7)]
    flat = [n for shard in owners for n in shard]
    assert sorted(flat) == sorted(names)  # every object exactly once
    assert all(owners)  # 140 names over 7 shards: none empty
    # stable: a sha256 of the name, not Python's per-process hash()
    assert gp.Shard(3, 7).owns(names[0]) == (
        int.from_bytes(hashlib.sha256(names[0].encode()).digest()[:8], "big") % 7 == 3
    )


def test_shard_from_cloud_run_env_and_flag() -> None:
    assert gp.Shard.from_env({"CLOUD_RUN_TASK_INDEX": "4", "CLOUD_RUN_TASK_COUNT": "16"}) == (
        gp.Shard(4, 16)
    )
    assert gp.Shard.from_env({}) == gp.WHOLE
    assert gp.Shard.parse("2/5") == gp.Shard(2, 5)
    for bad in ("5/5", "-1/3", "1/0", "x"):
        with pytest.raises(ValueError):
            gp.Shard.parse(bad)


def _many_files(store: FakeStore, n: int = 12) -> list[str]:
    names = []
    for d in range(1, n + 1):
        name = _vp_name(f"2026-07-{d:02d}")
        store.put(name, _old_vp_file([[(-75.0, 40.0)]]))
        names.append(name)
    return names


def test_cli_patch_by_shard_covers_everything_once(capsys: pytest.CaptureFixture[str]) -> None:
    store = FakeStore()
    names = _many_files(store)
    patched = 0
    for i in range(3):
        assert (
            gp.main(
                ["patch", "--bucket", BUCKET, "--shard", f"{i}/3", "--json"],
                client=FakeClient(store),
            )
            == 0
        )
        summary = json.loads(capsys.readouterr().out)
        assert summary["shard"] == f"{i}/3"
        patched += summary["files_patched"]
    assert patched == len(names)
    assert sorted(store.uploads) == sorted(names)  # no object written twice
    # rerunning any task is a no-op from the listing alone
    store.downloads.clear()
    assert gp.main(["patch", "--bucket", BUCKET, "--shard", "1/3"], client=FakeClient(store)) == 0
    assert store.downloads == []


def test_cli_reads_shard_from_cloud_run_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = FakeStore()
    names = _many_files(store)
    monkeypatch.setenv("CLOUD_RUN_TASK_INDEX", "0")
    monkeypatch.setenv("CLOUD_RUN_TASK_COUNT", "4")
    assert gp.main(["dry-run", "--bucket", BUCKET, "--json"], client=FakeClient(store)) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["shard"] == "0/4"
    assert summary["dry_run"] is True
    assert summary["files_would_patch"] == sum(gp.Shard(0, 4).owns(n) for n in names)
    assert store.uploads == []


def test_cli_canary_filters_and_failure_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = FakeStore()
    _many_files(store)
    store.put(_vp_name("2026-07-03", "https://other.example.com/vp"), b"x")
    argv = [
        "patch",
        "--bucket",
        BUCKET,
        "--table",
        "vehicle_positions",
        "--feed-url",
        FEED,
        "--start-date",
        "2026-07-01",
        "--end-date",
        "2026-07-07",
        "--shard",
        "0/1",
        "--json",
    ]
    assert gp.main(argv, client=FakeClient(store)) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["files_seen"] == 7 and summary["files_patched"] == 7

    def failing_verify(*_a: Any, **_k: Any) -> None:
        raise gp.PatchVerificationError("boom")

    monkeypatch.setattr(gp, "verify_patch", failing_verify)
    argv[argv.index("2026-07-07")] = "2026-07-08"
    assert gp.main(argv, client=FakeClient(store)) == 2
    assert json.loads(capsys.readouterr().out)["files_failed"] == 1


# ---- schedule files (specs/behaviors/geoparquet.md § Schedule tables) ------

SCHEDULE_URL = "https://gtfs.example.com/schedule.zip"
DIGEST_A = "v1:" + "a" * 64
DIGEST_B = "v1:" + "b" * 64


def _schedule_name(stem: str, digest: str = DIGEST_A, url: str = SCHEDULE_URL) -> str:
    return f"schedules/base64url={encode_base64url(url)}/_feed_digest={digest}/{stem}.parquet"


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


def _put_schedule_files(store: FakeStore, digest: str = DIGEST_A) -> None:
    store.put(_schedule_name("stops", digest), _schedule_file(STOPS_COLUMNS))
    store.put(_schedule_name("shapes", digest), _schedule_file(SHAPES_COLUMNS))
    store.put(_schedule_name("routes", digest), _schedule_file({"route_id": ["r1"]}))
    store.put(
        f"schedules/base64url={encode_base64url(SCHEDULE_URL)}/_feed_digest={digest}/metadata.json",
        b"{}",
    )


def test_schedule_stops_text_coordinates_null_and_no_location() -> None:
    original = _schedule_file(STOPS_COLUMNS)
    patched = gp.patch_parquet_bytes(original, "schedule_stops")
    old_t = pq.read_table(io.BytesIO(original))
    new_t = pq.read_table(io.BytesIO(patched.data))
    assert new_t.column_names == [*old_t.column_names, "geometry"]
    for name in old_t.column_names:
        assert new_t.column(name).equals(old_t.column(name)), name
    geometry = new_t.column("geometry").to_pylist()
    assert geometry[0] == point_wkb(-75.1652, 39.9526)  # parsed from text, exact decimal
    assert geometry[1] == point_wkb(-74.0, 40.5)  # surrounding blanks ignored
    assert geometry[2:] == [None] * 4
    # blank, null and the generic node's blanks are absent; "north" is invalid
    assert (patched.stats.with_geometry, patched.stats.null_absent) == (2, 3)
    assert patched.stats.null_invalid == 1
    geo = json.loads(pq.read_metadata(io.BytesIO(patched.data)).metadata[b"geo"])
    assert geo["columns"]["geometry"] == {
        "encoding": "WKB",
        "geometry_types": ["Point"],
        "bbox": [-75.1652, 39.9526, -74.0, 40.5],
    }


def test_schedule_stops_without_coordinate_columns_are_null_geometry() -> None:
    original = _schedule_file({"stop_id": ["s1", "s2"], "stop_name": ["a", "b"]})
    patched = gp.patch_parquet_bytes(original, "schedule_stops")
    new_t = pq.read_table(io.BytesIO(patched.data))
    assert new_t.column("geometry").to_pylist() == [None, None]
    assert (patched.stats.null_absent, patched.stats.null_invalid) == (2, 0)
    geo = json.loads(pq.read_metadata(io.BytesIO(patched.data)).metadata[b"geo"])
    assert "bbox" not in geo["columns"]["geometry"]  # every geometry null


def test_schedule_shapes_one_point_per_row_order_and_count_kept() -> None:
    original = _schedule_file(SHAPES_COLUMNS)
    patched = gp.patch_parquet_bytes(original, "schedule_shapes")
    new_t = pq.read_table(io.BytesIO(patched.data))
    assert new_t.num_rows == 5
    assert new_t.column("shape_id").to_pylist() == SHAPES_COLUMNS["shape_id"]
    assert new_t.column("shape_pt_sequence").to_pylist() == SHAPES_COLUMNS["shape_pt_sequence"]
    gdf = geopandas.read_parquet(io.BytesIO(patched.data))
    assert list(gdf.geometry.geom_type[:3]) == ["Point"] * 3
    assert [(p.x, p.y) for p in gdf.geometry[:3]] == [(-75.1, 39.1), (-75.2, 39.2), (-75.3, 39.3)]
    assert gdf.geometry.iloc[3] is None  # latitude 91: not a valid position
    assert (gdf.geometry.iloc[4].x, gdf.geometry.iloc[4].y) == (10.0, 40.0)  # "1e1" parses
    assert (patched.stats.with_geometry, patched.stats.null_invalid) == (4, 1)


def test_schedule_verify_refuses_changed_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rewrite that also "normalized" the text coordinates is refused, and
    over storage the file is left untouched."""
    real_with_geometry = gp.with_geometry

    def normalizing(table: pa.Table, spec: Any) -> tuple[pa.Table, Any]:
        out, stats = real_with_geometry(table, spec)
        idx = out.column_names.index("stop_lat")
        lat = pa.array([v + "00" if v else v for v in out.column(idx).to_pylist()], pa.string())
        return out.set_column(idx, out.schema.field(idx), lat), stats

    monkeypatch.setattr(gp, "with_geometry", normalizing)
    with pytest.raises(gp.PatchVerificationError, match="stop_lat differs"):
        gp.patch_parquet_bytes(_schedule_file(STOPS_COLUMNS), "schedule_stops")

    store = FakeStore()
    _put_schedule_files(store)
    before = store.objects[_schedule_name("stops")]
    summary = _run(store, tables=["schedule_stops"], dry_run=False)
    assert (summary.failed, summary.patched) == (1, 0)
    assert store.uploads == []
    assert store.objects[_schedule_name("stops")] is before


def test_schedule_patch_over_storage_touches_only_stops_and_shapes() -> None:
    store = FakeStore()
    _put_schedule_files(store)
    routes = _schedule_name("routes")
    routes_before = store.objects[routes]
    summary = _run(store, tables=["schedule_stops", "schedule_shapes"], dry_run=False)
    assert (summary.seen, summary.patched, summary.failed) == (2, 2, 0)
    assert sorted(store.uploads) == sorted([_schedule_name("stops"), _schedule_name("shapes")])
    for stem in ("stops", "shapes"):
        obj = store.objects[_schedule_name(stem)]
        assert obj.metadata == {STAMP_KEY: STAMP_VALUE}
        assert gp.is_geoparquet(pq.read_metadata(io.BytesIO(obj.data)))
    assert store.objects[routes] is routes_before  # non-spatial schedule table untouched
    assert store.list_prefixes == ["schedules/base64url=", "schedules/base64url="]
    meta = summary.geometry.as_metadata()
    assert meta["schedule_stops"]["geometry_non_null"] == 2
    assert meta["schedule_shapes"]["geometry_rows"] == 5

    # idempotent: a rerun skips both from the listing alone
    store.downloads.clear()
    again = _run(store, tables=["schedule_stops", "schedule_shapes"], dry_run=False)
    assert (again.skipped_done, again.patched) == (2, 0)
    assert store.downloads == []


def test_default_tables_include_schedules_and_dated_files_come_first() -> None:
    store = FakeStore()
    _put_schedule_files(store, DIGEST_A)
    _put_schedule_files(store, DIGEST_B)
    store.put(_vp_name("2026-07-01"), _old_vp_file([[(-75.0, 40.0)]]))
    summary = _run(store, dry_run=False)
    assert summary.patched == 5
    assert store.uploads[0] == _vp_name("2026-07-01")
    # then the schedule files by descending name: digest B before digest A,
    # so the version a glob lists first changes last
    assert store.uploads[1:] == sorted(store.uploads[1:], reverse=True)
    assert all(DIGEST_B in name for name in store.uploads[1:3])


def test_schedule_files_filtered_by_feed_and_left_out_by_a_date_bound() -> None:
    store = FakeStore()
    _put_schedule_files(store)
    other = "https://other.example.com/gtfs.zip"
    store.put(_schedule_name("stops", url=other), _schedule_file(STOPS_COLUMNS))
    tables = ["schedule_stops", "schedule_shapes"]
    assert _run(store, tables=tables).would_patch == 3
    assert _run(store, tables=tables, feed_url=SCHEDULE_URL).would_patch == 2
    assert _run(store, tables=tables, start_date="2026-01-01").seen == 0


def test_schedule_files_are_sharded_with_everything_else() -> None:
    names = [
        _schedule_name(stem, f"v1:{d:064x}", f"https://f{f}.example.com/gtfs.zip")
        for stem in ("stops", "shapes")
        for d in range(20)
        for f in range(4)
    ]
    owners = [[n for n in names if gp.Shard(i, 32).owns(n)] for i in range(32)]
    assert sorted(n for shard in owners for n in shard) == sorted(names)
    assert sum(1 for shard in owners if shard) > 16


def test_schedule_dry_run_and_status_counts(capsys: pytest.CaptureFixture[str]) -> None:
    store = FakeStore()
    _put_schedule_files(store, DIGEST_A)
    _put_schedule_files(store, DIGEST_B)
    # digest A (listed first by a glob) already stamped, B not: mixed
    for stem in ("stops", "shapes"):
        name = _schedule_name(stem, DIGEST_A)
        store.objects[name] = FakeObject(
            gp.patch_parquet_bytes(store.objects[name].data, f"schedule_{stem}").data,
            store.next_generation(),
            {STAMP_KEY: STAMP_VALUE},
        )
    argv = ["dry-run", "--bucket", BUCKET, "--table", "schedule_stops", "--table"]
    assert gp.main([*argv, "schedule_shapes", "--json"], client=FakeClient(store)) == 0
    summary = json.loads(capsys.readouterr().out)
    assert (summary["files_seen"], summary["files_would_patch"]) == (4, 2)
    assert summary["files_skipped_done"] == 2
    assert store.uploads == []

    assert gp.main(["status", "--bucket", BUCKET, "--json"], client=FakeClient(store)) == 0
    status = json.loads(capsys.readouterr().out)
    assert list(status) == [
        "vehicle_positions",
        "stops",
        "shapes",
        "schedule_stops",
        "schedule_shapes",
    ]
    for table in ("schedule_stops", "schedule_shapes"):
        assert status[table] == {
            "total": 2,
            "stamped": 1,
            "remaining": 1,
            "oldest_unstamped_date": None,  # schedule files have no date
            "newest_unstamped_date": None,
            "feed_tables": 1,
            "mixed_feed_tables": 1,
        }
    assert gp.main(["status", "--bucket", BUCKET], client=FakeClient(store)) == 0
    text = capsys.readouterr().out
    assert "schedule_shapes" in text and "schedule_stops" in text


def test_dry_run_accepts_anonymous(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = FakeStore()
    _put_schedule_files(store)
    from google.cloud import storage

    monkeypatch.setattr(
        storage.Client, "create_anonymous_client", staticmethod(lambda: FakeClient(store))
    )
    argv = ["dry-run", "--bucket", BUCKET, "--anonymous", "--table", "schedule_stops", "--json"]
    assert gp.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["files_would_patch"] == 1
    with pytest.raises(SystemExit):
        gp.main(["patch", "--bucket", BUCKET, "--anonymous"])  # writes need credentials
