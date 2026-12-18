#!/usr/bin/env python3
"""Helper for .github/workflows/terraform.yml (replaces the Jenkinsfile logic).

Commands:
  targets  decide which database folders this run works on, and run the safety checks
  plan     copy base/, terraform init + validate + plan for one database folder
  apply    after the Approve click: plan again, check it is the approved plan, terraform apply

All settings arrive as environment variables set by the workflow. Standard library
only, so it runs on any runner that has python3.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

ACCOUNTS_DIR = "accounts"
BASE_DIR = "base"
TEMPLATE_ACCOUNT = "awsaccount-template"
TFVARS = "terraform.tfvars"
PLAN_FILE = "tfplan.out"
APPLY_BRANCH = "refs/heads/master"
ACTIONS = ("plan", "apply", "drift")
LOG_LEVELS = ("OFF", "ERROR", "WARN", "INFO", "DEBUG", "TRACE")
MODULE_REPOS = ("example-module", "example-constants")  # private repos Terraform downloads
MODULE_ORG_URL = "github.com/example-org"
CONSTANTS_PATH = "constants/aws/accounts.tf"  # the account list inside the constants repository
# env values in the account list -> the three environments this workflow knows
ENV_ALIASES = {
    "nonprod": "nonprod", "dev": "nonprod", "uat": "nonprod",
    "stag": "stag", "preprod": "stag",
    "prod": "prod",
}
MAX_AUTO_PLANS = 10         # a pull request touching more folders than this is planned by hand
COMMENT_LIMIT = 60000       # GitHub rejects comments above 65,536 characters
SUMMARY_LIMIT = 500000      # GitHub rejects a step summary above 1 MiB
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# The command that starts Terraform. Tests replace this list with a fake.
TERRAFORM = [os.environ.get("TERRAFORM_BINARY") or "terraform"]


class Stop(Exception):
    """A problem the person running the workflow can act on. Ends the step in red."""


class AccountProblem(Stop):
    """The account itself is the problem: missing from the account list, or an unknown env."""


# ---------------------------------------------------------------- GitHub output

def annotate(kind, message):
    text = str(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print("::{}::{}".format(kind, text), flush=True)


def write_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("{}={}\n".format(name, value))
    else:
        print("{}={}".format(name, value), flush=True)


def write_summary(markdown):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(markdown[:SUMMARY_LIMIT] + "\n")


def github_api(method, path, body=None):
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise Stop("GITHUB_TOKEN is not set for this step.")
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Authorization", "Bearer " + token)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8")) if raw else None


# ---------------------------------------------------------------- account list

_accounts_cache = {}


def constants_repo():
    repo = os.environ.get("TFCI_CONSTANTS_REPO", "").strip()
    if not repo:
        raise Stop(
            "Could not check the account. This is not a problem with the account itself: the "
            "setting TFCI_CONSTANTS_REPO (the repository that holds the account list) is empty."
        )
    return repo


def fetch_constants():
    """Text of the account list, from the default branch (the same one Terraform downloads)."""
    repo = constants_repo()
    not_the_account = (
        "Could not check the account. This is not a problem with the account itself: the account "
        "list {}/{} could not be read".format(repo, CONSTANTS_PATH)
    )
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    request = urllib.request.Request("{}/repos/{}/contents/{}".format(base, repo, CONSTANTS_PATH))
    request.add_header("Accept", "application/vnd.github.raw+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    token = os.environ.get("TF_MODULES_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403, 404):
            raise Stop(
                "{} (HTTP {}). The token in secret TF_MODULES_TOKEN is missing, has expired or may "
                "not read that repository.".format(not_the_account, error.code)
            )
        raise Stop("{} (HTTP {}). Try again.".format(not_the_account, error.code))
    except urllib.error.URLError as error:
        raise Stop("{}: GitHub could not be reached ({}). Try again.".format(not_the_account, error.reason))


def parse_accounts(text):
    """The account list is Terraform code: name = { account_id = "..." env = "..." }."""
    text = re.sub(r"(^|\s)(#|//).*$", "", text, flags=re.MULTILINE)
    accounts = {}
    for name, body in re.findall(r'"?([A-Za-z0-9_-]+)"?\s*=\s*\{([^{}]*)\}', text):
        fields = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', body))
        if "env" in fields:
            accounts[name] = fields["env"]
    return accounts


def load_accounts():
    if "accounts" not in _accounts_cache:
        accounts = parse_accounts(fetch_constants())
        if not accounts:
            raise Stop(
                "Could not check the account. This is not a problem with the account itself: no "
                "accounts were found in {}/{}. Its layout may have changed.".format(
                    constants_repo(), CONSTANTS_PATH
                )
            )
        _accounts_cache["accounts"] = accounts
    return _accounts_cache["accounts"]


# ---------------------------------------------------------------- targets

def env_of(account):
    """The environment comes from the account list, not from the account name.

    Terraform reads the same list, so an account that is missing there can never be planned.
    """
    accounts = load_accounts()
    if account not in accounts:
        raise AccountProblem(
            "Account '{0}' is not in the account list {1}/{2}. Terraform cannot plan an account "
            "that is missing there. The folder name under accounts/ must be exactly the account "
            "name in that list. If the name is right, ask the owners of {1} to add the "
            "account.".format(account, constants_repo(), CONSTANTS_PATH)
        )
    env = ENV_ALIASES.get(accounts[account].strip().lower())
    if not env:
        raise AccountProblem(
            "Account '{}' has env '{}' in the account list {}/{}. This workflow only knows: "
            "{}.".format(account, accounts[account], constants_repo(), CONSTANTS_PATH,
                         ", ".join(sorted(ENV_ALIASES)))
        )
    return env


def parse_target(text):
    """'accounts/<account>/<region>/<database>' -> (account, region, database)."""
    cleaned = (text or "").strip().replace("\\", "/").strip("/")
    parts = [part for part in cleaned.split("/") if part != "."]
    if parts and parts[0] == ACCOUNTS_DIR:
        parts = parts[1:]
    if len(parts) != 3:
        raise Stop(
            "Target '{}' is not a database folder. Use the form "
            "accounts/<account>/<region>/<database>, for example "
            "accounts/pocstagapps/virginia/poc-stag-mysql.".format(text)
        )
    for part in parts:
        if not NAME_RE.match(part):
            raise Stop("Target '{}' has a part that is not a plain folder name: '{}'.".format(text, part))
    if parts[0] == TEMPLATE_ACCOUNT:
        raise Stop("'{}' is the template folder, not a real account.".format(TEMPLATE_ACCOUNT))
    return parts[0], parts[1], parts[2]


def list_dirs(path):
    if not os.path.isdir(path):
        return []
    return sorted(
        name for name in os.listdir(path)
        if os.path.isdir(os.path.join(path, name)) and not name.startswith(".")
    )


def check_target(account, region, database):
    """Stop with the list of valid choices when a folder is missing (this replaces the dropdowns)."""
    levels = (
        ("Account", account, ACCOUNTS_DIR),
        ("Region", region, os.path.join(ACCOUNTS_DIR, account)),
        ("Database", database, os.path.join(ACCOUNTS_DIR, account, region)),
    )
    for label, name, parent in levels:
        if not os.path.isdir(os.path.join(parent, name)):
            choices = [c for c in list_dirs(parent) if c != TEMPLATE_ACCOUNT]
            raise Stop(
                "{} '{}' was not found in {}/ on this branch. Found here: {}".format(
                    label, name, parent.replace(os.sep, "/"), ", ".join(choices) or "(nothing)"
                )
            )
    folder = os.path.join(ACCOUNTS_DIR, account, region, database)
    if not os.path.isfile(os.path.join(folder, TFVARS)):
        raise Stop("{}/{} is missing. The plan needs it.".format(folder.replace(os.sep, "/"), TFVARS))


def state_key(account, region, database):
    """Jenkins stores state at poc/<Jenkins job name>/<account>/<region>/<database>.

    The same key must be used here, or Terraform would see an empty state.
    """
    name = "TFCI_STATE_PREFIX_" + env_of(account).upper()
    prefix = os.environ.get(name, "").strip().strip("/")
    if not prefix:
        raise Stop(
            "Repository variable {} is not set. It must hold the state path the Jenkins {} job uses, "
            "in the form poc/<Jenkins job name>. Without it Terraform would not find the existing "
            "state.".format(name.replace("TFCI_", "TF_"), env_of(account))
        )
    return "/".join((prefix, account, region, database))


def resolve(text):
    account, region, database = parse_target(text)
    check_target(account, region, database)
    return {
        "account": account,
        "region": region,
        "database": database,
        "env": env_of(account),
        "target": "/".join((ACCOUNTS_DIR, account, region, database)),
        "dir": os.path.join(ACCOUNTS_DIR, account, region, database),
        "state_key": state_key(account, region, database),
    }


def targets_from_files(filenames):
    """Changed files of a pull request -> (database folders to plan, notes for the summary)."""
    found = set()
    notes = []
    base_changed = False
    for name in filenames:
        parts = name.split("/")
        if parts[0] == BASE_DIR:
            base_changed = True
        elif parts[0] == ACCOUNTS_DIR and len(parts) >= 5 and parts[1] != TEMPLATE_ACCOUNT:
            found.add("/".join(parts[:4]))
    targets = []
    problems = []
    for target in sorted(found):
        try:
            account, region, database = parse_target(target)
        except Stop as problem:
            notes.append("Skipped {}: {}".format(target, problem))
            continue
        folder = os.path.join(ACCOUNTS_DIR, account, region, database)
        if not os.path.isdir(folder):
            notes.append("Skipped {}: the folder does not exist after this change.".format(target))
        elif not os.path.isfile(os.path.join(folder, TFVARS)):
            notes.append("Skipped {}: it has no {}.".format(target, TFVARS))
        else:
            try:
                env_of(account)
            except AccountProblem as problem:
                problems.append("{}: {}".format(target, problem))
                continue
            targets.append(target)
    if problems:
        # Red on purpose: such a folder can never be planned, and a skipped plan is easy to miss.
        raise Stop("This pull request cannot be planned.\n" + "\n".join(problems))
    if base_changed:
        notes.append(
            "This pull request changes base/, which is copied into every database folder. "
            "No automatic plan covers that: run plans by hand for the databases you want to check."
        )
    if len(targets) > MAX_AUTO_PLANS:
        notes.append(
            "This pull request changes {} database folders. Automatic plans stop at {}, so none "
            "were run. Run them by hand: {}".format(len(targets), MAX_AUTO_PLANS, ", ".join(targets))
        )
        targets = []
    return targets, notes


def pr_files(number):
    repo = os.environ["GITHUB_REPOSITORY"]
    names = []
    for page in range(1, 31):  # the API returns at most 3,000 files
        batch = github_api("GET", "/repos/{}/pulls/{}/files?per_page=100&page={}".format(repo, number, page))
        for item in batch:
            names.append(item["filename"])
            if item.get("previous_filename"):
                names.append(item["previous_filename"])
        if len(batch) < 100:
            break
    return names


def require_approval_button(name):
    """Refuse to apply unless the GitHub environment makes the run wait for an Approve click.

    The click is how the person reviews the plan before it is applied (the Jenkins "Apply Plan?"
    button). Without required reviewers on the environment GitHub would not wait at all. The
    person who started the run may be the one who approves.
    """
    repo = os.environ["GITHUB_REPOSITORY"]
    fix = (
        " A repository admin must give environment '{0}' required reviewers (Settings > Environments) "
        "and should limit it to the master branch.".format(name)
    )
    try:
        data = github_api("GET", "/repos/{}/environments/{}".format(repo, name))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise Stop("GitHub environment '{}' does not exist, so apply is blocked.{}".format(name, fix))
        raise Stop(
            "Could not read the settings of GitHub environment '{}' (HTTP {}), so apply is "
            "blocked.".format(name, error.code)
        )
    except urllib.error.URLError as error:
        raise Stop("Could not reach GitHub to check environment '{}': {}".format(name, error.reason))
    rules = (data or {}).get("protection_rules") or []
    if not any(rule.get("type") == "required_reviewers" for rule in rules):
        raise Stop(
            "GitHub environment '{}' has no required reviewers, so there would be no Approve step. "
            "Apply is blocked.{}".format(name, fix)
        )


def read_action():
    action = (os.environ.get("TFCI_ACTION") or "plan").strip().lower()
    if action not in ACTIONS:
        raise Stop("Unknown action '{}'. Allowed: {}.".format(action, ", ".join(ACTIONS)))
    return action


def check_apply_allowed(environment):
    """Apply is never automatic: a person starts it, from master, with a change ticket in prod."""
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise Stop("Apply only runs when a person starts it by hand (Run workflow).")
    if os.environ.get("GITHUB_REF") != APPLY_BRANCH:
        raise Stop(
            "Apply only runs from the master branch. This run uses '{}'. Merge the pull request "
            "first, then run apply from master.".format(os.environ.get("GITHUB_REF", ""))
        )
    if environment == "prod" and not os.environ.get("TFCI_CHANGE_TICKET", "").strip():
        raise Stop("A change ticket is required for apply in prod. Fill in the change_ticket field.")


def cmd_targets():
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    environment = ""
    notes = []
    if event == "workflow_dispatch":
        action = read_action()
        target = resolve(os.environ.get("TFCI_TARGET", ""))
        environment = target["env"]
        if action == "apply":
            check_apply_allowed(environment)
            require_approval_button(environment)
        targets = [target["target"]]
    elif event == "pull_request":
        targets, notes = targets_from_files(pr_files(os.environ["TFCI_PR_NUMBER"]))
    else:
        raise Stop("This workflow does not handle the '{}' event.".format(event))

    for note in notes:
        annotate("warning", note)
    write_output("targets", json.dumps(targets))
    write_output("count", len(targets))
    write_output("environment", environment)
    lines = ["### Database folders in this run", ""]
    lines += ["- `{}`".format(t) for t in targets] or ["None."]
    lines += ["", ""] + ["> {}".format(note) for note in notes]
    write_summary("\n".join(lines))
    return 0


# ---------------------------------------------------------------- terraform

def tf_env():
    env = dict(os.environ)
    level = (env.get("TFCI_LOG_LEVEL") or "OFF").strip().upper()
    if level not in LOG_LEVELS:
        raise Stop("Unknown Terraform log level '{}'. Allowed: {}.".format(level, ", ".join(LOG_LEVELS)))
    if level == "OFF":
        env.pop("TF_LOG", None)
    else:
        env["TF_LOG"] = level
    env["TF_IN_AUTOMATION"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"  # fail instead of waiting for a password
    env.pop("GITHUB_TOKEN", None)     # Terraform has no use for it
    token = env.get("TF_MODULES_TOKEN", "").strip()
    if token:
        # Same effect as the Jenkins "git config url...insteadOf" lines, but only for this
        # process, so the token is never written to disk on the runner.
        env["GIT_CONFIG_COUNT"] = str(len(MODULE_REPOS))
        for index, repo in enumerate(MODULE_REPOS):
            env["GIT_CONFIG_KEY_{}".format(index)] = "url.https://x-access-token:{}@{}/{}.insteadOf".format(
                token, MODULE_ORG_URL, repo
            )
            env["GIT_CONFIG_VALUE_{}".format(index)] = "https://{}/{}".format(MODULE_ORG_URL, repo)
    else:
        annotate("notice", "Secret TF_MODULES_TOKEN is empty: private Terraform modules may fail to download.")
    return env


def terraform(args, cwd, env, capture=False):
    print("+ terraform {}".format(" ".join(args)), flush=True)
    result = subprocess.run(
        TERRAFORM + list(args),
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE if capture else None,
        universal_newlines=True,
    )
    return result.returncode, (result.stdout or "")


def copy_base(folder):
    """Jenkins did: cp -a base/* <database folder>."""
    for name in sorted(os.listdir(BASE_DIR)):
        source = os.path.join(BASE_DIR, name)
        destination = os.path.join(folder, name)
        if os.path.isdir(source):
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(source, destination)


def init_validate_plan(target, env):
    """Returns (plan exit code, plan text). Exit code 0 = no changes, 2 = changes present."""
    folder = target["dir"]
    copy_base(folder)
    print("State key: {}".format(target["state_key"]), flush=True)
    code, _ = terraform(
        ["init", "-input=false", "-reconfigure", "-upgrade=true",
         "-backend-config=key={}".format(target["state_key"])],
        folder, env,
    )
    if code != 0:
        raise Stop("terraform init failed for {}. See the log above.".format(target["target"]))
    code, _ = terraform(["validate"], folder, env)
    if code != 0:
        raise Stop("terraform validate failed for {}. See the log above.".format(target["target"]))
    code, _ = terraform(
        ["plan", "-input=false", "-var-file={}".format(TFVARS),
         "-var", "account_name={}".format(target["account"]),
         "-out={}".format(PLAN_FILE), "-detailed-exitcode"],
        folder, env,
    )
    if code not in (0, 2):
        raise Stop("terraform plan failed for {}. See the log above.".format(target["target"]))
    show_code, text = terraform(["show", "-no-color", PLAN_FILE], folder, env, capture=True)
    if show_code != 0:
        raise Stop("terraform show failed for {}. See the log above.".format(target["target"]))
    return code, text


def remove_plan_file(target):
    # The plan file holds the database master password in clear text.
    path = os.path.join(target["dir"], PLAN_FILE)
    if os.path.exists(path):
        os.remove(path)


def plan_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_url():
    return "{}/{}/actions/runs/{}".format(
        os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("GITHUB_RUN_ID", ""),
    )


def report(target, heading, result, text, limit):
    shown = text.strip()
    if len(shown) > limit:
        shown = shown[:limit] + "\n\n... cut here. The full plan is in the run log."
    return "\n".join([
        "### {} `{}`".format(heading, target["target"]),
        "",
        "**{}**".format(result),
        "",
        "Environment: {} | Commit: `{}` | [Run log]({})".format(
            target["env"], os.environ.get("TFCI_COMMIT", "")[:8] or "?", run_url()
        ),
        "",
        "<details><summary>Plan output</summary>",
        "",
        "````text",
        shown,
        "````",
        "",
        "</details>",
    ])


def plan_result_line(code, text):
    if code == 0:
        return "No changes. Terraform and AWS match."
    match = re.search(r"^Plan: .*$", text, re.MULTILINE)
    return "Changes present. " + (match.group(0) if match else "See the plan output.")


def post_pr_comment(number, marker, body):
    """Keep one comment per database folder, updated on every new plan."""
    repo = os.environ["GITHUB_REPOSITORY"]
    body = marker + "\n" + body
    existing = None
    for page in range(1, 11):
        batch = github_api("GET", "/repos/{}/issues/{}/comments?per_page=100&page={}".format(repo, number, page))
        for comment in batch:
            if marker in (comment.get("body") or ""):
                existing = comment["id"]
        if len(batch) < 100:
            break
    if existing:
        github_api("PATCH", "/repos/{}/issues/comments/{}".format(repo, existing), {"body": body})
    else:
        github_api("POST", "/repos/{}/issues/{}/comments".format(repo, number), {"body": body})


def cmd_plan():
    action = read_action()
    target = resolve(os.environ.get("TFCI_TARGET", ""))
    try:
        code, text = init_validate_plan(target, tf_env())
    finally:
        remove_plan_file(target)

    result = plan_result_line(code, text)
    write_output("exitcode", code)
    write_output("plan_sha", plan_sha(text))
    write_summary(report(target, "Plan", result, text, SUMMARY_LIMIT))

    number = os.environ.get("TFCI_PR_NUMBER", "").strip()
    if os.environ.get("GITHUB_EVENT_NAME") == "pull_request" and number:
        marker = "<!-- tfci:plan:{} -->".format(target["target"])
        body = report(target, "Plan", result, text, COMMENT_LIMIT)
        try:
            post_pr_comment(number, marker, body)
        except (urllib.error.URLError, Stop) as problem:
            annotate("warning", "The plan ran, but the pull request comment could not be posted: {}".format(problem))

    if code == 2:
        if action == "drift":
            annotate("error", "Drift found in {}: AWS no longer matches Terraform. {}".format(target["target"], result))
            return 1
        if action == "apply":
            annotate("notice", "{}: {} Review the plan, then approve the Apply step.".format(target["target"], result))
        else:
            annotate("warning", "{}: {}".format(target["target"], result))
    else:
        annotate("notice", "{}: {}".format(target["target"], result))
    return 0


def cmd_apply():
    """Runs after the person pressed Approve on the plan.

    The plan file holds the master password, so it is not kept between the plan step and this
    one. This step plans again and applies only if the result is the plan that was approved.
    """
    if read_action() != "apply":
        raise Stop("The apply step was started for a run whose action is not apply.")
    target = resolve(os.environ.get("TFCI_TARGET", ""))
    check_apply_allowed(target["env"])
    expected = os.environ.get("TFCI_EXPECTED_PLAN_SHA", "").strip()
    if not expected:
        raise Stop("The fingerprint of the approved plan is missing, so nothing was applied.")
    env = tf_env()
    try:
        code, text = init_validate_plan(target, env)
        if code == 0:
            raise Stop("There is nothing to apply any more for {}. Nothing was applied.".format(target["target"]))
        if plan_sha(text) != expected:
            write_summary(report(target, "Not applied", "The plan changed after approval.", text, SUMMARY_LIMIT))
            raise Stop(
                "The plan for {} is no longer the plan that was approved (something changed in AWS or "
                "in the state in between). Nothing was applied. Run the workflow again.".format(target["target"])
            )
        apply_code, _ = terraform(["apply", "-input=false", PLAN_FILE], target["dir"], env)
    finally:
        remove_plan_file(target)
    if apply_code != 0:
        write_summary(report(target, "Apply FAILED", "terraform apply ended with an error.", text, SUMMARY_LIMIT))
        raise Stop("terraform apply failed for {}. See the log above.".format(target["target"]))
    write_summary(report(target, "Applied", plan_result_line(code, text), text, SUMMARY_LIMIT))
    annotate("notice", "{}: changes applied.".format(target["target"]))
    return 0


COMMANDS = {"targets": cmd_targets, "plan": cmd_plan, "apply": cmd_apply}


def main(argv):
    if len(argv) != 2 or argv[1] not in COMMANDS:
        print("usage: tfci.py {}".format("|".join(sorted(COMMANDS))), file=sys.stderr)
        return 2
    try:
        return COMMANDS[argv[1]]()
    except Stop as problem:
        annotate("error", problem)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
