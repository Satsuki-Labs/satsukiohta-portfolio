# Google Cloud には手元の ADC（gcloud auth application-default login）で認証する。
# サービスアカウントの鍵ファイルは使わない。
# 予算の API をユーザーの認証情報で使うため、user_project_override と billing_project を付ける。
provider "google" {
  project               = var.admin_project_id
  region                = "us-west1"
  user_project_override = true
  billing_project       = var.admin_project_id
}
