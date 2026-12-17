// Copy this folder to accounts/<account>/<region>/<database> and fill in the names.
// The account name must contain nonprod, stag or prod.

resource "aws_db_parameter_group" "this" {
  name        = var.parameter_group_name
  family      = "mysql8.4"
  description = "POC existing parameter group"
}
