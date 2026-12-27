resource "google_service_account" "ops_button" {
  count = var.ops_button == "off" ? 0 : 1

  project      = var.admin_project_id
  account_id   = "ops-button"
  display_name = "Ops Button Runtime"

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_custom_role" "ops_button_stop_vm" {
  count = var.ops_button == "off" ? 0 : 1

  project     = var.prod_project_id
  role_id     = "opsButtonStopVm"
  title       = "Ops Button Stop VM"
  permissions = ["compute.instances.get", "compute.instances.stop"]

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "ops_button_stop_vm" {
  count = var.ops_button == "off" ? 0 : 1

  project = var.prod_project_id
  role    = google_project_iam_custom_role.ops_button_stop_vm[0].id
  member  = "serviceAccount:${google_service_account.ops_button[0].email}"

  condition {
    title      = "portfolio-web-only"
    expression = "resource.type == \"compute.googleapis.com/Instance\" && resource.name == \"projects/${var.prod_project_id}/zones/${local.ops_watch_vm_zone}/instances/${local.ops_watch_vm_name}\""
  }
}

resource "google_storage_bucket_iam_member" "ops_button_config" {
  count = var.ops_button == "off" ? 0 : 1

  bucket = google_storage_bucket.config.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ops_button[0].email}"

  condition {
    title      = "ops-button-config-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.config.name}/objects/ops-button.json\""
  }
}

resource "google_storage_bucket_iam_member" "ops_button_state" {
  count = var.ops_button == "off" ? 0 : 1

  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.ops_button[0].email}"

  condition {
    title      = "ops-button-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}/objects/ops-button-state.json\""
  }
}

data "archive_file" "ops_button_source" {
  count = var.ops_button == "off" ? 0 : 1

  type             = "zip"
  source_dir       = "${path.module}/../../ops-button"
  output_path      = "${path.module}/.terraform/ops-button-source.zip"
  output_file_mode = "0644"
  excludes = [
    "test_ops_button.py",
    "test_*.py",
    "requirements.in",
    "pinned-message.json",
    "__pycache__",
    "**/__pycache__/**",
    "*.pyc",
  ]
}

resource "google_storage_bucket_object" "ops_button_source" {
  count = var.ops_button == "off" ? 0 : 1

  name   = "ops-button-${data.archive_file.ops_button_source[0].output_md5}.zip"
  bucket = google_storage_bucket.source.name
  source = data.archive_file.ops_button_source[0].output_path
}

resource "google_cloudfunctions2_function" "ops_button" {
  count = var.ops_button == "off" ? 0 : 1

  project     = var.admin_project_id
  name        = "ops-button"
  location    = local.region
  description = "Slack のボタンを受け取り、本番 VM の停止と自分の操作の記録を行う関数"

  build_config {
    runtime           = "python315"
    entry_point       = "button"
    service_account   = google_service_account.billing_guard_build.id
    docker_repository = google_artifact_registry_repository.billing_guard.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.ops_button_source[0].name
      }
    }
  }

  service_config {
    service_account_email            = google_service_account.ops_button[0].email
    max_instance_count               = 1
    max_instance_request_concurrency = 1
    min_instance_count               = 0
    available_memory                 = "256M"
    ingress_settings                 = "ALLOW_ALL"
    timeout_seconds                  = 60

    environment_variables = {
      PROD_PROJECT_ID = var.prod_project_id
      VM_ZONE         = local.ops_watch_vm_zone
      VM_NAME         = local.ops_watch_vm_name
      MODE            = var.ops_button
      ALLOWED_USER_ID = var.ops_button_user_id
      CONFIG_BUCKET   = google_storage_bucket.config.name
      STATE_BUCKET    = google_storage_bucket.state.name
    }
  }

  depends_on = [
    google_project_service.admin_apis["cloudfunctions.googleapis.com"],
    google_project_service.admin_apis["run.googleapis.com"],
    google_project_service.admin_apis["cloudbuild.googleapis.com"],
    google_project_iam_member.billing_guard_build_log_writer,
    google_project_iam_member.billing_guard_build_ar_writer,
    google_project_iam_member.billing_guard_build_gcf_sources_viewer,
    google_storage_bucket_iam_member.billing_guard_build_source_viewer,
    google_project_iam_member.ops_button_stop_vm,
    google_storage_bucket_iam_member.ops_button_config,
    google_storage_bucket_iam_member.ops_button_state,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "ops_button_invoker" {
  count = var.ops_button == "off" ? 0 : 1

  project  = google_cloudfunctions2_function.ops_button[0].project
  location = google_cloudfunctions2_function.ops_button[0].location
  name     = google_cloudfunctions2_function.ops_button[0].service_config[0].service
  role     = "roles/run.invoker"
  member   = "allUsers"
}
