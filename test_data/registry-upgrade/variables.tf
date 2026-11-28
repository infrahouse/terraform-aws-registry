variable "region" {}
variable "role_arn" {
  default = null
}

variable "frontend_subnets" {}
variable "backend_subnets" {}
variable "zone_id" {}

# Only the module block for the local source uses it: the releases have no replication_region.
variable "replication_region" {}
