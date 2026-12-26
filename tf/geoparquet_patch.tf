# One-off GeoParquet history patch (specs/behaviors/geoparquet.md).
#
# A Cloud Run job, not a Dagster job, so the patch never fills Dagster's run
# history. Each execution runs many tasks; every task takes the objects whose
# stable name hash falls in its shard (CLOUD_RUN_TASK_INDEX of
# CLOUD_RUN_TASK_COUNT), so tasks never collide and any task can be rerun.
# Each task works newest date first, so the oldest files change last.
# Release and deploy compaction first, then run the patch.
# No schedule: an operator executes it, overriding --args. The default args
# are a dry run, so an execution without overrides writes nothing.
#
#   gcloud run jobs execute geoparquet-patch --region us-central1 \
#     --tasks 32 --args patch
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

# Let the GitHub Actions deployer create and update the job as this service
# account, the same grant the Dagster service accounts get in dagster_iam.tf.
# Without it the job's creation is refused (iam.serviceaccounts.actAs).
resource "google_service_account_iam_member" "github_actions_can_use_geoparquet_patch" {
  service_account_id = google_service_account.geoparquet_patch.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.github_actions.email}"
}

resource "google_cloud_run_v2_job" "geoparquet_patch" {
  name                = "geoparquet-patch"
  location            = var.region # us-central1, where the parquet bucket lives
  project             = var.project_id
  deletion_protection = false

  template {
    # Defaults for an execution; override per run with
    # `gcloud run jobs execute --tasks N --args ...`
    task_count  = 32
    parallelism = 32

    template {
      service_account = google_service_account.geoparquet_patch.email
      # Restartable: a retried task skips every file it already stamped.
      max_retries = 1
      # ~48 single-core hours over 32 tasks is ~1.5 hours each (measured
      # ~0.55 s/MB incl. verification); 4 hours leaves room for hash
      # imbalance. A retry resumes from the stamps.
      timeout = "14400s"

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

  depends_on = [google_service_account_iam_member.github_actions_can_use_geoparquet_patch]
}
