# 本番 VM のログ送信に使うサービスアカウントを作成するため IAM API を有効にする。
resource "google_project_service" "iam" {
  count = var.log_shipping_enabled ? 1 : 0

  service            = "iam.googleapis.com"
  disable_on_destroy = false
}

# 本番 VM から Cloud Logging へ書き込むための専用サービスアカウント（鍵ファイルは作らない）。
resource "google_service_account" "log_ship" {
  count = var.log_shipping_enabled ? 1 : 0

  account_id   = "portfolio-log-ship"
  display_name = "Portfolio VM log shipper"

  depends_on = [google_project_service.iam]
}

# Cloud Logging への書き込み権限だけを付与する（読み取り・削除は許可しない）。
resource "google_project_iam_member" "log_ship_writer" {
  count = var.log_shipping_enabled ? 1 : 0

  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.log_ship[0].email}"
}

# _Default ログバケットの保持期間を 30 日で明示的に管理する。
resource "google_logging_project_bucket_config" "default" {
  count = var.log_shipping_enabled ? 1 : 0

  project        = var.project_id
  location       = "global"
  bucket_id      = "_Default"
  retention_days = 30
}

# 全リージョンの Cloud Logging 書き込みバイト数上限を引き下げる（dimensions は指定しない）。
resource "google_cloud_quotas_quota_preference" "logging_write_bytes_per_minute" {
  count = var.log_write_bytes_per_minute != null ? 1 : 0

  parent               = "projects/${var.project_id}"
  name                 = "logging_googleapis_com-WriteBytesPerMinute"
  service              = "logging.googleapis.com"
  quota_id             = "WriteBytesPerMinute"
  ignore_safety_checks = "QUOTA_DECREASE_PERCENTAGE_TOO_HIGH"

  quota_config {
    preferred_value = tostring(var.log_write_bytes_per_minute)
  }

  depends_on = [google_project_service.cloudquotas]
}
