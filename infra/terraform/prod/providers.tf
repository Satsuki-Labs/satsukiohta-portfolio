# Google Cloud には手元の ADC（gcloud auth application-default login）で認証する。認証情報は書かない。
# Cloud Quotas API はユーザーの ADC で使うと課金先のプロジェクトの指定が必要なため、user_project_override と billing_project を付ける。
provider "google" {
  project               = var.project_id
  region                = "us-west1"
  zone                  = "us-west1-b"
  user_project_override = true
  billing_project       = var.project_id
}

# Cloudflare の API トークンは、環境変数 CLOUDFLARE_API_TOKEN から読む。ここには書かない。
provider "cloudflare" {}
