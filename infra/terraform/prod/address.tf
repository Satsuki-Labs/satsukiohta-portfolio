# 本番の VM に付ける固定の外部 IPv6 アドレス（Premium）。
resource "google_compute_address" "web_ipv6" {
  name               = "portfolio-web-ipv6"
  region             = "us-west1"
  address_type       = "EXTERNAL"
  ip_version         = "IPV6"
  ipv6_endpoint_type = "VM"
  subnetwork         = google_compute_subnetwork.main.id
  network_tier       = "PREMIUM"
}
