terraform {
  required_version = ">=1.10"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~>9.0"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~>5.0"
    }
  }
}