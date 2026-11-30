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
