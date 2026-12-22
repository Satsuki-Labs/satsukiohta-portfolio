# satsukiohta.dev（ゾーンの頂点）を Cloudflare のプロキシ経由で Oracle の VM に向ける A レコード。
# サイト公開時にこのレコードを削除し、本番の固定 IPv6 を指す AAAA レコードに置き換える。
# Cloudflare provider v5 では name = "@" だと plan のたびに差分が出るという報告があるため、ドメイン名で書く。
resource "cloudflare_dns_record" "root_a" {
  zone_id = var.cloudflare_zone_id
  name    = "satsukiohta.dev"
  type    = "A"
  content = var.oracle_vm_ipv4
  proxied = true
  ttl     = 1 # 1 は「自動」
}

# SSL/TLS 暗号化モードを Full (strict) にする。
resource "cloudflare_zone_setting" "ssl" {
  zone_id    = var.cloudflare_zone_id
  setting_id = "ssl"
  value      = "strict"
}

# 公開前の疎通確認用サブドメイン（check.satsukiohta.dev）を本番の固定 IPv6 に向ける AAAA レコード。
# サイト公開時に satsukiohta.dev に AAAA レコードを追加したら、このレコードは削除する。
resource "cloudflare_dns_record" "check_aaaa" {
  zone_id = var.cloudflare_zone_id
  name    = "check.satsukiohta.dev"
  type    = "AAAA"
  content = google_compute_address.web_ipv6.address
  proxied = true
  ttl     = 1 # 1 は「自動」
}

# Zone 単位の Authenticated Origin Pulls（mTLS）を有効にする。
# 証明書と秘密鍵は state に入れないため Terraform では管理せず、管理画面から手動でアップロードする。
resource "cloudflare_authenticated_origin_pulls_settings" "zone" {
  zone_id = var.cloudflare_zone_id
  enabled = true
}

# Cache Rules。
# 条件に一致したルールは順にすべて適用され、同じ設定は最後に一致したルールの値が有効になるため、
# 全体のキャッシュ設定を先に書き、キャッシュしない API の例外を後に書く（順番を入れ替えない）。
resource "cloudflare_ruleset" "cache" {
  zone_id = var.cloudflare_zone_id
  name    = "portfolio-cache"
  kind    = "zone"
  phase   = "http_request_cache_settings"

  rules = [
    {
      ref         = "cache_respect_origin"
      description = "すべての通信をキャッシュ対象にし、本番の Cache-Control に従わせ、クエリ文字列を無視する"
      expression  = "true"
      action      = "set_cache_settings"
      enabled     = true

      action_parameters = {
        cache = true

        edge_ttl = {
          mode = "respect_origin"
        }

        # 指定しないと、ゾーンの既定の Browser Cache TTL（4 時間）がオリジンの短い値を上書きする。
        browser_ttl = {
          mode = "respect_origin"
        }

        cache_key = {
          custom_key = {
            query_string = {
              exclude = {
                all = true
              }
            }
          }
        }
      }
    },
    {
      ref         = "bypass_dynamic_api"
      description = "動的な確認・計測用 API はキャッシュしない"
      expression  = "(http.request.uri.path eq \"/api/health\") or (http.request.uri.path eq \"/api/visit\") or starts_with(http.request.uri.path, \"/api/rollups/\")"
      action      = "set_cache_settings"
      enabled     = true

      action_parameters = {
        cache = false
      }
    },
  ]
}
