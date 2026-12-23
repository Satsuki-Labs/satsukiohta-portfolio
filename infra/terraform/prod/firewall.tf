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

# apt のパッケージ取得、Tailscale の管理・中継サーバーへの接続、外部 API へのアクセス。
resource "google_compute_firewall" "egress_web_ipv6" {
  name               = "allow-egress-web-ipv6"
  network            = google_compute_network.main.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = ["::/0"]

  allow {
    protocol = "tcp"
    ports    = ["80", "443"]
  }
}

# Tailscale の STUN と、標準ポートを使う端末への直接接続。
resource "google_compute_firewall" "egress_tailscale_ipv6" {
  name               = "allow-egress-tailscale-ipv6"
  network            = google_compute_network.main.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = ["::/0"]

  allow {
    protocol = "udp"
    ports    = ["3478", "41641"]
  }
}

# DHCPv6 による IPv6 アドレスの取得と更新。
resource "google_compute_firewall" "egress_dhcpv6" {
  name               = "allow-egress-dhcpv6"
  network            = google_compute_network.main.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = ["::/0"]

  allow {
    protocol = "udp"
    ports    = ["547"]
  }
}

# ICMPv6 による経路 MTU 探索と近隣探索。
resource "google_compute_firewall" "egress_icmpv6" {
  name               = "allow-egress-icmpv6"
  network            = google_compute_network.main.id
  direction          = "EGRESS"
  priority           = 1000
  destination_ranges = ["::/0"]

  allow {
    protocol = "58"
  }
}

# 適用中に必要な新規接続を遮断しないよう、許可ルールをすべて作成してから拒否ルールを作成する。
resource "google_compute_firewall" "egress_deny_ipv6" {
  name               = "deny-egress-ipv6"
  network            = google_compute_network.main.id
  direction          = "EGRESS"
  priority           = 65000
  destination_ranges = ["::/0"]
  disabled           = !var.egress_deny_enabled

  deny {
    protocol = "all"
  }

  depends_on = [
    google_compute_firewall.egress_web_ipv6,
    google_compute_firewall.egress_tailscale_ipv6,
    google_compute_firewall.egress_dhcpv6,
    google_compute_firewall.egress_icmpv6,
  ]
}

resource "google_compute_firewall" "egress_deny_ipv4" {
  name               = "deny-egress-ipv4"
  network            = google_compute_network.main.id
  direction          = "EGRESS"
  priority           = 65000
  destination_ranges = ["0.0.0.0/0"]
  disabled           = !var.egress_deny_enabled

  deny {
    protocol = "all"
  }

  depends_on = [
    google_compute_firewall.egress_web_ipv6,
    google_compute_firewall.egress_tailscale_ipv6,
    google_compute_firewall.egress_dhcpv6,
    google_compute_firewall.egress_icmpv6,
  ]
}
