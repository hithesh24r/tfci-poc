variable "account_name" {
  description = "Name of the account folder. The workflow passes it in."
  type        = string
}

variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "vpc_env" {
  description = "nonprod, stag or prod"
  type        = string
}
