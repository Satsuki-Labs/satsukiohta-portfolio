# ゾーンの情報から Cloudflare のアカウント ID を取得する。
data "cloudflare_zone" "main" {
  zone_id = var.cloudflare_zone_id
}

# 本番 VM（IPv6 のみ）から Slack の Incoming Webhook へ通知を中継する Worker。
# secret（SLACK_WEBHOOK_URL・RELAY_KEY）は state に入れないため Terraform には書かず、
# Cloudflare の管理画面で登録する。
# keep_bindings = ["secret_text"] は、再デプロイしても管理画面で登録した secret を残すための設定。
# observability を無効にするのは、リクエストのヘッダーと URL が Cloudflare のログに残らないようにするため。
resource "cloudflare_workers_script" "slack_relay" {
  account_id         = data.cloudflare_zone.main.account.id
  script_name        = "portfolio-slack-relay"
  content_file       = "${path.module}/../../workers/slack-relay/worker.js"
  content_sha256     = filesha256("${path.module}/../../workers/slack-relay/worker.js")
  main_module        = "worker.js"
  compatibility_date = "2026-12-01"
  keep_bindings      = ["secret_text"]

  observability = {
    enabled = false
  }
}

# Worker を workers.dev で公開する（プレビュー URL は無効）。
# script_name にリソース参照を使い、Worker 本体の作成より先に作られないようにする。
resource "cloudflare_workers_script_subdomain" "slack_relay" {
  account_id       = data.cloudflare_zone.main.account.id
  script_name      = cloudflare_workers_script.slack_relay.script_name
  enabled          = true
  previews_enabled = false
}
