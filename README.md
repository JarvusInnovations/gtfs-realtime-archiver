# GTFS-RT Archiver

A lightweight, resilient service for archiving GTFS-Realtime feeds to Google Cloud Storage at configurable intervals.

## Overview

GTFS-RT Archiver is a single-container Python service designed to:

- Fetch hundreds of GTFS-Realtime feeds reliably and efficiently
- Archive raw protobuf responses to GCS with Hive-style partitioning
- Handle network failures, feed outages, and transient errors gracefully
- Provide comprehensive observability via Prometheus metrics and structured logging

**Key Features:**

- Async I/O for high concurrency (500+ feeds with <1GB memory)
- Per-feed configurable intervals (5-3600 seconds)
- Exponential backoff retry for transient failures
- Deterministic sharding for horizontal scaling
- Cloud Run and Kubernetes ready

## Architecture

```
┌─────────────────────────────────────────┐
│    GTFS-RT Archiver Container           │
├─────────────────────────────────────────┤
│  APScheduler (per-feed jobs)            │
│        ↓                                │
│  httpx.AsyncClient (fetch feeds)        │
│        ↓                                │
│  gcloud-aio-storage (upload to GCS)     │
│        ↓                                │
│  Prometheus metrics + Health endpoints  │
└─────────────────────────────────────────┘
           ↓
    GCS: protobuf.gtfsrt.io
    (Hive-partitioned protobuf archives)
           ↓
┌─────────────────────────────────────────┐
│    Dagster Pipeline                     │
├─────────────────────────────────────────┤
│  Daily compaction (2am UTC)             │
│        ↓                                │
│  Parse protobuf → PyArrow tables        │
│        ↓                                │
│  Write Parquet (zstd compression)       │
└─────────────────────────────────────────┘
           ↓
    GCS: parquet.gtfsrt.io
    (Hive-partitioned parquet files)
```

See [specs/](specs/README.md) for the normative architecture and behavior
specifications, and [DESIGN.md](DESIGN.md) for background and rationale.

### Storage Layout

**Protobuf Archives** (raw snapshots):

```
gs://protobuf.gtfsrt.io/
└── {feed_type}/
    └── date={YYYY-MM-DD}/
        └── hour={YYYY-MM-DDTHH:00:00Z}/
            └── base64url={encoded-url}/
                ├── {timestamp}.pb    # Raw protobuf
                └── {timestamp}.meta  # Metadata JSON
```

**Parquet Files** (compacted daily):

```
gs://parquet.gtfsrt.io/
└── {feed_type}/
    └── date={YYYY-MM-DD}/
        └── base64url={encoded-url}/
            └── data.parquet         # All records for the day
```

The `base64url` partition uniquely identifies each feed by its URL. Parquet files are compacted daily for efficient analytics queries.

**GeoParquet**: `vehicle_positions`, `stops` and `shapes` files are
[GeoParquet 1.1](https://geoparquet.org). Their last column, `geometry`, is a
WKB Point (from longitude/latitude) or LineString (from `encoded_polyline`),
NULL when the coordinates are missing or out of range; the scalar columns are
unchanged. DuckDB 1.5+ reads it as `GEOMETRY` with no setup:

```sql
LOAD spatial;  -- only for the ST_ functions
SELECT vehicle_id, ST_X(geometry) AS lon, ST_Y(geometry) AS lat
FROM read_parquet('http://parquet.gtfsrt.io/vehicle_positions/date=2026-12-23/base64url=<feed>/data.parquet');
```

GeoPandas (`geopandas.read_parquet`) and QGIS/GDAL open the files as spatial
data too. In BigQuery the column is `BYTES`; `ST_GEOGFROMWKB(geometry)` gives a
`GEOGRAPHY`. Every file has the column, including the ones written before
GeoParquet was introduced, which a one-off backfill converted. In the schedule
area, each version's `stops.parquet` and `shapes.parquet` are GeoParquet too:
a Point per row from `stop_lon`/`stop_lat` or `shape_pt_lon`/`shape_pt_lat` (a
`shapes.txt` row is one point of a shape).
See [specs/behaviors/geoparquet.md](specs/behaviors/geoparquet.md).

## Developer Quickstart

### Prerequisites

- [asdf](https://asdf-vm.com/) for version management
- Python 3.12+
- [uv](https://github.com/astral-sh/uv) for dependency management

### Setup

```bash
# Install tools via asdf
asdf plugin add python
asdf plugin add uv
asdf install

# Install dependencies
uv sync --dev

# Copy example configuration
cp agencies.example.yaml agencies.yaml
# Edit agencies.yaml with your agency/feed URLs

# Set required environment variables
export GCS_BUCKET_RT_PROTOBUF=my-test-bucket
```

### Development Commands

```bash
# Run locally
uv run python -m gtfs_rt_archiver

# Run tests
uv run pytest tests/ -v

# Type check
uv run mypy src/

# Lint and format
uv run ruff check src/ tests/
uv run ruff format src/ tests/

# Build container
docker build -t gtfs-rt-archiver .

# Run container locally (requires GCS credentials)
docker run \
  -v ~/.config/gcloud:/root/.config/gcloud:ro \
  -e GOOGLE_APPLICATION_CREDENTIALS=/root/.config/gcloud/application_default_credentials.json \
  -e GCS_BUCKET_RT_PROTOBUF=my-bucket \
  -p 8080:8080 \
  gtfs-rt-archiver
```

### Local Development with Docker Compose

For local development without GCS credentials, use Docker Compose with a fake GCS server:

```bash
# Copy example configuration
cp agencies.example.yaml agencies.yaml
cp .env.example .env
sed -i "s|DAGSTER_HOME=/path/to/gtfs-realtime-archiver/.dagster_home|DAGSTER_HOME=$(pwd)/.dagster_home|" .env

# Start services (fake-gcs + archiver)
docker compose up --build

# In another terminal, verify feeds are being archived
ls -la data/rt-protobuf/
curl -s http://localhost:8080/health | jq

# Start Dagster UI for pipeline development
uv run dg dev
# Open http://localhost:3000
```

The `data/` directory maps to fake GCS buckets:

```
data/
├── protobuf.gtfsrt.io/                    # Raw protobuf archives
│   └── vehicle_positions/
│       └── date=2026-01-02/
│           └── hour=2026-01-02T03:00:00Z/
│               └── base64url=.../
└── parquet.gtfsrt.io/                     # Compacted parquet (after Dagster run)
    └── vehicle_positions/
        └── date=2026-01-02/
            └── base64url=.../
                └── data.parquet
```

## Configuration

### Environment Variables

| Variable | Required | Default | Description |
| ---------- | ---------- | --------- | ------------- |
| `GCS_BUCKET_RT_PROTOBUF` | Yes | - | GCS bucket for raw protobuf archives |
| `GCS_BUCKET_RT_PARQUET` | Dagster | - | GCS bucket for compacted parquet files |
| `GCP_PROJECT_ID` | If auth used | - | GCP project ID for Secret Manager |
| `CONFIG_PATH` | No | `./agencies.yaml` | Path to agencies configuration file |
| `MAX_CONCURRENT` | No | `100` | Maximum concurrent fetches |
| `HEALTH_PORT` | No | `8080` | Port for health/metrics server |
| `LOG_LEVEL` | No | `INFO` | Logging level (DEBUG, INFO, WARNING, ERROR) |
| `LOG_FORMAT` | No | `json` | Log format (json or text) |
| `SHARD_INDEX` | No | `0` | Shard index for multi-instance deployments |
| `TOTAL_SHARDS` | No | `1` | Total number of shards |
| `DAGSTER_HOME` | Dagster | - | Dagster home directory (absolute path) |
| `STORAGE_EMULATOR_HOST` | Local dev | - | Fake GCS server URL for local development |

### Agency Configuration (`agencies.yaml`)

```yaml
defaults:
  interval_seconds: 20      # Fetch every 20 seconds
  timeout_seconds: 30       # HTTP timeout
  retry:
    max_attempts: 3
    backoff_base: 1.0
    backoff_max: 10.0

feeds:
  - id: septa-vehicles
    name: SEPTA Vehicle Positions
    url: https://www3.septa.org/gtfsrt/septa-pa-us/Vehicle/rtVehiclePosition.pb
    feed_type: vehicle_positions  # vehicle_positions | trip_updates | service_alerts
    agency: septa
    interval_seconds: 15          # Override default

  # Feed with header authentication (via GCP Secret Manager)
  - id: mta-vehicles
    name: MTA Vehicles
    url: https://api.mta.info/feeds
    feed_type: vehicle_positions
    agency: mta
    auth:
      type: header              # Auth via HTTP header
      secret_name: mta-api-key  # Secret name in GCP Secret Manager
      key: x-api-key            # Header name
      # value field is optional - when omitted, uses entire secret directly

  # Feed with query parameter authentication
  - id: bart-trips
    name: BART Trip Updates
    url: https://api.bart.gov/gtfsrt/tripupdate.aspx
    feed_type: trip_updates
    agency: bart
    auth:
      type: query               # Auth via query parameter
      secret_name: bart-api-key
      key: key                  # Query parameter name

  # Advanced: Feed with templated authentication (e.g., Bearer token)
  - id: github-feed
    name: GitHub GTFS Feed
    url: https://api.github.com/repos/example/gtfs
    feed_type: vehicle_positions
    agency: github
    auth:
      type: header
      secret_name: github-token
      key: Authorization
      value: "Bearer ${SECRET}"  # Template to prefix secret with "Bearer "
```

### Feed Authentication

Feeds can authenticate via HTTP headers or query parameters using secrets stored in GCP Secret Manager.

**Configuration:**

- `type`: `header` or `query` - authentication method
- `secret_name`: name of the secret in GCP Secret Manager
- `key`: header name or query parameter name
- `value`: (optional) template string with `${SECRET}` placeholder
  - When omitted: uses the entire secret value directly
  - When provided: replaces `${SECRET}` with the secret value (e.g., `"Bearer ${SECRET}"`)

**Creating secrets:**

```bash
# Create the secret
gcloud secrets create mta-api-key --replication-policy=automatic

# Add the secret value
echo -n "your-api-key" | gcloud secrets versions add mta-api-key --data-file=-

# Tag the secret for IAM access (if using Terraform-managed tags)
gcloud resource-manager tags bindings create \
  --tag-value=${PROJECT_ID}/type/feed-key \
  --parent=//secretmanager.googleapis.com/projects/${PROJECT_ID}/secrets/mta-api-key \
  --location=global
```

### API Endpoints

- **GET /health** - Health check with scheduler status
- **GET /ready** - Kubernetes readiness probe
- **GET /metrics** - Prometheus metrics

### Prometheus Metrics

Key metrics exposed on `/metrics`:

- `gtfs_rt_fetch_total` - Total fetch attempts by feed
- `gtfs_rt_fetch_success_total` - Successful fetches
- `gtfs_rt_fetch_errors_total{error_type}` - Failed fetches by error type
- `gtfs_rt_fetch_duration_seconds` - Fetch latency histogram
- `gtfs_rt_upload_errors_total{error_type}` - Upload failures by error type
- `gtfs_rt_active_feeds` - Number of feeds being processed

All metrics include `feed_id`, `feed_type`, and `agency` labels.

## Dagster Pipeline

The Dagster pipeline compacts raw protobuf archives into daily Parquet files for efficient analytics.

### Assets

| Asset | Description |
| ------- | ------------- |
| `vehicle_positions_parquet` | Vehicle position records for a day |
| `trip_updates_parquet` | Trip update records (denormalized by stop_time_update) |
| `service_alerts_parquet` | Service alert records (denormalized by informed_entity) |
| `trip_modifications_parquet` | TripModifications (detour) entities, one row per entity |
| `shapes_parquet` | Shape (detour geometry) entities, one row per entity |
| `stops_parquet` | Ad-hoc/replacement Stop entities, one row per entity |

The last three ride the trip_updates parse: some agencies publish
TripModifications/Shape/Stop entities inside their trip_updates feed URLs,
so one `@multi_asset` extracts all four tables from a single pass over the
raw files (materializing any of the four materializes all four).

### Schedule

Assets are materialized daily at 2am UTC, processing the previous day's data.

### Commands

```bash
# Start Dagster UI
uv run dg dev

# List all definitions
uv run dg list defs

# Validate definitions load correctly
uv run dg check defs

# Manually materialize an asset for a specific date and feed
uv run dg launch --assets vehicle_positions_parquet --partition "2026-01-01|gtfs.example.com/feed"
```

Partition keys are `date|feed`, where `feed` is the scheme-stripped feed URL (`~` prefix for `http`); the feed dimension is dynamic, so the key must already be registered.

### GeoParquet status

Every GeoParquet object carries the custom metadata `geoparquet: 1.1.0`, set
in the same upload as the file. Count it per table any time, read-only:

```bash
uv run python -m dagster_pipeline.geoparquet_status --bucket parquet.gtfsrt.io --anonymous [--json]
```

The `geoparquet_complete` asset check on `bucket_inventory` counts the same
thing daily and goes red if any spatial file lacks the stamp.

### Environment

Required for Dagster:

- `DAGSTER_HOME`: Absolute path to Dagster home directory
- `GCS_BUCKET_RT_PROTOBUF`: Source bucket with protobuf archives
- `GCS_BUCKET_RT_PARQUET`: Target bucket for parquet output

### Deployment topology

The Cloud Run deployment supports two topologies via the `dagster_deployment_mode`
Terraform variable: `split` (default — webserver, daemon, and code server as
separate Cloud Run resources) and `consolidated` (all three as containers in one
always-on instance, for the lowest cost floor with a single code location). See
"Deployment Topologies" in `.claude/CLAUDE.md` for constraints and cost
break-even details.

## Public bucket usage

`parquet.gtfsrt.io` is served straight from a public Cloud Storage bucket.
Two things in `tf/` show how it is used. Neither limits a download, and Google
Cloud has no hard spending cap. A CDN, rate limiting, requester-pays access or
an automatic cutoff would be stronger options for future work.

**Usage logs** (`tf/storage.tf`): Cloud Storage writes a CSV row for every
request, anonymous ones included, to the private bucket
`gs://gtfs-archiver-usage-logs`. Each row has the time, requester IP, user
agent, host, object, status and bytes sent. Logs usually arrive 15 minutes
after the end of each hour, but can be hours late, and Google does not guarantee
that they are complete. Because they hold IP addresses, they are deleted after
90 days (`usage_logs_retention_days`). Keep local copies no longer than you need
them.

**Download alert** (`tf/monitoring.tf`): a Cloud Monitoring alert opens when the
bucket sends more than 500 GiB in a rolling 24 hours, about a quarter of the
archive in December 2026. Change it with `download_alert_threshold_gib` and
`download_alert_window_hours`. The count includes the project's own reads, such
as pipeline jobs and BigQuery queries.

The alert notifies nobody until a channel is set. Either variable works:

- `alert_notification_channel_ids`: existing Cloud Monitoring channels.
- `alert_email_address`: creates an email channel. Never commit an address.

Releases set `alert_notification_channel_ids` from the GitHub Actions variable
`ALERT_NOTIFICATION_CHANNEL_IDS`, a JSON list. A channel set only in a local
apply is removed by the next release. `alert_email_address` is not passed by
releases.

To send the alert to Slack:

1. In the Google Cloud console, open Monitoring > Alerting > Edit notification
   channels, and add a Slack channel. This needs a Slack workspace owner or
   admin, who signs in to Slack and clicks Allow. For a private Slack channel,
   then send `/invite @Google Cloud Monitoring` in it.
2. Click "Send test notification" and check that the message arrives. Save.
3. Copy the channel's name:

   ```bash
   gcloud beta monitoring channels list --project=gtfs-archiver \
     --filter='type="slack"' --format='value(name)'
   ```

4. Set the variable, then publish a release:

   ```bash
   gh variable set ALERT_NOTIFICATION_CHANNEL_IDS \
     --body '["projects/gtfs-archiver/notificationChannels/ID"]'
   ```

Google keeps the Slack token, so there is no secret to store here. Slack shares
one delivery service with several other channel types, so Google recommends
adding an email or Pub/Sub channel as a backup.

### Who downloaded how much

With read access to the log bucket, copy the days you need (the date in a log's
name is UTC) and total them with [DuckDB](https://duckdb.org):

```bash
mkdir -p usage-logs
gcloud storage cp "gs://gtfs-archiver-usage-logs/parquet.gtfsrt.io_usage_2026_12_*" usage-logs/
```

```sql
SELECT
  c_ip,
  cs_user_agent,
  count(*) AS requests,
  round(sum(sc_bytes) / 1024 ** 3, 2) AS gib_sent,
  to_timestamp(min(time_micros) / 1e6) AS first_seen,
  to_timestamp(max(time_micros) / 1e6) AS last_seen
FROM (
  -- Google may deliver a row twice
  SELECT DISTINCT ON (s_request_id) *
  FROM read_csv('usage-logs/*_usage_*', header = true, union_by_name = true,
                types = {'time_micros': 'BIGINT', 'sc_bytes': 'BIGINT'})
)
WHERE to_timestamp(time_micros / 1e6) >= now() - INTERVAL 7 DAY
GROUP BY ALL
ORDER BY gib_sent DESC
LIMIT 20;
```

Group by `cs_object` instead to see what was downloaded. Google documents
[every field, and how to load the logs into BigQuery](https://cloud.google.com/storage/docs/access-logs).

## Dashboards

`dashboards/` holds temporary local analysis dashboards. Currently:

- **`proto-parquet-reconciliation/`** — an [Evidence](https://evidence.dev)
  dashboard validating the protobuf → parquet compaction pipeline (raw `.pb`
  counts vs parquet row counts, missing partitions, dropped-file classification).
  See its [README](dashboards/proto-parquet-reconciliation/README.md) for the
  two-command extract-and-serve flow. Requires ADC with read access to the raw
  protobuf bucket.

## License

AGPL-3.0
