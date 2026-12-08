# HashiCorp の署名の鍵が盗まれた件に備え、本体と google の版を "=" で固定する。
# 公式の手当てが終わるまで terraform init -upgrade は実行しない。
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
