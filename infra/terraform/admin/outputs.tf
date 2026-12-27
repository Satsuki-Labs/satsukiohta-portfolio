# バケット名・トピック名・予算名にはプロジェクト ID や請求先アカウント ID が含まれるため sensitive にする。
# 取り出すときは terraform output -raw <名前>。

output "config_bucket_name" {
  description = "notify.json、egress-notify.json、ops-notify.json、ops-button.json、monthly-limit.json を配置する設定バケットの名前"
  value       = google_storage_bucket.config.name
  sensitive   = true
}

output "state_bucket_name" {
  description = "month-state.json、egress-state.json、ops-state.json、ops-button-state.json を保存する記録バケットの名前"
  value       = google_storage_bucket.state.name
  sensitive   = true
}

output "pubsub_topic_id" {
  description = "予算通知を受ける Pub/Sub トピックの完全な名前"
  value       = google_pubsub_topic.billing_guard.id
  sensitive   = true
}

output "portfolio_budget_name" {
  description = "取り込んだポートフォリオ予算の完全な名前"
  value       = google_billing_budget.portfolio.name
  sensitive   = true
}

output "function_name" {
  description = "請求停止関数の名前"
  value       = google_cloudfunctions2_function.billing_guard.name
}

output "ops_button_url" {
  description = "ops-button 関数の Request URL（ops_button が off のときは null）"
  value       = var.ops_button == "off" ? null : google_cloudfunctions2_function.ops_button[0].service_config[0].uri
  sensitive   = true
}
