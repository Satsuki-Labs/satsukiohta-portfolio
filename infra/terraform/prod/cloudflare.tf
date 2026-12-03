# satsukiohta.dev（ゾーンの頂点）を Cloudflare のプロキシ経由で本番 VM に向ける A レコード。
# Cloudflare provider v5 では name = "@" だと state が揺れて毎回差分が出る報告があるため、ドメイン名で書く。
resource "cloudflare_dns_record" "root_a" {
  zone_id = var.cloudflare_zone_id
  name    = "satsukiohta.dev"
  type    = "A"
  content = oci_core_instance.prod.public_ip
  proxied = true
  ttl     = 1 # 1 は「自動」
}

# SSL/TLS 暗号化モードを Full (strict) にする。
resource "cloudflare_zone_setting" "ssl" {
  zone_id    = var.cloudflare_zone_id
  setting_id = "ssl"
  value      = "strict"
}
