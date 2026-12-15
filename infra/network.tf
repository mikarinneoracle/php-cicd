resource "oci_core_vcn" "app" {
  compartment_id = var.compartment_id
  display_name   = "php-cicd"
  dns_label      = "phpcicd"
  cidr_blocks    = ["10.82.0.0/16"]
}

resource "oci_core_nat_gateway" "app" {
  compartment_id = var.compartment_id
  display_name   = "php-cicd-app"
  vcn_id         = oci_core_vcn.app.id
}

resource "oci_core_internet_gateway" "lb" {
  compartment_id = var.compartment_id
  display_name   = "php-cicd-lb"
  vcn_id         = oci_core_vcn.app.id
}

resource "oci_core_route_table" "app" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.app.id
  display_name   = "php-cicd-app"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_nat_gateway.app.id
  }
}

resource "oci_core_route_table" "lb" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.app.id
  display_name   = "php-cicd-lb"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.lb.id
  }
}

resource "oci_core_security_list" "empty" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.app.id
  display_name   = "php-cicd-use-nsgs"
}

moved {
  from = oci_core_subnet.private["app"]
  to   = oci_core_subnet.app
}

moved {
  from = oci_core_subnet.private["data"]
  to   = oci_core_subnet.cache
}

resource "oci_core_subnet" "app" {
  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.app.id
  display_name               = "php-cicd-app"
  dns_label                  = "app"
  cidr_block                 = "10.82.1.0/24"
  prohibit_public_ip_on_vnic = true
  security_list_ids          = [oci_core_security_list.empty.id]
  route_table_id             = oci_core_route_table.app.id
}

resource "oci_core_subnet" "cache" {
  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.app.id
  display_name               = "php-cicd-data"
  dns_label                  = "data"
  cidr_block                 = "10.82.2.0/24"
  prohibit_public_ip_on_vnic = true
  security_list_ids          = [oci_core_security_list.empty.id]
  route_table_id             = oci_core_vcn.app.default_route_table_id

  lifecycle {
    # OCI Cache attaches its own security list to this subnet.
    ignore_changes = [security_list_ids]
  }
}

resource "oci_core_subnet" "lb" {
  compartment_id    = var.compartment_id
  vcn_id            = oci_core_vcn.app.id
  display_name      = "php-cicd-lb"
  dns_label         = "lb"
  cidr_block        = "10.82.3.0/24"
  route_table_id    = oci_core_route_table.lb.id
  security_list_ids = [oci_core_security_list.empty.id]
}

resource "oci_core_network_security_group" "role" {
  for_each = toset(["app", "cache", "lb"])

  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.app.id
  display_name   = "php-cicd-${each.key}"
}

locals {
  connections = {
    app_to_lb    = { from = "app", to = "lb", port = 80 }
    lb_to_app    = { from = "lb", to = "app", port = 80 }
    app_to_cache = { from = "app", to = "cache", port = 6379 }
  }
}

resource "oci_core_network_security_group_security_rule" "ingress" {
  for_each = local.connections

  network_security_group_id = oci_core_network_security_group.role[each.value.to].id
  direction                 = "INGRESS"
  protocol                  = "6"
  source                    = oci_core_network_security_group.role[each.value.from].id
  source_type               = "NETWORK_SECURITY_GROUP"

  tcp_options {
    destination_port_range {
      min = each.value.port
      max = each.value.port
    }
  }
}

resource "oci_core_network_security_group_security_rule" "egress" {
  for_each = local.connections

  network_security_group_id = oci_core_network_security_group.role[each.value.from].id
  direction                 = "EGRESS"
  protocol                  = "6"
  destination               = oci_core_network_security_group.role[each.value.to].id
  destination_type          = "NETWORK_SECURITY_GROUP"

  tcp_options {
    destination_port_range {
      min = each.value.port
      max = each.value.port
    }
  }
}

resource "oci_core_network_security_group_security_rule" "app_https" {
  network_security_group_id = oci_core_network_security_group.role["app"].id
  direction                 = "EGRESS"
  protocol                  = "6"
  destination               = "0.0.0.0/0"

  tcp_options {
    destination_port_range {
      min = 443
      max = 443
    }
  }
}

resource "oci_core_security_list" "mysql" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.app.id
  display_name   = "php-cicd-mysql"

  ingress_security_rules {
    protocol = "6"
    source   = oci_core_subnet.app.cidr_block

    tcp_options {
      min = 3306
      max = 3306
    }
  }
}

resource "oci_core_subnet" "mysql" {
  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.app.id
  display_name               = "php-cicd-mysql"
  dns_label                  = "mysqldata"
  cidr_block                 = "10.82.4.0/24"
  prohibit_public_ip_on_vnic = true
  security_list_ids          = [oci_core_security_list.mysql.id]
}

resource "oci_core_network_security_group_security_rule" "mysql_egress" {
  network_security_group_id = oci_core_network_security_group.role["app"].id
  direction                 = "EGRESS"
  protocol                  = "6"
  destination               = oci_core_subnet.mysql.cidr_block

  tcp_options {
    destination_port_range {
      min = 3306
      max = 3306
    }
  }
}
