locals {
  region = "us-west1"

  # 管理用プロジェクトで有効にする API 一覧
  admin_apis = toset([
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "cloudbilling.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudfunctions.googleapis.com",
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "eventarc.googleapis.com",
    "pubsub.googleapis.com",
    "storage.googleapis.com",
    "logging.googleapis.com",
  ])
}

resource "google_project_service" "admin_apis" {
  for_each = local.admin_apis

  project            = var.admin_project_id
  service            = each.value
  disable_on_destroy = false
}

# プロジェクト番号は変数に持たず、データソースから引く。
# 最初の plan で番号を確かめられるよう depends_on は付けない（cloudresourcemanager は README の手順で先に有効にする）。
data "google_project" "admin" {
  project_id = var.admin_project_id
}

data "google_project" "prod" {
  project_id = var.prod_project_id
}

data "google_project" "taiyo" {
  project_id = var.taiyo_project_id
}

# 関数が実行時に使うサービスアカウント
resource "google_service_account" "billing_guard" {
  project      = var.admin_project_id
  account_id   = "billing-guard"
  display_name = "Billing Guard Runtime"

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

# 関数のビルド時に Cloud Build が使うサービスアカウント
resource "google_service_account" "billing_guard_build" {
  project      = var.admin_project_id
  account_id   = "billing-guard-build"
  display_name = "Billing Guard Build"

  depends_on = [google_project_service.admin_apis["iam.googleapis.com"]]
}

# --- billing-guard の権限（足す形のみ。別用途プロジェクトには何も付けない） ---

resource "google_project_iam_member" "billing_guard_prod_billing_manager" {
  project = var.prod_project_id
  role    = "roles/billing.projectManager"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudresourcemanager.googleapis.com"]]
}

resource "google_project_iam_member" "billing_guard_prod_browser" {
  project = var.prod_project_id
  role    = "roles/browser"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudresourcemanager.googleapis.com"]]
}

resource "google_project_iam_member" "billing_guard_admin_billing_manager" {
  project = var.admin_project_id
  role    = "roles/billing.projectManager"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudresourcemanager.googleapis.com"]]
}

resource "google_project_iam_member" "billing_guard_admin_browser" {
  project = var.admin_project_id
  role    = "roles/browser"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudresourcemanager.googleapis.com"]]
}

# 使い捨てプロジェクトで本当に請求を外す試しをするときだけ権限を付ける。
resource "google_project_iam_member" "billing_guard_test_billing_manager" {
  count = var.test_project_id != "" ? 1 : 0

  project = var.test_project_id
  role    = "roles/billing.projectManager"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudresourcemanager.googleapis.com"]]
}

resource "google_project_iam_member" "billing_guard_test_browser" {
  count = var.test_project_id != "" ? 1 : 0

  project = var.test_project_id
  role    = "roles/browser"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudresourcemanager.googleapis.com"]]
}

# 請求先アカウント側は Billing Account Viewer のみ（Administrator は付けない）。
resource "google_billing_account_iam_member" "billing_guard_viewer" {
  billing_account_id = var.billing_account_id
  role               = "roles/billing.viewer"
  member             = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [google_project_service.admin_apis["cloudbilling.googleapis.com"]]
}

# Eventarc がイベントを受け取るための権限
resource "google_project_iam_member" "billing_guard_eventarc_receiver" {
  project = var.admin_project_id
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.billing_guard.email}"

  depends_on = [
    google_project_service.admin_apis["eventarc.googleapis.com"],
    google_project_service.admin_apis["cloudresourcemanager.googleapis.com"],
  ]
}

# --- billing-guard-build の権限（足す形のみ。設定・記録バケットは読ませない） ---

resource "google_project_iam_member" "billing_guard_build_log_writer" {
  project = var.admin_project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.billing_guard_build.email}"

  depends_on = [
    google_project_service.admin_apis["logging.googleapis.com"],
    google_project_service.admin_apis["cloudresourcemanager.googleapis.com"],
  ]
}

resource "google_project_iam_member" "billing_guard_build_ar_writer" {
  project = var.admin_project_id
  role    = "roles/artifactregistry.writer"
  member  = "serviceAccount:${google_service_account.billing_guard_build.email}"

  depends_on = [
    google_project_service.admin_apis["artifactregistry.googleapis.com"],
    google_project_service.admin_apis["cloudresourcemanager.googleapis.com"],
  ]
}

# ソースのバケットとは別に、Cloud Run functions のビルドで使う内部バケットのみ読めるようにする。
resource "google_project_iam_member" "billing_guard_build_gcf_sources_viewer" {
  project = var.admin_project_id
  role    = "roles/storage.objectViewer"
  member  = "serviceAccount:${google_service_account.billing_guard_build.email}"

  condition {
    title       = "cloud-functions-internal-source-buckets"
    description = "Cloud Run functions のビルドで使う内部バケットのオブジェクトのみ読み取りを許可する"
    expression  = "resource.type == \"storage.googleapis.com/Object\" && (resource.name.startsWith(\"projects/_/buckets/gcf-v2-sources-\") || resource.name.startsWith(\"projects/_/buckets/gcf-v2-uploads-\") || resource.name.startsWith(\"projects/_/buckets/run-sources-\"))"
  }

  depends_on = [
    google_project_service.admin_apis["storage.googleapis.com"],
    google_project_service.admin_apis["cloudresourcemanager.googleapis.com"],
  ]
}
