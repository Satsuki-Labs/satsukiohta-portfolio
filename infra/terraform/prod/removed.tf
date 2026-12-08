# 本番の state に残っている Oracle の資源（ハニーポットになる）を、消さずに管理から外す。
# 段1の apply が済んだら、このファイルごと消す。

removed {
  from = oci_identity_compartment.portfolio

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_vcn.main

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_internet_gateway.main

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_route_table.main

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_subnet.public

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_default_security_list.default

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_security_list.main

  lifecycle {
    destroy = false
  }
}

removed {
  from = oci_core_instance.prod

  lifecycle {
    destroy = false
  }
}
