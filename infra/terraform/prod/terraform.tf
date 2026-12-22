# HashiCorp の署名鍵の漏洩（2026-12 に報道）に備え、Terraform 本体と google プロバイダーのバージョンを "=" で固定する。
# 公式の対応が完了するまで terraform init -upgrade は実行しない。
terraform {
  required_version = "= 1.17.2"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 8.12.0"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~>5.0"
    }
  }
}
