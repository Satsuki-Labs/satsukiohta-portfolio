# GitHub Actions が署名付きの配布用アーカイブと bundle を置き、
# 本番 VM が R2 中継用 Worker（未実装）を通して読み取るためのバケット。
# latest を上書きするため、バケットロックは付けない。
resource "cloudflare_r2_bucket" "dist" {
  account_id    = data.cloudflare_zone.main.account.id
  name          = "portfolio-dist"
  location      = "wnam"
  storage_class = "Standard"
}
