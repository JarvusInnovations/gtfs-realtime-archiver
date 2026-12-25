"""Bucket inventory asset for discovering parquet files and generating inventory.json."""

import binascii
import io
import json
import re
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import dagster as dg
import gcsfs  # type: ignore[import-untyped]
import pyarrow.parquet as pq
from google.cloud import storage
from pydantic import Field

from dagster_pipeline.defs.assets.compaction import (
    TRIP_UPDATES_TABLES,
    decode_base64url,
    url_to_partition_key,
)
from dagster_pipeline.defs.assets.geoparquet import GeoParquetCoverage
from dagster_pipeline.defs.resources import GCSResource


class BucketScanResult:
    """Results from scanning the parquet bucket in a single pass."""

    def __init__(self) -> None:
        self.rt_parquet_files: list[dict[str, Any]] = []
        self.schedule_metadata: list[dict[str, str]] = []  # [{path, base64url, feed_digest}]
        # GeoParquet stamp coverage of vehicle_positions/stops/shapes, counted
        # from the same listing (specs/behaviors/geoparquet.md § Tracking progress)
        self.geoparquet = GeoParquetCoverage()


# RT pattern: {feed_type}/date={YYYY-MM-DD}/base64url={encoded}/data.parquet.
# Feed-type prefixes are an explicit allowlist of the PRIMARY per-feed
# tables: the inventory aggregates by base64url alone, and the entity-grain
# tables (trip_modifications/shapes/stops, #95-#97) share base64urls with
# trip_updates feeds — an open [^/]+ match would silently sum their rows
# into the feeds' trip_updates counts. Surfacing the derived tables in the
# inventory is follow-up work, not an accident of the scan regex.
_RT_PATTERN = re.compile(
    r"^(?P<feed_type>vehicle_positions|trip_updates|service_alerts)"
    r"/date=(?P<date>\d{4}-\d{2}-\d{2})/base64url=(?P<base64url>[A-Za-z0-9_-]+)/data\.parquet$"
)

# Schedule pattern: schedules/base64url={encoded}/_feed_digest={hash}/metadata.json
_SCHEDULE_PATTERN = re.compile(
    r"^schedules/base64url=(?P<base64url>[A-Za-z0-9_-]+)/_feed_digest=(?P<feed_digest>[^/]+)/metadata\.json$"
)


def scan_bucket(
    client: storage.Client,
    bucket_name: str,
) -> BucketScanResult:
    """Single-pass scan of the parquet bucket for RT data files and schedule metadata."""
    bucket = client.bucket(bucket_name)
    result = BucketScanResult()

    for blob in bucket.list_blobs():
        name = blob.name

        if name.endswith("data.parquet"):
            result.geoparquet.add_object(name, blob.metadata)
            match = _RT_PATTERN.match(name)
            if match:
                result.rt_parquet_files.append(
                    {
                        "path": name,
                        "feed_type": match.group("feed_type"),
                        "date": match.group("date"),
                        "base64url": match.group("base64url"),
                        "size_bytes": blob.size or 0,
                    }
                )
        elif name.endswith("metadata.json") and name.startswith("schedules/"):
            match = _SCHEDULE_PATTERN.match(name)
            if match:
                result.schedule_metadata.append(
                    {
                        "path": name,
                        "base64url": match.group("base64url"),
                        "feed_digest": match.group("feed_digest"),
                    }
                )

    return result


def read_parquet_row_count(
    fs: gcsfs.GCSFileSystem,
    bucket_name: str,
    path: str,
) -> int:
    """Read row count from parquet file metadata using efficient range reads.

    Uses gcsfs to read only the parquet footer (~8KB) instead of the entire file.
    """
    gcs_path = f"{bucket_name}/{path}"
    metadata = pq.read_metadata(gcs_path, filesystem=fs)
    return int(metadata.num_rows)


def load_feeds_metadata(
    client: storage.Client,
    bucket_name: str,
) -> dict[str, dict[str, str | None]]:
    """Load feeds.parquet and return lookup by base64url.

    Returns dict mapping base64url -> {agency_id, agency_name, system_id, system_name, feed_type}
    """
    bucket = client.bucket(bucket_name)
    blob = bucket.blob("feeds.parquet")

    if not blob.exists():
        return {}

    buffer = io.BytesIO()
    blob.download_to_file(buffer)
    buffer.seek(0)

    table = pq.read_table(
        buffer,
        columns=[
            "base64url",
            "url",
            "agency_id",
            "agency_name",
            "system_id",
            "system_name",
            "feed_type",
        ],
    )
    feeds: dict[str, dict[str, str | None]] = {}
    for row in table.to_pylist():
        feeds[row["base64url"]] = {
            "url": row["url"],
            "agency_id": row["agency_id"],
            "agency_name": row["agency_name"],
            "system_id": row["system_id"],
            "system_name": row["system_name"],
            "feed_type": row["feed_type"],
        }
    return feeds


# --- Completeness audit (specs/behaviors/compaction.md, "Completeness audit") ---

# A .pb at or below this size is a header-only FeedMessage: an empty feed's
# header is ~15 bytes and the smallest message carrying one entity is ~21.
# Same threshold as the reconciliation dashboard's HEADER_ONLY_MAX.
HEADER_ONLY_MAX_BYTES = 20

# A day whose raws are contentful but never larger than this is "suspect":
# almost always HTTP-200 vendor error bodies (41-byte BusTime gateway
# errors, few-hundred-byte HTML not-found pages) that fail to parse.
SUSPECT_MAX_BYTES = 1024

# Trailing complete days audited per run. Never the full raw retention:
# the raw bucket holds ~300k .pb per day fleet-wide.
MISSING_PARTITION_WINDOW_DAYS = 7
MISSING_PARTITION_WINDOW_MAX_DAYS = 31

# Daily compaction for date D fires at this hour UTC on D+1 (schedules.py;
# a test pins the two together). A day is audited only once that run has
# had COMPACTION_GRACE to finish, so a busy feed still compacting is not
# reported as missing.
COMPACTION_SCHEDULE_HOUR_UTC = 2
COMPACTION_GRACE = timedelta(hours=24)

# Raw feed types and the parquet tables their compaction asset writes. The
# trip_updates multi-asset writes four tables from one pass; any of them
# existing means the partition was compacted.
COMPACTION_OUTPUT_TABLES: dict[str, tuple[str, ...]] = {
    "vehicle_positions": ("vehicle_positions",),
    "trip_updates": tuple(spec.table_name for spec in TRIP_UPDATES_TABLES),
    "service_alerts": ("service_alerts",),
}

# Asset keys to re-materialize for each raw feed type (a backfill must name
# every member of the non-subsettable trip_updates multi-asset).
COMPACTION_ASSET_KEYS: dict[str, tuple[str, ...]] = {
    feed_type: tuple(f"{table}_parquet" for table in tables)
    for feed_type, tables in COMPACTION_OUTPUT_TABLES.items()
}

MISSING_PARTITIONS_CHECK = "no_missing_partitions"

_LISTING_WORKERS = 16

_RAW_FEED_PATTERN = re.compile(r"/base64url=(?P<base64url>[A-Za-z0-9_-]+)/[^/]+\.pb$")


@dataclass
class RawFeedDay:
    """Raw .pb counts for one (feed_type, date, base64url)."""

    total: int = 0
    contentful: int = 0
    max_bytes: int = 0


def missing_partition_window(now: datetime, days: int) -> list[date]:
    """Trailing ``days`` UTC dates, newest first, safe to audit at ``now``.

    The newest date is the latest D whose compaction run (COMPACTION_SCHEDULE_HOUR_UTC
    on D+1) fired at least COMPACTION_GRACE before ``now``. Today is never included.
    """
    if days < 1:
        raise ValueError("days must be >= 1")
    now_utc = now.astimezone(UTC)
    settled = now_utc - COMPACTION_GRACE - timedelta(hours=COMPACTION_SCHEDULE_HOUR_UTC)
    newest = settled.date() - timedelta(days=1)
    return [newest - timedelta(days=i) for i in range(days)]


def _utcnow() -> datetime:
    """Current time; a seam for tests."""
    return datetime.now(UTC)


def _hour_prefixes(feed_type: str, day: date) -> list[str]:
    """Raw hour prefixes for a day; the format is fixed by storage.py."""
    d = day.isoformat()
    return [f"{feed_type}/date={d}/hour={d}T{h:02d}:00:00Z/" for h in range(24)]


def _scan_raw_prefix(bucket: storage.Bucket, prefix: str) -> dict[str, RawFeedDay]:
    """Aggregate .pb names and sizes under one raw hour prefix, per base64url."""
    result: dict[str, RawFeedDay] = {}
    blobs = bucket.list_blobs(
        prefix=prefix,
        match_glob="**.pb",
        fields="items(name,size),nextPageToken",
    )
    for blob in blobs:
        match = _RAW_FEED_PATTERN.search(blob.name)
        if not match:
            continue
        size = int(blob.size or 0)
        agg = result.setdefault(match.group("base64url"), RawFeedDay())
        agg.total += 1
        if size > HEADER_ONLY_MAX_BYTES:
            agg.contentful += 1
        agg.max_bytes = max(agg.max_bytes, size)
    return result


def _scan_parquet_prefix(bucket: storage.Bucket, table: str, day: date) -> set[str]:
    """base64urls with a data.parquet for one table and date."""
    present: set[str] = set()
    blobs = bucket.list_blobs(
        prefix=f"{table}/date={day.isoformat()}/",
        fields="items(name),nextPageToken",
    )
    for blob in blobs:
        match = re.search(r"/base64url=([A-Za-z0-9_-]+)/data\.parquet$", blob.name)
        if match:
            present.add(match.group(1))
    return present


def _merge_raw(
    target: dict[str, RawFeedDay],
    part: dict[str, RawFeedDay],
) -> None:
    for b64, agg in part.items():
        acc = target.setdefault(b64, RawFeedDay())
        acc.total += agg.total
        acc.contentful += agg.contentful
        acc.max_bytes = max(acc.max_bytes, agg.max_bytes)


def classify_missing_partitions(
    raw: dict[tuple[str, date], dict[str, RawFeedDay]],
    parquet_present: dict[tuple[str, date], set[str]],
) -> list[dict[str, Any]]:
    """Compare raw feed-days with parquet presence; return reported partitions.

    ``raw`` is keyed by (feed_type, date); ``parquet_present`` by
    (table, date). Header-only feed-days are never reported.
    """
    reported: list[dict[str, Any]] = []
    for (feed_type, day), feeds in raw.items():
        tables = COMPACTION_OUTPUT_TABLES[feed_type]
        present: set[str] = set()
        for table in tables:
            present |= parquet_present.get((table, day), set())
        for b64, agg in feeds.items():
            if agg.contentful == 0 or b64 in present:
                continue
            try:
                url: str | None = decode_base64url(b64)
            except (binascii.Error, UnicodeDecodeError, ValueError):
                url = None
            reported.append(
                {
                    "feed_type": feed_type,
                    "date": day.isoformat(),
                    "base64url": b64,
                    "feed_url": url,
                    "partition_key": (
                        f"{day.isoformat()}|{url_to_partition_key(url)}" if url else None
                    ),
                    "assets": list(COMPACTION_ASSET_KEYS[feed_type]),
                    "pb_count": agg.total,
                    "contentful_count": agg.contentful,
                    "max_bytes": agg.max_bytes,
                    "class": "missing" if agg.max_bytes > SUSPECT_MAX_BYTES else "suspect",
                }
            )
    reported.sort(key=lambda r: (r["date"], r["feed_type"], r["feed_url"] or r["base64url"]))
    return reported


def find_missing_partitions(
    client: storage.Client,
    protobuf_bucket: str,
    parquet_bucket: str,
    days: Iterable[date],
    feed_types: Iterable[str] = tuple(COMPACTION_OUTPUT_TABLES),
    workers: int = _LISTING_WORKERS,
) -> list[dict[str, Any]]:
    """List the raw and parquet sides over ``days`` and classify the gaps.

    Listing only: object names and sizes, no downloads. Raw listing fans out
    over (feed_type, date, hour) prefixes, never per feed.
    """
    days = list(days)
    feed_types = list(feed_types)
    raw_bucket = client.bucket(protobuf_bucket)
    pq_bucket = client.bucket(parquet_bucket)

    raw_units = [
        (feed_type, day, prefix)
        for feed_type in feed_types
        for day in days
        for prefix in _hour_prefixes(feed_type, day)
    ]
    pq_units = [
        (table, day)
        for feed_type in feed_types
        for table in COMPACTION_OUTPUT_TABLES[feed_type]
        for day in days
    ]

    raw: dict[tuple[str, date], dict[str, RawFeedDay]] = {
        (feed_type, day): {} for feed_type in feed_types for day in days
    }
    parquet_present: dict[tuple[str, date], set[str]] = {}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        raw_results = pool.map(lambda u: _scan_raw_prefix(raw_bucket, u[2]), raw_units)
        pq_results = pool.map(lambda u: _scan_parquet_prefix(pq_bucket, u[0], u[1]), pq_units)
        for (feed_type, day, _), part in zip(raw_units, raw_results, strict=True):
            _merge_raw(raw[(feed_type, day)], part)
        for unit, present in zip(pq_units, pq_results, strict=True):
            parquet_present[unit] = present

    return classify_missing_partitions(raw, parquet_present)


def missing_partitions_check_result(
    reported: list[dict[str, Any]],
    window: list[date],
) -> dg.AssetCheckResult:
    """ERROR when any partition is missing, WARN when only suspect ones exist."""
    missing = [r for r in reported if r["class"] == "missing"]
    suspect = [r for r in reported if r["class"] == "suspect"]
    metadata: dict[str, Any] = {
        "window_start": window[-1].isoformat(),
        "window_end": window[0].isoformat(),
        "missing_count": len(missing),
        "suspect_count": len(suspect),
        "missing_partitions": dg.MetadataValue.json(missing),
        "suspect_partitions": dg.MetadataValue.json(suspect),
    }
    if missing:
        return dg.AssetCheckResult(
            check_name=MISSING_PARTITIONS_CHECK,
            passed=False,
            severity=dg.AssetCheckSeverity.ERROR,
            metadata=metadata,
            description=(
                f"{len(missing)} partition(s) have contentful raws and no parquet; "
                "re-materialize them (see the backfill procedure)."
            ),
        )
    if suspect:
        return dg.AssetCheckResult(
            check_name=MISSING_PARTITIONS_CHECK,
            passed=False,
            severity=dg.AssetCheckSeverity.WARN,
            metadata=metadata,
            description=(
                f"{len(suspect)} partition(s) have only small (<= {SUSPECT_MAX_BYTES} B) "
                "raws and no parquet; likely vendor error bodies."
            ),
        )
    return dg.AssetCheckResult(
        check_name=MISSING_PARTITIONS_CHECK,
        passed=True,
        metadata=metadata,
    )


GEOPARQUET_CHECK = "geoparquet_complete"


def geoparquet_check_result(coverage: GeoParquetCoverage) -> dg.AssetCheckResult:
    """ERROR while any vehicle_positions/stops/shapes file lacks the
    GeoParquet object stamp: red until the history patch is done, and red
    again if a regression ever writes an unstamped file. Any UNSAFE
    feed-table (an older date stamped while a newer one is not, which breaks
    plain glob readers) is called out first; that count must always be 0."""
    unsafe = {name: cov.unsafe_feeds() for name, cov in coverage.by_table.items() if cov.unsafe}
    metadata: dict[str, Any] = {
        "unstamped_count": coverage.remaining,
        "oldest_unstamped_date": coverage.oldest_unstamped or "",
        "unsafe_feed_tables": coverage.unsafe,
        "unsafe": dg.MetadataValue.json(unsafe),
        "coverage": dg.MetadataValue.json(coverage.as_dict()),
    }
    if coverage.unsafe:
        return dg.AssetCheckResult(
            check_name=GEOPARQUET_CHECK,
            passed=False,
            severity=dg.AssetCheckSeverity.ERROR,
            metadata=metadata,
            description=(
                f"UNSAFE: {coverage.unsafe} feed-table(s) have an older date stamped while a "
                "newer date is not; plain glob reads of those feeds fail. Run the "
                "geoparquet-patch job (it patches newest first) for them."
            ),
        )
    if coverage.remaining:
        return dg.AssetCheckResult(
            check_name=GEOPARQUET_CHECK,
            passed=False,
            severity=dg.AssetCheckSeverity.ERROR,
            metadata=metadata,
            description=(
                f"{coverage.remaining} spatial parquet file(s) lack the GeoParquet stamp, "
                f"oldest {coverage.oldest_unstamped}; run the geoparquet-patch Cloud Run job."
            ),
        )
    return dg.AssetCheckResult(check_name=GEOPARQUET_CHECK, passed=True, metadata=metadata)


class BucketInventoryConfig(dg.Config):
    """Run config for bucket_inventory; defaults suit the daily schedule."""

    missing_partition_window_days: int = Field(
        default=MISSING_PARTITION_WINDOW_DAYS,
        ge=1,
        le=MISSING_PARTITION_WINDOW_MAX_DAYS,
        description="Trailing complete UTC days audited for missing partitions",
    )


def _audit_missing_partitions(
    context: dg.AssetExecutionContext,
    gcs: GCSResource,
    client: storage.Client,
    window_days: int,
) -> tuple[list[dict[str, Any]], list[date]]:
    window = missing_partition_window(_utcnow(), window_days)
    context.log.info(
        f"Auditing missing partitions for {window[-1].isoformat()}..{window[0].isoformat()} "
        f"in gs://{gcs.protobuf_bucket}"
    )
    reported = find_missing_partitions(client, gcs.protobuf_bucket, gcs.parquet_bucket, window)
    for r in reported:
        context.log.warning(
            f"{r['class']} partition: {r['feed_type']} {r['partition_key'] or r['base64url']} "
            f"({r['contentful_count']} contentful .pb, max {r['max_bytes']} B)"
        )
    return reported, window


def _audit_metadata(reported: list[dict[str, Any]], window: list[date]) -> dict[str, Any]:
    return {
        "missing_partitions": dg.MetadataValue.json(reported),
        "missing_partition_count": sum(1 for r in reported if r["class"] == "missing"),
        "suspect_partition_count": sum(1 for r in reported if r["class"] == "suspect"),
        "missing_partition_window": f"{window[-1].isoformat()}..{window[0].isoformat()}",
    }


@dg.asset(
    compute_kind="python",
    group_name="metadata",
    description="Bucket inventory JSON file for CLI tooling to discover available feeds and date ranges",
    deps=[dg.AssetKey("feeds_metadata")],
    check_specs=[
        dg.AssetCheckSpec(
            name=MISSING_PARTITIONS_CHECK,
            asset="bucket_inventory",
            description=(
                "Every (feed type, date, feed) with contentful raw protobufs in the "
                "trailing window has a parquet partition (specs/behaviors/compaction.md)"
            ),
        ),
        dg.AssetCheckSpec(
            name=GEOPARQUET_CHECK,
            asset="bucket_inventory",
            description=(
                "Every vehicle_positions, stops and shapes file carries the GeoParquet "
                "object stamp (specs/behaviors/geoparquet.md)"
            ),
        ),
    ],
)
def bucket_inventory(
    context: dg.AssetExecutionContext,
    config: BucketInventoryConfig,
    gcs: GCSResource,
) -> Iterator[dg.Output[dict[str, int]] | dg.AssetCheckResult]:
    """Generate inventory.json at bucket root summarizing all available parquet data.

    Lists all data.parquet blobs, reads their metadata for row counts,
    aggregates per feed URL, and writes inventory.json to bucket root. Then
    audits a trailing window of the raw bucket for partitions compaction
    should have written, reported as metadata and the no_missing_partitions
    asset check.
    """
    client = gcs.get_client()
    fs = gcsfs.GCSFileSystem(project=gcs.project_id)

    # Step 1: Load feeds metadata for agency info lookup
    context.log.info("Loading feeds metadata from feeds.parquet")
    feeds_lookup = load_feeds_metadata(client, gcs.parquet_bucket)
    context.log.info(f"Loaded metadata for {len(feeds_lookup)} feeds")

    # Step 2: Single-pass bucket scan for RT parquet + schedule metadata
    context.log.info(f"Scanning gs://{gcs.parquet_bucket}")
    scan = scan_bucket(client, gcs.parquet_bucket)
    parquet_files = scan.rt_parquet_files
    context.log.info(
        f"Found {len(parquet_files)} RT parquet files, "
        f"{len(scan.schedule_metadata)} schedule versions"
    )

    if not parquet_files and not scan.schedule_metadata:
        context.log.info("No data found, writing empty inventories")
        _upload_json(client, gcs.parquet_bucket, "inventory.json", [])
        _upload_json(client, gcs.parquet_bucket, "schedules.json", [])
        reported, window = _audit_missing_partitions(
            context, gcs, client, config.missing_partition_window_days
        )
        yield dg.Output(
            {"feeds_count": 0, "files_processed": 0, "schedule_feeds": 0, "schedule_versions": 0},
            metadata={
                "feeds_count": 0,
                "files_processed": 0,
                **_audit_metadata(reported, window),
                "geoparquet_coverage": dg.MetadataValue.json(scan.geoparquet.as_dict()),
            },
        )
        yield missing_partitions_check_result(reported, window)
        yield geoparquet_check_result(scan.geoparquet)
        return

    # Step 3: Read row counts for each file (uses range reads for efficiency)
    context.log.info("Reading parquet metadata for row counts")
    for i, pf in enumerate(parquet_files):
        if (i + 1) % 50 == 0:
            context.log.info(f"Progress: {i + 1}/{len(parquet_files)} files")
        path = str(pf["path"])
        pf["row_count"] = read_parquet_row_count(fs, gcs.parquet_bucket, path)

    # Step 4: Aggregate per feed (by base64url)
    # Group by base64url across all feed types
    feed_aggregates: dict[str, dict[str, Any]] = {}

    for pf in parquet_files:
        base64url = str(pf["base64url"])

        if base64url not in feed_aggregates:
            # Look up URL and agency info from feeds metadata
            feed_meta = feeds_lookup.get(base64url, {})
            feed_aggregates[base64url] = {
                "base64url": base64url,
                "agency_id": feed_meta.get("agency_id"),
                "agency_name": feed_meta.get("agency_name"),
                "system_id": feed_meta.get("system_id"),
                "system_name": feed_meta.get("system_name"),
                "feed_type": feed_meta.get("feed_type"),
                "dates": set(),
                "total_records": 0,
                "total_bytes": 0,
            }

        agg = feed_aggregates[base64url]
        agg["dates"].add(pf["date"])
        agg["total_records"] += pf["row_count"]
        agg["total_bytes"] += pf["size_bytes"]

    # Step 5: Build feeds array
    feeds_output: list[dict[str, Any]] = []
    total_records = 0
    total_bytes = 0

    for base64url, agg in feed_aggregates.items():
        feed_meta = feeds_lookup.get(base64url, {})
        url = feed_meta.get("url")

        if not url:
            context.log.warning(f"No URL mapping for base64url={base64url}, skipping")
            continue

        sorted_dates = sorted(agg["dates"])
        feeds_output.append(
            {
                "url": url,
                "base64url": base64url,
                "agency_id": agg["agency_id"],
                "agency_name": agg["agency_name"],
                "system_id": agg["system_id"],
                "system_name": agg["system_name"],
                "feed_type": agg["feed_type"],
                "date_min": sorted_dates[0] if sorted_dates else None,
                "date_max": sorted_dates[-1] if sorted_dates else None,
                "total_records": agg["total_records"],
                "total_bytes": agg["total_bytes"],
            }
        )
        total_records += agg["total_records"]
        total_bytes += agg["total_bytes"]

    # Step 6: Upload RT inventory
    _upload_json(client, gcs.parquet_bucket, "inventory.json", feeds_output)
    context.log.info(f"Wrote inventory.json with {len(feeds_output)} RT feeds")

    # Step 7: Build and upload schedule inventory
    schedule_feeds = _build_schedule_inventory(client, gcs.parquet_bucket, scan.schedule_metadata)
    _upload_json(client, gcs.parquet_bucket, "schedules.json", schedule_feeds)
    schedule_versions = sum(len(f.get("versions", [])) for f in schedule_feeds)
    context.log.info(
        f"Wrote schedules.json with {len(schedule_feeds)} feeds, {schedule_versions} versions"
    )

    # Step 8: Audit the trailing window for missing partitions (metadata +
    # asset check only; inventory.json's published shape is unchanged)
    reported, window = _audit_missing_partitions(
        context, gcs, client, config.missing_partition_window_days
    )

    yield dg.Output(
        {
            "feeds_count": len(feeds_output),
            "files_processed": len(parquet_files),
            "schedule_feeds": len(schedule_feeds),
            "schedule_versions": schedule_versions,
        },
        metadata={
            "feeds_count": len(feeds_output),
            "files_processed": len(parquet_files),
            "total_records": total_records,
            "total_bytes": total_bytes,
            "schedule_feeds": len(schedule_feeds),
            "schedule_versions": schedule_versions,
            **_audit_metadata(reported, window),
            "geoparquet_coverage": dg.MetadataValue.json(scan.geoparquet.as_dict()),
        },
    )
    yield missing_partitions_check_result(reported, window)
    yield geoparquet_check_result(scan.geoparquet)


def _build_schedule_inventory(
    client: storage.Client,
    bucket_name: str,
    schedule_metadata: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Read schedule metadata.json files and group by schedule URL.

    Returns list of dicts: {schedule_url, base64url, versions: [{_feed_digest, date_retrieved, ...}]}
    """
    bucket = client.bucket(bucket_name)

    by_url: dict[str, dict[str, Any]] = {}

    for entry in schedule_metadata:
        blob = bucket.blob(entry["path"])
        try:
            content = blob.download_as_text()
            meta = json.loads(content)
        except Exception:
            continue

        schedule_url = meta.get("schedule_url", "")
        if not schedule_url:
            continue

        base64url = entry["base64url"]

        if schedule_url not in by_url:
            by_url[schedule_url] = {
                "schedule_url": schedule_url,
                "base64url": base64url,
                "versions": [],
            }

        by_url[schedule_url]["versions"].append(
            {
                "_feed_digest": meta.get("_feed_digest", ""),
                "date_retrieved": meta.get("date_retrieved", ""),
                "feed_start_date": meta.get("feed_start_date"),
                "feed_end_date": meta.get("feed_end_date"),
            }
        )

    # Sort versions by date_retrieved within each feed
    result = []
    for feed in sorted(by_url.values(), key=lambda f: f["schedule_url"]):
        feed["versions"] = sorted(feed["versions"], key=lambda v: v.get("date_retrieved", ""))
        result.append(feed)

    return result


def _upload_json(
    client: storage.Client,
    bucket_name: str,
    filename: str,
    data: list[dict[str, Any]],
) -> None:
    """Upload a JSON file to bucket root."""
    bucket = client.bucket(bucket_name)
    blob = bucket.blob(filename)
    content = json.dumps(data, indent=2)
    blob.upload_from_string(content, content_type="application/json")
