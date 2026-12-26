"""The read-only GeoParquet status report (specs/behaviors/geoparquet.md
§ The stamp): one listing per spatial table, stamp counted from the listing
alone, no object read."""

import json
from dataclasses import dataclass, field

import pytest

from dagster_pipeline import geoparquet_status as gs
from dagster_pipeline.defs.assets.compaction import encode_base64url
from dagster_pipeline.defs.assets.geoparquet import STAMP_KEY, STAMP_VALUE

BUCKET = "parquet-bucket"
FEED = "https://gtfs.example.com/vehicle_positions"
SCHEDULE_URL = "https://gtfs.example.com/schedule.zip"
STAMP = {STAMP_KEY: STAMP_VALUE}


@dataclass
class Listed:
    name: str
    metadata: dict[str, str] | None


@dataclass
class FakeClient:
    """Listing only: any attempt to read an object fails the test."""

    objects: dict[str, dict[str, str] | None] = field(default_factory=dict)
    list_prefixes: list[str] = field(default_factory=list)

    def list_blobs(self, _bucket: str, prefix: str = "") -> list[Listed]:
        self.list_prefixes.append(prefix)
        return [Listed(n, m) for n, m in sorted(self.objects.items()) if n.startswith(prefix)]


def _vp_name(day: str) -> str:
    return f"vehicle_positions/date={day}/base64url={encode_base64url(FEED)}/data.parquet"


def _schedule_name(stem: str, digest: str) -> str:
    b64 = encode_base64url(SCHEDULE_URL)
    return f"schedules/base64url={b64}/_feed_digest={digest}/{stem}.parquet"


def _client() -> FakeClient:
    return FakeClient(
        {
            _vp_name("2026-07-01"): None,
            _vp_name("2026-07-03"): STAMP,
            _vp_name("2026-07-05"): None,
            "stops/date=2026-08-06/base64url=abc/data.parquet": None,
            "trip_updates/date=2026-07-01/base64url=abc/data.parquet": None,  # not spatial
            _schedule_name("stops", "v1:aa"): STAMP,
            _schedule_name("stops", "v1:bb"): None,
            _schedule_name("shapes", "v1:aa"): STAMP,
            _schedule_name("routes", "v1:aa"): None,  # not spatial
        }
    )


def test_status_counts_from_one_listing_per_table() -> None:
    client = _client()
    coverage = gs.coverage_status(client, BUCKET)
    assert client.list_prefixes == [
        "vehicle_positions/date=",
        "stops/date=",
        "shapes/date=",
        "schedules/base64url=",
        "schedules/base64url=",
    ]
    empty = {
        "total": 0,
        "stamped": 0,
        "remaining": 0,
        "oldest_unstamped_date": None,
        "newest_unstamped_date": None,
        "feed_tables": 0,
    }
    assert coverage.as_dict() == {
        "vehicle_positions": {
            "total": 3,
            "stamped": 1,
            "remaining": 2,
            "oldest_unstamped_date": "2026-07-01",
            "newest_unstamped_date": "2026-07-05",
            "feed_tables": 1,
        },
        "stops": {
            "total": 1,
            "stamped": 0,
            "remaining": 1,
            "oldest_unstamped_date": "2026-08-06",
            "newest_unstamped_date": "2026-08-06",
            "feed_tables": 1,
        },
        "shapes": empty,
        "schedule_stops": {
            "total": 2,
            "stamped": 1,
            "remaining": 1,
            "oldest_unstamped_date": None,  # schedule files have no date
            "newest_unstamped_date": None,
            "feed_tables": 1,
        },
        "schedule_shapes": {**empty, "total": 1, "stamped": 1, "feed_tables": 1},
    }
    assert coverage.remaining == 4
    text = gs.format_status(coverage)
    assert "2026-07-01..2026-07-05" in text
    assert "schedule_stops" in text and "mixed" not in text


def test_status_limited_to_one_table() -> None:
    client = _client()
    coverage = gs.coverage_status(client, BUCKET, ["schedule_stops"])
    assert client.list_prefixes == ["schedules/base64url="]
    assert coverage.by_table["schedule_stops"].total == 2
    assert coverage.by_table["vehicle_positions"].total == 0


def test_non_spatial_table_is_refused() -> None:
    with pytest.raises(ValueError, match="holds no location"):
        gs.coverage_status(_client(), BUCKET, ["trip_updates"])


def test_status_cli_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert gs.main(["--bucket", BUCKET, "--json"], client=_client()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["vehicle_positions"]["remaining"] == 2
    assert out["stops"]["oldest_unstamped_date"] == "2026-08-06"
    assert all("mixed_feed_tables" not in table for table in out.values())


def test_status_cli_anonymous_client(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from google.cloud import storage

    monkeypatch.setattr(storage.Client, "create_anonymous_client", staticmethod(_client))
    assert gs.main(["--bucket", BUCKET, "--anonymous"]) == 0
    assert "2026-07-01..2026-07-05" in capsys.readouterr().out


def test_status_cli_needs_a_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GCS_BUCKET_RT_PARQUET", raising=False)
    with pytest.raises(SystemExit):
        gs.main([], client=_client())
