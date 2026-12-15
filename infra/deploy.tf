resource "oci_identity_policy" "image_pull" {
  compartment_id = var.compartment_id
  name           = "php-cicd-ocir-pull"
  description    = "Allow Container Instances to pull the php-cicd image"
  statements = [
    "Allow any-user to read repos in compartment id ${var.compartment_id} where all {request.principal.type = 'computecontainerinstance', request.principal.compartment.id = '${var.compartment_id}', target.repo.name = '${var.ocir_repository}'}"
  ]
}
