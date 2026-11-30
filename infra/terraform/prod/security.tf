# Cloudflare の IP アドレスの一覧（読むだけ）。
data "cloudflare_ip_ranges" "cloudflare" {}

resource "oci_core_security_list" "main" {
  compartment_id = oci_identity_compartment.portfolio.id
  vcn_id         = oci_core_vcn.main.id
  display_name   = "portfolio-sl"

  # 443 番（HTTPS）：Cloudflare の IPv4 の範囲ごとに、ルールを1つずつ作る。
  dynamic "ingress_security_rules" {
    for_each = data.cloudflare_ip_ranges.cloudflare.ipv4_cidrs
    content {
      protocol    = "6" # TCP
      source      = ingress_security_rules.value
      source_type = "CIDR_BLOCK"
      tcp_options {
        min = 443
        max = 443
      }
    }
  }

  # 22 番（SSH）：家の IP アドレスからだけ。変数が空のときは、このルールを作らない。
  dynamic "ingress_security_rules" {
    for_each = var.home_ipv4 == "" ? [] : ["${var.home_ipv4}/32"]
    content {
      protocol    = "6" # TCP
      source      = ingress_security_rules.value
      source_type = "CIDR_BLOCK"
      tcp_options {
        min = 22
        max = 22
      }
    }
  }

  # 経路の MTU を知るための ICMP。Oracle の既定のセキュリティリストと同じ。
  ingress_security_rules {
    protocol    = "1" # ICMP
    source      = "0.0.0.0/0"
    source_type = "CIDR_BLOCK"
    icmp_options {
      type = 3
      code = 4
    }
  }

  # 出る通信は、すべて許す。
  egress_security_rules {
    protocol         = "all"
    destination      = "0.0.0.0/0"
    destination_type = "CIDR_BLOCK"
  }
}
