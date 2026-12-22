# CPU のクォータを Terraform で管理するために Cloud Quotas API を有効にする。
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
