# 本番の VPC。既存のリソースに合わせ、network_firewall_policy_enforcement_order は既定（AFTER_CLASSIC_FIREWALL）のままにする。
resource "google_compute_network" "main" {
  name                    = "portfolio-vpc"
  auto_create_subnetworks = false
  routing_mode            = "REGIONAL"
}

# 本番のサブネット。import したうえで外部 IPv6（dual-stack）を追加する。
resource "google_compute_subnetwork" "main" {
  name                     = "portfolio-subnet"
  region                   = "us-west1"
  ip_cidr_range            = "10.10.0.0/24"
  network                  = google_compute_network.main.id
  private_ip_google_access = false
  stack_type               = "IPV4_IPV6"
  ipv6_access_type         = "EXTERNAL"
}
