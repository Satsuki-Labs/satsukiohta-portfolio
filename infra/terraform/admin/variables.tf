# 手元から渡す値。値そのものは terraform.tfvars（公開リポジトリに含めない）に書く。

variable "billing_account_id" {
  description = "対象の請求先アカウント ID"
  type        = string
}

variable "admin_project_id" {
  description = "課金の自動停止と予算を管理する、管理用プロジェクトの ID"
  type        = string
}

variable "prod_project_id" {
  description = "ポートフォリオ本番プロジェクトの ID"
  type        = string

  validation {
    condition     = var.prod_project_id != var.admin_project_id
    error_message = "prod_project_id に admin_project_id と同じ値は入れられない（管理用は自動停止しないため）。"
  }
}

variable "budget_id" {
  description = "手動で作成した既存予算の ID（import ブロックでのみ使う）"
  type        = string
}

variable "simulate" {
  description = "true のときは請求先アカウントのリンクを解除せず、ログと通知だけを行う。動作確認後に false へ切り替える"
  type        = bool
  default     = true
}

variable "egress_simulate" {
  description = "true のときは送信量が上限を超えても VM を停止せず、テスト通知だけを送る"
  type        = bool
  default     = true
  nullable    = false
}

variable "egress_stop_bytes" {
  description = "直近 24 時間の送信量がこのバイト数を超えたら VM を停止する"
  type        = number
  default     = 5368709120
  nullable    = false

  validation {
    condition     = var.egress_stop_bytes >= 1 && var.egress_stop_bytes <= 5368709120 && floor(var.egress_stop_bytes) == var.egress_stop_bytes
    error_message = "egress_stop_bytes は 1 以上 5368709120（5GiB）以下の整数にしてください。"
  }
}

variable "egress_month_stop_bytes" {
  description = "1 か月の送信量がこのバイト数を超えたら VM を停止する"
  type        = number
  default     = 107374182400
  nullable    = false

  validation {
    condition     = var.egress_month_stop_bytes >= 1 && var.egress_month_stop_bytes <= 107374182400 && floor(var.egress_month_stop_bytes) == var.egress_month_stop_bytes
    error_message = "egress_month_stop_bytes は 1 以上 107374182400（100GiB）以下の整数にしてください。"
  }
}

variable "honeypot_guard" {
  description = "ハニーポットの自動遮断の動作モード。off（無効）、simulate（遮断せず通知だけ）、on（自動遮断）から選ぶ"
  type        = string
  default     = "off"
  nullable    = false

  validation {
    condition     = contains(["off", "simulate", "on"], var.honeypot_guard)
    error_message = "honeypot_guard は off、simulate、on のいずれかにしてください。"
  }
}

variable "ops_watch" {
  description = "外からの監視と自動復旧（ops-watch）の動作モード。off（リソースを作らない）、simulate（リセットせずテスト通知と Issue を作る）、on（自動リセットも行う）から選ぶ"
  type        = string
  default     = "off"
  nullable    = false

  validation {
    condition     = contains(["off", "simulate", "on"], var.ops_watch)
    error_message = "ops_watch は off、simulate、on のいずれかにしてください。"
  }
}

variable "ops_site_url" {
  description = "ops-watch が外から確認するヘルスチェック URL（https:// のみ）"
  type        = string
  default     = "https://check.satsukiohta.dev/api/health"
  nullable    = false

  validation {
    condition     = startswith(var.ops_site_url, "https://") && can(regex("^https://[^/\\s]+(/\\S*)?$", var.ops_site_url))
    error_message = "ops_site_url は https:// で始まる有効な URL にしてください。"
  }
}

variable "ops_log_heartbeat_filter" {
  description = "ops-watch が本番 VM からのハートビートログを確認する Cloud Logging フィルター。空ならログの途絶を判定しない"
  type        = string
  default     = ""
  nullable    = false
}

variable "ops_issue_repo" {
  description = "ops-watch が Issue を作成・追記する GitHub リポジトリ（<owner>/<repo>）"
  type        = string
  default     = "Satsuki-Labs/satsukiohta-portfolio-ops"
  nullable    = false

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$", var.ops_issue_repo)) && !endswith(var.ops_issue_repo, "/.") && !endswith(var.ops_issue_repo, "/..")
    error_message = "ops_issue_repo は <owner>/<repo> の形式にしてください。"
  }
}

variable "ops_button" {
  description = "Slack のボタンで本番 VM を停止する関数（ops-button）の動作モード。off（リソースを作らない）、simulate（検証・記録・テスト返信のみ）、on（VM を停止する）から選ぶ"
  type        = string
  default     = "off"
  nullable    = false

  validation {
    condition     = contains(["off", "simulate", "on"], var.ops_button)
    error_message = "ops_button は off、simulate、on のいずれかにしてください。"
  }

  validation {
    condition     = var.ops_button == "off" || (var.ops_watch != "off" && var.ops_button_user_id != "")
    error_message = "ops_button を off 以外にするには、ops_watch が off でなく、ops_button_user_id が空でない必要があります。"
  }
}

variable "ops_button_user_id" {
  description = "ops-button の操作を許可する Slack ユーザー ID（U または W で始まる英大文字と数字）"
  type        = string
  default     = ""
  nullable    = false
  sensitive   = true

  validation {
    condition     = var.ops_button_user_id == "" || can(regex("^[UW][A-Z0-9]+$", var.ops_button_user_id))
    error_message = "ops_button_user_id は空、または U か W で始まる英大文字と数字にしてください。"
  }
}

variable "ops_auto_stop" {
  description = "見覚えのない変更・ログインの通知に返事がないときに、ops-watch から本番 VM を自動停止するかどうか"
  type        = bool
  default     = false
  nullable    = false

  validation {
    condition     = !var.ops_auto_stop || (var.ops_watch == "on" && var.ops_button == "on")
    error_message = "ops_auto_stop を true にできるのは、ops_watch と ops_button がどちらも on のときだけです。"
  }
}

variable "ops_test_alert" {
  description = "ops-watch のボタン付き通知・自動停止を試験するための入力値（空なら無効、値ごとに 1 回だけテスト通知を送る）"
  type        = string
  default     = ""
  nullable    = false

  validation {
    condition     = var.ops_test_alert == "" || can(regex("^[A-Za-z0-9-]{1,32}$", var.ops_test_alert))
    error_message = "ops_test_alert は空、または英数字とハイフンの 32 文字以内にしてください。"
  }

  validation {
    condition     = var.ops_test_alert == "" || var.ops_button != "off"
    error_message = "ops_test_alert を設定できるのは ops_button が off でないときだけです。"
  }
}

variable "ops_prod_detect" {
  description = "本番 VM への見覚えのないログイン、ファイルの変更、承認されていないデプロイを ops-watch で検知するかどうか"
  type        = bool
  default     = false
  nullable    = false

  validation {
    condition     = !var.ops_prod_detect || (var.ops_button != "off" && trimspace(var.ops_log_heartbeat_filter) != "" && length(var.ops_known_logins) > 0 && var.ops_deploy_approver_id != "")
    error_message = "ops_prod_detect を true にできるのは、ops_button が off 以外で、ops_log_heartbeat_filter、ops_known_logins、ops_deploy_approver_id がすべて空でないときだけです。"
  }
}

variable "ops_known_logins" {
  description = "本番 VM への通常のログインとして登録する SSH 鍵のフィンガープリントと接続元 IP アドレスの一覧"
  type        = list(object({ fingerprint = string, addresses = list(string) }))
  default     = []
  nullable    = false
  sensitive   = true

  validation {
    condition     = alltrue([for item in var.ops_known_logins : item != null && item.fingerprint != null && can(regex("^SHA256:[A-Za-z0-9+/]{43}$", item.fingerprint)) && item.addresses != null && length(item.addresses) > 0 && alltrue([for addr in item.addresses : addr != null && trimspace(addr) == addr && !strcontains(addr, "/") && (can(cidrhost("${addr}/32", 0)) || can(cidrhost("${addr}/128", 0)))])])
    error_message = "ops_known_logins の各項目には、SHA256: と 43 文字のフィンガープリント、および 1 件以上の有効な IPv4 または IPv6 アドレス（CIDR 表記不可）を指定してください。"
  }
}

variable "ops_deploy_approver_id" {
  description = "GitHub Actions のデプロイ承認者として照合する GitHub ユーザー ID（数字のみ）"
  type        = string
  default     = ""
  nullable    = false

  validation {
    condition     = var.ops_deploy_approver_id == "" || can(regex("^[0-9]+$", var.ops_deploy_approver_id))
    error_message = "ops_deploy_approver_id は空、または数字だけにしてください。"
  }
}

variable "ops_release_repo" {
  description = "デプロイの承認記録を照合する公開リポジトリ（<owner>/<repo>）"
  type        = string
  default     = "Satsuki-Labs/satsukiohta-portfolio"
  nullable    = false

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$", var.ops_release_repo)) && !endswith(var.ops_release_repo, "/.") && !endswith(var.ops_release_repo, "/..")
    error_message = "ops_release_repo は <owner>/<repo> の形式にしてください。"
  }
}

variable "test_project_id" {
  description = "請求先アカウントのリンク解除を実際に試すための、テスト用の一時プロジェクトの ID。空でないときは停止対象をこのプロジェクトだけにする"
  type        = string
  default     = ""

  validation {
    condition     = var.test_project_id == "" || var.test_project_id != var.admin_project_id
    error_message = "test_project_id に admin_project_id と同じ値は入れられない（管理用は自動停止しないため）。"
  }

  validation {
    condition     = var.test_project_id == "" || var.test_project_id != var.prod_project_id
    error_message = "test_project_id に prod_project_id と同じ値は入れられない（本番を試しで止めないため）。"
  }
}
