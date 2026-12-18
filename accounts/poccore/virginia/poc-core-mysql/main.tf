// Existing parameter group poc-core-mysql, created outside Terraform and imported here.
// The account name has no nonprod, stag or prod in it: the environment comes from the account list.

resource "aws_db_parameter_group" "this" {
  name        = var.parameter_group_name
  family      = "mysql8.4"
  description = "POC existing parameter group"
}
