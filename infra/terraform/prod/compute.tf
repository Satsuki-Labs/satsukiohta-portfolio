# 東京の可用性ドメイン（1つだけ）。作る前でも値が決まるよう、テナンシーの OCID で探す。
data "oci_identity_availability_domains" "ads" {
  compartment_id = var.tenancy_ocid
}

# Oracle の公式の Ubuntu 24.04 の x86 用（Minimal ではない通常版）を、新しい順に探す。
# 名前が「Canonical-Ubuntu-24.04-」のすぐ後に数字（日付）が来るものだけにし、
# Arm 用（-aarch64-）と Minimal を外す。
data "oci_core_images" "ubuntu" {
  compartment_id = var.tenancy_ocid
  shape          = "VM.Standard.E2.1.Micro"
  sort_by        = "TIMECREATED"
  sort_order     = "DESC"

  filter {
    name   = "display_name"
    values = ["^Canonical-Ubuntu-24\\.04-[0-9]"]
    regex  = true
  }
}

resource "oci_core_instance" "prod" {
  compartment_id      = oci_identity_compartment.portfolio.id
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[0].name
  display_name        = "portfolio-prod"
  # 東京の A1（Arm）は空きがなく取れなかったため、Always Free の E2.1.Micro（x86、メモリ 1GB）を本番にした。
  # 大きさが決まった形なので、shape_config は書かない。
  shape = "VM.Standard.E2.1.Micro"

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu.images[0].id
    boot_volume_size_in_gbs = 50
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.public.id
    assign_public_ip = true
  }

  metadata = {
    ssh_authorized_keys = file(var.ssh_public_key_path)
  }

  # 新しいイメージが出ても、apply のたびに VM を作り直さない。
  lifecycle {
    ignore_changes = [source_details[0].source_id]
  }
}
