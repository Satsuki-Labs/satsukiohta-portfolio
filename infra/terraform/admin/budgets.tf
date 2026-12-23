locals {
  billing_stop_amount_jpy = 3000
  billing_budget_jpy      = 1000
}

# 予算からのプログラムによる通知を受ける Pub/Sub トピック。
# Cloud Billing が発行者権限を自動で付けるため、トピックの IAM は Terraform で上書きしない。
resource "google_pubsub_topic" "billing_guard" {
  project = var.admin_project_id
  name    = "billing-guard"

  depends_on = [google_project_service.admin_apis["pubsub.googleapis.com"]]
}

# 手動で作成した既存の予算を state に import する。
import {
  to = google_billing_budget.portfolio
  id = "billingAccounts/${var.billing_account_id}/budgets/${var.budget_id}"
}

# ポートフォリオ（本番 + 管理用）の予算。費用から無料枠のみを差し引き、特典クレジットは差し引かない。
resource "google_billing_budget" "portfolio" {
  billing_account = var.billing_account_id
  display_name    = "portfolio"

  budget_filter {
    projects = [
      "projects/${data.google_project.prod.number}",
      "projects/${data.google_project.admin.number}",
    ]
    credit_types_treatment = "INCLUDE_SPECIFIED_CREDITS"
    credit_types           = ["FREE_TIER"]
  }

  amount {
    specified_amount {
      currency_code = "JPY"
      units         = tostring(local.billing_budget_jpy)
    }
  }

  threshold_rules {
    threshold_percent = 0.8
    spend_basis       = "CURRENT_SPEND"
  }

  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "CURRENT_SPEND"
  }

  threshold_rules {
    threshold_percent = 1.5
    spend_basis       = "CURRENT_SPEND"
  }

  threshold_rules {
    threshold_percent = local.billing_stop_amount_jpy / local.billing_budget_jpy
    spend_basis       = "CURRENT_SPEND"
  }

  all_updates_rule {
    pubsub_topic                   = google_pubsub_topic.billing_guard.id
    schema_version                 = "1.0"
    disable_default_iam_recipients = false
  }

  depends_on = [google_project_service.admin_apis["billingbudgets.googleapis.com"]]
}
