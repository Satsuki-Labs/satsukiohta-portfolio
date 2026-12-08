# satsukiohta.dev（ゾーンの頂点）を Cloudflare のプロキシ経由で Oracle の VM に向ける A レコード。
# 公開（工程 2-13）のときにこのレコードを消し、本番の固定 IPv6 を指す AAAA レコードに替える。
# Cloudflare provider v5 では name = "@" だと state が揺れて毎回差分が出る報告があるため、ドメイン名で書く。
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
