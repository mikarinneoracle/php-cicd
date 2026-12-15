terraform {
  required_version = ">= 1.15, < 2.0"

  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "9.15.0"
    }
  }

  backend "oci" {
    key = "php-cicd/terraform.tfstate"
  }
}

provider "oci" {}

variable "compartment_id" {
  type = string

  validation {
    condition     = startswith(var.compartment_id, "ocid1.compartment.")
    error_message = "Use the compartment OCID."
  }
}

variable "mysql_admin_password" {
  type      = string
  sensitive = true

  validation {
    condition     = length(var.mysql_admin_password) >= 8 && length(var.mysql_admin_password) <= 32
    error_message = "Use an OCI MySQL admin password of 8 to 32 characters."
  }
}

variable "cache_password" {
  type      = string
  sensitive = true

  validation {
    condition     = length(var.cache_password) >= 24
    error_message = "Use a generated password of at least 24 characters."
  }
}

variable "mysql_certificate_id" {
  type    = string
  default = ""
}

variable "ocir_repository" {
  type    = string
  default = "php-cicd"
}

data "oci_identity_availability_domains" "current" {
  compartment_id = var.compartment_id
}

resource "oci_mysql_mysql_db_system" "app" {
  compartment_id          = var.compartment_id
  availability_domain     = data.oci_identity_availability_domains.current.availability_domains[0].name
  display_name            = "php-cicd-mysql"
  shape_name              = "MySQL.2"
  data_storage_size_in_gb = 64
  subnet_id               = oci_core_subnet.private["data"].id
  nsg_ids                 = [oci_core_network_security_group.role["mysql"].id]
  hostname_label          = "mysql"
  admin_username          = "phpadmin"
  admin_password          = var.mysql_admin_password
  is_highly_available     = false

  dynamic "secure_connections" {
    for_each = var.mysql_certificate_id == "" ? [] : [var.mysql_certificate_id]
    content {
      certificate_generation_type = "BYOC"
      certificate_id              = secure_connections.value
    }
  }

  backup_policy {
    is_enabled        = true
    retention_in_days = 7
  }
}

resource "oci_redis_redis_cluster" "sessions" {
  compartment_id     = var.compartment_id
  display_name       = "php-cicd-sessions"
  subnet_id          = oci_core_subnet.private["data"].id
  nsg_ids            = [oci_core_network_security_group.role["cache"].id]
  cluster_mode       = "NONSHARDED"
  node_count         = 2
  node_memory_in_gbs = 2
  software_version   = "VALKEY 8.1"
}

resource "oci_redis_oci_cache_user" "sessions" {
  compartment_id = var.compartment_id
  name           = "default"
  description    = "PHP session storage on its dedicated cluster"
  acl_string     = "allkeys allcommands allchannels"
  status         = "ON"

  authentication_mode {
    authentication_type = "PASSWORD"
    hashed_passwords    = [sha256(var.cache_password)]
  }
}

resource "oci_redis_redis_cluster_attach_oci_cache_user" "sessions" {
  redis_cluster_id = oci_redis_redis_cluster.sessions.id
  oci_cache_users  = [oci_redis_oci_cache_user.sessions.id]
}

resource "oci_artifacts_container_repository" "app" {
  compartment_id = var.compartment_id
  display_name   = var.ocir_repository
  is_public      = false
}

output "runtime" {
  value = {
    vcn_id         = oci_core_vcn.app.id
    app_subnet_id  = oci_core_subnet.private["app"].id
    app_nsg_id     = oci_core_network_security_group.role["app"].id
    lb_subnet_id   = oci_core_subnet.lb.id
    lb_nsg_id      = oci_core_network_security_group.role["lb"].id
    mysql_host     = "mysql.${oci_core_subnet.private["data"].dns_label}.${oci_core_vcn.app.dns_label}.oraclevcn.com"
    cache_host     = oci_redis_redis_cluster.sessions.primary_fqdn
    ocir_namespace = oci_artifacts_container_repository.app.namespace
    ocir_repo      = oci_artifacts_container_repository.app.display_name
  }
}
