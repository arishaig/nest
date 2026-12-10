terraform {
  required_version = ">= 1.5"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "0.125.1"
    }
    adguard = {
      source  = "gmichels/adguard"
      version = "1.8.0"
    }
    null = {
      source  = "hashicorp/null"
      version = "3.3.2"
    }
    vultr = {
      source  = "vultr/vultr"
      version = "2.34.0"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.29.0"
    }
  }
}
