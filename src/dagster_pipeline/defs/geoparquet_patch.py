"""One-off, restartable GeoParquet patch of existing parquet files.

specs/behaviors/geoparquet.md § Bringing history up. Each vehicle_positions,
stops and shapes file is rewritten FROM ITSELF: read it, append `geometry`
computed from its own columns, add the `geo` key, verify every pre-existing
column is unchanged, and replace the object only if its generation is still
the one that was read. Run by an operator (Dagster launchpad or
`dg launch --job geoparquet_patch_job`), never on a schedule. Dry run is
the default. Progress lives in the bucket: every file written as GeoParquet
carries the object stamp (STAMP_KEY), and `status` mode / the CLI below
count it from one listing per table (CLI: dagster_pipeline.geoparquet_status).
"""

import io
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

import dagster as dg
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
    parquet_writer_kwargs,
    stamp_metadata,
    with_geometry,
)
from dagster_pipeline.defs.resources import GCSResource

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


def list_patch_targets(
    client: Any,
    bucket_name: str,
    table_name: str,
    start_date: str | None = None,
    end_date: str | None = None,
    feed_url: str | None = None,
) -> Iterator[_Blob]:
    """`{table}/date=*/base64url=*/data.parquet` objects, optionally limited
    to a date range (inclusive) and one feed. Listings carry each object's
    custom metadata, so the stamp check costs no extra request."""
    feed_segment = f"base64url={encode_base64url(feed_url)}/" if feed_url else None
    if start_date or end_date:
        if not (start_date and end_date):
            raise ValueError("start_date and end_date must be given together")
        prefixes: Iterable[str] = (
            f"{table_name}/date={d}/{feed_segment or ''}" for d in _dates(start_date, end_date)
        )
    else:
        prefixes = (f"{table_name}/date=",)
    for prefix in prefixes:
        for blob in client.list_blobs(bucket_name, prefix=prefix):
            if not blob.name.endswith("/data.parquet"):
                continue
            if feed_segment and f"/{feed_segment}" not in blob.name:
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
) -> PatchSummary:
    """Patch every matching file, one object at a time. Restartable: stamped
    files are skipped from the listing alone. Never creates or deletes an
    object."""
    summary = PatchSummary(dry_run=dry_run)
    bucket = client.bucket(bucket_name)
    for table_name in _check_tables(tables):
        for listed in list_patch_targets(
            client, bucket_name, table_name, start_date, end_date, feed_url
        ):
            patch_object(bucket, listed, table_name, summary, log)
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
    """Human-readable status table."""
    header = f"{'table':<18} {'total':>8} {'stamped':>8} {'remaining':>9}  oldest..newest unstamped"
    lines = [header]
    for name, cov in coverage.by_table.items():
        span = f"{cov.oldest_unstamped}..{cov.newest_unstamped}" if cov.oldest_unstamped else "-"
        lines.append(f"{name:<18} {cov.total:>8} {cov.stamped:>8} {cov.remaining:>9}  {span}")
    return "\n".join(lines)


class GeoParquetPatchConfig(dg.Config):
    """Run config for geoparquet_patch_job."""

    # dry_run: count only. patch: rewrite and stamp. status: stamp coverage
    # from one listing per table, nothing read or written.
    mode: str = "dry_run"
    tables: list[str] = list(PATCH_TABLES)
    start_date: str | None = None  # inclusive, YYYY-MM-DD; with end_date
    end_date: str | None = None
    feed_url: str | None = None


@dg.op(description="Patch existing parquet files to GeoParquet in place (dry run by default)")
def geoparquet_patch(
    context: dg.OpExecutionContext, config: GeoParquetPatchConfig, gcs: GCSResource
) -> dict[str, Any]:
    if config.mode not in MODES:
        raise dg.Failure(f"mode must be one of {MODES}, not {config.mode!r}")
    client = gcs.get_client()
    if config.mode == "status":
        coverage = coverage_status(client, gcs.parquet_bucket, config.tables)
        context.log.info("\n" + format_status(coverage))
        status = coverage.as_dict()
        context.add_output_metadata(
            {
                "coverage": dg.MetadataValue.json(status),
                "remaining": coverage.remaining,
                "oldest_unstamped_date": coverage.oldest_unstamped or "",
            }
        )
        return status
    summary = patch_bucket(
        client,
        gcs.parquet_bucket,
        tables=config.tables,
        start_date=config.start_date,
        end_date=config.end_date,
        feed_url=config.feed_url,
        dry_run=config.mode == "dry_run",
        log=context.log.info,
    )
    result = summary.as_metadata()
    context.add_output_metadata(
        {
            k: dg.MetadataValue.json(v) if isinstance(v, dict | list) else v
            for k, v in result.items()
        }
    )
    if summary.failed:
        context.log.warning(f"{summary.failed} file(s) failed and were left untouched")
    return result


@dg.job(
    description=(
        "One-off operator job: bring existing vehicle_positions/stops/shapes "
        "parquet files up to GeoParquet (specs/behaviors/geoparquet.md). "
        "mode: dry_run (default) | patch | status."
    )
)
def geoparquet_patch_job() -> None:
    geoparquet_patch()
