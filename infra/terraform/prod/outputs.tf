# 本番の VM に付けた固定の外部 IPv6 アドレス。
output "web_ipv6" {
  description = "本番の VM に付けた固定の外部 IPv6 アドレス"
  value       = google_compute_address.web_ipv6.address
  sensitive   = true
}
