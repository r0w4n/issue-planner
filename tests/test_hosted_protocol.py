import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace

from issue_planner.contract import ContractError, requirements
from tests.hosted_protocol import FIXTURE_BODY, FIXTURE_TITLE, run
from test_runner import ActionsFixture, ENV, OWNER


def dispatch(command, owner=OWNER):
    return {"sender": {"id": owner}, "inputs": {"issue_number": "1", "command": command}}


class HostedProtocolTests(unittest.TestCase):
    def setUp(self):
        self.api = ActionsFixture()
        self.api.source = requirements(FIXTURE_TITLE + "cancellation", FIXTURE_BODY)
        self.api.issues["P"] = replace(
            self.api.issues["P"], title=self.api.source["title"], body=self.api.source["body"],
        )
        fetch = self.api.request
        self.api.request = lambda path: {**fetch(path), "labels": []}
        self.env = {**ENV, "GITHUB_EVENT_NAME": "workflow_dispatch"}

    def test_cancel_boundary_leaves_one_child_and_zero_authority(self):
        with self.assertRaisesRegex(ContractError, "real GitHub Actions cancellation"):
            run(dispatch("fixed-interrupt"), self.env, lambda _: self.api, pause=lambda _: None)
        self.assertEqual(self.api.writes.count("create_child"), 1)
        self.assertNotIn("child_found", self.api.writes)
        self.assertEqual(self.api.verdict().authorised, ())
        del self.api.create_child
        run(dispatch("fixed-recover"), self.env, lambda _: self.api)
        self.assertEqual(self.api.writes.count("reserve"), 1)
        self.assertEqual(self.api.writes.count("create_child"), 2)
        self.assertEqual(len(self.api.verdict().authorised), 2)

    def test_non_fixture_has_no_writes(self):
        self.api.source["body"] = "Not a fixture"
        with self.assertRaisesRegex(ContractError, "not a fixed protocol fixture"):
            run(dispatch("fixed-interrupt"), self.env, lambda _: self.api)
        self.assertFalse(self.api.writes)

    def test_canary_entry_logs_failure_and_returns_nonzero(self):
        with tempfile.NamedTemporaryFile(mode="w") as stream:
            json.dump(dispatch("fixed-interrupt", owner=1), stream)
            stream.flush()
            result = subprocess.run(
                [sys.executable, "-m", "tests.hosted_protocol", "check"],
                env={**os.environ, **self.env, "GITHUB_EVENT_PATH": stream.name},
                text=True, capture_output=True, check=False,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("explicit owner dispatch", result.stderr)
