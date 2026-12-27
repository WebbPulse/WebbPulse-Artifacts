terraform {
  required_version = ">= 1.16.3, <= 1.16.5"

  required_providers {
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }

    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.100, < 7.0"
    }

    awscc = {
      source  = "hashicorp/awscc"
      version = ">= 1.105, < 2.0"
    }
  }
}
