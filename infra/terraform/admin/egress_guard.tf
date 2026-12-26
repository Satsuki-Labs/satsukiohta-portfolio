locals {
  egress_vm_zone = "us-west1-b"
  egress_vm_name = "portfolio-web"
}

resource "google_service_account" "egress_guard" {
  project      = var.admin_project_id
  account_id   = "egress-guard"
  display_name = "Egress Guard Runtime"

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_custom_role" "egress_stop_vm" {
  project     = var.prod_project_id
  role_id     = "egressGuardStopVm"
  title       = "Egress Guard Stop VM"
  permissions = ["compute.instances.get", "compute.instances.stop"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_custom_role" "egress_read_metrics" {
  project     = var.prod_project_id
  role_id     = "egressGuardReadMetrics"
  title       = "Egress Guard Read Metrics"
  permissions = ["monitoring.timeSeries.list"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "egress_stop_vm" {
  project = var.prod_project_id
  role    = google_project_iam_custom_role.egress_stop_vm.id
  member  = "serviceAccount:${google_service_account.egress_guard.email}"

  condition {
    title      = "portfolio-web-only"
    expression = "resource.type == \"compute.googleapis.com/Instance\" && resource.name == \"projects/${var.prod_project_id}/zones/${local.egress_vm_zone}/instances/${local.egress_vm_name}\""
  }
}

resource "google_project_iam_member" "egress_read_metrics" {
  project = var.prod_project_id
  role    = google_project_iam_custom_role.egress_read_metrics.id
  member  = "serviceAccount:${google_service_account.egress_guard.email}"
}

resource "google_storage_bucket_iam_member" "egress_config" {
  bucket = google_storage_bucket.config.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.egress_guard.email}"

  condition {
    title      = "egress-notify-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.config.name}/objects/egress-notify.json\""
  }
}

resource "google_storage_bucket_iam_member" "egress_state" {
  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.egress_guard.email}"

  condition {
    title      = "egress-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/egress-state.json\""
  }
}

resource "google_storage_bucket_iam_member" "honeypot_config" {
  bucket = google_storage_bucket.config.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.egress_guard.email}"

  condition {
    title      = "honeypot-guard-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.config.name}/objects/honeypot-guard.json\""
  }
}

resource "google_storage_bucket_iam_member" "honeypot_state" {
  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.egress_guard.email}"

  condition {
    title      = "honeypot-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/honeypot-state.json\""
  }
}

data "archive_file" "egress_guard_source" {
  type             = "zip"
  source_dir       = "${path.module}/../../egress-guard"
  output_path      = "${path.module}/.terraform/egress-guard-source.zip"
  output_file_mode = "0644"
  excludes = [
    "test_decide.py",
    "test_honeypot.py",
    "requirements.in",
    "__pycache__",
    "**/__pycache__/**",
    "*.pyc",
  ]
}

resource "google_storage_bucket_object" "egress_guard_source" {
  name   = "egress-guard-${data.archive_file.egress_guard_source.output_md5}.zip"
  bucket = google_storage_bucket.source.name
  source = data.archive_file.egress_guard_source.output_path
}

resource "google_cloudfunctions2_function" "egress_guard" {
  project     = var.admin_project_id
  name        = "egress-guard"
  location    = local.region
  description = "直近 24 時間か 1 か月の送信量が上限を超えたら本番の VM を停止する関数"

  build_config {
    runtime           = "python315"
    entry_point       = "check_egress"
    service_account   = google_service_account.billing_guard_build.id
    docker_repository = google_artifact_registry_repository.billing_guard.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.egress_guard_source.name
      }
    }
  }

  service_config {
    service_account_email            = google_service_account.egress_guard.email
    max_instance_count               = 1
    max_instance_request_concurrency = 1
    min_instance_count               = 0
    available_memory                 = "256M"
    ingress_settings                 = "ALLOW_INTERNAL_ONLY"
    timeout_seconds                  = 300

    environment_variables = {
      PROD_PROJECT_ID  = var.prod_project_id
      VM_ZONE          = local.egress_vm_zone
      VM_NAME          = local.egress_vm_name
      ADMIN_PROJECT_ID = var.admin_project_id
      STOP_BYTES       = tostring(var.egress_stop_bytes)
      MONTH_STOP_BYTES = tostring(var.egress_month_stop_bytes)
      SIMULATE         = tostring(var.egress_simulate)
      HONEYPOT_GUARD   = var.honeypot_guard
      CONFIG_BUCKET    = google_storage_bucket.config.name
      STATE_BUCKET     = google_storage_bucket.state.name
    }
  }

  depends_on = [
    google_project_service.admin_apis["cloudfunctions.googleapis.com"],
    google_project_service.admin_apis["run.googleapis.com"],
    google_project_service.admin_apis["cloudbuild.googleapis.com"],
    google_project_service.admin_apis["monitoring.googleapis.com"],
    google_project_iam_member.billing_guard_build_log_writer,
    google_project_iam_member.billing_guard_build_ar_writer,
    google_project_iam_member.billing_guard_build_gcf_sources_viewer,
    google_storage_bucket_iam_member.billing_guard_build_source_viewer,
    google_project_iam_member.egress_stop_vm,
    google_project_iam_member.egress_read_metrics,
    google_storage_bucket_iam_member.egress_config,
    google_storage_bucket_iam_member.egress_state,
    google_storage_bucket_iam_member.honeypot_config,
    google_storage_bucket_iam_member.honeypot_state,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "egress_guard_invoker" {
  project  = google_cloudfunctions2_function.egress_guard.project
  location = google_cloudfunctions2_function.egress_guard.location
  name     = google_cloudfunctions2_function.egress_guard.service_config[0].service
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.egress_guard.email}"
}

resource "google_cloud_scheduler_job" "egress_guard" {
  project          = var.admin_project_id
  region           = local.region
  name             = "egress-guard"
  schedule         = "*/5 * * * *"
  time_zone        = "Etc/UTC"
  attempt_deadline = "320s"

  retry_config {
    retry_count          = 3
    min_backoff_duration = "10s"
    max_backoff_duration = "60s"
  }

  http_target {
    http_method = "POST"
    uri         = google_cloudfunctions2_function.egress_guard.service_config[0].uri

    oidc_token {
      service_account_email = google_service_account.egress_guard.email
      audience              = google_cloudfunctions2_function.egress_guard.service_config[0].uri
    }
  }

  depends_on = [
    google_project_service.admin_apis["cloudscheduler.googleapis.com"],
    google_cloud_run_v2_service_iam_member.egress_guard_invoker,
  ]
}
