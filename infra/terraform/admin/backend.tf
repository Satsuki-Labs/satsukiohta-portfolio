# state の置き場。Cloudflare R2 のバケットに、S3 の backend で置く。
# 接続先（endpoints）はアカウントID が入るので、ここには書かず、
# 手元の backend.hcl から `terraform init -backend-config=backend.hcl` で渡す。
# R2 の鍵は、環境変数 AWS_ACCESS_KEY_ID と AWS_SECRET_ACCESS_KEY で渡す。
terraform {
  backend "s3" {
    bucket = "tfstate"
    key    = "admin/terraform.tfstate"
    region = "auto"

    # R2 は AWS ではないので、AWS にしかない確かめを止める。
    skip_credentials_validation = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_s3_checksum            = true
    use_path_style              = true
  }
}
