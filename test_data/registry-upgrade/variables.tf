variable "region" {}
variable "environment" {}
variable "role_arn" {
  default = null
}

variable "frontend_subnets" {}
variable "backend_subnets" {}
variable "zone_id" {}

# Only releases from 2.0.0 and the local source take it: earlier releases have no replication_region.
variable "replication_region" {}
