"""GTFS Schedule ingestion assets.

Two assets:
- gtfs_schedule_check: daily unpartitioned check for new feed versions
- gtfs_schedule_ingest: partitioned by schedule URL, writes new versions as exploded parquet

stops.parquet and shapes.parquet are written as GeoParquet with the object
stamp (specs/behaviors/geoparquet.md § Schedule tables), by rewriting
gtfs-digester's file from itself (rewrite_as_geoparquet).
"""

import hashlib
import io
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import dagster as dg
import requests
import yaml
from gtfs_digester import FeedMetadata, GTFSArchive, version_exists, write_exploded

from dagster_pipeline.defs.assets.compaction import (
    encode_base64url,
    partition_key_to_url,
    url_to_partition_key,
)
from dagster_pipeline.defs.assets.geoparquet import (
    SCHEDULE_TABLES,
    TableGeometryStats,
    rewrite_as_geoparquet,
    stamp_metadata,
)
from dagster_pipeline.defs.resources import GCSResource, SecretManagerResource
from dagster_pipeline.schedule_digest import digest_zip_in_subprocess
from gtfs_rt_archiver.config import flatten_agencies
from gtfs_rt_archiver.models import AgenciesFileConfig, AuthConfig, AuthType

# Dynamic partitions for schedule feeds — keyed by stripped URL (same as RT feeds)
schedule_feed_partitions = dg.DynamicPartitionsDefinition(name="schedule_feeds")


def _resolve_schedule_auth(
    config: AgenciesFileConfig,
    secret_manager: SecretManagerResource,
    context: dg.AssetExecutionContext,
) -> dict[str, AuthConfig | None]:
    """Build a map of schedule_url -> auth config, with secrets resolved."""
    feeds = flatten_agencies(config)
    url_to_auth: dict[str, AuthConfig | None] = {}
    for feed in feeds:
        for url in feed.schedule_urls:
            url_str = str(url)
            if url_str not in url_to_auth:
                url_to_auth[url_str] = feed.auth

    # Resolve secrets for all unique auth configs
    resolved_secrets: dict[str, str] = {}
    for auth in url_to_auth.values():
        if auth is None or auth.secret_name in resolved_secrets:
            continue
        try:
            secret_value = secret_manager.get_secret(auth.secret_name)
            resolved_secrets[auth.secret_name] = secret_value
            context.log.info(f"Resolved secret: {auth.secret_name}")
        except Exception as e:
            context.log.warning(f"Failed to resolve secret {auth.secret_name}: {e}")

    # Populate resolved_value on each auth config
    for auth in url_to_auth.values():
        if auth is None:
            continue
        resolved = resolved_secrets.get(auth.secret_name)
        if resolved is not None:
            if auth.value is None:
                auth.resolved_value = resolved
            else:
                auth.resolved_value = auth.value.replace("${SECRET}", resolved)

    return url_to_auth


def _download_schedule(url: str, auth: AuthConfig | None, timeout: int = 60) -> bytes:
    """Download a GTFS schedule zip, applying auth if needed."""
    headers: dict[str, str] = {}
    params: dict[str, str] = {}

    if auth and auth.resolved_value:
        if auth.type == AuthType.HEADER:
            headers[auth.key] = auth.resolved_value
        elif auth.type == AuthType.QUERY:
            params[auth.key] = auth.resolved_value

    resp = requests.get(url, headers=headers, params=params, timeout=timeout)
    resp.raise_for_status()
    return bytes(resp.content)


def _fetch_and_digest(url: str, auth: AuthConfig | None) -> tuple[str, str]:
    """Download a schedule zip and return (sha256 of the zip, fingerprint).

    The zip is held only for the duration of the call, and the parsed tables
    only in the digest's own process.
    """
    with tempfile.TemporaryDirectory() as tmp:
        zip_path = Path(tmp) / "schedule.zip"
        zip_path.write_bytes(_download_schedule(url, auth))
        with zip_path.open("rb") as f:
            source_sha256 = hashlib.file_digest(f, "sha256").hexdigest()
        return source_sha256, digest_zip_in_subprocess(zip_path)


COMMIT_MARKER = "metadata.json"


def write_schedule_version(
    archive: GTFSArchive,
    bucket: Any,
    b64: str,
    schedule_url: str,
    date_retrieved: str,
    source_sha256: str,
) -> tuple[FeedMetadata, TableGeometryStats]:
    """Write one schedule version to `schedules/base64url={b64}/_feed_digest={fp}/`.

    gtfs-digester explodes the archive into a local directory; each file is
    then uploaded, metadata.json (the commit marker) last, as the digester
    orders its own writes. stops.parquet and shapes.parquet are first
    rewritten as GeoParquet by rewrite_as_geoparquet (geometry appended,
    `geo` key, every other column verified unchanged) and carry the stamp
    in the same upload. Every other file is uploaded as the digester wrote it.
    """
    geometry = TableGeometryStats()
    prefix = f"schedules/base64url={b64}/_feed_digest={archive.fingerprint.root_hash}"
    with tempfile.TemporaryDirectory() as tmp:
        metadata = write_exploded(
            archive,
            base_path=tmp,
            schedule_url=schedule_url,
            date_retrieved=date_retrieved,
            source_sha256=source_sha256,
        )
        version_dir = Path(tmp) / f"_feed_digest={archive.fingerprint.root_hash}"
        files = sorted(p.name for p in version_dir.iterdir() if p.name != COMMIT_MARKER)
        for filename in [*files, COMMIT_MARKER]:
            data = (version_dir / filename).read_bytes()
            blob = bucket.blob(f"{prefix}/{filename}")
            table_name = SCHEDULE_TABLES.get(filename.removesuffix(".parquet"))
            if table_name is not None and filename.endswith(".parquet"):
                rewritten = rewrite_as_geoparquet(data, table_name)
                data = rewritten.data
                geometry.add(table_name, rewritten.stats)
                # The stamp rides the same upload as the content
                # (specs/behaviors/geoparquet.md § The stamp).
                blob.metadata = stamp_metadata()
            # Fixed, not guessed: the content types the existing objects carry,
            # whatever the host's MIME table says about .parquet.
            json_file = filename.endswith(".json")
            content_type = "application/json" if json_file else "application/octet-stream"
            blob.upload_from_file(io.BytesIO(data), content_type=content_type)
    return metadata, geometry


def _load_agencies_config(secret_manager: SecretManagerResource) -> AgenciesFileConfig:
    """Load and parse agencies.yaml from Secret Manager."""
    agencies_yaml = secret_manager.get_secret()
    raw_config = yaml.safe_load(agencies_yaml)
    return AgenciesFileConfig.model_validate(raw_config)


@dg.asset(
    compute_kind="python",
    group_name="schedule",
    description="Check all schedule URLs for new feed versions",
)
def gtfs_schedule_check(
    context: dg.AssetExecutionContext,
    gcs: GCSResource,
    secret_manager: SecretManagerResource,
) -> dg.Output[dict[str, Any]]:
    """Daily check for new GTFS schedule feed versions.

    For each unique schedule_url in agencies.yaml:
    1. Download the zip
    2. Run gtfs-digester to compute fingerprint, in a process of its own
    3. Check if this fingerprint already exists in the parquet bucket
    4. If new: register the URL as a dynamic partition (if not already) and record the discovery

    A feed that cannot be downloaded or digested, including one whose digest
    runs out of memory, is counted and named in the metadata. The others are
    still checked (specs/architecture.md § Orchestration model).
    """
    config = _load_agencies_config(secret_manager)
    url_auth = _resolve_schedule_auth(config, secret_manager, context)

    unique_urls = sorted(url_auth.keys())
    context.log.info(f"Checking {len(unique_urls)} unique schedule URLs")

    new_feeds: list[dict[str, str]] = []
    unchanged = 0
    failed_partition_keys: list[str] = []

    for url in unique_urls:
        b64 = encode_base64url(url)
        base_path = f"gs://{gcs.parquet_bucket}/schedules/base64url={b64}"
        partition_key = url_to_partition_key(url)

        try:
            source_sha256, fp = _fetch_and_digest(url, url_auth[url])

            if version_exists(base_path, fp):
                context.log.debug(f"Unchanged: {url} -> {fp[:24]}...")
                unchanged += 1
                continue

            new_feeds.append(
                {
                    "schedule_url": url,
                    "base64url": b64,
                    "fingerprint": fp,
                    "source_sha256": source_sha256,
                    "partition_key": partition_key,
                }
            )

            # Register partition if new
            context.instance.add_dynamic_partitions(
                partitions_def_name="schedule_feeds",
                partition_keys=[partition_key],
            )

            context.log.info(f"New feed: {url} -> {fp[:24]}...")

        except Exception as e:
            context.log.error(f"Error checking {url}: {e}")
            failed_partition_keys.append(partition_key)

    result: dict[str, Any] = {
        "urls_checked": len(unique_urls),
        "new_feeds": len(new_feeds),
        "unchanged": unchanged,
        "errors": len(failed_partition_keys),
        "new_feed_details": new_feeds,
    }

    new_partition_keys = [f["partition_key"] for f in new_feeds]

    return dg.Output(
        result,
        metadata={
            "urls_checked": len(unique_urls),
            "new_feeds": len(new_feeds),
            "unchanged": unchanged,
            "errors": len(failed_partition_keys),
            "new_partition_keys": dg.MetadataValue.json(new_partition_keys),
            "failed_partition_keys": dg.MetadataValue.json(failed_partition_keys),
        },
    )


@dg.asset(
    compute_kind="python",
    group_name="schedule",
    partitions_def=schedule_feed_partitions,
    description="Ingest the latest GTFS schedule version for a feed URL as exploded parquet",
)
def gtfs_schedule_ingest(
    context: dg.AssetExecutionContext,
    gcs: GCSResource,
    secret_manager: SecretManagerResource,
) -> dg.Output[dict[str, Any]]:
    """Ingest the current GTFS schedule for a URL.

    Partition key is a stripped URL (same format as RT feeds).
    Downloads fresh, digests, writes exploded parquet if the fingerprint is new.
    """
    partition_key = context.partition_key
    schedule_url = partition_key_to_url(partition_key)
    b64 = encode_base64url(schedule_url)
    base_path = f"gs://{gcs.parquet_bucket}/schedules/base64url={b64}"

    # Resolve auth
    config = _load_agencies_config(secret_manager)
    url_auth = _resolve_schedule_auth(config, secret_manager, context)
    auth = url_auth.get(schedule_url)

    # Download and digest
    context.log.info(f"Downloading: {schedule_url}")
    zip_bytes = _download_schedule(schedule_url, auth)
    source_sha256 = hashlib.sha256(zip_bytes).hexdigest()

    archive = GTFSArchive.from_zip(zip_bytes)
    fp = archive.fingerprint.root_hash

    # Check if already ingested (idempotent)
    if version_exists(base_path, fp):
        context.log.info(f"Already ingested: {schedule_url} -> {fp[:24]}...")
        return dg.Output(
            {"status": "already_exists", "fingerprint": fp},
            metadata={"status": "already_exists", "fingerprint": fp},
        )

    # Write exploded parquet
    context.log.info(f"Writing: {base_path}/_feed_digest={fp[:24]}...")

    metadata, geometry = write_schedule_version(
        archive,
        gcs.get_client().bucket(gcs.parquet_bucket),
        b64,
        schedule_url=schedule_url,
        date_retrieved=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        source_sha256=source_sha256,
    )

    result: dict[str, Any] = {
        "status": "ingested",
        "fingerprint": fp,
        "schedule_url": schedule_url,
        "files": len(archive.filenames),
        "feed_start_date": metadata.feed_start_date,
        "feed_end_date": metadata.feed_end_date,
    }

    context.log.info(
        f"Ingested {len(archive.filenames)} files "
        f"(service: {metadata.feed_start_date} to {metadata.feed_end_date})"
    )

    return dg.Output(
        result,
        metadata={
            "fingerprint": fp,
            "schedule_url": schedule_url,
            "files": len(archive.filenames),
            "feed_start_date": metadata.feed_start_date or "",
            "feed_end_date": metadata.feed_end_date or "",
            "geometry": dg.MetadataValue.json(geometry.as_metadata()),
        },
    )
