# 手元から渡す値。値そのものは terraform.tfvars（公開のリポジトリに入れない）に書く。

variable "billing_account_id" {
  description = "対象の請求先アカウント ID"
  type        = string
}

variable "admin_project_id" {
  description = "請求停止の仕組みと予算を管理する、管理用プロジェクトの ID"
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
  description = "true のときは請求を外さずログと通知だけを行う。動作確認後に false へ切り替える"
  type        = bool
  default     = true
}

variable "test_project_id" {
  description = "請求を外す動作を実際に試すための使い捨てプロジェクトの ID。空でないときは停止先をこのプロジェクトだけにする"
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
