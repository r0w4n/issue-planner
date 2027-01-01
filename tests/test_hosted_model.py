import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

from tests import hosted_model


class HostedModelDispatchTests(unittest.TestCase):
    def dispatch(self, *, owner=6553343, issue=None, automatic="", command=None):
        event = {"sender": {"id": owner}}
        if issue is not None:
            event["inputs"] = {"issue_number": issue, "command": "model-calibrate"}
        elif command is not None:
            event["inputs"] = {"command": command}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as file:
            json.dump(event, file)
            file.flush()
            github = Mock(issue_path="/issues/200")
            github.request.return_value = {
                "title": hosted_model.CALIBRATION_TITLE,
                "body": hosted_model.PREFIX + "\n\nFixture details",
                "labels": [],
            }
            environment = {"GITHUB_EVENT_PATH": file.name, "GITHUB_EVENT_NAME": "workflow_dispatch",
                           "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "400",
                           "PLANNER_OWNER_ID": "6553343", "PLANNER_CANARY_ISSUE": automatic}
            with patch.dict(os.environ, environment), \
                    patch.object(hosted_model, "environment_github", return_value=github) as connect, \
                    patch.object(hosted_model, "confirm", return_value={"issue": 200}) as confirm, \
                    patch.object(hosted_model, "emit") as emit, \
                    redirect_stderr(io.StringIO()) as stderr:
                status = hosted_model.main()
        return status, stderr.getvalue(), connect, confirm, emit

    def test_owner_auto_fixture_uses_verified_live_issue(self):
        status, error, connect, confirm, emit = self.dispatch(automatic="200", command="self-calibrate")
        self.assertEqual((status, error), (0, ""))
        connect.assert_called_once_with(200)
        confirm.assert_called_once()
        emit.assert_called_once_with("ticket", {"issue": 200})

    def test_explicit_fixture_still_supported(self):
        status, error, connect, _, _ = self.dispatch(issue="200")
        self.assertEqual((status, error), (0, ""))
        connect.assert_called_once_with(200)

    def test_auto_fixture_rejects_non_owner_and_conflicting_issue(self):
        for options in ({"owner": 123, "automatic": "200"},
                        {"issue": "201", "automatic": "200"},
                        {"command": "fixed-publish", "automatic": "200"}):
            with self.subTest(options=options):
                status, error, connect, confirm, _ = self.dispatch(**options)
                self.assertEqual(status, 1)
                self.assertIn("canary", error)
                connect.assert_not_called()
                confirm.assert_not_called()
