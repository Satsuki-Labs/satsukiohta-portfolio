# 本番の VM に使う Ubuntu 24.04 LTS（AMD64）の最新イメージを取得する。
data "google_compute_image" "ubuntu_2404" {
  project = "ubuntu-os-cloud"
  family  = "ubuntu-2404-lts-amd64"
}

# 本番の VM。外部 IPv4 は付けず、固定の外部 IPv6 と Tailscale で運用する。
# 既定ではサービスアカウントを付けず、log_shipping_enabled が true のときだけログ送信用の専用サービスアカウントを割り当てる。
resource "google_compute_instance" "web" {
  name                      = "portfolio-web"
  machine_type              = "e2-micro"
  zone                      = "us-west1-b"
  tags                      = ["portfolio-web"]
  allow_stopping_for_update = var.log_shipping_enabled ? true : null

  # 誤って削除しないよう削除保護を有効にする。再作成するときは先に false にして apply する。
  deletion_protection = true

  boot_disk {
    initialize_params {
      image = data.google_compute_image.ubuntu_2404.self_link
      size  = 20
      type  = "pd-standard"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.main.id
    stack_type = "IPV4_IPV6"

    ipv6_access_config {
      network_tier                = "PREMIUM"
      external_ipv6               = google_compute_address.web_ipv6.address
      external_ipv6_prefix_length = 96
    }
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  dynamic "service_account" {
    for_each = var.log_shipping_enabled ? [1] : []
    content {
      email  = google_service_account.log_ship[0].email
      scopes = ["https://www.googleapis.com/auth/logging.write"]
    }
  }

  # OS Login とプロジェクトの SSH 鍵は無効にする。
  # シリアルコンソールを開けるときだけ、接続確認用の ssh-keys をメタデータに登録する。
  metadata = merge(
    {
      user-data = templatefile("${path.module}/cloud-init.yaml.tftpl", {
        admin_username       = var.admin_username
        serial_password_hash = var.serial_password_hash
        ssh_public_key       = trimspace(file(var.ssh_public_key_path))
        tailscale_auth_key   = var.tailscale_auth_key
      })
      enable-oslogin         = "FALSE"
      block-project-ssh-keys = "TRUE"
      serial-port-enable     = var.serial_port_enable ? "TRUE" : "FALSE"
    },
    var.serial_port_enable ? {
      ssh-keys = "${var.admin_username}:${trimspace(file(var.ssh_public_key_path))}"
    } : {}
  )

  # 新しいイメージが公開されても、Tailscale の認証キーを変更しても、VM を再作成しない。
  lifecycle {
    ignore_changes = [
      boot_disk[0].initialize_params[0].image,
      metadata["user-data"],
    ]
  }
}
