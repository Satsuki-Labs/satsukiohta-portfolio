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

variable "home_ipv4" {
  description = "最初の SSH を許す、家の IPv4 アドレス1つ（/32 は付けない）。空のときは 22 番を開けない"
  type        = string
  default     = ""
}

variable "cloudflare_zone_id" {
  description = "satsukiohta.dev の Cloudflare ゾーン ID"
  type        = string
}
