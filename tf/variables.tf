variable "project_id" {
  description = "GCP project ID"
  type        = string
}

variable "region" {
  description = "GCP region for resources"
  type        = string
  default     = "us-central1"
}

variable "container_image" {
  description = "Container image URL for the archiver (via Artifact Registry remote repo)"
  type        = string
  # Note: GHCR normalizes repository names to lowercase
  default = "us-central1-docker.pkg.dev/gtfs-archiver/ghcr-remote/jarvusinnovations/gtfs-realtime-archiver:latest"
}

variable "service_name" {
  description = "Name of the Cloud Run service"
  type        = string
  default     = "gtfs-rt-archiver"
}

variable "protobuf_bucket_name" {
  description = "Name of the GCS bucket for raw protobuf archives"
  type        = string
  default     = "protobuf.gtfsrt.io"
}

variable "parquet_bucket_name" {
  description = "Name of the GCS bucket for compacted parquet files"
  type        = string
  default     = "parquet.gtfsrt.io"
}

variable "bucket_location" {
  description = "Location of the GCS buckets"
  type        = string
  default     = "us-central1"
}

variable "max_concurrent" {
  description = "Maximum concurrent feed fetches"
  type        = number
  default     = 100
}

variable "cpu" {
  description = "CPU allocation for Cloud Run service"
  type        = string
  default     = "1"
}

variable "memory" {
  description = "Memory allocation for Cloud Run service"
  type        = string
  default     = "512Mi"
}

variable "min_instances" {
  description = "Minimum number of instances (0 for scale to zero)"
  type        = number
  default     = 1
}

variable "max_instances" {
  description = "Maximum number of instances"
  type        = number
  default     = 1
}

variable "log_level" {
  description = "Logging level (DEBUG, INFO, WARNING, ERROR)"
  type        = string
  default     = "INFO"
}

variable "github_org" {
  description = "GitHub organization for Workload Identity Federation"
  type        = string
  default     = "JarvusInnovations"
}

variable "github_repo" {
  description = "GitHub repository for Workload Identity Federation"
  type        = string
  default     = "gtfs-realtime-archiver"
}

variable "agencies_secret_id" {
  description = "Secret Manager secret ID containing agencies.yaml configuration"
  type        = string
  default     = "agencies-config"
}

variable "dns_zone_name" {
  description = "Name of the externally-managed Cloud DNS zone for gtfsrt.io"
  type        = string
  default     = "gtfsrt-io"
}

# Cloud SQL configuration
variable "cloudsql_tier" {
  description = "Cloud SQL machine tier (e.g., db-f1-micro, db-g1-small, db-custom-1-3840)"
  type        = string
  default     = "db-f1-micro"
}

# Dagster container images
variable "dagster_webserver_image" {
  description = "Container image URL for Dagster webserver"
  type        = string
  default     = "us-central1-docker.pkg.dev/gtfs-archiver/ghcr-remote/jarvusinnovations/gtfs-realtime-archiver/dagster-webserver:latest"
}

variable "dagster_daemon_image" {
  description = "Container image URL for Dagster daemon"
  type        = string
  default     = "us-central1-docker.pkg.dev/gtfs-archiver/ghcr-remote/jarvusinnovations/gtfs-realtime-archiver/dagster-daemon:latest"
}

variable "dagster_code_server_image" {
  description = "Container image URL for Dagster code server"
  type        = string
  default     = "us-central1-docker.pkg.dev/gtfs-archiver/ghcr-remote/jarvusinnovations/gtfs-realtime-archiver/dagster-code-server:latest"
}

# Dagster deployment topology
variable "dagster_deployment_mode" {
  description = "Dagster topology: \"split\" (default, each component its own resource) or \"consolidated\" (webserver + daemon + code server in one always-on instance; lowest cost floor, single code location)."
  type        = string
  default     = "split"

  validation {
    condition     = contains(["split", "consolidated"], var.dagster_deployment_mode)
    error_message = "dagster_deployment_mode must be either \"split\" or \"consolidated\"."
  }
}

# Dagster IAP configuration
variable "dagster_iap_allowed_domain" {
  description = "Google Workspace domain allowed to access Dagster via IAP (e.g., 'example.com'). Set to null to disable IAP."
  type        = string
  default     = null
}

variable "dagster_domain" {
  description = "Custom domain for Dagster webserver"
  type        = string
  default     = "dagster.gtfsrt.io"
}

variable "archiver_domain" {
  description = "Custom domain for the archiver Cloud Run service"
  type        = string
  default     = "archiver.gtfsrt.io"
}

# Public bucket usage logs and download alert
variable "usage_logs_bucket_name" {
  description = "Name of the private GCS bucket that receives the parquet bucket's usage logs"
  type        = string
  default     = "gtfs-archiver-usage-logs"
}

variable "usage_logs_retention_days" {
  description = "Days to keep usage logs, which hold requester IP addresses, before deleting them"
  type        = number
  default     = 90

  validation {
    condition     = var.usage_logs_retention_days >= 1 && floor(var.usage_logs_retention_days) == var.usage_logs_retention_days
    error_message = "usage_logs_retention_days must be a whole number of at least 1."
  }
}

variable "download_alert_threshold_gib" {
  description = "Alert when the parquet bucket sends more than this many GiB within the window. The default is about a quarter of the archive's size in December 2026; raise it as the archive or its normal use grows."
  type        = number
  default     = 500

  validation {
    condition     = var.download_alert_threshold_gib > 0
    error_message = "download_alert_threshold_gib must be greater than 0."
  }
}

variable "download_alert_window_hours" {
  description = "Rolling window for the download alert, in hours. Cloud Monitoring allows at most 25."
  type        = number
  default     = 24

  validation {
    condition     = var.download_alert_window_hours >= 1 && var.download_alert_window_hours <= 25 && floor(var.download_alert_window_hours) == var.download_alert_window_hours
    error_message = "download_alert_window_hours must be a whole number from 1 to 25."
  }
}

variable "alert_notification_channel_ids" {
  description = "Existing Cloud Monitoring notification channels to notify, as projects/PROJECT/notificationChannels/ID"
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for id in var.alert_notification_channel_ids : can(regex("^projects/[^/]+/notificationChannels/[0-9]+$", id))])
    error_message = "Each alert_notification_channel_ids entry must look like projects/PROJECT/notificationChannels/ID."
  }
}

variable "alert_email_address" {
  description = "Email address to notify. Creates an email notification channel when set."
  type        = string
  default     = null
  sensitive   = true
}
