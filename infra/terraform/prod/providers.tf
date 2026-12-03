# Oracle には API の鍵で名乗る。値は variables.tf の変数で、手元の terraform.tfvars から渡す。
# 秘密鍵は file() で読まず、パスを渡す（鍵の中身を Terraform の値にしないため）。
provider "oci" {
  tenancy_ocid     = var.tenancy_ocid
  user_ocid        = var.user_ocid
  fingerprint      = var.fingerprint
  private_key_path = var.private_key_path
  region           = "ap-tokyo-1"
}

# Cloudflare のトークンは、環境変数 CLOUDFLARE_API_TOKEN から読む。ここには書かない。
provider "cloudflare" {}
