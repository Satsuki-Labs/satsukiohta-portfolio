# state の保存先。Cloudflare R2 のバケットに、S3 の backend で保存する。
# 接続先（endpoints）はアカウント ID を含むので、ここには書かず、
# 手元の backend.hcl から `terraform init -backend-config=backend.hcl` で渡す。
# R2 のアクセスキーは、環境変数 AWS_ACCESS_KEY_ID と AWS_SECRET_ACCESS_KEY で渡す。
terraform {
  backend "s3" {
    bucket = "tfstate"
    key    = "admin/terraform.tfstate"
    region = "auto"

    # R2 は AWS ではないので、AWS 固有の検証を無効にする。
    skip_credentials_validation = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_s3_checksum            = true
    use_path_style              = true
  }
}
