# One Aurora PostgreSQL Serverless v2 cluster per shard (count = shard_count) plus the identity cluster.
# Adding a shard = bump shard_count and register it in identity.shards (rebalancer AuroraProvisioner).
terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}

variable "name_prefix" { type = string }
variable "shard_count" { type = number }
variable "vpc_id" { type = string }
variable "db_subnet_group" { type = string }
variable "allowed_cidrs" { type = list(string) }
variable "min_acu" { type = number }
variable "max_acu" { type = number }
variable "engine_version" { type = string }
variable "deletion_protected" { type = bool }
variable "tags" { type = map(string) }

locals {
  clusters = merge(
    { identity = "identity" },
    { for i in range(var.shard_count) : "shard-${i}" => "shard-${i}" }
  )
}

resource "aws_security_group" "db" {
  name_prefix = "${var.name_prefix}-db-"
  vpc_id      = var.vpc_id

  ingress {
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidrs
  }
  tags = var.tags
}

resource "aws_rds_cluster_parameter_group" "pg" {
  name_prefix = "${var.name_prefix}-pg16-"
  family      = "aurora-postgresql16"

  parameter {
    name  = "log_min_duration_statement"
    value = "500"
  }
  tags = var.tags
}

resource "aws_rds_cluster" "this" {
  for_each = local.clusters

  cluster_identifier              = "${var.name_prefix}-${each.key}"
  engine                          = "aurora-postgresql"
  engine_mode                     = "provisioned"
  engine_version                  = var.engine_version
  database_name                   = each.key == "identity" ? "corpus_identity" : "corpus"
  master_username                 = "corpus"
  manage_master_user_password     = true
  db_subnet_group_name            = var.db_subnet_group
  vpc_security_group_ids          = [aws_security_group.db.id]
  db_cluster_parameter_group_name = aws_rds_cluster_parameter_group.pg.name
  storage_encrypted               = true
  backup_retention_period         = 7
  deletion_protection             = var.deletion_protected
  skip_final_snapshot             = !var.deletion_protected

  serverlessv2_scaling_configuration {
    min_capacity = var.min_acu
    max_capacity = var.max_acu
  }
  tags = merge(var.tags, { role = each.key })
}

resource "aws_rds_cluster_instance" "writer" {
  for_each = local.clusters

  identifier           = "${var.name_prefix}-${each.key}-writer"
  cluster_identifier   = aws_rds_cluster.this[each.key].id
  instance_class       = "db.serverless"
  engine               = aws_rds_cluster.this[each.key].engine
  engine_version       = aws_rds_cluster.this[each.key].engine_version
  db_subnet_group_name = var.db_subnet_group
  tags                 = var.tags
}

output "shard_endpoints" {
  value = [for i in range(var.shard_count) : aws_rds_cluster.this["shard-${i}"].endpoint]
}

output "identity_endpoint" {
  value = aws_rds_cluster.this["identity"].endpoint
}
