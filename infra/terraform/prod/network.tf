# 手で作った VPC とサブネットを取り込む。
# 取り込みの apply が済んだら、この2つのブロックを消す（消すのは別のコミット）。
import {
  to = google_compute_network.main
  id = "projects/${var.project_id}/global/networks/portfolio-vpc"
}

import {
  to = google_compute_subnetwork.main
  id = "projects/${var.project_id}/regions/us-west1/subnetworks/portfolio-subnet"
}

# 本番の VPC。既存の資源に合わせ、network_firewall_policy_enforcement_order は既定（AFTER_CLASSIC_FIREWALL）のままにする。
resource "google_compute_network" "main" {
  name                    = "portfolio-vpc"
  auto_create_subnetworks = false
  routing_mode            = "REGIONAL"
}

# 本番のサブネット。取り込んだうえで外部の IPv6（dual-stack）を足す。
resource "google_compute_subnetwork" "main" {
  name                     = "portfolio-subnet"
  region                   = "us-west1"
  ip_cidr_range            = "10.10.0.0/24"
  network                  = google_compute_network.main.id
  private_ip_google_access = false
  stack_type               = "IPV4_IPV6"
  ipv6_access_type         = "EXTERNAL"
}
