"""gtfs_schedule_check digests each feed in its own process, so one feed that
fails or runs out of memory does not lose the others
(specs/architecture.md § Orchestration model).
"""

import io
import os
import signal
import zipfile
from pathlib import Path
from typing import Any

import dagster as dg
import pytest
from gtfs_digester import GTFSArchive

from dagster_pipeline import schedule_digest
from dagster_pipeline.defs.assets import schedule
from dagster_pipeline.defs.resources import GCSResource, SecretManagerResource
from gtfs_rt_archiver.models import AgenciesFileConfig

URLS = [f"https://example.com/{name}.zip" for name in ("a", "b", "c")]


def _gtfs_zip(agency: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(
            "agency.txt",
            "agency_id,agency_name,agency_url,agency_timezone\n"
            f"{agency},{agency},https://example.com,America/New_York\n",
        )
    return out.getvalue()


def _digest_or_die(path: Path) -> str:
    """Stands in for digest_zip: feed b is killed as the kernel would do it."""
    if b"b,b,https" in path.read_bytes():
        os.kill(os.getpid(), signal.SIGKILL)
    return GTFSArchive.from_zip(path).fingerprint.root_hash


def test_subprocess_digest_matches_in_process(tmp_path: Path) -> None:
    path = tmp_path / "feed.zip"
    path.write_bytes(_gtfs_zip("a"))
    expected = GTFSArchive.from_zip(path).fingerprint.root_hash
    assert schedule_digest.digest_zip_in_subprocess(path) == expected


def test_digest_exception_reaches_the_caller(tmp_path: Path) -> None:
    path = tmp_path / "feed.zip"
    path.write_bytes(b"<html>not a zip</html>")
    with pytest.raises(zipfile.BadZipFile):
        schedule_digest.digest_zip_in_subprocess(path)


def test_killed_digest_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule_digest, "digest_zip", _digest_or_die)
    path = tmp_path / "feed.zip"
    path.write_bytes(_gtfs_zip("b"))
    with pytest.raises(schedule_digest.ScheduleDigestError, match="memory"):
        schedule_digest.digest_zip_in_subprocess(path)


def test_zip_is_gone_after_each_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path] = []

    def digest(path: Path) -> str:
        assert path.exists()
        seen.append(path)
        return "v1:x"

    monkeypatch.setattr(schedule, "_download_schedule", lambda _url, _auth: b"zip")
    monkeypatch.setattr(schedule, "digest_zip_in_subprocess", digest)
    schedule._fetch_and_digest(URLS[0], None)
    assert not seen[0].exists()


def test_killed_feed_does_not_lose_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    config = AgenciesFileConfig.model_validate(
        {
            "agencies": [
                {
                    "id": url[-5],
                    "name": url[-5],
                    "schedule_url": url,
                    "feeds": [{"feed_type": "trip_updates", "url": f"{url}.pb"}],
                }
                for url in URLS
            ]
        }
    )
    monkeypatch.setattr(schedule, "_load_agencies_config", lambda _sm: config)
    monkeypatch.setattr(schedule, "_download_schedule", lambda url, _auth: _gtfs_zip(url[-5]))
    monkeypatch.setattr(schedule, "version_exists", lambda _base, _fp: False)
    monkeypatch.setattr(schedule_digest, "digest_zip", _digest_or_die)

    with dg.DagsterInstance.ephemeral() as instance:
        result = dg.materialize(
            [schedule.gtfs_schedule_check],
            instance=instance,
            resources={
                "gcs": GCSResource(protobuf_bucket="raw", parquet_bucket="parquet"),
                "secret_manager": SecretManagerResource(project_id="test"),
            },
        )
        registered = set(instance.get_dynamic_partitions("schedule_feeds"))

    assert result.success
    metadata: dict[str, Any] = {
        key: value.value
        for key, value in result.asset_materializations_for_node("gtfs_schedule_check")[
            0
        ].metadata.items()
    }
    assert metadata["urls_checked"] == 3
    assert metadata["new_partition_keys"] == ["example.com/a.zip", "example.com/c.zip"]
    assert metadata["failed_partition_keys"] == ["example.com/b.zip"]
    assert metadata["errors"] == 1
    assert registered == {"example.com/a.zip", "example.com/c.zip"}
