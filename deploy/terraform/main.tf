# AWS reference architecture for Corpus. SKELETON: never applied by this repo.
terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }
}

provider "aws" {
  region = var.region
}

# CloudFront WAF web ACLs must live in us-east-1.
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
}

data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  azs  = slice(data.aws_availability_zones.available.names, 0, 3)
  name = "corpus-${var.environment}"
  tags = {
    project     = "corpus"
    environment = var.environment
  }
}

# ---------------------------------------------------------------- network (VPC, 3 AZ)
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.13"

  name = local.name
  cidr = var.vpc_cidr
  azs  = local.azs

  private_subnets  = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 4, i)]
  public_subnets   = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, 200 + i)]
  database_subnets = [for i, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, 100 + i)]

  enable_nat_gateway           = true
  one_nat_gateway_per_az       = true
  create_database_subnet_group = true

  private_subnet_tags = {
    "karpenter.sh/discovery" = local.name
  }
  tags = local.tags
}

# ---------------------------------------------------------------- compute (EKS + Karpenter)
module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.24"

  cluster_name    = local.name
  cluster_version = var.eks_version
  vpc_id          = module.vpc.vpc_id
  subnet_ids      = module.vpc.private_subnets

  cluster_endpoint_public_access           = true
  enable_cluster_creator_admin_permissions = true

  # Small managed node group hosts Karpenter + KEDA; application nodes are Karpenter-provisioned.
  eks_managed_node_groups = {
    system = {
      instance_types = ["m7g.large"]
      ami_type       = "AL2023_ARM_64_STANDARD"
      min_size       = 2
      max_size       = 3
      desired_size   = 2
      labels         = { "corpus/pool" = "system" }
    }
  }

  node_security_group_tags = {
    "karpenter.sh/discovery" = local.name
  }
  tags = local.tags
}

module "karpenter" {
  source  = "terraform-aws-modules/eks/aws//modules/karpenter"
  version = "~> 20.24"

  cluster_name          = module.eks.cluster_name
  enable_v1_permissions = true

  node_iam_role_additional_policies = {
    ssm = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  }
  tags = local.tags
}

# ---------------------------------------------------------------- data stores
module "aurora" {
  source = "./modules/aurora_shards"

  name_prefix        = local.name
  shard_count        = var.shard_count
  vpc_id             = module.vpc.vpc_id
  db_subnet_group    = module.vpc.database_subnet_group_name
  allowed_cidrs      = module.vpc.private_subnets_cidr_blocks
  min_acu            = var.aurora_min_acu
  max_acu            = var.aurora_max_acu
  engine_version     = var.aurora_engine_version
  deletion_protected = var.environment == "prod"
  tags               = local.tags
}

module "media" {
  source = "./modules/media"
  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }

  name_prefix          = local.name
  object_lock_days     = var.media_object_lock_days
  cloudfront_key_group = var.cloudfront_public_key_pem
  tags                 = local.tags
}

module "streaming" {
  source = "./modules/streaming"

  name_prefix        = local.name
  vpc_id             = module.vpc.vpc_id
  subnet_ids         = module.vpc.private_subnets
  allowed_cidrs      = module.vpc.private_subnets_cidr_blocks
  redis_node_type    = var.redis_node_type
  opensearch_version = var.opensearch_version
  tags               = local.tags
}
