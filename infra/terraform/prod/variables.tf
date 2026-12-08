# 手元から渡す値。値そのものは terraform.tfvars（公開のリポジトリに入れない）に書く。

variable "tenancy_ocid" {
  description = "Oracle のテナンシーの OCID"
  type        = string
}

variable "user_ocid" {
  description = "Oracle で API の鍵を登録したユーザーの OCID"
  type        = string
}

variable "fingerprint" {
  description = "Oracle に登録した API の鍵の fingerprint"
  type        = string
}

variable "private_key_path" {
  description = "Oracle の API の秘密鍵のファイルのパス（手元の PC）"
  type        = string
}

variable "ssh_public_key_path" {
  description = "VM に置く SSH の公開鍵のファイルのパス（手元の PC）"
  type        = string
}

variable "cloudflare_zone_id" {
  description = "satsukiohta.dev の Cloudflare ゾーン ID"
  type        = string
}

variable "oracle_vm_ipv4" {
  description = "公開（工程 2-13）まで satsukiohta.dev が指す、Oracle の VM（ハニーポットになる）の公開の IPv4 アドレス"
  type        = string
  sensitive   = true
}
