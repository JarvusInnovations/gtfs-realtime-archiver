"""Tests for the bucket_inventory completeness audit (missing partitions).

Spec: specs/behaviors/compaction.md, "Completeness audit (missing partitions)".
All GCS access goes through in-memory fakes; nothing touches the network.
"""

import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import dagster as dg
import pytest

from dagster_pipeline.defs.assets import inventory
from dagster_pipeline.defs.assets.compaction import encode_base64url
from dagster_pipeline.defs.assets.geoparquet import STAMP_KEY, STAMP_VALUE
from dagster_pipeline.defs.assets.inventory import (
    COMPACTION_GRACE,
    COMPACTION_SCHEDULE_HOUR_UTC,
    GEOPARQUET_CHECK,
    HEADER_ONLY_MAX_BYTES,
    MISSING_PARTITIONS_CHECK,
    SUSPECT_MAX_BYTES,
    bucket_inventory,
    find_missing_partitions,
    missing_partition_window,
)
from dagster_pipeline.defs.resources import GCSResource
from dagster_pipeline.defs.schedules import (
    service_alerts_schedule,
    trip_updates_schedule,
    vehicle_positions_schedule,
)

RAW = "raw-bucket"
PARQUET = "parquet-bucket"
DAY = date(2026, 9, 5)

HTTPS_URL = "https://gtfs.example.com/rt/tripUpdates"
HTTP_URL = "http://legacy.example.org/rtt/alert"


class FakeBlob:
    def __init__(self, bucket: "FakeBucket", name: str, size: int | None = None) -> None:
        self._bucket = bucket
        self.name = name
        self.size = size
        self.metadata = bucket.object_metadata.get(name)

    def exists(self) -> bool:
        return self.name in self._bucket.objects

    def upload_from_string(self, content: str, **_: Any) -> None:
        self._bucket.objects[self.name] = len(content)
        self._bucket.uploads[self.name] = content


class FakeBucket:
    def __init__(self, objects: dict[str, int] | None = None) -> None:
        self.objects: dict[str, int] = dict(objects or {})
        self.uploads: dict[str, str] = {}
        self.object_metadata: dict[str, dict[str, str]] = {}
        self.list_calls: list[dict[str, Any]] = []

    def list_blobs(
        self,
        prefix: str | None = None,
        match_glob: str | None = None,
        **_: Any,
    ) -> list[FakeBlob]:
        self.list_calls.append({"prefix": prefix, "match_glob": match_glob})
        names = sorted(self.objects)
        if prefix:
            names = [n for n in names if n.startswith(prefix)]
        if match_glob is not None:
            # Only the one glob the audit uses is modeled.
            assert match_glob == "**.pb"
            names = [n for n in names if n.endswith(".pb")]
        return [FakeBlob(self, n, self.objects[n]) for n in names]

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name, self.objects.get(name))


class FakeClient:
    def __init__(self, buckets: dict[str, FakeBucket]) -> None:
        self.buckets = buckets

    def bucket(self, name: str) -> FakeBucket:
        return self.buckets[name]


def raw_objects(
    feed_type: str,
    url: str,
    day: date,
    sizes: list[int],
    hour: int = 12,
) -> dict[str, int]:
    """Raw .pb objects (with .meta sidecars, which the audit must ignore)."""
    d = day.isoformat()
    b64 = encode_base64url(url)
    out: dict[str, int] = {}
    for i, size in enumerate(sizes):
        base = f"{feed_type}/date={d}/hour={d}T{hour:02d}:00:00Z/base64url={b64}/{d}T{hour:02d}:00:{i:02d}.000Z"
        out[f"{base}.pb"] = size
        out[f"{base}.meta"] = 5000  # large, to prove .meta never counts
    return out


def parquet_object(table: str, url: str, day: date) -> dict[str, int]:
    return {f"{table}/date={day.isoformat()}/base64url={encode_base64url(url)}/data.parquet": 1234}


def run_audit(raw: dict[str, int], parquet: dict[str, int]) -> list[dict[str, Any]]:
    client = FakeClient({RAW: FakeBucket(raw), PARQUET: FakeBucket(parquet)})
    return find_missing_partitions(client, RAW, PARQUET, [DAY], workers=2)  # type: ignore[arg-type]


# --- classification -------------------------------------------------------


def test_header_only_day_is_not_reported() -> None:
    raw = raw_objects("service_alerts", HTTP_URL, DAY, [15] * 50 + [HEADER_ONLY_MAX_BYTES])
    assert run_audit(raw, {}) == []


def test_contentful_raws_without_parquet_are_missing() -> None:
    raw = raw_objects("trip_updates", HTTPS_URL, DAY, [15, 50_000, 2_400_000])
    [entry] = run_audit(raw, {})
    assert entry["class"] == "missing"
    assert entry["feed_type"] == "trip_updates"
    assert entry["date"] == "2026-09-05"
    assert entry["feed_url"] == HTTPS_URL
    assert entry["pb_count"] == 3
    assert entry["contentful_count"] == 2
    assert entry["max_bytes"] == 2_400_000
    assert entry["assets"] == [
        "trip_updates_parquet",
        "trip_modifications_parquet",
        "shapes_parquet",
        "stops_parquet",
    ]


def test_error_body_sized_raws_without_parquet_are_suspect() -> None:
    # 41-byte BusTime gateway error bodies and a 948-byte HTML not-found page.
    raw = raw_objects("service_alerts", HTTP_URL, DAY, [15, 41, 41, 948])
    [entry] = run_audit(raw, {})
    assert entry["class"] == "suspect"
    assert entry["contentful_count"] == 3
    assert entry["max_bytes"] == 948


def test_suspect_threshold_boundary() -> None:
    at = raw_objects("vehicle_positions", HTTPS_URL, DAY, [SUSPECT_MAX_BYTES])
    over = raw_objects("vehicle_positions", HTTPS_URL, DAY, [SUSPECT_MAX_BYTES + 1])
    assert run_audit(at, {})[0]["class"] == "suspect"
    assert run_audit(over, {})[0]["class"] == "missing"


def test_parquet_present_is_not_reported() -> None:
    raw = raw_objects("vehicle_positions", HTTPS_URL, DAY, [8000] * 10)
    parquet = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    assert run_audit(raw, parquet) == []


def test_trip_updates_sibling_table_counts_as_compacted() -> None:
    # A day whose trip_updates raws held only detour entities writes
    # trip_modifications but no trip_updates table: compaction did run.
    raw = raw_objects("trip_updates", HTTPS_URL, DAY, [8000])
    parquet = parquet_object("trip_modifications", HTTPS_URL, DAY)
    assert run_audit(raw, parquet) == []


def test_parquet_for_another_feed_type_does_not_count() -> None:
    raw = raw_objects("service_alerts", HTTPS_URL, DAY, [8000])
    parquet = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    assert [e["class"] for e in run_audit(raw, parquet)] == ["missing"]


def test_counts_aggregate_across_hours() -> None:
    raw = {
        **raw_objects("vehicle_positions", HTTPS_URL, DAY, [15, 9000], hour=0),
        **raw_objects("vehicle_positions", HTTPS_URL, DAY, [12000], hour=23),
    }
    [entry] = run_audit(raw, {})
    assert (entry["pb_count"], entry["contentful_count"], entry["max_bytes"]) == (3, 2, 12000)


# --- partition keys --------------------------------------------------------


def test_partition_key_for_https_feed() -> None:
    raw = raw_objects("trip_updates", HTTPS_URL, DAY, [5000])
    [entry] = run_audit(raw, {})
    assert entry["partition_key"] == "2026-09-05|gtfs.example.com/rt/tripUpdates"


def test_partition_key_for_http_feed() -> None:
    raw = raw_objects("service_alerts", HTTP_URL, DAY, [5000])
    [entry] = run_audit(raw, {})
    # url_to_partition_key: "http://" becomes "~", never "~http://".
    assert entry["partition_key"] == "2026-09-05|~legacy.example.org/rtt/alert"


def test_partition_key_round_trips_unpadded_base64url() -> None:
    # Lengths that need 1 and 2 padding characters once encoded.
    for url in ("https://a.example.com/x", "https://a.example.com/xy"):
        assert "=" not in encode_base64url(url)
        [entry] = run_audit(raw_objects("vehicle_positions", url, DAY, [5000]), {})
        assert entry["feed_url"] == url


# --- listing shape ---------------------------------------------------------


def test_listing_is_per_hour_prefix_and_pb_only() -> None:
    raw_bucket = FakeBucket(raw_objects("vehicle_positions", HTTPS_URL, DAY, [5000]))
    client = FakeClient({RAW: raw_bucket, PARQUET: FakeBucket()})
    find_missing_partitions(client, RAW, PARQUET, [DAY], workers=2)  # type: ignore[arg-type]
    prefixes = [c["prefix"] for c in raw_bucket.list_calls]
    assert len(prefixes) == 3 * 24  # feed types x hours, never per feed
    assert all(c["match_glob"] == "**.pb" for c in raw_bucket.list_calls)
    hour_re = re.compile(r"^[a-z_]+/date=2026-09-05/hour=2026-09-05T\d{2}:00:00Z/$")
    assert all(hour_re.match(p) for p in prefixes)


# --- trailing window -------------------------------------------------------


def test_window_at_daily_inventory_run() -> None:
    # The 04:00 UTC inventory run on 12-23: 12-22's compaction started only
    # two hours ago, so the newest audited day is 12-21.
    window = missing_partition_window(datetime(2026, 12, 23, 4, 0, tzinfo=UTC), 7)
    assert window[0] == date(2026, 12, 21)
    assert window[-1] == date(2026, 12, 15)
    assert len(window) == 7


def test_window_never_includes_today_or_unsettled_days() -> None:
    now = datetime(2026, 12, 23, 1, 59, tzinfo=UTC)
    window = missing_partition_window(now, 3)
    assert window == [date(2026, 12, 20), date(2026, 12, 19), date(2026, 12, 18)]
    # 12-22 becomes eligible exactly COMPACTION_GRACE after its compaction
    # run (12-23 at the schedule hour), and not a moment before.
    boundary = datetime(2026, 12, 23, COMPACTION_SCHEDULE_HOUR_UTC, tzinfo=UTC) + COMPACTION_GRACE
    assert missing_partition_window(boundary, 1) == [date(2026, 12, 22)]
    just_before = boundary - timedelta(microseconds=1)
    assert missing_partition_window(just_before, 1) == [date(2026, 12, 21)]


def test_window_rejects_non_positive_days() -> None:
    with pytest.raises(ValueError):
        missing_partition_window(datetime(2026, 12, 23, tzinfo=UTC), 0)


@pytest.mark.parametrize(
    "schedule",
    [vehicle_positions_schedule, trip_updates_schedule, service_alerts_schedule],
)
def test_grace_hour_matches_compaction_schedule(schedule: dg.ScheduleDefinition) -> None:
    minute, hour, *_ = str(schedule.cron_schedule).split()
    assert (minute, int(hour)) == ("0", COMPACTION_SCHEDULE_HOUR_UTC)
    assert schedule.execution_timezone == "UTC"


# --- the asset check, end to end against fakes -----------------------------

NOW = datetime(2026, 9, 7, 4, 0, tzinfo=UTC)  # newest audited day: 2026-09-05


def materialize_inventory(
    monkeypatch: pytest.MonkeyPatch,
    raw: dict[str, int],
    parquet: dict[str, int],
    stamped: Iterable[str] = (),
) -> tuple[dg.ExecuteInProcessResult, FakeClient]:
    parquet_bucket = FakeBucket(parquet)
    for name in stamped:
        parquet_bucket.object_metadata[name] = {STAMP_KEY: STAMP_VALUE}
    client = FakeClient({RAW: FakeBucket(raw), PARQUET: parquet_bucket})
    monkeypatch.setattr(GCSResource, "get_client", lambda _self: client)
    monkeypatch.setattr(inventory.gcsfs, "GCSFileSystem", lambda **_: None)
    monkeypatch.setattr(inventory, "read_parquet_row_count", lambda *_: 10)
    monkeypatch.setattr(inventory, "_utcnow", lambda: NOW)
    result = dg.materialize(
        [bucket_inventory],
        resources={"gcs": GCSResource(protobuf_bucket=RAW, parquet_bucket=PARQUET)},
        run_config={"ops": {"bucket_inventory": {"config": {"missing_partition_window_days": 2}}}},
    )
    return result, client


def check_evaluation(
    result: dg.ExecuteInProcessResult, check_name: str = MISSING_PARTITIONS_CHECK
) -> Any:
    evaluations = {e.check_name: e for e in result.get_asset_check_evaluations()}
    assert set(evaluations) == {MISSING_PARTITIONS_CHECK, GEOPARQUET_CHECK}
    return evaluations[check_name]


def test_check_fails_with_error_for_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {
        **raw_objects("trip_updates", HTTPS_URL, DAY, [2_400_000]),
        **raw_objects("service_alerts", HTTP_URL, DAY, [41]),
    }
    result, _ = materialize_inventory(monkeypatch, raw, {})
    evaluation = check_evaluation(result)
    assert not evaluation.passed
    assert evaluation.severity == dg.AssetCheckSeverity.ERROR
    assert evaluation.metadata["missing_count"].value == 1
    assert evaluation.metadata["suspect_count"].value == 1
    [missing] = evaluation.metadata["missing_partitions"].value
    assert missing["partition_key"] == "2026-09-05|gtfs.example.com/rt/tripUpdates"

    [mat] = result.asset_materializations_for_node("bucket_inventory")
    assert mat.metadata["missing_partition_count"].value == 1
    assert mat.metadata["suspect_partition_count"].value == 1
    assert mat.metadata["missing_partition_window"].value == "2026-09-04..2026-09-05"
    assert len(mat.metadata["missing_partitions"].value) == 2


def test_check_warns_for_suspect_only(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = raw_objects("service_alerts", HTTP_URL, DAY, [41, 638])
    result, _ = materialize_inventory(monkeypatch, raw, {})
    evaluation = check_evaluation(result)
    assert not evaluation.passed
    assert evaluation.severity == dg.AssetCheckSeverity.WARN


def test_check_passes_when_clean_and_inventory_shape_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = {
        **raw_objects("vehicle_positions", HTTPS_URL, DAY, [8000]),
        **raw_objects("service_alerts", HTTP_URL, DAY, [15, 15]),  # header-only
    }
    parquet = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    result, client = materialize_inventory(monkeypatch, raw, parquet)
    assert check_evaluation(result).passed
    # No feeds.parquet in the fake, so the feed has no URL mapping and is
    # omitted: inventory.json stays a plain array with no audit fields.
    assert client.buckets[PARQUET].uploads["inventory.json"] == "[]"


def test_check_runs_on_empty_parquet_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = raw_objects("vehicle_positions", HTTPS_URL, DAY, [8000])
    result, _ = materialize_inventory(monkeypatch, raw, {})
    evaluation = check_evaluation(result)
    assert evaluation.severity == dg.AssetCheckSeverity.ERROR
    assert not evaluation.passed


def test_raw_outside_window_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {
        **raw_objects("vehicle_positions", HTTPS_URL, date(2026, 9, 6), [8000]),  # unsettled
        **raw_objects("vehicle_positions", HTTPS_URL, date(2026, 9, 3), [8000]),  # too old
    }
    result, _ = materialize_inventory(monkeypatch, raw, {})
    assert check_evaluation(result).passed


# --- GeoParquet stamp coverage (specs/behaviors/geoparquet.md) ----------


def test_geoparquet_check_fails_while_any_spatial_file_is_unstamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_day = date(2026, 8, 1)
    vp_old = parquet_object("vehicle_positions", HTTPS_URL, old_day)
    vp_new = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    stops = parquet_object("stops", HTTPS_URL, DAY)
    shapes = parquet_object("shapes", HTTPS_URL, old_day)
    tu = parquet_object("trip_updates", HTTPS_URL, old_day)  # not spatial: never counted
    parquet = {**vp_old, **vp_new, **stops, **shapes, **tu}
    result, client = materialize_inventory(monkeypatch, {}, parquet, stamped=[*vp_new, *stops])
    evaluation = check_evaluation(result, GEOPARQUET_CHECK)
    assert not evaluation.passed
    assert evaluation.severity == dg.AssetCheckSeverity.ERROR
    assert evaluation.metadata["unstamped_count"].value == 2
    assert evaluation.metadata["oldest_unstamped_date"].value == "2026-08-01"
    coverage = evaluation.metadata["coverage"].value
    assert coverage["vehicle_positions"] == {
        "total": 2,
        "stamped": 1,
        "remaining": 1,
        "oldest_unstamped_date": "2026-08-01",
        "newest_unstamped_date": "2026-08-01",
        "feed_tables": 1,
        "mixed_feed_tables": 0,
    }
    assert evaluation.metadata["mixed_feed_tables"].value == 0
    assert coverage["stops"]["remaining"] == 0
    assert coverage["shapes"]["remaining"] == 1
    [mat] = result.asset_materializations_for_node("bucket_inventory")
    assert mat.metadata["geoparquet_coverage"].value == coverage
    # inventory.json's published shape is untouched by the coverage scan
    assert client.buckets[PARQUET].uploads["inventory.json"] == "[]"


def test_geoparquet_check_passes_when_every_spatial_file_is_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vp = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    shapes = parquet_object("shapes", HTTPS_URL, DAY)
    sa = parquet_object("service_alerts", HTTP_URL, DAY)  # unstamped but not spatial
    result, _ = materialize_inventory(
        monkeypatch, {}, {**vp, **shapes, **sa}, stamped=[*vp, *shapes]
    )
    evaluation = check_evaluation(result, GEOPARQUET_CHECK)
    assert evaluation.passed
    assert evaluation.metadata["unstamped_count"].value == 0


def test_geoparquet_check_passes_on_empty_parquet_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _ = materialize_inventory(monkeypatch, {}, {})
    assert check_evaluation(result, GEOPARQUET_CHECK).passed


def test_geoparquet_check_reports_mixed_feed_tables_as_information(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older date stamped while a newer date is not (the mixed state,
    expected while the patch runs) is reported, not a failure of its own:
    pass/fail is only "every file stamped"."""
    old = parquet_object("vehicle_positions", HTTPS_URL, date(2026, 8, 1))
    new = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    result, _ = materialize_inventory(monkeypatch, {}, {**old, **new}, stamped=[*old])
    evaluation = check_evaluation(result, GEOPARQUET_CHECK)
    assert not evaluation.passed  # because one file is unstamped
    assert evaluation.metadata["unstamped_count"].value == 1
    assert evaluation.metadata["mixed_feed_tables"].value == 1
    assert evaluation.metadata["mixed"].value == {
        "vehicle_positions": [encode_base64url(HTTPS_URL)]
    }
    assert "mixed" in evaluation.description

    # all stamped: green, mixed is necessarily 0
    result, _ = materialize_inventory(monkeypatch, {}, {**old, **new}, stamped=[*old, *new])
    evaluation = check_evaluation(result, GEOPARQUET_CHECK)
    assert evaluation.passed
    assert evaluation.metadata["mixed_feed_tables"].value == 0


def schedule_object(stem: str, url: str, digest: str) -> dict[str, int]:
    return {
        f"schedules/base64url={encode_base64url(url)}/_feed_digest={digest}/{stem}.parquet": 1234
    }


def test_geoparquet_check_counts_schedule_stops_and_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The schedule stops.parquet and shapes.parquet are counted beside the
    realtime tables; every other schedule file is not."""
    vp = parquet_object("vehicle_positions", HTTPS_URL, DAY)
    stops_a = schedule_object("stops", HTTPS_URL, "v1:aa")
    stops_b = schedule_object("stops", HTTPS_URL, "v1:bb")
    shapes_a = schedule_object("shapes", HTTPS_URL, "v1:aa")
    routes = schedule_object("routes", HTTPS_URL, "v1:aa")  # not spatial: never counted
    parquet = {**vp, **stops_a, **stops_b, **shapes_a, **routes}
    result, client = materialize_inventory(
        monkeypatch, {}, parquet, stamped=[*vp, *stops_a, *shapes_a]
    )
    evaluation = check_evaluation(result, GEOPARQUET_CHECK)
    assert not evaluation.passed
    assert evaluation.metadata["unstamped_count"].value == 1
    assert evaluation.metadata["oldest_unstamped_date"].value == ""  # no date on schedules
    assert "oldest" not in evaluation.description
    coverage = evaluation.metadata["coverage"].value
    assert coverage["schedule_stops"] == {
        "total": 2,
        "stamped": 1,
        "remaining": 1,
        "oldest_unstamped_date": None,
        "newest_unstamped_date": None,
        "feed_tables": 1,
        # v1:aa (listed first by a glob) stamped while v1:bb is not
        "mixed_feed_tables": 1,
    }
    assert coverage["schedule_shapes"]["total"] == 1
    assert coverage["schedule_shapes"]["remaining"] == 0
    assert evaluation.metadata["mixed"].value == {"schedule_stops": [encode_base64url(HTTPS_URL)]}
    # the published inventories keep their shapes
    assert client.buckets[PARQUET].uploads["schedules.json"] == "[]"

    result, _ = materialize_inventory(
        monkeypatch, {}, parquet, stamped=[*vp, *stops_a, *stops_b, *shapes_a]
    )
    assert check_evaluation(result, GEOPARQUET_CHECK).passed
