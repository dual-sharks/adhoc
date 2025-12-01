terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

########################
# Variables
########################

variable "aws_region" {
  type        = string
  description = "AWS region to deploy resources into"
  default     = "us-east-1"
}

variable "az_a" {
  type        = string
  description = "Primary availability zone"
  default     = "us-east-1a"
}

variable "az_b" {
  type        = string
  description = "Secondary availability zone"
  default     = "us-east-1b"
}

variable "ssh_ingress_cidr" {
  type        = string
  description = "CIDR block allowed to SSH into the restore host"
  default     = "0.0.0.0/0"
}

variable "db_instance_class" {
  type        = string
  description = "RDS instance class for the USAspending database"
  default     = "db.m6i.xlarge"
}

variable "db_master_username" {
  type        = string
  description = "Master username for the USAspending RDS instance"
  default     = "masteruser"
}

variable "db_master_password" {
  type        = string
  description = "Master password for the USAspending RDS instance"
  sensitive   = true
}

########################
# VPC + Subnets
########################

resource "aws_vpc" "usaspending" {
  cidr_block           = "10.0.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = "usaspending-vpc"
  }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.usaspending.id

  tags = {
    Name = "usaspending-igw"
  }
}

# Public subnet for EC2 (AZ a)
resource "aws_subnet" "public_a" {
  vpc_id                  = aws_vpc.usaspending.id
  cidr_block              = "10.0.1.0/24"
  availability_zone       = var.az_a
  map_public_ip_on_launch = true

  tags = {
    Name = "usaspending-public-a"
  }
}

# Private subnets for RDS (two AZs, as RDS requires)
resource "aws_subnet" "private_a" {
  vpc_id            = aws_vpc.usaspending.id
  cidr_block        = "10.0.2.0/24"
  availability_zone = var.az_a

  tags = {
    Name = "usaspending-private-a"
  }
}

resource "aws_subnet" "private_b" {
  vpc_id            = aws_vpc.usaspending.id
  cidr_block        = "10.0.3.0/24"
  availability_zone = var.az_b
  tags = {
    Name = "usaspending-private-b"
  }
}

# Route table for public subnet -> Internet
resource "aws_route_table" "public" {
  vpc_id = aws_vpc.usaspending.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }

  tags = {
    Name = "usaspending-public-rt"
  }
}

resource "aws_route_table_association" "public_a" {
  subnet_id      = aws_subnet.public_a.id
  route_table_id = aws_route_table.public.id
}

########################
# Security Groups
########################

# EC2 SG: allow SSH from your IP, all outbound
resource "aws_security_group" "ec2" {
  name        = "usaspending-ec2-sg"
  description = "EC2 restore host SG"
  vpc_id      = aws_vpc.usaspending.id

  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.ssh_ingress_cidr]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "usaspending-ec2-sg"
  }
}

# RDS SG: allow Postgres only from EC2 SG
resource "aws_security_group" "rds" {
  name        = "usaspending-rds-sg"
  description = "RDS Postgres SG"
  vpc_id      = aws_vpc.usaspending.id

  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.ec2.id]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "usaspending-rds-sg"
  }
}

########################
# DB Subnet Group
########################

resource "aws_db_subnet_group" "this" {
  name       = "usaspending-db-subnet-group"
  subnet_ids = [aws_subnet.private_a.id, aws_subnet.private_b.id]

  tags = {
    Name = "usaspending-db-subnet-group"
  }
}

########################
# RDS PostgreSQL
########################

resource "aws_db_instance" "usaspending" {
  identifier = "usaspending-rds-13"

  engine            = "postgres"
  engine_version    = "13.11"         # or other 13.x
  instance_class    = var.db_instance_class
  allocated_storage = 3500            # 3.5 TB

  db_name  = "datastore_api"
  username = var.db_master_username
  password = var.db_master_password

  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.rds.id]

  storage_type          = "gp3"
  publicly_accessible   = false
  backup_retention_period = 7
  skip_final_snapshot   = true

  deletion_protection = false

  tags = {
    Name = "usaspending-rds"
  }
}

########################
# IAM Role for EC2 (S3 read)
########################

data "aws_iam_policy_document" "ec2_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "restore_role" {
  name               = "UsaspendingRestoreHostRole"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json
}

# Attach S3 read-only
resource "aws_iam_role_policy_attachment" "s3_readonly" {
  role       = aws_iam_role.restore_role.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonS3ReadOnlyAccess"
}

resource "aws_iam_instance_profile" "restore_profile" {
  name = "UsaspendingRestoreHostInstanceProfile"
  role = aws_iam_role.restore_role.name
}

########################
# EC2 Restore Host
########################

variable "ubuntu_ami_id" {
  type        = string
  description = "Ubuntu 22.04 AMI ID"
}

variable "ec2_key_name" {
  type    = string
  description = "Existing EC2 key pair name to use for SSH"
}

locals {
  s3_bucket = "usa-spending-data-dump"
  s3_key    = "usa-spending/usaspending-db_20251106.zip"
}

resource "aws_instance" "restore_host" {
  ami                         = var.ubuntu_ami_id
  instance_type               = "t3.large"
  subnet_id                   = aws_subnet.public_a.id
  vpc_security_group_ids      = [aws_security_group.ec2.id]
  associate_public_ip_address = true

  iam_instance_profile = aws_iam_instance_profile.restore_profile.name
  key_name             = var.ec2_key_name

  user_data = <<-EOF
    #!/bin/bash
    set -euo pipefail

    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y postgresql-client unzip awscli

    mkdir -p /dump/data0
    cd /dump/data0

    # Download the USAspending PostgreSQL dump from S3
    aws s3 cp s3://${local.s3_bucket}/${local.s3_key} usaspending-db_20251106.zip

    # Unzip to get the directory-format dump (pruned_data_store__api_dump)
    unzip usaspending-db_20251106.zip

    export DBUSER="${aws_db_instance.usaspending.username}"
    export DBPASSWORD="${aws_db_instance.usaspending.password}"
    export DBHOST="${aws_db_instance.usaspending.address}"
    export DBPORT="5432"
    export DBNAME="${aws_db_instance.usaspending.db_name}"
    export CONN="postgresql://${DBUSER}:${DBPASSWORD}@${DBHOST}:${DBPORT}"

    export DUMP_DIR="/dump/data0"
    export DUMP="${DUMP_DIR}/pruned_data_store__api_dump"

    # Create DB (drop if exists)
    psql "$CONN/postgres" -c "DROP DATABASE IF EXISTS $DBNAME;"
    psql "$CONN/postgres" -c "CREATE DATABASE $DBNAME;"

    # Build list of all objects EXCEPT materialized view data
    pg_restore --list "$DUMP" | sed '/MATERIALIZED VIEW DATA/d' > "${DUMP_DIR}/restore.list"

    # Restore all non-MV data (matches USAspending restore docs from their database download page)
    pg_restore \
      --format=directory \
      --jobs=16 \
      --dbname="$CONN/$DBNAME" \
      --verbose \
      --exit-on-error \
      --no-owner \
      --use-list="${DUMP_DIR}/restore.list" \
      "$DUMP"

    # Analyze after base tables loaded
    psql "$CONN/$DBNAME" -c "ANALYZE VERBOSE;"

    # OPTIONAL: restore materialized view data
    # pg_restore --list "$DUMP" | grep "MATERIALIZED VIEW DATA" > "${DUMP_DIR}/refresh.list"
    # pg_restore \
    #   --format=directory \
    #   --jobs=16 \
    #   --dbname="$CONN/$DBNAME" \
    #   --verbose \
    #   --exit-on-error \
    #   --no-owner \
    #   --use-list="${DUMP_DIR}/refresh.list" \
    #   "$DUMP"

    # Progress logs available in /var/log/cloud-init-output.log
  EOF

  tags = {
    Name = "usaspending-restore-host"
  }
}

output "vpc_id" {
  value = aws_vpc.usaspending.id
}

output "rds_endpoint" {
  value = aws_db_instance.usaspending.address
}

output "restore_host_public_ip" {
  value = aws_instance.restore_host.public_ip
}