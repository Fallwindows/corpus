variable "region" {
  type    = string
  default = "us-west-2"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "eks_version" {
  type    = string
  default = "1.31"
}

variable "shard_count" {
  description = "Number of Aurora shard clusters (the identity cluster is always created in addition)."
  type        = number
  default     = 4
}

variable "aurora_min_acu" {
  type    = number
  default = 0.5
}

variable "aurora_max_acu" {
  type    = number
  default = 64
}

variable "aurora_engine_version" {
  type    = string
  default = "16.4"
}

variable "media_object_lock_days" {
  type    = number
  default = 30
}

variable "cloudfront_public_key_pem" {
  description = "PEM public key whose private half signs CloudFront URLs (held by the API)."
  type        = string
  default     = ""
}

variable "redis_node_type" {
  type    = string
  default = "cache.r7g.large"
}

variable "opensearch_version" {
  type    = string
  default = "OpenSearch_2.17"
}
