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


class TargetRules(RepoCase):
    def test_environment_follows_the_jenkins_rule_for_real_account_names(self):
        expected = {
            "pocnonprodapps": "nonprod",
            "pocnonprodweb": "nonprod",
            "abc-poc-nonprod-data": "nonprod",
            "pocinfnonprodcorp": "nonprod",
            "pocstagcrm": "stag",
            "pocstagcontent": "stag",
            "pocprodapps": "prod",
            "pocprodsubscriptions": "prod",
        }
        for account, env in expected.items():
            self.assertEqual(tfci.env_of(account), env, account)
        with self.assertRaises(tfci.Stop):
            tfci.env_of("sandboxacct")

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
            "url.https://x-access-token:modules-token@github.com/example-org/example-module-a.insteadOf",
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
                return [{"id": 5, "body": "<!-- tfci:open:{} -->\nold".format(STAG)}] if len(sent) > 2 else []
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
