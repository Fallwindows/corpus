output "eks_cluster_name" {
  value = module.eks.cluster_name
}

output "shard_endpoints" {
  description = "Writer endpoint per shard, indexed by shard number."
  value       = module.aurora.shard_endpoints
}

output "identity_endpoint" {
  value = module.aurora.identity_endpoint
}

output "media_bucket" {
  value = module.media.bucket
}

output "media_domain" {
  value = module.media.cloudfront_domain
}

output "kafka_cluster_arn" {
  value = module.streaming.msk_cluster_arn
}

output "opensearch_endpoint" {
  value = module.streaming.opensearch_endpoint
}

output "redis_endpoint" {
  value = module.streaming.redis_endpoint
}

output "queue_urls" {
  value = module.streaming.queue_urls
}
