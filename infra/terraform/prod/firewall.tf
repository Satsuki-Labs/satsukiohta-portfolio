# Cloudflare の IPv6 の IP レンジからだけ TCP 443 を受け付ける。
# 一覧が変わると plan に差分が出るので、内容を確認してから apply し、VM 内の ipset と Nginx の set_real_ip_from も合わせて更新する。
resource "google_compute_firewall" "cloudflare_https" {
  name      = "allow-cloudflare-https"
  network   = google_compute_network.main.id
  direction = "INGRESS"

  allow {
    protocol = "tcp"
    ports    = ["443"]
  }

  source_ranges = data.cloudflare_ip_ranges.cloudflare.ipv6_cidrs
  target_tags   = ["portfolio-web"]
}
