# Dagster deployment module instantiation

# Get project number for IAP service account
data "google_project" "current" {
  project_id = var.project_id
}

# Shared-pg switchover (2026-07): Dagster metadata now lives in the
# multi-tenant jarvus-shared-postgres instance (tenant: dagster_gtfsrt; see
# infra-ops projects/shared-postgres). The local dagster-postgres instance
# (PG14, EOL pressure) is retained for rollback until the cleanup PR.
data "google_secret_manager_secret_version" "shared_pg_password" {
  secret = "shared-pg-dagster_gtfsrt-password"
}

module "dagster" {
  # Extracted to the Terraform Registry (JarvusInnovations/terraform-google-dagster-cloud-run).
  # Explicit registry host: bare sources resolve against registry.opentofu.org for
  # tofu, where the module isn't listed yet.
  source  = "registry.terraform.io/JarvusInnovations/dagster-cloud-run/google"
  version = "0.3.1"

  project_id                = var.project_id
  region                    = var.region
  cloud_sql_connection_name = "jarvus-shared-postgres:us-east4:shared-pg"

  # External-database mode: the shared root provisions the isolated tenant
  # database + SQL-native user; the module only composes the URL.
  manage_database = false
  db_name         = "dagster_gtfsrt"
  db_user         = "dagster_gtfsrt_app"
  db_password     = data.google_secret_manager_secret_version.shared_pg_password.secret_data

  # Consumer-domain wiring: the module is generic, this project's buckets and
  # secrets are expressed as env + grants (see modules/dagster/variables.tf).
  extra_env = {
    GCS_BUCKET_RT_PROTOBUF = google_storage_bucket.protobuf.name
    GCS_BUCKET_RT_PARQUET  = google_storage_bucket.parquet.name
    AGENCIES_SECRET_ID     = var.agencies_secret_id
  }

  bucket_grants = {
    # Sensors (primary SA) discover feeds by listing; run workers read source
    # protobufs for compaction.
    rt-protobuf = {
      bucket          = google_storage_bucket.protobuf.name
      dagster_role    = "roles/storage.objectViewer"
      run_worker_role = "roles/storage.objectViewer"
    }
    # Run workers write compacted parquet output.
    rt-parquet = {
      bucket          = google_storage_bucket.parquet.name
      run_worker_role = "roles/storage.objectUser"
    }
  }

  secret_grants = {
    # agencies.yaml config, read by the feeds_metadata asset in run workers.
    agencies = {
      secret_id  = var.agencies_secret_id
      run_worker = true
    }
  }

  deployment_mode = var.dagster_deployment_mode

  webserver_image = var.dagster_webserver_image
  daemon_image    = var.dagster_daemon_image

  code_locations = {
    gtfsrt = {
      image             = var.dagster_code_server_image
      module_name       = "dagster_pipeline.definitions"
      port              = 3030
      run_worker_cpu    = "2"
      run_worker_memory = "4Gi"
    }
  }

  # The module's code server gets no startup CPU boost, and its startup probe
  # fails the deploy when the definitions take over 30s to import. Two CPUs are
  # what the boost would give a 1 CPU container. CPU is billed only while the
  # server starts or handles a request.
  code_server_resources = {
    cpu    = "2"
    memory = "1Gi"
  }

  # IAP configuration
  iap_allowed_domain = var.dagster_iap_allowed_domain
  project_number     = data.google_project.current.number
  custom_domain      = var.dagster_iap_allowed_domain != null ? var.dagster_domain : null

  labels = {
    project = "gtfs-rt-archiver"
  }

}
