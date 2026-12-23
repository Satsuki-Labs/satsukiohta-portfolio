# 手元から渡す値。値そのものは terraform.tfvars（公開リポジトリに含めない）に書く。

variable "project_id" {
  description = "本番の Google Cloud プロジェクトの ID"
  type        = string
}

variable "admin_username" {
  description = "初期設定で作成する、VM 内のユーザーの名前"
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,31}$", var.admin_username)) && !contains(["root", "ubuntu"], var.admin_username)
    error_message = "admin_username は小文字で始まり、小文字・数字・- のみ 32 文字以内で、root と ubuntu 以外を指定してください。"
  }
}

variable "ssh_public_key_path" {
  description = "VM に登録する SSH 公開鍵のファイルのパス（手元の PC）"
  type        = string
}

variable "serial_password_hash" {
  description = "シリアルコンソールでログインするためのパスワードのハッシュ（SHA-512 の crypt 形式。作り方は README を参照）"
  type        = string
  sensitive   = true

  validation {
    condition     = startswith(var.serial_password_hash, "$6$")
    error_message = "serial_password_hash は $6$ で始まる SHA-512 の crypt 形式で指定してください。"
  }
}

variable "tailscale_auth_key" {
  description = "Tailscale に参加するための one-off の認証キー（VM の作成時だけ使う）"
  type        = string
  sensitive   = true
}

variable "serial_port_enable" {
  description = "シリアルコンソールを開けるか"
  type        = bool
  default     = false
}

variable "egress_deny_enabled" {
  description = "IPv4 と IPv6 の送信拒否ルールを有効にするか"
  type        = bool
  default     = true
}

variable "cloudflare_zone_id" {
  description = "satsukiohta.dev の Cloudflare ゾーン ID"
  type        = string
}

variable "oracle_vm_ipv4" {
  description = "サイト公開まで satsukiohta.dev が指す、Oracle の VM の公開 IPv4 アドレス"
  type        = string
  sensitive   = true
}
