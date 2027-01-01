import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from issue_planner.contract import ContractError
from issue_planner import planning
from issue_planner.planning import confirm, publish
from test_contract import proposal
from test_runner import ActionsFixture, OWNER


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.api = ActionsFixture()
        self.api.tracked_paths = lambda _: {"app.py"}
        self.ticket = confirm(self.api, OWNER, 100)

    def test_publisher_rejects_changed_reservation_and_unverified_paths(self):
        payload = json.dumps(proposal())
        with self.assertRaisesRegex(ContractError, "stale"):
            publish(self.api, self.ticket, payload, run=101)
        self.api.tracked_paths = lambda _: {"another.py"}
        with self.assertRaisesRegex(ContractError, "unknown reference"):
            publish(self.api, self.ticket, payload, run=100)
        self.assertEqual(self.api.writes, ["attempt", "reserve"])

    def test_validated_proposal_is_published_and_confirmation_reuses(self):
        published = publish(self.api, self.ticket, json.dumps(proposal()), run=100)
        self.assertEqual(published.validity, "valid")
        self.assertEqual(len(published.authorised), 2)
        count = len(self.api.writes)
        self.assertIsNone(confirm(self.api, OWNER, 101))
        self.assertEqual(len(self.api.writes), count)

    def test_analysis_rerun_rejects_before_credentials_or_network(self):
        result = subprocess.run(
            [sys.executable, "-m", "issue_planner.analyse"],
            env={**os.environ, "GITHUB_RUN_ATTEMPT": "2"},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot rerun a spent reservation", result.stderr)

    def test_revised_answer_can_follow_an_interrupted_clarification_attempt(self):
        questions = {"outcome": "needs_clarification", "questions": ["Which result is intended?"]}
        publish(self.api, self.ticket, json.dumps(questions), run=100)
        self.api.source = {**self.api.source, "answers": ["Use stdout"]}
        self.api.revision = "7" * 64
        self.assertEqual(confirm(self.api, OWNER, 101)["generation"], 2)
        self.api.source = {**self.api.source, "answers": ["Use stdout", "Use UTF-8"]}
        self.api.revision = "8" * 64
        self.assertEqual(confirm(self.api, OWNER, 102)["generation"], 3)
        self.assertEqual(self.api.journal().current.readiness["method"], "clarification")

    def test_malformed_publisher_data_reports_to_issue_after_connection(self):
        self.api.publisher = {"bot_id": 22}
        self.api.pages = lambda path: []
        with patch.dict(os.environ, {"PLANNER_TICKET": "ticket", "GITHUB_RUN_ID": "100",
                                      "PLANNER_ANALYSIS_RESULT": "success"}), \
                patch.object(planning, "checked_ticket", return_value=self.ticket), \
                patch.object(planning, "environment_github", return_value=self.api), \
                patch.object(planning, "publish", side_effect=TypeError("untrusted data")):
            self.assertEqual(planning.main(), 1)
        self.assertEqual(self.api.comments[-1].body,
                         "Issue planner run 100: planning requires reconciliation. "
                         "See the workflow job log for the failure reason.")
