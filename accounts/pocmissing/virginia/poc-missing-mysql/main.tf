// The account "pocmissing" is not in the account list on purpose.
// A pull request with this folder must fail and say that the account is not listed.

resource "aws_db_parameter_group" "this" {
  name        = var.parameter_group_name
  family      = "mysql8.4"
  description = "POC existing parameter group"
}
