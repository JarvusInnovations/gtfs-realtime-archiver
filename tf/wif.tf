# Workload Identity Federation for GitHub Actions
#
# Enables keyless authentication from GitHub Actions to GCP using OIDC tokens.
# This eliminates the need for service account keys in GitHub Secrets.

# Workload Identity Pool for GitHub Actions
resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github-actions"
  display_name              = "GitHub Actions"
  description               = "Identity pool for GitHub Actions OIDC authentication"
  project                   = var.project_id
}

# Workload Identity Provider for GitHub OIDC
resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-provider"
  display_name                       = "GitHub Provider"
  project                            = var.project_id

  attribute_mapping = {
    "google.subject"             = "assertion.sub"
    "attribute.actor"            = "assertion.actor"
    "attribute.repository"       = "assertion.repository"
    "attribute.repository_owner" = "assertion.repository_owner"
    "attribute.ref"              = "assertion.ref"
  }

  # Only allow tokens from our specific repository
  attribute_condition = "assertion.repository_owner == '${var.github_org}' && assertion.repository == '${var.github_org}/${var.github_repo}'"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

# Service account for GitHub Actions deployments
resource "google_service_account" "github_actions" {
  account_id   = "github-actions-deploy"
  display_name = "GitHub Actions Deployment Service Account"
  project      = var.project_id
}

# Allow GitHub Actions to impersonate the deployment service account
resource "google_service_account_iam_member" "github_actions_wif" {
  service_account_id = google_service_account.github_actions.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository/${var.github_org}/${var.github_repo}"
}

# Grant Cloud Run Admin to deploy services
resource "google_project_iam_member" "github_actions_run_admin" {
  project = var.project_id
  role    = "roles/run.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Grant ability to act as the archiver service account (required for Cloud Run deployments)
resource "google_service_account_iam_member" "github_actions_archiver_user" {
  service_account_id = google_service_account.archiver.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.github_actions.email}"
}

# Grant access to Terraform state bucket
resource "google_storage_bucket_iam_member" "github_actions_state" {
  bucket = "gtfs-archiver-tf-state"
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.github_actions.email}"
}

# Additional permissions for Terraform to manage infrastructure
# These are required for tofu plan/apply to read and modify resources

# Artifact Registry Admin - manage remote repository
resource "google_project_iam_member" "github_actions_ar_admin" {
  project = var.project_id
  role    = "roles/artifactregistry.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Storage Admin - manage GCS buckets
resource "google_project_iam_member" "github_actions_storage_admin" {
  project = var.project_id
  role    = "roles/storage.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Service Account Admin - manage service accounts
resource "google_project_iam_member" "github_actions_sa_admin" {
  project = var.project_id
  role    = "roles/iam.serviceAccountAdmin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Workload Identity Pool Admin - manage WIF pools
resource "google_project_iam_member" "github_actions_wif_admin" {
  project = var.project_id
  role    = "roles/iam.workloadIdentityPoolAdmin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Project IAM Admin - manage IAM bindings
resource "google_project_iam_member" "github_actions_iam_admin" {
  project = var.project_id
  role    = "roles/resourcemanager.projectIamAdmin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Secret Manager Admin - manage secrets and their IAM policies
resource "google_project_iam_member" "github_actions_secret_admin" {
  project = var.project_id
  role    = "roles/secretmanager.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Tag Admin - manage resource tags for IAM conditions
resource "google_project_iam_member" "github_actions_tag_admin" {
  project = var.project_id
  role    = "roles/resourcemanager.tagAdmin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# DNS Admin - manage DNS zones and records
resource "google_project_iam_member" "github_actions_dns_admin" {
  project = var.project_id
  role    = "roles/dns.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# BigQuery Admin - manage datasets and tables
resource "google_project_iam_member" "github_actions_bigquery_admin" {
  project = var.project_id
  role    = "roles/bigquery.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Cloud SQL Admin - manage Cloud SQL instances and databases
resource "google_project_iam_member" "github_actions_cloudsql_admin" {
  project = var.project_id
  role    = "roles/cloudsql.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# IAP Admin - manage Identity-Aware Proxy settings and IAM policies
resource "google_project_iam_member" "github_actions_iap_admin" {
  project = var.project_id
  role    = "roles/iap.admin"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Monitoring AlertPolicy Editor - manage alert policies
resource "google_project_iam_member" "github_actions_alert_policy_editor" {
  project = var.project_id
  role    = "roles/monitoring.alertPolicyEditor"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Monitoring NotificationChannel Editor - manage the optional email channel
resource "google_project_iam_member" "github_actions_notification_channel_editor" {
  count = local.create_alert_email_channel ? 1 : 0

  project = var.project_id
  role    = "roles/monitoring.notificationChannelEditor"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}

# Monitoring NotificationChannel Viewer - attach channels created outside OpenTofu
resource "google_project_iam_member" "github_actions_notification_channel_viewer" {
  count = length(var.alert_notification_channel_ids) > 0 ? 1 : 0

  project = var.project_id
  role    = "roles/monitoring.notificationChannelViewer"
  member  = "serviceAccount:${google_service_account.github_actions.email}"
}
