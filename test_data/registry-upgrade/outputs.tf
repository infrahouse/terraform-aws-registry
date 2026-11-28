# Only outputs that both 0.5.0 and the local source have.

output "bucket_name" {
  value = module.registry.bucket_name
}
