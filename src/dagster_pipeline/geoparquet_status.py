"""Read-only GeoParquet stamp coverage of the parquet bucket.

specs/behaviors/geoparquet.md § The stamp. One listing per spatial table
(vehicle_positions, stops, shapes, and the schedule stops.parquet and
shapes.parquet files as schedule_stops and schedule_shapes) counts the files
that carry the `geoparquet` object stamp. Every spatial file is expected to
be stamped; the daily `geoparquet_complete` check on `bucket_inventory`
counts the same thing. Needs no Dagster, and with --anonymous no
credentials (the bucket is public).

    python -m dagster_pipeline.geoparquet_status [--bucket B] [--table T ...] [--json] [--anonymous]
"""

import argparse
import json
import os
import sys
from collections.abc import Iterable
from typing import Any

from dagster_pipeline.defs.assets.geoparquet import (
    GEOMETRY_SPECS,
    GeoParquetCoverage,
    listing_prefix,
    spatial_object,
)

SPATIAL_TABLES = tuple(GEOMETRY_SPECS)


def coverage_status(
    client: Any, bucket_name: str, tables: Iterable[str] = SPATIAL_TABLES
) -> GeoParquetCoverage:
    """Stamp coverage from one listing per table: total, stamped, remaining,
    oldest and newest unstamped dates (none for the schedule tables, which
    have no date). Read-only."""
    coverage = GeoParquetCoverage()
    for table_name in tables:
        if table_name not in GEOMETRY_SPECS:
            raise ValueError(f"{table_name} holds no location; tables: {SPATIAL_TABLES}")
        for blob in client.list_blobs(bucket_name, prefix=listing_prefix(table_name)):
            obj = spatial_object(blob.name)
            if obj is not None and obj.table == table_name:
                coverage.add_object(blob.name, blob.metadata)
    return coverage


def format_status(coverage: GeoParquetCoverage) -> str:
    """Human-readable status table."""
    header = (
        f"{'table':<18} {'total':>8} {'stamped':>8} {'remaining':>9} "
        f"{'feeds':>6}  oldest..newest unstamped"
    )
    lines = [header]
    for name, cov in coverage.by_table.items():
        span = f"{cov.oldest_unstamped}..{cov.newest_unstamped}" if cov.oldest_unstamped else "-"
        lines.append(
            f"{name:<18} {cov.total:>8} {cov.stamped:>8} {cov.remaining:>9} "
            f"{cov.feed_tables:>6}  {span}"
        )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dagster_pipeline.geoparquet_status",
        description="GeoParquet stamp coverage per table, read-only "
        "(specs/behaviors/geoparquet.md)",
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get("GCS_BUCKET_RT_PARQUET"),
        help="parquet bucket (default: $GCS_BUCKET_RT_PARQUET)",
    )
    parser.add_argument("--table", action="append", choices=SPATIAL_TABLES)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--anonymous", action="store_true", help="read without credentials (public bucket)"
    )
    return parser


def main(argv: list[str] | None = None, client: Any = None) -> int:
    """CLI entry point; read-only, exit 0 once the report is printed."""
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.bucket:
        parser.error("--bucket (or GCS_BUCKET_RT_PARQUET) is required")
    tables = args.table or list(SPATIAL_TABLES)
    if client is None:
        from google.cloud import storage

        client = storage.Client.create_anonymous_client() if args.anonymous else storage.Client()
    coverage = coverage_status(client, args.bucket, tables)
    print(json.dumps(coverage.as_dict(), indent=2) if args.json else format_status(coverage))
    return 0


if __name__ == "__main__":
    sys.exit(main())
