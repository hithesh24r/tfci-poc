// Existing parameter group poc-nonprod-mysql, created outside Terraform and imported here. Now managed by Terraform.

resource "aws_db_parameter_group" "this" {
  name        = var.parameter_group_name
  family      = "mysql8.4"
  description = "POC existing parameter group"
}
