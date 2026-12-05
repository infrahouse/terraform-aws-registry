variable "region" {}
variable "environment" {}
variable "role_arn" {
  default = null
}

variable "frontend_subnets" {}
variable "backend_subnets" {}
variable "zone_id" {}

variable "ami_id" {
  default = null
}
