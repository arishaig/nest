# ──────────────────────────────────────────────
# AdGuard Secondary — DNS Rewrites & Configuration
# Mirrors adguard.tf exactly
# ──────────────────────────────────────────────

resource "adguard_rewrite" "dns_secondary" {
  provider = adguard.secondary
  for_each = local.dns_rewrites
  domain   = each.key
  answer   = each.value

  depends_on = [proxmox_virtual_environment_container.dns_secondary]
}

resource "adguard_config" "secondary" {
  provider = adguard.secondary

  # fallback_dns: Unbound dead or wedged (2026-11-29: NVMe dropped, AdGuard
  # SERVFAILed every uncached name for 10 h and clients do not fail over on
  # SERVFAIL), so answer through the other Pi's Unbound. Its Unbound, not its
  # AdGuard, so two broken resolvers cannot fall back to each other in a loop.
  # Needs unbound.conf.j2's LAN listener deployed first. upstream_timeout is 2 s:
  # at 3 s a lookup with the local Unbound stopped took 3-4 s and one failed
  # (2026-11-29 test), too close to the ~5 s a client waits.
  dns = {
    upstream_dns              = ["127.0.0.1:5335"]
    fallback_dns              = ["192.168.7.7:5335"]
    upstream_timeout          = 2
    bootstrap_dns             = ["127.0.0.1:5335", "::1:5335"]
    rate_limit                = 0
    blocking_mode             = "refused"
    cache_size                = 4194304
    cache_ttl_min             = 0
    cache_ttl_max             = 0
    cache_optimistic          = true
    dnssec_enabled            = true
    use_private_ptr_resolvers = true
    local_ptr_upstreams       = ["127.0.0.1:5335"]
    allowed_clients = [
      "192.168.1.0/24",
      "192.168.2.0/24",
      "192.168.3.0/24",
      "192.168.4.0/24",
      "192.168.7.0/24",
    ]
  }

  stats = {
    enabled         = true
    interval        = 2160
    ignored_enabled = false
  }

  filtering = {
    enabled         = true
    update_interval = 24
  }

  dhcp = {
    enabled   = false
    interface = ""
    ipv4_settings = {
      gateway_ip     = "10.0.0.1"
      subnet_mask    = "255.255.255.0"
      range_start    = "10.0.0.100"
      range_end      = "10.0.0.200"
      lease_duration = 86400
    }
    ipv6_settings = {
      range_start    = "fe80::"
      lease_duration = 86400
    }
  }

  querylog = {
    enabled         = true
    interval        = 2160
    ignored_enabled = false
  }

  tls = {
    enabled           = true
    server_name       = "dns2.arishaig.site"
    force_https       = true
    port_https        = 443
    port_dns_over_tls = 853
    certificate_chain = "/opt/AdGuardHome/ssl/fullchain.pem"
    private_key       = "/opt/AdGuardHome/ssl/privkey.pem"
    serve_plain_dns   = true
  }

  depends_on = [proxmox_virtual_environment_container.dns_secondary]
}

resource "adguard_user_rules" "secondary" {
  provider = adguard.secondary
  rules = [
    "@@||stats.grafana.org^",
  ]
}

resource "adguard_list_filter" "hagezi_pro_secondary" {
  provider = adguard.secondary
  name     = "HaGeZi's Pro Blocklist"
  url      = "https://adguardteam.github.io/HostlistsRegistry/assets/filter_48.txt"
  enabled  = true

  depends_on = [proxmox_virtual_environment_container.dns_secondary]
}

resource "adguard_list_filter" "hagezi_gambling_secondary" {
  provider = adguard.secondary
  name     = "HaGeZi's Gambling Blocklist"
  url      = "https://adguardteam.github.io/HostlistsRegistry/assets/filter_47.txt"
  enabled  = true

  depends_on = [proxmox_virtual_environment_container.dns_secondary]
}

resource "adguard_list_filter" "hagezi_threat_intel_secondary" {
  provider = adguard.secondary
  name     = "HaGeZi's Threat Intelligence Feeds"
  url      = "https://adguardteam.github.io/HostlistsRegistry/assets/filter_44.txt"
  enabled  = true

  depends_on = [proxmox_virtual_environment_container.dns_secondary]
}
