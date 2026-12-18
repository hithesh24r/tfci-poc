# tfci-poc

Proof of concept: Terraform plan, apply and drift for existing AWS resources, run by GitHub Actions.
Everything here is dummy content.

- `accounts/<account>/<region>/<database>/` holds the Terraform files of one database.
- `base/` is copied into the database folder before Terraform runs.
- `.github/workflows/terraform.yml` is the workflow, `.github/scripts/tfci.py` its logic.

| What | How |
|---|---|
| Plan for review | Open a pull request. The plan is posted as a comment and refreshed on every push. |
| Plan, apply or drift by hand | Actions > Terraform RDS MySQL > Run workflow, with the folder path as target. |

Apply is never automatic. It runs only from `master`, shows the plan, and waits for the Approve button.
Nothing runs when a pull request is merged.
The account folder must be listed in the account list (a second repository); its `env` there decides nonprod, stag or prod.
