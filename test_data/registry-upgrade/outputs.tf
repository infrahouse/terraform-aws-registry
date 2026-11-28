# Only outputs that the released versions and the local source all have.

output "bucket_name" {
  value = module.registry.bucket_name
}
