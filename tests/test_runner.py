import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

from issue_planner.contract import ContractError
from issue_planner.runner import dispatch
from test_protocol import GitHubFixture


OWNER = 6553343
ENV = {
    "PLANNER_OWNER_ID": str(OWNER), "PLANNER_TODO_ID": "3",
    "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "721", "GITHUB_RUN_ATTEMPT": "1",
}


class ActionsFixture(GitHubFixture):
    default_branch = "main"
    issue_path = "/repos/example/repo/issues/1"
    number = 1
    todo = 3

    def request(self, path):
        if path != self.issue_path:
            raise AssertionError("unexpected fixture request")
        return {
            "node_id": "P", "user": {"id": OWNER}, "status": {"id": 3, "category": "planned"},
            "assignees": [], "state": "open", "state_reason": None,
        }

    def default_sha(self):
        return "a" * 40


def status_event(actor=OWNER):
    return {
        "action": "status_changed", "sender": {"id": actor},
        "status": {"id": 3}, "changes": {"status": {"from": {"id": 2}}},
        "issue": {"node_id": "P", "number": 1, "user": {"id": OWNER}, "status": {"id": 3}},
    }


def confirmation(actor=OWNER):
    return {"sender": {"id": actor}, "inputs": {"issue_number": "1", "command": "confirm"}}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.github = ActionsFixture()
        self.tickets = []

    def dispatch(self, event_name, event, env=ENV):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            dispatch(event_name, event, env, connect=lambda _: self.github,
                     write_ticket=lambda key, value: self.tickets.append((key, value)))
        return output.getvalue()

    def test_matching_late_event_does_not_prove_current_period(self):
        previous = status_event()
        self.assertIn("unproven", self.dispatch("issues", previous))
        self.github.period = "f" * 64
        self.assertIn("unproven", self.dispatch("issues", previous))
        self.assertFalse(self.github.writes)

    def test_null_initial_status_and_assignment_hold_without_spend(self):
        initial = status_event()
        initial["changes"]["status"]["from"] = None
        self.assertIn("initial or reopening", self.dispatch("issues", initial))
        assigned = status_event()
        assigned["issue"]["assignees"] = [{"id": OWNER}]
        self.assertIn("assignment", self.dispatch("issues", assigned))
        self.assertFalse(self.github.writes)

    def test_manual_confirmation_persists_evidence_and_rerun_cannot_invent_it(self):
        rerun = {**ENV, "GITHUB_RUN_ATTEMPT": "2"}
        self.assertIn("unpublished", self.dispatch("workflow_dispatch", confirmation(), rerun))
        self.assertFalse(self.github.writes)
        self.assertIn("Ignored", self.dispatch("workflow_dispatch", confirmation(123)))
        self.assertFalse(self.github.writes)
        self.assertIn("Owner readiness and one expenditure reservation stored",
                      self.dispatch("workflow_dispatch", confirmation()))
        self.assertEqual(self.github.writes, ["attempt", "reserve"])
        self.assertEqual(len(self.tickets), 1)
        attempt = self.github.journal().current
        self.assertEqual(attempt.readiness["owner"], OWNER)
        self.assertTrue(attempt.budget_reserved)
        self.dispatch("workflow_dispatch", confirmation(), rerun)
        self.assertEqual(self.github.writes, ["attempt", "reserve"])
        self.assertEqual(len(self.tickets), 1)

    def test_reconciliation_never_reserves_again_after_lost_inference(self):
        self.dispatch("workflow_dispatch", confirmation())
        with self.assertRaisesRegex(ContractError, "expenditure will not be repeated"):
            self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "722"})
        self.assertEqual(self.github.writes, ["attempt", "reserve"])

    def test_evidence_from_nondefault_branch_cannot_authorise(self):
        with self.assertRaisesRegex(ContractError, "default branch"):
            self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_REF": "refs/heads/topic"})
        self.assertFalse(self.github.writes)

    def test_requirements_racing_owner_confirmation_are_not_authorised(self):
        def changed():
            self.github.source = {**self.github.source, "amendments": ["Changed after confirmation"]}
            return "a" * 40

        self.github.default_sha = changed
        with self.assertRaisesRegex(ContractError, "requirements changed while recording readiness"):
            self.dispatch("workflow_dispatch", confirmation())
        self.assertFalse(self.github.writes)

    def test_runner_exit_codes_for_unauthorised_and_missing_credentials(self):
        for actor, expected, log in [(123, 0, "Ignored"), (OWNER, 1, "missing or invalid PLANNER_APP_ID")]:
            with self.subTest(actor=actor), tempfile.NamedTemporaryFile(mode="w") as stream:
                json.dump(confirmation(actor), stream)
                stream.flush()
                env = {**os.environ, **ENV, "GITHUB_EVENT_PATH": stream.name,
                       "GITHUB_EVENT_NAME": "workflow_dispatch", "PLANNER_APP_ID": ""}
                result = subprocess.run(
                    [sys.executable, "-m", "issue_planner.runner"], env=env,
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, expected)
                self.assertIn(log, result.stdout + result.stderr)
