variable "region" {}
variable "role_arn" {
  default = null
}

variable "frontend_subnets" {}
variable "backend_subnets" {}
variable "zone_id" {}

# Only the module block for the local source uses it: 0.5.0 has no replication_region.
variable "replication_region" {}
