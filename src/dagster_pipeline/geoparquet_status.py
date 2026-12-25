"""Read-only GeoParquet patch status from the command line.

    uv run python -m dagster_pipeline.geoparquet_status --bucket parquet.gtfsrt.io [--json] [--anonymous]

One listing per spatial table; counts the object stamp
(specs/behaviors/geoparquet.md § Tracking progress). --anonymous lists
without credentials, which works because the parquet bucket is public.
"""

import argparse
import json
import os
import sys

from google.cloud import storage

from dagster_pipeline.defs.geoparquet_patch import PATCH_TABLES, coverage_status, format_status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dagster_pipeline.geoparquet_status")
    parser.add_argument("--bucket", default=os.environ.get("GCS_BUCKET_RT_PARQUET"))
    parser.add_argument("--table", action="append", choices=PATCH_TABLES)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--anonymous", action="store_true", help="list without credentials")
    args = parser.parse_args(argv)
    if not args.bucket:
        parser.error("--bucket (or GCS_BUCKET_RT_PARQUET) is required")
    client = storage.Client.create_anonymous_client() if args.anonymous else storage.Client()
    coverage = coverage_status(client, args.bucket, args.table or PATCH_TABLES)
    print(json.dumps(coverage.as_dict(), indent=2) if args.json else format_status(coverage))
    return 0


if __name__ == "__main__":
    sys.exit(main())
