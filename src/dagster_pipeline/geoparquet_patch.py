"""One-off, restartable GeoParquet patch of existing parquet files.

specs/behaviors/geoparquet.md § Bringing history up. Each vehicle_positions,
stops and shapes file, and each schedule stops.parquet and shapes.parquet
(tables schedule_stops and schedule_shapes), is rewritten FROM ITSELF: read
it, append `geometry` computed from its own columns, add the `geo` key,
verify every pre-existing column is unchanged, and replace the object only
if its generation is still the one that was read.

Runs as ONE Cloud Run job with many tasks (tf/geoparquet_patch.tf), never on
a schedule and never through Dagster: each task takes the objects whose
stable name hash falls in its shard (CLOUD_RUN_TASK_INDEX of
CLOUD_RUN_TASK_COUNT, or --shard i/n by hand), so tasks never collide and
any task can be rerun. Each task works newest date first, then the schedule
files by descending feed digest, so the files plain glob readers take their
schema from (the oldest date, the smallest digest) change last. Progress
lives in the bucket: every file written as GeoParquet carries the object
stamp (STAMP_KEY), counted by `status`.

    python -m dagster_pipeline.geoparquet_patch status  [--json] [--anonymous]
    python -m dagster_pipeline.geoparquet_patch dry-run [filters] [--shard i/n] [--anonymous]
    python -m dagster_pipeline.geoparquet_patch patch   [filters] [--shard i/n]
"""

import argparse
import hashlib
import io
import json
import logging
import os
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

import pyarrow as pa
import pyarrow.parquet as pq
from google.api_core.exceptions import NotFound, PreconditionFailed

from dagster_pipeline.defs.assets.compaction import encode_base64url
from dagster_pipeline.defs.assets.geoparquet import (
    GEO_METADATA_KEY,
    GEOMETRY_COLUMN,
    GEOMETRY_SPECS,
    GeometryStats,
    GeoParquetCoverage,
    TableGeometryStats,
    geo_metadata_json,
    is_stamped,
    listing_prefix,
    parquet_writer_kwargs,
    spatial_object,
    stamp_metadata,
    with_geometry,
)

PATCH_TABLES = tuple(GEOMETRY_SPECS)
PARQUET_MAGIC = b"PAR1"
ARROW_SCHEMA_KEY = b"ARROW:schema"


class PatchVerificationError(Exception):
    """The rebuilt file is not the original plus exactly one column."""


@dataclass
class PatchedFile:
    data: bytes
    stats: GeometryStats


def is_geoparquet(metadata: pq.FileMetaData) -> bool:
    """Already patched (or written by compaction the new way): a `geo` key
    and a `geometry` column."""
    kv = metadata.metadata or {}
    return GEO_METADATA_KEY in kv and GEOMETRY_COLUMN in metadata.schema.to_arrow_schema().names


def _float_bits(array: pa.Array) -> pa.Array:
    """Reinterpret floats as same-width ints so comparison is bitwise:
    NaN equals itself, -0.0 differs from 0.0."""
    if pa.types.is_float32(array.type):
        return array.view(pa.int32())
    if pa.types.is_float64(array.type):
        return array.view(pa.int64())
    return array


def _columns_identical(a: pa.ChunkedArray | pa.Array, b: pa.ChunkedArray | pa.Array) -> bool:
    a_arr = a.combine_chunks() if isinstance(a, pa.ChunkedArray) else a
    b_arr = b.combine_chunks() if isinstance(b, pa.ChunkedArray) else b
    if a_arr.type != b_arr.type or a_arr.null_count != b_arr.null_count:
        return False
    return bool(_float_bits(a_arr).equals(_float_bits(b_arr)))


def verify_patch(original: pq.ParquetFile, patched: pq.ParquetFile) -> None:
    """Same row count, same row groups, the original schema plus exactly one
    last `geometry` column, every pre-existing column equal value for value
    (bitwise for floats, nulls included), and a `geo` key."""
    old_meta, new_meta = original.metadata, patched.metadata
    if new_meta.num_rows != old_meta.num_rows:
        raise PatchVerificationError(
            f"row count {new_meta.num_rows} != original {old_meta.num_rows}"
        )
    if new_meta.num_row_groups != old_meta.num_row_groups:
        raise PatchVerificationError(
            f"row groups {new_meta.num_row_groups} != original {old_meta.num_row_groups}"
        )
    old_schema, new_schema = original.schema_arrow, patched.schema_arrow
    if len(new_schema) != len(old_schema) + 1:
        raise PatchVerificationError("patched schema is not the original plus one column")
    last = new_schema.field(len(new_schema) - 1)
    if last.name != GEOMETRY_COLUMN or last.type != pa.binary():
        raise PatchVerificationError(f"last column is {last.name}: {last.type}, not geometry")
    for i, old_field in enumerate(old_schema):
        if not new_schema.field(i).equals(old_field, check_metadata=True):
            raise PatchVerificationError(f"field {old_field.name} changed")
    if GEO_METADATA_KEY not in (new_meta.metadata or {}):
        raise PatchVerificationError("patched file has no geo key")
    old_kv = {k: v for k, v in (old_meta.metadata or {}).items() if k != ARROW_SCHEMA_KEY}
    new_kv = {
        k: v
        for k, v in (new_meta.metadata or {}).items()
        if k not in (ARROW_SCHEMA_KEY, GEO_METADATA_KEY)
    }
    if old_kv != new_kv:
        raise PatchVerificationError("file key-value metadata other than geo changed")
    for rg in range(old_meta.num_row_groups):
        old_rg = original.read_row_group(rg)
        new_rg = patched.read_row_group(rg)
        if new_rg.num_rows != old_rg.num_rows:
            raise PatchVerificationError(f"row group {rg} row count changed")
        for name in old_schema.names:
            if not _columns_identical(old_rg.column(name), new_rg.column(name)):
                raise PatchVerificationError(f"row group {rg} column {name} differs")


def patch_parquet_bytes(data: bytes, table_name: str) -> PatchedFile:
    """Rewrite one parquet file from itself as GeoParquet and verify it.

    Streams row groups, keeps row-group boundaries and row order, writes
    with compaction's settings, appends `geometry` last and adds `geo`.
    Raises PatchVerificationError if the result is not the original plus
    exactly one column.
    """
    spec = GEOMETRY_SPECS[table_name]
    original = pq.ParquetFile(io.BytesIO(data))
    old_kv = original.metadata.metadata or {}
    schema = original.schema_arrow.append(pa.field(GEOMETRY_COLUMN, pa.binary()))
    # Carry every key-value pair except ARROW:schema, which the writer
    # regenerates to describe the new column.
    schema = schema.with_metadata({k: v for k, v in old_kv.items() if k != ARROW_SCHEMA_KEY})

    stats = GeometryStats()
    out = io.BytesIO()
    with pq.ParquetWriter(out, schema, **parquet_writer_kwargs(schema)) as writer:
        for rg in range(original.metadata.num_row_groups):
            group = original.read_row_group(rg)
            group, group_stats = with_geometry(group, spec)
            stats.merge(group_stats)
            writer.write_table(group, row_group_size=max(group.num_rows, 1))
        writer.add_key_value_metadata({GEO_METADATA_KEY.decode(): geo_metadata_json(spec, stats)})
    patched_bytes = out.getvalue()
    verify_patch(original, pq.ParquetFile(io.BytesIO(patched_bytes)))
    return PatchedFile(patched_bytes, stats)


# ---- storage --------------------------------------------------------------


class _Blob(Protocol):
    name: str
    generation: int | None
    size: int | None
    storage_class: str | None
    content_type: str | None
    cache_control: str | None
    metadata: dict[str, str] | None

    def download_as_bytes(self, *args: Any, **kwargs: Any) -> bytes: ...

    def upload_from_file(self, file_obj: Any, *args: Any, **kwargs: Any) -> None: ...


def read_footer_metadata(blob: _Blob, size: int) -> pq.FileMetaData:
    """Read only a parquet file's footer with two ranged reads, so the
    fallback skip check does not download whole files."""
    tail = blob.download_as_bytes(start=size - 8, end=size - 1)
    if len(tail) != 8 or tail[4:] != PARQUET_MAGIC:
        raise ValueError("not a parquet file (missing trailing magic)")
    footer_len = int.from_bytes(tail[:4], "little")
    footer = blob.download_as_bytes(start=size - 8 - footer_len, end=size - 9)
    return pq.read_metadata(io.BytesIO(PARQUET_MAGIC + footer + tail))


MODES = ("dry_run", "patch", "status")


@dataclass
class PatchSummary:
    dry_run: bool
    seen: int = 0
    patched: int = 0
    stamped_only: int = 0
    would_patch: int = 0
    would_stamp: int = 0
    skipped_done: int = 0
    skipped_changed: int = 0
    failed: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    failures: list[str] = field(default_factory=list)
    geometry: TableGeometryStats = field(default_factory=TableGeometryStats)

    def as_metadata(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "files_seen": self.seen,
            "files_patched": self.patched,
            "files_stamped_only": self.stamped_only,
            "files_would_patch": self.would_patch,
            "files_would_stamp": self.would_stamp,
            "files_skipped_done": self.skipped_done,
            "files_skipped_changed": self.skipped_changed,
            "files_failed": self.failed,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "failures": self.failures,
            "geometry": self.geometry.as_metadata(),
        }


def _dates(start: str, end: str) -> Iterator[str]:
    day, last = date.fromisoformat(start), date.fromisoformat(end)
    if last < day:
        raise ValueError(f"end_date {end} is before start_date {start}")
    while day <= last:
        yield day.isoformat()
        day += timedelta(days=1)


@dataclass(frozen=True)
class Shard:
    """Task `index` of `count`; (0, 1) is the whole listing."""

    index: int
    count: int

    @classmethod
    def parse(cls, text: str) -> "Shard":
        index_text, _, count_text = text.partition("/")
        shard = cls(int(index_text), int(count_text))
        if shard.count < 1 or not 0 <= shard.index < shard.count:
            raise ValueError(f"shard must be i/n with 0 <= i < n, not {text!r}")
        return shard

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> "Shard":
        """Cloud Run job tasks get CLOUD_RUN_TASK_INDEX/COUNT; elsewhere 0/1."""
        index = int(environ.get("CLOUD_RUN_TASK_INDEX", "0"))
        count = int(environ.get("CLOUD_RUN_TASK_COUNT", "1"))
        return cls.parse(f"{index}/{count}")

    def owns(self, object_name: str) -> bool:
        """Stable across processes and Python versions (unlike hash())."""
        digest = hashlib.sha256(object_name.encode()).digest()
        return int.from_bytes(digest[:8], "big") % self.count == self.index


WHOLE = Shard(0, 1)


def _work_order(blob: _Blob) -> tuple[str, str]:
    """Sort key, taken in reverse: newest date first, then (schedule files,
    which have no date) by name, so within a feed the largest digest comes
    first and the one a glob lists first changes last."""
    obj = spatial_object(blob.name)
    return ((obj.date or "") if obj else "", blob.name)


def list_patch_targets(
    client: Any,
    bucket_name: str,
    table_name: str,
    start_date: str | None = None,
    end_date: str | None = None,
    feed_url: str | None = None,
    shard: Shard = WHOLE,
) -> Iterator[_Blob]:
    """This shard's objects of `table_name` from ONE listing of the table:
    `{table}/date=*/base64url=*/data.parquet` for a realtime table, or
    `schedules/base64url=*/_feed_digest=*/{stops,shapes}.parquet` for a
    schedule table, optionally limited to one feed and to dates in
    [start_date, end_date] (either bound optional). Schedule files have no
    date, so a date bound excludes them. Listings carry each object's custom
    metadata, so the stamp check costs no request."""
    only = encode_base64url(feed_url) if feed_url else None
    for blob in client.list_blobs(bucket_name, prefix=listing_prefix(table_name)):
        obj = spatial_object(blob.name)
        if obj is None or obj.table != table_name:
            continue
        if start_date or end_date:
            day = obj.date
            if day is None:
                continue
            if (start_date and day < start_date) or (end_date and day > end_date):
                continue
        if only and obj.base64url != only:
            continue
        if not shard.owns(blob.name):
            continue
        yield blob


def _stamp_in_place(bucket: Any, listed: _Blob) -> None:
    """Metadata-only patch adding the stamp, under the generation the
    footer was read from. Raises PreconditionFailed if the object moved."""
    target = bucket.blob(listed.name)
    target.metadata = stamp_metadata(listed.metadata)
    target.patch(if_generation_match=listed.generation)


def patch_object(
    bucket: Any,
    listed: _Blob,
    table_name: str,
    summary: PatchSummary,
    log: Callable[[str], None],
) -> None:
    """Patch one object, recording the outcome in `summary`."""
    summary.seen += 1
    # The stamp is the record: a stamped object is done, with no read.
    if is_stamped(listed.metadata):
        summary.skipped_done += 1
        return
    generation = listed.generation
    size = int(listed.size or 0)
    # Reads are pinned to the listed generation, so a file re-materialized
    # meanwhile is never read half-old/half-new.
    pinned = bucket.blob(listed.name, generation=generation)
    try:
        footer = read_footer_metadata(pinned, size)
    except NotFound:
        summary.skipped_changed += 1
        log(f"changed underneath (gone before read): {listed.name}")
        return
    except Exception as e:
        summary.failed += 1
        summary.failures.append(f"{listed.name}: unreadable footer: {e}")
        log(f"FAILED (footer): {listed.name}: {e}")
        return
    if is_geoparquet(footer):
        # Valid GeoParquet without the stamp (written by anything that did
        # not stamp it): stamp it in place, never rewrite it.
        if summary.dry_run:
            summary.would_stamp += 1
            return
        try:
            _stamp_in_place(bucket, listed)
        except (PreconditionFailed, NotFound):
            summary.skipped_changed += 1
            log(f"changed underneath (generation moved), not stamped: {listed.name}")
            return
        summary.stamped_only += 1
        log(f"stamped (already GeoParquet): {listed.name}")
        return
    if summary.dry_run:
        summary.would_patch += 1
        summary.bytes_before += size
        return

    try:
        data = pinned.download_as_bytes()
    except NotFound:
        summary.skipped_changed += 1
        log(f"changed underneath (gone before download): {listed.name}")
        return
    try:
        patched = patch_parquet_bytes(data, table_name)
    except Exception as e:
        summary.failed += 1
        summary.failures.append(f"{listed.name}: {type(e).__name__}: {e}")
        log(f"FAILED verification, left untouched: {listed.name}: {e}")
        return

    target = bucket.blob(listed.name)
    # Keep the object's tier and serving metadata (a patched file stays in
    # the storage class lifecycle already moved it to), and add the stamp
    # in this same upload so content and stamp cannot disagree.
    target.storage_class = listed.storage_class
    target.cache_control = listed.cache_control
    target.metadata = stamp_metadata(listed.metadata)
    content_type = listed.content_type or "application/octet-stream"
    try:
        target.upload_from_file(
            io.BytesIO(patched.data),
            content_type=content_type,
            if_generation_match=generation,
        )
    except PreconditionFailed:
        summary.skipped_changed += 1
        log(f"changed underneath (generation moved), not overwritten: {listed.name}")
        return
    summary.patched += 1
    summary.bytes_before += len(data)
    summary.bytes_after += len(patched.data)
    summary.geometry.add(table_name, patched.stats)
    log(f"patched {listed.name}: {len(data)} -> {len(patched.data)} bytes")


def _check_tables(tables: Iterable[str]) -> list[str]:
    names = list(tables)
    for table_name in names:
        if table_name not in GEOMETRY_SPECS:
            raise ValueError(f"{table_name} holds no location; tables: {PATCH_TABLES}")
    return names


def patch_bucket(
    client: Any,
    bucket_name: str,
    tables: Iterable[str] = PATCH_TABLES,
    start_date: str | None = None,
    end_date: str | None = None,
    feed_url: str | None = None,
    dry_run: bool = True,
    log: Callable[[str], None] = lambda _msg: None,
    shard: Shard = WHOLE,
) -> PatchSummary:
    """Patch this shard's files one object at a time, NEWEST DATE FIRST across
    all tables and feeds, from one listing per table taken at the start, so
    all tasks sweep from the newest dates toward the oldest together and the
    oldest files change last. A failed or changed-underneath file is counted
    and the task carries on. Restartable: stamped files are skipped from the
    listing alone. Never creates or deletes an object."""
    if start_date and end_date and end_date < start_date:
        raise ValueError(f"end_date {end_date} is before start_date {start_date}")
    summary = PatchSummary(dry_run=dry_run)
    bucket = client.bucket(bucket_name)
    targets = [
        (table_name, listed)
        for table_name in _check_tables(tables)
        for listed in list_patch_targets(
            client, bucket_name, table_name, start_date, end_date, feed_url, shard
        )
    ]
    targets.sort(key=lambda t: _work_order(t[1]), reverse=True)
    for table_name, listed in targets:
        patch_object(bucket, listed, table_name, summary, log)
    return summary


def coverage_status(
    client: Any, bucket_name: str, tables: Iterable[str] = PATCH_TABLES
) -> GeoParquetCoverage:
    """Stamp coverage from one listing per table: total, stamped, remaining,
    oldest and newest unstamped dates (none for the schedule tables, which
    have no date). Read-only."""
    coverage = GeoParquetCoverage()
    for table_name in _check_tables(tables):
        for blob in client.list_blobs(bucket_name, prefix=listing_prefix(table_name)):
            obj = spatial_object(blob.name)
            if obj is not None and obj.table == table_name:
                coverage.add_object(blob.name, blob.metadata)
    return coverage


def format_status(coverage: GeoParquetCoverage) -> str:
    """Human-readable status table. `mixed` counts feed-tables with an older
    date (schedule tables: a smaller digest) stamped while a newer one is
    not: expected while the patch runs."""
    header = (
        f"{'table':<18} {'total':>8} {'stamped':>8} {'remaining':>9} "
        f"{'feeds':>6} {'mixed':>6}  oldest..newest unstamped"
    )
    lines = [header]
    for name, cov in coverage.by_table.items():
        span = f"{cov.oldest_unstamped}..{cov.newest_unstamped}" if cov.oldest_unstamped else "-"
        lines.append(
            f"{name:<18} {cov.total:>8} {cov.stamped:>8} {cov.remaining:>9} "
            f"{cov.feed_tables:>6} {cov.mixed:>6}  {span}"
        )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dagster_pipeline.geoparquet_patch",
        description="GeoParquet history patch (specs/behaviors/geoparquet.md)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("status", "stamp coverage per table from one listing each; read-only"),
        ("dry-run", "count what patch would do; writes nothing"),
        ("patch", "rewrite and stamp unstamped files"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument(
            "--bucket",
            default=os.environ.get("GCS_BUCKET_RT_PARQUET"),
            help="parquet bucket (default: $GCS_BUCKET_RT_PARQUET)",
        )
        cmd.add_argument("--table", action="append", choices=PATCH_TABLES)
        cmd.add_argument("--json", action="store_true", help="machine-readable output")
        if name != "patch":
            cmd.add_argument(
                "--anonymous", action="store_true", help="read without credentials (public bucket)"
            )
        if name == "status":
            continue
        cmd.add_argument("--start-date", help="inclusive YYYY-MM-DD, with --end-date")
        cmd.add_argument("--end-date", help="inclusive YYYY-MM-DD, with --start-date")
        cmd.add_argument("--feed-url", help="limit to one feed (its URL)")
        cmd.add_argument(
            "--shard",
            type=Shard.parse,
            help="i/n: this run takes shard i of n "
            "(default: CLOUD_RUN_TASK_INDEX/CLOUD_RUN_TASK_COUNT, else 0/1)",
        )
    return parser


def main(argv: list[str] | None = None, client: Any = None) -> int:
    """CLI entry point. Exit 0 on success, 2 when any file failed (and was
    left untouched), so a Cloud Run task reports it."""
    args = _parser().parse_args(argv)
    if not args.bucket:
        _parser().error("--bucket (or GCS_BUCKET_RT_PARQUET) is required")
    tables = args.table or list(PATCH_TABLES)
    if client is None:
        from google.cloud import storage

        anonymous = getattr(args, "anonymous", False)
        client = storage.Client.create_anonymous_client() if anonymous else storage.Client()

    if args.command == "status":
        coverage = coverage_status(client, args.bucket, tables)
        print(json.dumps(coverage.as_dict(), indent=2) if args.json else format_status(coverage))
        return 0

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    log = logging.getLogger("geoparquet_patch").info
    shard = args.shard or Shard.from_env()
    log(f"{args.command} gs://{args.bucket} tables={tables} shard={shard.index}/{shard.count}")
    summary = patch_bucket(
        client,
        args.bucket,
        tables=tables,
        start_date=args.start_date,
        end_date=args.end_date,
        feed_url=args.feed_url,
        dry_run=args.command == "dry-run",
        log=log,
        shard=shard,
    )
    result = {"shard": f"{shard.index}/{shard.count}", **summary.as_metadata()}
    # The run summary is for diagnosis; the stamp is the record of progress.
    print(json.dumps(result, indent=2 if not args.json else None))
    return 2 if summary.failed else 0


if __name__ == "__main__":
    sys.exit(main())
