// Existing parameter group poc-prod-mysql, created outside Terraform and imported here.

resource "aws_db_parameter_group" "this" {
  name        = var.parameter_group_name
  family      = "mysql8.4"
  description = "POC existing parameter group"
}
