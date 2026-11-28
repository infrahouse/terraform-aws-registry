# Add your outputs here

output "registry_url" {
  value = module.registry.registry_url
}

output "asg_name" {
  value = module.registry.asg_name
}
