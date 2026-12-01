# MSK Serverless (events), OpenSearch (admin read model), ElastiCache Redis (status cache/leases), SQS.
terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}

variable "name_prefix" { type = string }
variable "vpc_id" { type = string }
variable "subnet_ids" { type = list(string) }
variable "allowed_cidrs" { type = list(string) }
variable "redis_node_type" { type = string }
variable "opensearch_version" { type = string }
variable "tags" { type = map(string) }

resource "aws_security_group" "data" {
  name_prefix = "${var.name_prefix}-data-"
  vpc_id      = var.vpc_id

  dynamic "ingress" {
    for_each = [6379, 9098, 443]
    content {
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = var.allowed_cidrs
    }
  }
  tags = var.tags
}

# ---- MSK Serverless (IAM auth). Retention is a per-topic setting managed by the app bootstrap.
resource "aws_msk_serverless_cluster" "events" {
  cluster_name = "${var.name_prefix}-events"

  vpc_config {
    subnet_ids         = var.subnet_ids
    security_group_ids = [aws_security_group.data.id]
  }
  client_authentication {
    sasl {
      iam {
        enabled = true
      }
    }
  }
  tags = var.tags
}

# ---- OpenSearch
resource "aws_opensearch_domain" "admin" {
  domain_name    = "${var.name_prefix}-admin"
  engine_version = var.opensearch_version

  cluster_config {
    instance_type          = "r7g.large.search"
    instance_count         = 3
    zone_awareness_enabled = true
    zone_awareness_config {
      availability_zone_count = 3
    }
  }
  ebs_options {
    ebs_enabled = true
    volume_type = "gp3"
    volume_size = 100
  }
  vpc_options {
    subnet_ids         = var.subnet_ids
    security_group_ids = [aws_security_group.data.id]
  }
  encrypt_at_rest {
    enabled = true
  }
  node_to_node_encryption {
    enabled = true
  }
  domain_endpoint_options {
    enforce_https = true
  }
  tags = var.tags
}

# ---- ElastiCache (Redis replication group, Multi-AZ)
resource "aws_elasticache_subnet_group" "redis" {
  name       = "${var.name_prefix}-redis"
  subnet_ids = var.subnet_ids
}

resource "aws_elasticache_replication_group" "redis" {
  replication_group_id       = "${var.name_prefix}-redis"
  description                = "Corpus status cache, leases and rate limits"
  engine                     = "redis"
  node_type                  = var.redis_node_type
  num_cache_clusters         = 3
  automatic_failover_enabled = true
  multi_az_enabled           = true
  subnet_group_name          = aws_elasticache_subnet_group.redis.name
  security_group_ids         = [aws_security_group.data.id]
  at_rest_encryption_enabled = true
  transit_encryption_enabled = true
  tags                       = var.tags
}

# ---- SQS (ingest/work queues with DLQs)
locals {
  queues = ["ingest", "media-derive", "export"]
}

resource "aws_sqs_queue" "dlq" {
  for_each                  = toset(local.queues)
  name                      = "${var.name_prefix}-${each.key}-dlq"
  message_retention_seconds = 1209600
  tags                      = var.tags
}

resource "aws_sqs_queue" "main" {
  for_each                   = toset(local.queues)
  name                       = "${var.name_prefix}-${each.key}"
  visibility_timeout_seconds = 300
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq[each.key].arn
    maxReceiveCount     = 5
  })
  tags = var.tags
}

output "msk_cluster_arn" {
  value = aws_msk_serverless_cluster.events.arn
}

output "opensearch_endpoint" {
  value = aws_opensearch_domain.admin.endpoint
}

output "redis_endpoint" {
  value = aws_elasticache_replication_group.redis.primary_endpoint_address
}

output "queue_urls" {
  value = { for k, q in aws_sqs_queue.main : k => q.url }
}
