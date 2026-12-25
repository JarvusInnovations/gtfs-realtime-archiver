# One-off GeoParquet history patch (specs/behaviors/geoparquet.md).
#
# A Cloud Run job, not a Dagster job, so the patch never fills Dagster's run
# history. Each execution runs many tasks; every task owns whole feed-tables
# (stable hash of table + base64url modulo CLOUD_RUN_TASK_COUNT), so tasks
# never collide, any task can be rerun, and each feed-table is patched
# strictly newest date first (plain glob readers take the oldest file's
# schema). Parallelism is bounded by feed count (22 vehicle_positions feeds,
# 29 feed-tables in all as of 2026-12-25).
# No schedule: an operator executes it, overriding --args. The default args
# are a dry run, so an execution without overrides writes nothing.
#
#   gcloud run jobs execute geoparquet-patch --region us-central1 \
#     --tasks 16 --args patch
#
# Progress is the `geoparquet` stamp on each object, read with
# `python -m dagster_pipeline.geoparquet_patch status`.

resource "google_service_account" "geoparquet_patch" {
  account_id   = "geoparquet-patch"
  display_name = "GeoParquet history patch job"
  project      = var.project_id
}

# Read, overwrite (create + delete under a generation precondition) and
# metadata-patch objects in the parquet bucket only. No project-wide role.
resource "google_storage_bucket_iam_member" "geoparquet_patch_parquet" {
  bucket = google_storage_bucket.parquet.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.geoparquet_patch.email}"
}

# Pull the code-server image through the GHCR remote repository
resource "google_artifact_registry_repository_iam_member" "geoparquet_patch_reader" {
  repository = google_artifact_registry_repository.ghcr.name
  location   = google_artifact_registry_repository.ghcr.location
  project    = var.project_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.geoparquet_patch.email}"
}

resource "google_cloud_run_v2_job" "geoparquet_patch" {
  name                = "geoparquet-patch"
  location            = var.region # us-central1, where the parquet bucket lives
  project             = var.project_id
  deletion_protection = false

  template {
    # Defaults for an execution; override per run with
    # `gcloud run jobs execute --tasks N --args ...`
    task_count  = 16
    parallelism = 16

    template {
      service_account = google_service_account.geoparquet_patch.email
      # Restartable: a retried task skips every file it already stamped.
      max_retries = 1
      # One task patches a whole feed-table sequentially: the largest feed
      # (57 GB, 299 files) is ~9 hours at the measured ~0.55 s/MB, and two
      # large feeds can hash to the same task. A retry resumes from the stamps.
      timeout = "86400s"

      containers {
        # The Dagster code-server image already carries dagster_pipeline;
        # the command bypasses Dagster entirely.
        image   = var.dagster_code_server_image
        command = ["python", "-m", "dagster_pipeline.geoparquet_patch"]
        args    = ["dry-run"]

        resources {
          limits = {
            cpu    = "1"
            memory = "4Gi" # one file in memory at a time; 1.1 GB peak measured on a 223 MB file
          }
        }

        env {
          name  = "GCS_BUCKET_RT_PARQUET"
          value = google_storage_bucket.parquet.name
        }
      }
    }
  }

  labels = {
    project = "gtfs-rt-archiver"
  }

  depends_on = [
    google_storage_bucket_iam_member.geoparquet_patch_parquet,
    google_artifact_registry_repository_iam_member.geoparquet_patch_reader,
  ]
}
