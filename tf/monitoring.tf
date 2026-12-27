# Alert on unusually high download volume from the public parquet bucket.
# It only notifies; nothing here limits or blocks downloads.

locals {
  # Whether an address is set is not sensitive, only the address is
  create_alert_email_channel = nonsensitive(var.alert_email_address != null && var.alert_email_address != "")
}

resource "google_monitoring_notification_channel" "email" {
  count = local.create_alert_email_channel ? 1 : 0

  project      = var.project_id
  display_name = "GTFS-RT Archiver alerts"
  type         = "email"

  labels = {
    email_address = var.alert_email_address
  }

  depends_on = [google_project_iam_member.github_actions_notification_channel_editor]
}

resource "google_monitoring_alert_policy" "parquet_download_volume" {
  project      = var.project_id
  display_name = "High download volume from ${var.parquet_bucket_name}"
  combiner     = "OR"
  severity     = "WARNING"

  conditions {
    display_name = "More than ${var.download_alert_threshold_gib} GiB sent in ${var.download_alert_window_hours}h"

    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"gcs_bucket\"",
        "resource.labels.bucket_name = \"${google_storage_bucket.parquet.name}\"",
        "metric.type = \"storage.googleapis.com/network/sent_bytes_count\"",
      ])

      # Total bytes over the rolling window, summed over the metric's
      # per-method, per-response-code series
      aggregations {
        alignment_period     = "${var.download_alert_window_hours * 3600}s"
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["resource.label.bucket_name"]
      }

      comparison      = "COMPARISON_GT"
      threshold_value = var.download_alert_threshold_gib * 1024 * 1024 * 1024
      duration        = "0s"
    }
  }

  notification_channels = concat(
    var.alert_notification_channel_ids,
    google_monitoring_notification_channel.email[*].id,
  )

  documentation {
    mime_type = "text/markdown"
    content   = <<-EOT
      `gs://${google_storage_bucket.parquet.name}` sent more than ${var.download_alert_threshold_gib} GiB in the last ${var.download_alert_window_hours} hours. Someone may be copying a large part of the public archive. The count covers every read of the bucket, so it can also be the project's own jobs or queries.

      Nothing has been blocked: this alert only notifies.

      **Who is downloading:** usage logs are in `gs://${google_storage_bucket.usage_logs.name}`, usually within 15 minutes of the end of each hour, sometimes hours later. Each row has the requester IP, user agent, object and bytes sent. To list the top requesters, follow "Public bucket usage" in the [README](https://github.com/${var.github_org}/${var.github_repo}#public-bucket-usage).
    EOT
  }

  depends_on = [
    google_project_iam_member.github_actions_alert_policy_editor,
    google_project_iam_member.github_actions_notification_channel_viewer,
  ]
}
