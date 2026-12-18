"""Tests for tfci.py. Run from the repository root:

    python3 -m unittest discover -s .github/scripts/tests

Terraform and GitHub are replaced by fakes, so no AWS or network access is needed.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import tfci  # noqa: E402

STAG = "accounts/pocstagapps/virginia/poc-stag-mysql"
NONPROD = "accounts/pocnonprodapps/virginia/db-one"
PROD = "accounts/pocprodapps/virginia/prod-test-db"
CHANGES = "module.x will be imported\n\nPlan: 3 to import, 0 to add, 0 to change, 0 to destroy.\n"

# Account name -> env, as written in the account list. Several names have no nonprod / stag /
# prod in them, and one name says nonprod while the list says prod.
ACCOUNT_ENVS = {
    "pocstagapps": "stag",
    "pocnonprodapps": "nonprod",
    "pocprodapps": "prod",
    "poccore": "prod",
    "pocshareddev": "nonprod",
    "pocdevtools": "dev",
    "sampleuatacct": "uat",
    "samplepreacct": "preprod",
    "pocnonprodservo": "prod",
    "sampleoddacct": "sandbox",
}


def account_list(envs):
    """The account list in the layout of constants/aws/accounts.tf."""
    blocks = "".join(
        '    {} = {{\n      account_id = "111111111111"\n      company    = "abc"\n'
        '      bu         = "xy"\n      env        = "{}"\n    }}\n'.format(name, env)
        for name, env in envs.items()
    )
    return "locals {\n  accounts = {\n" + blocks + "  }\n}\n"


class RepoCase(unittest.TestCase):
    """Gives every test a small copy of the repository layout and a clean environment."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)

        os.makedirs("base")
        for name in ("backend.tf", "providers.tf"):
            with open(os.path.join("base", name), "w") as handle:
                handle.write("# base file\n")
        for target in (STAG, NONPROD, PROD):
            os.makedirs(target)
            for name in ("main.tf", "terraform.tfvars"):
                with open(os.path.join(target, name), "w") as handle:
                    handle.write("# db file\n")
        os.makedirs("accounts/pocnonprodapps/virginia/no-tfvars")
        os.makedirs("accounts/awsaccount-template/region-template/database-template")

        self.log = os.path.join(self.root, "tf.log")
        self.outputs = os.path.join(self.root, "outputs.txt")
        self.summary = os.path.join(self.root, "summary.md")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "FAKE_TF_LOG": self.log,
            "GITHUB_OUTPUT": self.outputs,
            "GITHUB_STEP_SUMMARY": self.summary,
            "GITHUB_REPOSITORY": "example-user/tfci-poc",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/master",
            "GITHUB_TOKEN": "gh-token",
            "TF_MODULES_TOKEN": "modules-token",
            "TFCI_CONSTANTS_REPO": "example-org/example-constants",
            "TFCI_STATE_PREFIX_NONPROD": "poc/job-nonprod",
            "TFCI_STATE_PREFIX_STAG": "poc/folder/job-stag/",
            "TFCI_STATE_PREFIX_PROD": "poc/job-prod",
        }
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        fake = mock.patch.object(tfci, "TERRAFORM", [sys.executable, os.path.join(HERE, "fake_terraform.py")])
        fake.start()
        self.addCleanup(fake.stop)
        tfci._accounts_cache.clear()
        self.addCleanup(tfci._accounts_cache.clear)
        constants = mock.patch.object(tfci, "fetch_constants", return_value=account_list(ACCOUNT_ENVS))
        self.fetch_constants = constants.start()
        self.addCleanup(constants.stop)

    def add_database(self, account, database="db-one"):
        target = "accounts/{}/virginia/{}".format(account, database)
        os.makedirs(target)
        open(os.path.join(target, "terraform.tfvars"), "w").close()
        return target

    def run_cmd(self, command, **env):
        """Runs one tfci command. Returns (exit code, everything it printed)."""
        printed = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(printed):
            code = tfci.main(["tfci.py", command])
        return code, printed.getvalue()

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def commands(self):
        return [call["args"][0] for call in self.calls()]

    def output(self, name):
        with open(self.outputs, encoding="utf-8") as handle:
            values = dict(line.rstrip("\n").split("=", 1) for line in handle)
        return values[name]


class AccountList(RepoCase):
    def test_environment_comes_from_the_account_list_not_from_the_name(self):
        expected = {
            "pocnonprodapps": "nonprod",
            "pocstagapps": "stag",
            "pocprodapps": "prod",
            "poccore": "prod",                 # no nonprod / stag / prod in the name
            "pocshareddev": "nonprod",  # no nonprod / stag / prod in the name
            "pocnonprodservo": "prod",  # the name says nonprod, the list says prod
        }
        for account, env in expected.items():
            self.assertEqual(tfci.env_of(account), env, account)

    def test_dev_and_uat_count_as_nonprod_and_preprod_as_stag(self):
        self.assertEqual(tfci.env_of("pocdevtools"), "nonprod")
        self.assertEqual(tfci.env_of("sampleuatacct"), "nonprod")
        self.assertEqual(tfci.env_of("samplepreacct"), "stag")

    def test_account_missing_from_the_list_is_refused_and_says_so(self):
        with self.assertRaises(tfci.AccountProblem) as caught:
            tfci.env_of("notlisted")
        self.assertIn("is not in the account list", str(caught.exception))
        self.assertIn("example-org/example-constants", str(caught.exception))

    def test_unknown_env_value_in_the_list_is_refused(self):
        with self.assertRaises(tfci.AccountProblem) as caught:
            tfci.env_of("sampleoddacct")
        self.assertIn("sandbox", str(caught.exception))

    def test_the_list_is_read_once_per_run(self):
        for account in ("poccore", "pocprodapps", "poccore"):
            tfci.env_of(account)
        self.assertEqual(self.fetch_constants.call_count, 1)

    def test_parser_reads_the_real_layout_and_ignores_comments(self):
        text = account_list({"one": "prod", "two": "dev"}) + (
            '# three = {\n#   env = "prod"\n# }\n'
            '// four = { env = "prod" }\n'
            '"five" = {\n  account_id = "1" // env = "prod"\n  env = "stag" # not prod\n}\n'
        )
        self.assertEqual(tfci.parse_accounts(text), {"one": "prod", "two": "dev", "five": "stag"})

    def test_an_empty_or_changed_list_stops_the_run_and_does_not_blame_the_account(self):
        self.fetch_constants.return_value = "locals {\n  something_else = true\n}\n"
        code, printed = self.run_cmd("targets", TFCI_TARGET=STAG)
        self.assertEqual(code, 1)
        self.assertIn("not a problem with the account itself", printed)

    def test_account_without_env_in_its_name_can_be_planned_and_gets_its_state_path(self):
        target = self.add_database("poccore")
        code, _ = self.run_cmd("targets", TFCI_ACTION="plan", TFCI_TARGET=target)
        self.assertEqual(code, 0)
        self.assertEqual(self.output("environment"), "prod")
        self.assertEqual(tfci.resolve(target)["state_key"], "poc/job-prod/poccore/virginia/db-one")
        dev = self.add_database("pocdevtools")
        self.assertEqual(
            tfci.resolve(dev)["state_key"], "poc/job-nonprod/pocdevtools/virginia/db-one"
        )

    def test_manual_run_for_an_account_missing_from_the_list_fails_before_terraform(self):
        target = self.add_database("notlisted")
        for command in ("targets", "plan"):
            code, printed = self.run_cmd(command, TFCI_TARGET=target)
            self.assertEqual(code, 1, command)
            self.assertIn("is not in the account list", printed)
        self.assertEqual(self.calls(), [])

    def test_account_the_list_calls_prod_needs_a_change_ticket_whatever_its_name_says(self):
        target = self.add_database("pocnonprodservo")
        answer = {"protection_rules": [{"type": "required_reviewers"}]}
        with mock.patch.object(tfci, "github_api", return_value=answer):
            code, printed = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=target)
        self.assertEqual(code, 1)
        self.assertIn("change ticket", printed)


class ReadingTheAccountList(unittest.TestCase):
    """fetch_constants itself, with GitHub replaced by a fake."""

    def fetch(self, env, answer=None, error=None):
        settings = {"TFCI_CONSTANTS_REPO": "example-org/example-constants"}
        settings.update(env)
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = (answer or "").encode("utf-8")
        with mock.patch.dict(os.environ, settings, clear=True), \
                mock.patch("urllib.request.urlopen", return_value=reply, side_effect=error) as urlopen:
            try:
                return tfci.fetch_constants(), urlopen
            except tfci.Stop as problem:
                return problem, urlopen

    def test_reads_the_file_from_the_constants_repository_with_the_modules_token(self):
        text, urlopen = self.fetch({"TF_MODULES_TOKEN": "modules-token", "GITHUB_TOKEN": "gh-token"}, "the list")
        self.assertEqual(text, "the list")
        request = urlopen.call_args[0][0]
        self.assertEqual(
            request.full_url,
            "https://api.github.com/repos/example-org/example-constants/contents/constants/aws/accounts.tf",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer modules-token")

    def test_falls_back_to_the_workflow_token_when_there_is_no_modules_token(self):
        _, urlopen = self.fetch({"TF_MODULES_TOKEN": " ", "GITHUB_TOKEN": "gh-token"}, "the list")
        self.assertEqual(urlopen.call_args[0][0].get_header("Authorization"), "Bearer gh-token")

    def test_a_token_problem_is_reported_as_such_and_not_as_an_account_problem(self):
        for status in (401, 403, 404):
            error = urllib.error.HTTPError("url", status, "no", {}, io.BytesIO())
            self.addCleanup(error.close)
            problem, _ = self.fetch({"TF_MODULES_TOKEN": "modules-token"}, error=error)
            self.assertNotIsInstance(problem, tfci.AccountProblem)
            self.assertIn("not a problem with the account itself", str(problem))
            self.assertIn("TF_MODULES_TOKEN", str(problem))

    def test_github_being_down_is_reported_as_such(self):
        for error in (urllib.error.URLError("timed out"),
                      urllib.error.HTTPError("url", 502, "bad gateway", {}, io.BytesIO())):
            problem, _ = self.fetch({"TF_MODULES_TOKEN": "modules-token"}, error=error)
            self.assertNotIsInstance(problem, tfci.AccountProblem)
            self.assertIn("not a problem with the account itself", str(problem))
            self.assertIn("Try again", str(problem))

    def test_missing_repository_setting_is_reported(self):
        problem, urlopen = self.fetch({"TFCI_CONSTANTS_REPO": ""})
        self.assertIn("TFCI_CONSTANTS_REPO", str(problem))
        urlopen.assert_not_called()


class TargetRules(RepoCase):
    def test_target_is_accepted_in_the_forms_people_paste(self):
        want = ("pocstagapps", "virginia", "poc-stag-mysql")
        for text in (STAG, STAG + "/", "/" + STAG, "./" + STAG, STAG.replace("/", "\\"),
                     "  " + STAG[len("accounts/"):] + " "):
            self.assertEqual(tfci.parse_target(text), want, text)

    def test_bad_targets_are_refused(self):
        for text in ("", "accounts/a/b", "accounts/a/b/c/d", "accounts/../../etc",
                     "accounts/a/b/c;rm -rf", "accounts/awsaccount-template/region-template/database-template"):
            with self.assertRaises(tfci.Stop, msg=text):
                tfci.parse_target(text)

    def test_missing_folder_error_lists_the_valid_choices(self):
        with self.assertRaises(tfci.Stop) as caught:
            tfci.resolve("accounts/pocstagapps/virginia/typo")
        self.assertIn("poc-stag-mysql", str(caught.exception))
        with self.assertRaises(tfci.Stop) as caught:
            tfci.resolve("accounts/typo/virginia/x")
        self.assertIn("pocprodapps", str(caught.exception))
        self.assertNotIn("awsaccount-template", str(caught.exception))

    def test_folder_without_tfvars_is_refused(self):
        with self.assertRaises(tfci.Stop) as caught:
            tfci.resolve("accounts/pocnonprodapps/virginia/no-tfvars")
        self.assertIn("terraform.tfvars", str(caught.exception))

    def test_state_key_is_the_jenkins_key(self):
        self.assertEqual(
            tfci.resolve(STAG)["state_key"],
            "poc/folder/job-stag/pocstagapps/virginia/poc-stag-mysql",
        )
        self.assertEqual(
            tfci.resolve(PROD)["state_key"], "poc/job-prod/pocprodapps/virginia/prod-test-db"
        )

    def test_missing_state_prefix_stops_the_run(self):
        del os.environ["TFCI_STATE_PREFIX_STAG"]
        code, printed = self.run_cmd("plan", TFCI_TARGET=STAG)
        self.assertEqual(code, 1)
        self.assertIn("TF_STATE_PREFIX_STAG", printed)
        self.assertEqual(self.calls(), [])


class PullRequestTargets(RepoCase):
    def test_changed_files_become_database_folders(self):
        targets, notes = tfci.targets_from_files([
            STAG + "/main.tf",
            STAG + "/import.tf",
            NONPROD + "/terraform.tfvars",
            "accounts/pocstagapps/account.auto.tfvars",
            "accounts/pocstagapps/virginia/loose-file.tf",
            "accounts/awsaccount-template/region-template/database-template/main.tf",
            "README.md",
        ])
        self.assertEqual(targets, sorted([STAG, NONPROD]))
        self.assertEqual(notes, [])

    def test_deleted_folder_and_folder_without_tfvars_are_skipped_with_a_note(self):
        targets, notes = tfci.targets_from_files([
            "accounts/pocstagapps/virginia/gone/main.tf",
            "accounts/pocnonprodapps/virginia/no-tfvars/main.tf",
        ])
        self.assertEqual(targets, [])
        self.assertEqual(len(notes), 2)

    def test_base_change_is_reported_and_not_planned(self):
        targets, notes = tfci.targets_from_files(["base/providers.tf"])
        self.assertEqual(targets, [])
        self.assertIn("base/", notes[0])

    def test_too_many_folders_plans_none(self):
        files = []
        for index in range(tfci.MAX_AUTO_PLANS + 1):
            folder = "accounts/pocnonprodapps/virginia/db-{}".format(index)
            os.makedirs(folder)
            open(os.path.join(folder, "terraform.tfvars"), "w").close()
            files.append(folder + "/main.tf")
        targets, notes = tfci.targets_from_files(files)
        self.assertEqual(targets, [])
        self.assertIn("by hand", notes[0])

    def test_targets_command_for_a_pull_request(self):
        pages = [[{"filename": STAG + "/main.tf"},
                  {"filename": NONPROD + "/x.tf", "previous_filename": PROD + "/x.tf"}]]
        with mock.patch.object(tfci, "github_api", side_effect=pages) as api:
            code, _ = self.run_cmd("targets", GITHUB_EVENT_NAME="pull_request", TFCI_PR_NUMBER="77")
        self.assertEqual(code, 0)
        self.assertIn("/pulls/77/files", api.call_args[0][1])
        self.assertEqual(json.loads(self.output("targets")), sorted([STAG, NONPROD, PROD]))
        self.assertEqual(self.output("count"), "3")

    def test_pull_request_for_an_account_missing_from_the_list_fails_and_says_why(self):
        missing = self.add_database("notlisted")
        pages = [[{"filename": STAG + "/main.tf"}, {"filename": missing + "/main.tf"}]]
        with mock.patch.object(tfci, "github_api", side_effect=pages):
            code, printed = self.run_cmd("targets", GITHUB_EVENT_NAME="pull_request", TFCI_PR_NUMBER="77")
        self.assertEqual(code, 1)
        self.assertIn("cannot be planned", printed)
        self.assertIn("Account 'notlisted' is not in the account list", printed)
        self.assertNotIn("not a problem with the account itself", printed)

    def test_pull_request_fails_with_the_other_reason_when_the_list_cannot_be_read(self):
        self.fetch_constants.side_effect = tfci.Stop(
            "Could not check the account. This is not a problem with the account itself: token"
        )
        pages = [[{"filename": STAG + "/main.tf"}]]
        with mock.patch.object(tfci, "github_api", side_effect=pages):
            code, printed = self.run_cmd("targets", GITHUB_EVENT_NAME="pull_request", TFCI_PR_NUMBER="77")
        self.assertEqual(code, 1)
        self.assertIn("not a problem with the account itself", printed)
        self.assertNotIn("is not in the account list", printed)

    def test_deleted_folder_of_an_unlisted_account_does_not_fail_the_pull_request(self):
        targets, notes = tfci.targets_from_files(["accounts/notlisted/virginia/gone/main.tf"])
        self.assertEqual(targets, [])
        self.assertEqual(len(notes), 1)

    def test_nothing_in_the_helper_depends_on_a_merged_pull_request(self):
        with open(tfci.__file__, encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("TFCI_PR_MERGED", source)
        self.assertNotIn("after merge", source)


class ManualTargets(RepoCase):
    def approve_button(self, **rule):
        """A GitHub environment that makes the run wait for an Approve click."""
        answer = {"protection_rules": [dict({"type": "required_reviewers"}, **rule)]}
        return mock.patch.object(tfci, "github_api", return_value=answer)

    def test_plan_from_a_branch_is_allowed(self):
        code, _ = self.run_cmd("targets", TFCI_ACTION="plan", TFCI_TARGET=STAG,
                               GITHUB_REF="refs/heads/some-import")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.output("targets")), [STAG])
        self.assertEqual(self.output("environment"), "stag")

    def test_apply_from_a_branch_is_refused(self):
        with self.approve_button():
            code, printed = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=STAG,
                                         GITHUB_REF="refs/heads/some-import")
        self.assertEqual(code, 1)
        self.assertIn("master", printed)

    def test_apply_from_master_is_allowed_when_the_environment_has_an_approve_step(self):
        with self.approve_button() as api:
            code, _ = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=STAG)
        self.assertEqual(code, 0)
        self.assertTrue(api.call_args[0][1].endswith("/environments/stag"))

    def test_the_person_who_started_the_run_may_approve_in_every_environment(self):
        for target in (NONPROD, STAG, PROD):
            for rule in ({"prevent_self_review": False}, {"prevent_self_review": True}, {}):
                with self.approve_button(**rule):
                    code, _ = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=target,
                                           TFCI_CHANGE_TICKET="CHG0012345")
                self.assertEqual(code, 0, (target, rule))

    def test_apply_is_refused_when_the_environment_has_no_approve_step(self):
        for answer in ({"protection_rules": []}, {"protection_rules": [{"type": "wait_timer"}]}, {}):
            with mock.patch.object(tfci, "github_api", return_value=answer):
                code, printed = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=STAG)
            self.assertEqual(code, 1, answer)
            self.assertIn("no Approve step", printed)

    def test_apply_is_refused_when_the_environment_is_missing_or_unreadable(self):
        for status in (404, 403):
            error = urllib.error.HTTPError("url", status, "no", {}, io.BytesIO())
            self.addCleanup(error.close)
            with mock.patch.object(tfci, "github_api", side_effect=error):
                code, printed = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=STAG)
            self.assertEqual(code, 1, status)
            self.assertIn("apply is blocked", printed)

    def test_plan_and_drift_do_not_look_at_the_environment(self):
        with mock.patch.object(tfci, "github_api", side_effect=AssertionError("not expected")):
            for action in ("plan", "drift"):
                code, _ = self.run_cmd("targets", TFCI_ACTION=action, TFCI_TARGET=PROD)
                self.assertEqual(code, 0, action)

    def test_prod_apply_needs_a_change_ticket(self):
        with self.approve_button():
            code, printed = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=PROD,
                                         TFCI_CHANGE_TICKET="  ")
            self.assertEqual(code, 1)
            self.assertIn("change ticket", printed)
            code, _ = self.run_cmd("targets", TFCI_ACTION="apply", TFCI_TARGET=PROD,
                                   TFCI_CHANGE_TICKET="CHG0012345")
            self.assertEqual(code, 0)

    def test_destroy_is_not_an_action(self):
        code, printed = self.run_cmd("targets", TFCI_ACTION="destroy", TFCI_TARGET=STAG)
        self.assertEqual(code, 1)
        self.assertIn("Unknown action", printed)


class PlanCommand(RepoCase):
    def test_plan_runs_the_same_terraform_steps_as_jenkins(self):
        code, _ = self.run_cmd("plan", TFCI_TARGET=STAG)
        self.assertEqual(code, 0)
        calls = self.calls()
        self.assertEqual(self.commands(), ["init", "validate", "plan", "show"])
        self.assertEqual(calls[0]["args"], [
            "init", "-input=false", "-reconfigure", "-upgrade=true",
            "-backend-config=key=poc/folder/job-stag/pocstagapps/virginia/poc-stag-mysql",
        ])
        self.assertEqual(calls[2]["args"], [
            "plan", "-input=false", "-var-file=terraform.tfvars",
            "-var", "account_name=pocstagapps", "-out=tfplan.out", "-detailed-exitcode",
        ])
        self.assertTrue(calls[0]["cwd"].replace("\\", "/").endswith(STAG))
        # base/ files were copied in before init
        self.assertIn("backend.tf", calls[0]["files"])
        self.assertIn("providers.tf", calls[0]["files"])

    def test_plan_file_with_the_password_is_removed(self):
        self.run_cmd("plan", TFCI_TARGET=STAG, FAKE_TF_PLAN_EXIT="2")
        self.assertFalse(os.path.exists(os.path.join(STAG, "tfplan.out")))

    def test_plan_with_changes_passes_with_a_warning(self):
        code, printed = self.run_cmd("plan", TFCI_TARGET=STAG, FAKE_TF_PLAN_EXIT="2",
                                     FAKE_TF_SHOW_TEXTS=json.dumps([CHANGES]))
        self.assertEqual(code, 0)
        self.assertIn("::warning::", printed)
        self.assertIn("3 to import", printed)
        with open(self.summary, encoding="utf-8") as handle:
            self.assertIn("3 to import", handle.read())

    def test_drift_with_changes_fails(self):
        code, printed = self.run_cmd("plan", TFCI_ACTION="drift", TFCI_TARGET=STAG, FAKE_TF_PLAN_EXIT="2")
        self.assertEqual(code, 1)
        self.assertIn("Drift found", printed)

    def test_drift_without_changes_passes(self):
        code, _ = self.run_cmd("plan", TFCI_ACTION="drift", TFCI_TARGET=STAG)
        self.assertEqual(code, 0)

    def test_plan_error_fails(self):
        code, _ = self.run_cmd("plan", TFCI_TARGET=STAG, FAKE_TF_PLAN_EXIT="1")
        self.assertEqual(code, 1)
        self.assertEqual(self.commands(), ["init", "validate", "plan"])

    def test_init_error_stops_before_plan(self):
        code, _ = self.run_cmd("plan", TFCI_TARGET=STAG, FAKE_TF_INIT_EXIT="1")
        self.assertEqual(code, 1)
        self.assertEqual(self.commands(), ["init"])

    def test_log_level_and_tokens_reach_terraform_correctly(self):
        self.run_cmd("plan", TFCI_TARGET=STAG, TFCI_LOG_LEVEL="DEBUG")
        call = self.calls()[0]
        self.assertEqual(call["TF_LOG"], "DEBUG")
        self.assertEqual(call["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(
            call["GIT_CONFIG_KEY_0"],
            "url.https://x-access-token:modules-token@github.com/example-org/example-module.insteadOf",
        )
        self.assertIsNone(call["GITHUB_TOKEN"])

    def test_log_level_off_sets_no_tf_log(self):
        self.run_cmd("plan", TFCI_TARGET=STAG, TFCI_LOG_LEVEL="OFF", TF_LOG="TRACE")
        self.assertIsNone(self.calls()[0]["TF_LOG"])

    def test_pull_request_plan_posts_one_comment_and_updates_it(self):
        sent = []

        def api(method, path, body=None):
            sent.append((method, path, body))
            if method == "GET":
                return [{"id": 5, "body": "<!-- tfci:plan:{} -->\nold".format(STAG)}] if len(sent) > 2 else []
            return {}

        with mock.patch.object(tfci, "github_api", side_effect=api):
            for _ in range(2):
                self.run_cmd("plan", TFCI_TARGET=STAG, GITHUB_EVENT_NAME="pull_request", TFCI_PR_NUMBER="9",
                             FAKE_TF_PLAN_EXIT="2", FAKE_TF_SHOW_TEXTS=json.dumps([CHANGES]))
        self.assertEqual([call[0] for call in sent], ["GET", "POST", "GET", "PATCH"])
        self.assertTrue(sent[1][1].endswith("/issues/9/comments"))
        self.assertTrue(sent[3][1].endswith("/issues/comments/5"))
        self.assertIn("3 to import", sent[1][2]["body"])

    def test_comment_failure_does_not_fail_the_plan(self):
        error = urllib.error.HTTPError("url", 403, "no", {}, io.BytesIO())
        self.addCleanup(error.close)
        with mock.patch.object(tfci, "github_api", side_effect=error):
            code, printed = self.run_cmd("plan", TFCI_TARGET=STAG, GITHUB_EVENT_NAME="pull_request",
                                         TFCI_PR_NUMBER="9")
        self.assertEqual(code, 0)
        self.assertIn("could not be posted", printed)


class ApplyCommand(RepoCase):
    def apply(self, **env):
        settings = {
            "TFCI_ACTION": "apply", "TFCI_TARGET": STAG, "FAKE_TF_PLAN_EXIT": "2",
            "FAKE_TF_SHOW_TEXTS": json.dumps([CHANGES]), "TFCI_EXPECTED_PLAN_SHA": tfci.plan_sha(CHANGES),
        }
        settings.update(env)
        return self.run_cmd("apply", **settings)

    def test_plan_step_hands_the_fingerprint_of_the_plan_to_the_apply_step(self):
        code, printed = self.run_cmd("plan", TFCI_ACTION="apply", TFCI_TARGET=STAG, FAKE_TF_PLAN_EXIT="2",
                                     FAKE_TF_SHOW_TEXTS=json.dumps([CHANGES]))
        self.assertEqual(code, 0)
        self.assertEqual(self.output("exitcode"), "2")
        self.assertEqual(self.output("plan_sha"), tfci.plan_sha(CHANGES))
        self.assertIn("approve the Apply step", printed)
        self.assertNotIn("apply", self.commands())

    def test_apply_runs_the_saved_plan_when_it_matches_the_approved_one(self):
        code, printed = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual(self.commands(), ["init", "validate", "plan", "show", "apply"])
        self.assertEqual(self.calls()[-1]["args"], ["apply", "-input=false", "tfplan.out"])
        self.assertIn("tfplan.out", self.calls()[-1]["files"])
        self.assertIn("changes applied", printed)

    def test_plan_file_with_the_password_is_removed_after_apply(self):
        self.apply()
        self.assertFalse(os.path.exists(os.path.join(STAG, "tfplan.out")))
        self.apply(FAKE_TF_APPLY_EXIT="1")
        self.assertFalse(os.path.exists(os.path.join(STAG, "tfplan.out")))

    def test_apply_is_refused_when_the_plan_changed_after_approval(self):
        code, printed = self.apply(FAKE_TF_SHOW_TEXTS=json.dumps([CHANGES + "one more change\n"]))
        self.assertEqual(code, 1)
        self.assertNotIn("apply", self.commands())
        self.assertIn("no longer the plan that was approved", printed)
        self.assertFalse(os.path.exists(os.path.join(STAG, "tfplan.out")))

    def test_apply_is_refused_without_the_approved_fingerprint(self):
        code, _ = self.apply(TFCI_EXPECTED_PLAN_SHA="")
        self.assertEqual(code, 1)
        self.assertEqual(self.calls(), [])

    def test_apply_is_refused_when_nothing_is_left_to_apply(self):
        code, _ = self.apply(FAKE_TF_PLAN_EXIT="0")
        self.assertEqual(code, 1)
        self.assertNotIn("apply", self.commands())

    def test_plan_error_stops_before_apply(self):
        code, _ = self.apply(FAKE_TF_PLAN_EXIT="1")
        self.assertEqual(code, 1)
        self.assertNotIn("apply", self.commands())

    def test_apply_is_refused_off_master_and_on_automatic_events(self):
        for env in ({"GITHUB_REF": "refs/heads/some-import"}, {"GITHUB_EVENT_NAME": "pull_request"},
                    {"TFCI_ACTION": "plan"}, {"TFCI_ACTION": "drift"}):
            code, _ = self.apply(**env)
            self.assertEqual(code, 1, env)
        self.assertEqual(self.calls(), [])

    def test_prod_apply_without_a_change_ticket_runs_no_terraform(self):
        code, printed = self.apply(TFCI_TARGET=PROD)
        self.assertEqual(code, 1)
        self.assertIn("change ticket", printed)
        self.assertEqual(self.calls(), [])
        code, _ = self.apply(TFCI_TARGET=PROD, TFCI_CHANGE_TICKET="CHG0012345")
        self.assertEqual(code, 0)
        self.assertEqual(self.commands()[-1], "apply")

    def test_failed_apply_fails_the_run(self):
        code, printed = self.apply(FAKE_TF_APPLY_EXIT="1")
        self.assertEqual(code, 1)
        self.assertIn("terraform apply failed", printed)


if __name__ == "__main__":
    unittest.main()
