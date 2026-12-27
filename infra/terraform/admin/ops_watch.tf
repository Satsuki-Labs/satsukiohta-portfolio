locals {
  ops_watch_vm_zone = "us-west1-b"
  ops_watch_vm_name = "portfolio-web"
}

resource "google_service_account" "ops_watch" {
  count = var.ops_watch == "off" ? 0 : 1

  project      = var.admin_project_id
  account_id   = "ops-watch"
  display_name = "Ops Watch Runtime"

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_custom_role" "ops_watch_reset_vm" {
  count = var.ops_watch == "off" ? 0 : 1

  project     = var.prod_project_id
  role_id     = "opsWatchResetVm"
  title       = "Ops Watch Reset VM"
  permissions = ["compute.instances.get", "compute.instances.reset"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_custom_role" "ops_watch_read_logs" {
  count = var.ops_watch == "off" ? 0 : 1

  project     = var.prod_project_id
  role_id     = "opsWatchReadLogs"
  title       = "Ops Watch Read Logs"
  permissions = ["logging.logEntries.list"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_custom_role" "ops_watch_read_metrics" {
  count = var.ops_watch == "off" ? 0 : 1

  project     = var.prod_project_id
  role_id     = "opsWatchReadMetrics"
  title       = "Ops Watch Read Metrics"
  permissions = ["monitoring.timeSeries.list"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "ops_watch_reset_vm" {
  count = var.ops_watch == "off" ? 0 : 1

  project = var.prod_project_id
  role    = google_project_iam_custom_role.ops_watch_reset_vm[0].id
  member  = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "portfolio-web-only"
    expression = "resource.type == \"compute.googleapis.com/Instance\" && resource.name == \"projects/${var.prod_project_id}/zones/${local.ops_watch_vm_zone}/instances/${local.ops_watch_vm_name}\""
  }
}

resource "google_project_iam_member" "ops_watch_read_logs" {
  count = var.ops_watch == "off" ? 0 : 1

  project = var.prod_project_id
  role    = google_project_iam_custom_role.ops_watch_read_logs[0].id
  member  = "serviceAccount:${google_service_account.ops_watch[0].email}"
}

resource "google_project_iam_member" "ops_watch_read_metrics" {
  count = var.ops_watch == "off" ? 0 : 1

  project = var.prod_project_id
  role    = google_project_iam_custom_role.ops_watch_read_metrics[0].id
  member  = "serviceAccount:${google_service_account.ops_watch[0].email}"
}

resource "google_storage_bucket_iam_member" "ops_watch_config" {
  count = var.ops_watch == "off" ? 0 : 1

  bucket = google_storage_bucket.config.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "ops-notify-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.config.name}/objects/ops-notify.json\""
  }
}

resource "google_storage_bucket_iam_member" "ops_watch_state" {
  count = var.ops_watch == "off" ? 0 : 1

  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "ops-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/ops-state.json\""
  }
}

resource "google_storage_bucket_iam_member" "ops_watch_egress_state" {
  count = var.ops_watch == "off" ? 0 : 1

  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "egress-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/egress-state.json\""
  }
}

resource "google_storage_bucket_iam_member" "ops_watch_month_state" {
  count = var.ops_watch == "off" ? 0 : 1

  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "month-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/month-state.json\""
  }
}

resource "google_storage_bucket_iam_member" "ops_watch_button_state" {
  count = var.ops_button == "off" ? 0 : 1

  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "ops-button-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/ops-button-state.json\""
  }
}

resource "google_project_iam_custom_role" "ops_watch_read_admin_metrics" {
  count = var.ops_button == "off" ? 0 : 1

  project     = var.admin_project_id
  role_id     = "opsWatchReadAdminMetrics"
  title       = "Ops Watch Read Admin Metrics"
  permissions = ["monitoring.timeSeries.list"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "ops_watch_read_admin_metrics" {
  count = var.ops_button == "off" ? 0 : 1

  project = var.admin_project_id
  role    = google_project_iam_custom_role.ops_watch_read_admin_metrics[0].id
  member  = "serviceAccount:${google_service_account.ops_watch[0].email}"
}

resource "google_project_iam_custom_role" "ops_watch_stop_vm" {
  count = var.ops_button == "off" ? 0 : 1

  project     = var.prod_project_id
  role_id     = "opsWatchStopVm"
  title       = "Ops Watch Stop VM"
  permissions = ["compute.instances.stop"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "ops_watch_stop_vm" {
  count = var.ops_auto_stop ? 1 : 0

  project = var.prod_project_id
  role    = google_project_iam_custom_role.ops_watch_stop_vm[0].id
  member  = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "portfolio-web-only"
    expression = "resource.type == \"compute.googleapis.com/Instance\" && resource.name == \"projects/${var.prod_project_id}/zones/${local.ops_watch_vm_zone}/instances/${local.ops_watch_vm_name}\""
  }
}

data "archive_file" "ops_watch_source" {
  count = var.ops_watch == "off" ? 0 : 1

  type             = "zip"
  source_dir       = "${path.module}/../../ops-watch"
  output_path      = "${path.module}/.terraform/ops-watch-source.zip"
  output_file_mode = "0644"
  excludes = [
    "test_ops_watch.py",
    "test_*.py",
    "requirements.in",
    "__pycache__",
    "**/__pycache__/**",
    "*.pyc",
  ]
}

resource "google_storage_bucket_object" "ops_watch_source" {
  count = var.ops_watch == "off" ? 0 : 1

  name   = "ops-watch-${data.archive_file.ops_watch_source[0].output_md5}.zip"
  bucket = google_storage_bucket.source.name
  source = data.archive_file.ops_watch_source[0].output_path
}

resource "google_cloudfunctions2_function" "ops_watch" {
  count = var.ops_watch == "off" ? 0 : 1

  project     = var.admin_project_id
  name        = "ops-watch"
  location    = local.region
  description = "サイトを外から確認し、VM のリセット、通知、Issue の作成を行う関数"

  build_config {
    runtime           = "python315"
    entry_point       = "watch"
    service_account   = google_service_account.billing_guard_build.id
    docker_repository = google_artifact_registry_repository.billing_guard.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.ops_watch_source[0].name
      }
    }
  }

  service_config {
    service_account_email            = google_service_account.ops_watch[0].email
    max_instance_count               = 1
    max_instance_request_concurrency = 1
    min_instance_count               = 0
    available_memory                 = "256M"
    ingress_settings                 = "ALLOW_INTERNAL_ONLY"
    timeout_seconds                  = 180

    environment_variables = {
      PROD_PROJECT_ID      = var.prod_project_id
      VM_ZONE              = local.ops_watch_vm_zone
      VM_NAME              = local.ops_watch_vm_name
      ADMIN_PROJECT_ID     = var.admin_project_id
      MODE                 = var.ops_watch
      SITE_URL             = var.ops_site_url
      LOG_HEARTBEAT_FILTER = var.ops_log_heartbeat_filter
      ISSUE_REPO           = var.ops_issue_repo
      EGRESS_GUARD_EMAIL   = google_service_account.egress_guard.email
      CONFIG_BUCKET        = google_storage_bucket.config.name
      STATE_BUCKET         = google_storage_bucket.state.name
      BUTTON_URL           = var.ops_button == "off" ? "" : google_cloudfunctions2_function.ops_button[0].service_config[0].uri
      AUTO_STOP            = var.ops_auto_stop ? "true" : "false"
      TEST_ALERT           = var.ops_test_alert
      PROD_DETECT          = var.ops_prod_detect ? "true" : "false"
      KNOWN_LOGINS         = var.ops_prod_detect ? jsonencode(var.ops_known_logins) : "[]"
      RELEASE_REPO         = var.ops_release_repo
      DEPLOY_APPROVER_ID   = var.ops_prod_detect ? var.ops_deploy_approver_id : ""
    }
  }

  depends_on = [
    google_project_service.admin_apis["cloudfunctions.googleapis.com"],
    google_project_service.admin_apis["run.googleapis.com"],
    google_project_service.admin_apis["cloudbuild.googleapis.com"],
    google_project_service.admin_apis["logging.googleapis.com"],
    google_project_service.admin_apis["monitoring.googleapis.com"],
    google_project_iam_member.billing_guard_build_log_writer,
    google_project_iam_member.billing_guard_build_ar_writer,
    google_project_iam_member.billing_guard_build_gcf_sources_viewer,
    google_storage_bucket_iam_member.billing_guard_build_source_viewer,
    google_project_iam_member.ops_watch_reset_vm,
    google_project_iam_member.ops_watch_read_logs,
    google_project_iam_member.ops_watch_read_metrics,
    google_storage_bucket_iam_member.ops_watch_config,
    google_storage_bucket_iam_member.ops_watch_state,
    google_storage_bucket_iam_member.ops_watch_egress_state,
    google_storage_bucket_iam_member.ops_watch_month_state,
    google_storage_bucket_iam_member.ops_watch_button_state,
    google_project_iam_member.ops_watch_read_admin_metrics,
    google_project_iam_member.ops_watch_stop_vm,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "ops_watch_invoker" {
  count = var.ops_watch == "off" ? 0 : 1

  project  = google_cloudfunctions2_function.ops_watch[0].project
  location = google_cloudfunctions2_function.ops_watch[0].location
  name     = google_cloudfunctions2_function.ops_watch[0].service_config[0].service
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.ops_watch[0].email}"
}

resource "google_cloud_scheduler_job" "ops_watch" {
  count = var.ops_watch == "off" ? 0 : 1

  project          = var.admin_project_id
  region           = local.region
  name             = "ops-watch"
  schedule         = "*/5 * * * *"
  time_zone        = "Etc/UTC"
  attempt_deadline = "200s"

  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri         = google_cloudfunctions2_function.ops_watch[0].service_config[0].uri

    oidc_token {
      service_account_email = google_service_account.ops_watch[0].email
      audience              = google_cloudfunctions2_function.ops_watch[0].service_config[0].uri
    }
  }

  depends_on = [
    google_project_service.admin_apis["cloudscheduler.googleapis.com"],
    google_cloud_run_v2_service_iam_member.ops_watch_invoker,
  ]
}
