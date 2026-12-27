locals {
  ops_watch_vm_zone = "us-west1-b"
  ops_watch_vm_name = "portfolio-web"

  ops_account_detect_services = compact([
    var.ops_account_detect.gcp ? "gcp" : "",
    var.ops_account_detect.gcp_billing ? "gcp_billing" : "",
    var.ops_account_detect.github ? "github" : "",
    var.ops_account_detect.cloudflare ? "cloudflare" : "",
    var.ops_account_detect.tailscale ? "tailscale" : "",
  ])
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

resource "google_storage_bucket_iam_member" "ops_watch_weekly_state" {
  count = var.ops_weekly_report ? 1 : 0

  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.ops_watch[0].email}"

  condition {
    title      = "ops-weekly-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/ops-weekly.json\""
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

# 検知を無効に戻してもロール自体は残す（削除から 7 日を過ぎると、同じ ID で最大約 44 日間作り直せないため）。
resource "google_project_iam_custom_role" "ops_watch_read_admin_logs" {
  count = var.ops_button == "off" ? 0 : 1

  project     = var.admin_project_id
  role_id     = "opsWatchReadAdminLogs"
  title       = "Ops Watch Read Admin Logs"
  permissions = ["logging.logEntries.list"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "ops_watch_read_admin_logs" {
  count = var.ops_account_detect.gcp || var.ops_weekly_report ? 1 : 0

  project = var.admin_project_id
  role    = google_project_iam_custom_role.ops_watch_read_admin_logs[0].id
  member  = "serviceAccount:${google_service_account.ops_watch[0].email}"
}

resource "google_billing_account_iam_member" "ops_watch_read_billing_logs" {
  count = var.ops_account_detect.gcp_billing ? 1 : 0

  billing_account_id = var.billing_account_id
  role               = "roles/logging.viewer"
  member             = "serviceAccount:${google_service_account.ops_watch[0].email}"

  depends_on = [google_project_service.admin_apis["cloudbilling.googleapis.com"]]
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
      WEEKLY_REPORT        = var.ops_weekly_report ? "true" : "false"
      MANUAL_EXPIRIES      = var.ops_weekly_report ? jsonencode(var.ops_manual_expiries) : "[]"
      ACCOUNT_DETECT = length(local.ops_account_detect_services) == 0 ? "" : jsonencode({
        services         = local.ops_account_detect_services
        billingAccountId = var.ops_account_detect.gcp_billing ? var.billing_account_id : ""
        projectNumbers   = var.ops_account_detect.gcp ? tolist([tostring(data.google_project.admin.number), tostring(data.google_project.prod.number)]) : tolist([])
        guardAccounts = var.ops_account_detect.gcp ? tomap({
          "billing-guard" = google_service_account.billing_guard.email
          "egress-guard"  = google_service_account.egress_guard.email
          "ops-watch"     = google_service_account.ops_watch[0].email
          "ops-button"    = google_service_account.ops_button[0].email
        }) : tomap({})
        guardRoles = var.ops_account_detect.gcp ? tomap({
          ("projects/${google_project_iam_custom_role.egress_stop_vm.project}/roles/${google_project_iam_custom_role.egress_stop_vm.role_id}")                                   = "egress-guard"
          ("projects/${google_project_iam_custom_role.egress_read_metrics.project}/roles/${google_project_iam_custom_role.egress_read_metrics.role_id}")                         = "egress-guard"
          ("projects/${google_project_iam_custom_role.ops_watch_reset_vm[0].project}/roles/${google_project_iam_custom_role.ops_watch_reset_vm[0].role_id}")                     = "ops-watch"
          ("projects/${google_project_iam_custom_role.ops_watch_read_logs[0].project}/roles/${google_project_iam_custom_role.ops_watch_read_logs[0].role_id}")                   = "ops-watch"
          ("projects/${google_project_iam_custom_role.ops_watch_read_metrics[0].project}/roles/${google_project_iam_custom_role.ops_watch_read_metrics[0].role_id}")             = "ops-watch"
          ("projects/${google_project_iam_custom_role.ops_watch_read_admin_metrics[0].project}/roles/${google_project_iam_custom_role.ops_watch_read_admin_metrics[0].role_id}") = "ops-watch"
          ("projects/${google_project_iam_custom_role.ops_watch_read_admin_logs[0].project}/roles/${google_project_iam_custom_role.ops_watch_read_admin_logs[0].role_id}")       = "ops-watch"
          ("projects/${google_project_iam_custom_role.ops_watch_stop_vm[0].project}/roles/${google_project_iam_custom_role.ops_watch_stop_vm[0].role_id}")                       = "ops-watch"
          ("projects/${google_project_iam_custom_role.ops_button_stop_vm[0].project}/roles/${google_project_iam_custom_role.ops_button_stop_vm[0].role_id}")                     = "ops-button"
        }) : tomap({})
        publicRepo          = var.ops_account_detect.github ? var.ops_release_repo : ""
        privateRepos        = var.ops_account_detect.github ? var.ops_private_repos : []
        cloudflareAccountId = var.ops_account_detect.cloudflare ? var.ops_cloudflare_account_id : ""
        tailscaleClientId   = var.ops_account_detect.tailscale ? var.ops_tailscale_client_id : ""
        tailscaleAudience   = var.ops_account_detect.tailscale ? var.ops_tailscale_audience : ""
      })
      KNOWN_PRINCIPALS = var.ops_account_detect.gcp ? jsonencode(concat(
        var.ops_known_principals,
        [
          google_service_account.billing_guard.email,
          google_service_account.billing_guard_build.email,
          google_service_account.egress_guard.email,
          google_service_account.ops_watch[0].email,
          google_service_account.ops_button[0].email,
          # 本番プロジェクト側のリソースはこの構成にないため、文字列で組み立てる。
          "portfolio-log-ship@${var.prod_project_id}.iam.gserviceaccount.com",
        ]
      )) : "[]"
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
    google_storage_bucket_iam_member.ops_watch_weekly_state,
    google_storage_bucket_iam_member.ops_watch_egress_state,
    google_storage_bucket_iam_member.ops_watch_month_state,
    google_storage_bucket_iam_member.ops_watch_button_state,
    google_project_iam_member.ops_watch_read_admin_metrics,
    google_project_iam_member.ops_watch_stop_vm,
    google_project_iam_member.ops_watch_read_admin_logs,
    google_billing_account_iam_member.ops_watch_read_billing_logs,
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
