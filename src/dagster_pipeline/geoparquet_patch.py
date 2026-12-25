"""One-off, restartable GeoParquet patch of existing parquet files.

specs/behaviors/geoparquet.md § Bringing history up. Each vehicle_positions,
stops and shapes file is rewritten FROM ITSELF: read it, append `geometry`
computed from its own columns, add the `geo` key, verify every pre-existing
column is unchanged, and replace the object only if its generation is still
the one that was read.

Runs as ONE Cloud Run job with many tasks (tf/geoparquet_patch.tf), never on
a schedule and never through Dagster. Each task owns whole FEED-TABLES (a
stable hash of (table, base64url) modulo CLOUD_RUN_TASK_COUNT equals
CLOUD_RUN_TASK_INDEX, or --shard i/n by hand), so tasks never collide, any
task can be rerun, and each feed-table is patched strictly newest date first:
a plain glob reader takes its schema from the oldest file, so an older file
must never gain `geometry` while a newer one lacks it. Progress lives in the bucket: every file written as
GeoParquet carries the object stamp (STAMP_KEY), counted by `status`.

    python -m dagster_pipeline.geoparquet_patch status  [--json] [--anonymous]
    python -m dagster_pipeline.geoparquet_patch dry-run [--table T] [--feed-url U] [--start-date D] [--shard i/n]
    python -m dagster_pipeline.geoparquet_patch patch   [--table T] [--feed-url U] [--start-date D] [--shard i/n]
"""

import argparse
import hashlib
import io
import json
import logging
import os
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import pyarrow as pa
import pyarrow.parquet as pq
from google.api_core.exceptions import NotFound, PreconditionFailed

from dagster_pipeline.defs.assets.compaction import encode_base64url
from dagster_pipeline.defs.assets.geoparquet import (
    GEO_METADATA_KEY,
    GEOMETRY_COLUMN,
    GEOMETRY_SPECS,
    SPATIAL_OBJECT_PATTERN,
    GeometryStats,
    GeoParquetCoverage,
    TableGeometryStats,
    feed_table_glob,
    geo_metadata_json,
    is_stamped,
    parquet_writer_kwargs,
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


DONE = "done"
STAMPED = "stamped"
PATCHED = "patched"
WOULD_STAMP = "would_stamp"
WOULD_PATCH = "would_patch"
CHANGED = "changed"
FAILED = "failed"
# Outcomes that stop a feed-table: its older dates are left untouched.
STOP_OUTCOMES = frozenset({CHANGED, FAILED})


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
    feed_tables: int = 0
    stopped: list[str] = field(default_factory=list)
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
            "feed_tables": self.feed_tables,
            "feed_tables_stopped": self.stopped,
            "geometry": self.geometry.as_metadata(),
        }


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

    def owns(self, key: str) -> bool:
        """Stable across processes and Python versions (unlike hash())."""
        digest = hashlib.sha256(key.encode()).digest()
        return int.from_bytes(digest[:8], "big") % self.count == self.index


def feed_table_key(table: str, base64url: str) -> str:
    """The shard key: one task owns every date of a feed-table, so it can
    patch them strictly newest first (§ Ordering in the spec)."""
    return f"{table}/{base64url}"


WHOLE = Shard(0, 1)


def _date_of(blob: _Blob) -> str:
    match = SPATIAL_OBJECT_PATTERN.match(blob.name)
    return match.group("date") if match else ""


def list_feed_tables(
    client: Any,
    bucket_name: str,
    table_name: str,
    feed_url: str | None = None,
    shard: Shard = WHOLE,
) -> dict[str, list[_Blob]]:
    """One listing of `{table}/date=`, grouped by feed (base64url) and kept
    to the feed-tables this shard owns; each group sorted NEWEST FIRST.
    Listings carry custom metadata, so the stamp check costs no request."""
    only = encode_base64url(feed_url) if feed_url else None
    groups: dict[str, list[_Blob]] = {}
    for blob in client.list_blobs(bucket_name, prefix=f"{table_name}/date="):
        match = SPATIAL_OBJECT_PATTERN.match(blob.name)
        if not match or match.group("table") != table_name:
            continue
        b64 = match.group("base64url")
        if only and b64 != only:
            continue
        if not shard.owns(feed_table_key(table_name, b64)):
            continue
        groups.setdefault(b64, []).append(blob)
    for blobs in groups.values():
        blobs.sort(key=_date_of, reverse=True)
    return dict(sorted(groups.items()))


def _list_one_feed_table(
    client: Any, bucket_name: str, table_name: str, base64url: str
) -> list[_Blob]:
    blobs = [
        b
        for b in client.list_blobs(
            bucket_name,
            prefix=f"{table_name}/date=",
            match_glob=feed_table_glob(table_name, base64url),
        )
        if (m := SPATIAL_OBJECT_PATTERN.match(b.name)) and m.group("base64url") == base64url
    ]
    return sorted(blobs, key=_date_of, reverse=True)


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
) -> str:
    """Patch one object, recording the outcome in `summary` and returning it:
    done, stamped, patched, would_stamp, would_patch, changed or failed."""
    summary.seen += 1
    # The stamp is the record: a stamped object is done, with no read.
    if is_stamped(listed.metadata):
        summary.skipped_done += 1
        return DONE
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
        return CHANGED
    except Exception as e:
        summary.failed += 1
        summary.failures.append(f"{listed.name}: unreadable footer: {e}")
        log(f"FAILED (footer): {listed.name}: {e}")
        return FAILED
    if is_geoparquet(footer):
        # Valid GeoParquet without the stamp (written by anything that did
        # not stamp it): stamp it in place, never rewrite it.
        if summary.dry_run:
            summary.would_stamp += 1
            return WOULD_STAMP
        try:
            _stamp_in_place(bucket, listed)
        except (PreconditionFailed, NotFound):
            summary.skipped_changed += 1
            log(f"changed underneath (generation moved), not stamped: {listed.name}")
            return CHANGED
        summary.stamped_only += 1
        log(f"stamped (already GeoParquet): {listed.name}")
        return STAMPED
    if summary.dry_run:
        summary.would_patch += 1
        summary.bytes_before += size
        return WOULD_PATCH

    try:
        data = pinned.download_as_bytes()
    except NotFound:
        summary.skipped_changed += 1
        log(f"changed underneath (gone before download): {listed.name}")
        return CHANGED
    try:
        patched = patch_parquet_bytes(data, table_name)
    except Exception as e:
        summary.failed += 1
        summary.failures.append(f"{listed.name}: {type(e).__name__}: {e}")
        log(f"FAILED verification, left untouched: {listed.name}: {e}")
        return FAILED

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
        return CHANGED
    summary.patched += 1
    summary.bytes_before += len(data)
    summary.bytes_after += len(patched.data)
    summary.geometry.add(table_name, patched.stats)
    log(f"patched {listed.name}: {len(data)} -> {len(patched.data)} bytes")
    return PATCHED


def _check_tables(tables: Iterable[str]) -> list[str]:
    names = list(tables)
    for table_name in names:
        if table_name not in GEOMETRY_SPECS:
            raise ValueError(f"{table_name} holds no location; tables: {PATCH_TABLES}")
    return names


def patch_feed_table(
    client: Any,
    bucket: Any,
    bucket_name: str,
    table_name: str,
    base64url: str,
    listing: list[_Blob],
    summary: PatchSummary,
    log: Callable[[str], None],
    start_date: str | None = None,
) -> None:
    """Patch one feed-table strictly NEWEST FIRST, one date at a time.

    Before each file the feed-table is listed again and the newest unstamped
    date is taken, so an older date is only ever patched once every newer
    date is stamped, even if compaction wrote an unstamped file meanwhile or
    a previous run stopped part-way. A file that fails or changed underneath
    stops the feed-table: nothing older is touched, so no plain glob reader
    ever sees an older file with `geometry` ahead of a newer one without.
    `start_date` is the oldest date to patch; there is no newest bound,
    because every newer date has to be patched first anyway."""
    summary.feed_tables += 1
    key = feed_table_key(table_name, base64url)
    for blob in listing:
        if is_stamped(blob.metadata):
            summary.seen += 1
            summary.skipped_done += 1

    def pending(blobs: list[_Blob]) -> list[_Blob]:
        return [
            b
            for b in blobs
            if not is_stamped(b.metadata) and (start_date is None or _date_of(b) >= start_date)
        ]

    if summary.dry_run:
        # Nothing changes, so one listing gives the order.
        for blob in pending(listing):
            outcome = patch_object(bucket, blob, table_name, summary, log)
            if outcome in STOP_OUTCOMES:
                summary.stopped.append(f"{key}: stopped at {_date_of(blob)} ({outcome})")
                return
        return

    attempted: set[tuple[str, int | None]] = set()
    current = listing
    while True:
        todo = pending(current)
        if not todo:
            return
        newest = todo[0]
        if (newest.name, newest.generation) in attempted:
            summary.stopped.append(f"{key}: no progress at {_date_of(newest)}")
            log(f"STOPPED {key}: {newest.name} still unstamped after an attempt")
            return
        attempted.add((newest.name, newest.generation))
        outcome = patch_object(bucket, newest, table_name, summary, log)
        if outcome in STOP_OUTCOMES:
            left = len(todo) - 1
            summary.stopped.append(
                f"{key}: stopped at {_date_of(newest)} ({outcome}); "
                f"{left} older unstamped date(s) left untouched"
            )
            log(f"STOPPED {key} at {_date_of(newest)} ({outcome}); {left} older left")
            return
        current = _list_one_feed_table(client, bucket_name, table_name, base64url)


def patch_bucket(
    client: Any,
    bucket_name: str,
    tables: Iterable[str] = PATCH_TABLES,
    start_date: str | None = None,
    feed_url: str | None = None,
    dry_run: bool = True,
    log: Callable[[str], None] = lambda _msg: None,
    shard: Shard = WHOLE,
) -> PatchSummary:
    """Patch every feed-table this shard owns, each newest date first.
    Restartable: stamped files are skipped from the listing alone. Never
    creates or deletes an object."""
    summary = PatchSummary(dry_run=dry_run)
    bucket = client.bucket(bucket_name)
    for table_name in _check_tables(tables):
        groups = list_feed_tables(client, bucket_name, table_name, feed_url, shard)
        for base64url, listing in groups.items():
            patch_feed_table(
                client,
                bucket,
                bucket_name,
                table_name,
                base64url,
                listing,
                summary,
                log,
                start_date,
            )
    return summary


def coverage_status(
    client: Any, bucket_name: str, tables: Iterable[str] = PATCH_TABLES
) -> GeoParquetCoverage:
    """Stamp coverage from one listing per table: total, stamped, remaining,
    oldest and newest unstamped dates. Read-only."""
    coverage = GeoParquetCoverage()
    for table_name in _check_tables(tables):
        for blob in client.list_blobs(bucket_name, prefix=f"{table_name}/date="):
            coverage.add_object(blob.name, blob.metadata)
    return coverage


def format_status(coverage: GeoParquetCoverage) -> str:
    """Human-readable status table. `unsafe` must always be 0."""
    header = (
        f"{'table':<18} {'total':>8} {'stamped':>8} {'remaining':>9} "
        f"{'feeds':>6} {'unsafe':>6}  oldest..newest unstamped"
    )
    lines = [header]
    for name, cov in coverage.by_table.items():
        span = f"{cov.oldest_unstamped}..{cov.newest_unstamped}" if cov.oldest_unstamped else "-"
        lines.append(
            f"{name:<18} {cov.total:>8} {cov.stamped:>8} {cov.remaining:>9} "
            f"{cov.feed_tables:>6} {cov.unsafe:>6}  {span}"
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
        if name == "status":
            cmd.add_argument("--anonymous", action="store_true", help="list without credentials")
            continue
        cmd.add_argument(
            "--start-date",
            help="oldest date to patch (YYYY-MM-DD); every newer date is patched first",
        )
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
