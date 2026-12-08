# Google Cloud には手元の ADC（gcloud auth application-default login）で名乗る。資格情報は書かない。
# Cloud Quotas の API はユーザーの ADC だと課金先のプロジェクトを求めるため、user_project_override と billing_project を付ける。
provider "google" {
  project               = var.project_id
  region                = "us-west1"
  zone                  = "us-west1-b"
  user_project_override = true
  billing_project       = var.project_id
}

# Cloudflare のトークンは、環境変数 CLOUDFLARE_API_TOKEN から読む。ここには書かない。
provider "cloudflare" {}
