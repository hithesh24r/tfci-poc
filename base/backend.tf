terraform {
  required_version = "~> 1.5"
  backend "s3" {
    bucket       = "StateBucketNametfci-poc-statebucket-qmdxavqbd8k6" // output StateBucketName of the CloudFormation stack
    region       = "us-east-1"
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.75"
    }
  }
}
