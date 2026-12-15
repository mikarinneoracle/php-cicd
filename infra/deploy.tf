variable "browser_http_cidr" {
  type    = string
  default = ""

  validation {
    condition     = var.browser_http_cidr == "" || can(cidrnetmask(var.browser_http_cidr))
    error_message = "Use an IPv4 CIDR for the optional browser HTTP rule."
  }
}

resource "oci_core_network_security_group_security_rule" "browser_http" {
  count                     = var.browser_http_cidr == "" ? 0 : 1
  network_security_group_id = oci_core_network_security_group.role["lb"].id
  direction                 = "INGRESS"
  protocol                  = "6"
  source                    = var.browser_http_cidr
  description               = "HTTP access for the live browser demo"

  tcp_options {
    destination_port_range {
      min = 80
      max = 80
    }
  }
}
