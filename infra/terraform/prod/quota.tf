# クォータを Terraform で管理するために Cloud Quotas API を有効にする。
resource "google_project_service" "cloudquotas" {
  service            = "cloudquotas.googleapis.com"
  disable_on_destroy = false
}

# 全リージョンの vCPU の上限を 4 に下げる（e2-micro を 2 vCPU と数え、本番と一時的な e2-micro の 2 台分）。
resource "google_cloud_quotas_quota_preference" "cpus_all_regions" {
  parent               = "projects/${var.project_id}"
  name                 = "compute_googleapis_com-CPUS-ALL-REGIONS-per-project"
  service              = "compute.googleapis.com"
  quota_id             = "CPUS-ALL-REGIONS-per-project"
  ignore_safety_checks = "QUOTA_DECREASE_PERCENTAGE_TOO_HIGH"

  quota_config {
    preferred_value = "4"
  }

  depends_on = [google_project_service.cloudquotas]
}

# 本番 VM のリージョンから、インターネットに送る通信の速さの上限を 10 Mbps に下げる（デフォルトは 20,000 Mbps）。
# 送信量に応じて料金がかかるため。同じリージョンに作る一時的な VM も、この上限を共有する。
resource "google_cloud_quotas_quota_preference" "vm_to_internet_egress" {
  parent               = "projects/${var.project_id}"
  name                 = "compute_googleapis_com-VM-TO-INTERNET-EGRESS-BANDWIDTH-us-west1"
  service              = "compute.googleapis.com"
  quota_id             = "VM-TO-INTERNET-EGRESS-BANDWIDTH-per-project-region"
  dimensions           = { region = "us-west1" }
  ignore_safety_checks = "QUOTA_DECREASE_PERCENTAGE_TOO_HIGH"

  quota_config {
    preferred_value = "10"
  }

  depends_on = [google_project_service.cloudquotas]
}
