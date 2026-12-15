resource "oci_identity_policy" "image_pull" {
  compartment_id = var.compartment_id
  name           = "php-cicd-ocir-pull"
  description    = "Allow Container Instances to pull the php-cicd image"
  statements = [
    "Allow any-user to read repos in compartment id ${var.compartment_id} where all {request.principal.type = 'computecontainerinstance', request.principal.compartment.id = '${var.compartment_id}', target.repo.name = '${var.ocir_repository}'}"
  ]
}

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
