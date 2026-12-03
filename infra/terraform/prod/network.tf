# 本番の資源をまとめる入れ物。destroy のときに一緒に消えるよう、enable_delete を付ける。
resource "oci_identity_compartment" "portfolio" {
  compartment_id = var.tenancy_ocid
  name           = "portfolio"
  description    = "portfolio production"
  enable_delete  = true
}

resource "oci_core_vcn" "main" {
  compartment_id = oci_identity_compartment.portfolio.id
  display_name   = "portfolio-vcn"
  cidr_blocks    = ["10.0.0.0/16"]
}

resource "oci_core_internet_gateway" "main" {
  compartment_id = oci_identity_compartment.portfolio.id
  vcn_id         = oci_core_vcn.main.id
  display_name   = "portfolio-igw"
  enabled        = true
}

resource "oci_core_route_table" "main" {
  compartment_id = oci_identity_compartment.portfolio.id
  vcn_id         = oci_core_vcn.main.id
  display_name   = "portfolio-rt"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.main.id
  }
}

resource "oci_core_subnet" "public" {
  compartment_id             = oci_identity_compartment.portfolio.id
  vcn_id                     = oci_core_vcn.main.id
  display_name               = "portfolio-public"
  cidr_block                 = "10.0.0.0/24"
  route_table_id             = oci_core_route_table.main.id
  security_list_ids          = [oci_core_security_list.main.id]
  prohibit_public_ip_on_vnic = false
}

# VCN に付いてくる既定のセキュリティリストは、どこからでも 22 番を許している。
# ルールを1つも書かないことで、中身を空にする。
resource "oci_core_default_security_list" "default" {
  compartment_id             = oci_identity_compartment.portfolio.id
  manage_default_resource_id = oci_core_vcn.main.default_security_list_id
  display_name               = "portfolio-default-empty"
}
