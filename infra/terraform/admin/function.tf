# --- Cloud Storage バケット（無料枠の対象である us-west1 / STANDARD、公開禁止） ---

# 関数のソースコード（zip）の保存先。billing-guard-build のみが読む。
resource "google_storage_bucket" "source" {
  project                     = var.admin_project_id
  name                        = "${var.admin_project_id}-billing-guard-source"
  location                    = local.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  depends_on = [google_project_service.admin_apis["storage.googleapis.com"]]
}

# 設定ファイルの保存先。egress-guard は egress-notify.json だけを読む。
resource "google_storage_bucket" "config" {
  project                     = var.admin_project_id
  name                        = "${var.admin_project_id}-billing-guard-config"
  location                    = local.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  depends_on = [google_project_service.admin_apis["storage.googleapis.com"]]
}

# 状態ファイルの保存先。egress-guard は egress-state.json だけを読み書きする。
resource "google_storage_bucket" "state" {
  project                     = var.admin_project_id
  name                        = "${var.admin_project_id}-billing-guard-state"
  location                    = local.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  depends_on = [google_project_service.admin_apis["storage.googleapis.com"]]
}

resource "google_storage_bucket_iam_member" "billing_guard_build_source_viewer" {
  bucket = google_storage_bucket.source.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.billing_guard_build.email}"
}

resource "google_storage_bucket_iam_member" "billing_guard_config_viewer" {
  bucket = google_storage_bucket.config.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.billing_guard.email}"
}

resource "google_storage_bucket_iam_member" "billing_guard_state_user" {
  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.billing_guard.email}"
}

# --- 関数のソースコードの zip とアップロード ---

data "archive_file" "billing_guard_source" {
  type             = "zip"
  source_dir       = "${path.module}/../../billing-guard"
  output_path      = "${path.module}/.terraform/billing-guard-source.zip"
  output_file_mode = "0644"
  excludes = [
    "test_decide.py",
    "requirements.in",
    "__pycache__",
    "**/__pycache__/**",
    "*.pyc",
  ]
}

resource "google_storage_bucket_object" "billing_guard_source" {
  name   = "billing-guard-${data.archive_file.billing_guard_source.output_md5}.zip"
  bucket = google_storage_bucket.source.name
  source = data.archive_file.billing_guard_source.output_path
}

# --- Artifact Registry（無料枠 0.5GB を超えないよう最新の 2 バージョンだけ残す） ---

resource "google_artifact_registry_repository" "billing_guard" {
  project                = var.admin_project_id
  location               = local.region
  repository_id          = "billing-guard"
  description            = "請求停止関数のコンテナイメージ"
  format                 = "DOCKER"
  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "delete-all-versions"
    action = "DELETE"
    condition {
      tag_state = "ANY"
    }
  }

  cleanup_policies {
    id     = "keep-recent-versions"
    action = "KEEP"
    most_recent_versions {
      keep_count = 2
    }
  }

  depends_on = [google_project_service.admin_apis["artifactregistry.googleapis.com"]]
}

# --- Cloud Run functions（第2世代） ---

resource "google_cloudfunctions2_function" "billing_guard" {
  project     = var.admin_project_id
  name        = "billing-guard"
  location    = local.region
  description = "予算通知を受けてポートフォリオの請求を停止する関数"

  build_config {
    runtime           = "python315"
    entry_point       = "stop_billing"
    service_account   = google_service_account.billing_guard_build.id
    docker_repository = google_artifact_registry_repository.billing_guard.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.billing_guard_source.name
      }
    }
  }

  service_config {
    service_account_email            = google_service_account.billing_guard.email
    max_instance_count               = 1
    max_instance_request_concurrency = 1
    min_instance_count               = 0
    available_memory                 = "256M"
    ingress_settings                 = "ALLOW_INTERNAL_ONLY"
    # Cloud Storage や Slack が遅くても、請求先アカウントのリンク解除まで完了できるように、既定の 60 秒より長くする。
    # タイムアウトは main.py と decide.py で短く設定している。課金の対象は実行時間だけ。
    timeout_seconds = 300

    # Webhook URL と Ping URL は state に入れないため、環境変数では渡さず CONFIG_BUCKET から読む。
    environment_variables = {
      TARGET_PROJECT_ID  = var.test_project_id != "" ? var.test_project_id : var.prod_project_id
      ADMIN_PROJECT_ID   = var.admin_project_id
      IS_TEST_TARGET     = var.test_project_id != "" ? "true" : "false"
      STOP_AMOUNT_JPY    = tostring(local.billing_stop_amount_jpy)
      BUDGET_ID          = reverse(split("/", google_billing_budget.portfolio.name))[0]
      BILLING_ACCOUNT_ID = var.billing_account_id
      SIMULATE           = tostring(var.simulate)
      CONFIG_BUCKET      = google_storage_bucket.config.name
      STATE_BUCKET       = google_storage_bucket.state.name
    }
  }

  event_trigger {
    trigger_region        = local.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.billing_guard.id
    retry_policy          = "RETRY_POLICY_DO_NOT_RETRY"
    service_account_email = google_service_account.billing_guard.email
  }

  depends_on = [
    google_project_service.admin_apis["cloudfunctions.googleapis.com"],
    google_project_service.admin_apis["run.googleapis.com"],
    google_project_service.admin_apis["cloudbuild.googleapis.com"],
    google_project_service.admin_apis["artifactregistry.googleapis.com"],
    google_project_service.admin_apis["eventarc.googleapis.com"],
    google_project_service.admin_apis["pubsub.googleapis.com"],
    google_project_service.admin_apis["logging.googleapis.com"],
    google_project_iam_member.billing_guard_build_log_writer,
    google_project_iam_member.billing_guard_build_ar_writer,
    google_project_iam_member.billing_guard_build_gcf_sources_viewer,
    google_storage_bucket_iam_member.billing_guard_build_source_viewer,
    google_project_iam_member.billing_guard_eventarc_receiver,
  ]
}

# Eventarc が関数の実体である Cloud Run サービスを呼ぶための権限
resource "google_cloud_run_v2_service_iam_member" "billing_guard_invoker" {
  project  = google_cloudfunctions2_function.billing_guard.project
  location = google_cloudfunctions2_function.billing_guard.location
  name     = google_cloudfunctions2_function.billing_guard.service_config[0].service
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.billing_guard.email}"
}
