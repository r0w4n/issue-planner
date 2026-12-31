import unittest
from unittest.mock import Mock

from issue_planner.contract import ContractError, digest, encode_record
from issue_planner.github import GitHub
from issue_planner.journal import Journal
from test_contract import PUBLISHER
from test_journal import attempt_data


class CursorTests(unittest.TestCase):
    def setUp(self):
        self.api = GitHub.__new__(GitHub)
        self.api.repository = "R"
        self.api.publisher = PUBLISHER
        self.api.repo_path = "/repos/me/repo"
        self.api.number = 1
        self.api.bot_node = "bot-node"
        self.pin = {"id": "cursor", "fullDatabaseId": "914"}
        self.api._pin = Mock(return_value=self.pin)
        self.api.graphql = Mock(return_value={"node": {
            "userContentEdits": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
        }})
        self.journal = Journal("R", "P", PUBLISHER)
        self.event = self.journal.event(1, "attempt", attempt_data())

    def row(self, head):
        return {
            "node_id": "cursor", "user": {"id": 22}, "performed_via_github_app": {"id": 21},
            "body": encode_record("cursor", self.api._cursor_value("P", head)),
        }

    def test_deleting_tail_of_journal_does_not_restore_older_head(self):
        current = self.row(digest(self.event))
        self.api.request = Mock(return_value=current)
        with self.assertRaisesRegex(ContractError, "does not match"):
            self.api._verify_cursor("P", [current], self.journal)
        self.journal.apply(self.event)
        self.assertEqual(self.api._verify_cursor("P", [current], self.journal), (self.pin, current))

    def test_losing_pin_or_non_app_edit_holds(self):
        self.journal.apply(self.event)
        current = self.row(digest(self.event))
        self.api.request = Mock(return_value=current)
        self.api._pin.return_value = None
        with self.assertRaisesRegex(ContractError, "missing or no longer pinned"):
            self.api._verify_cursor("P", [current], self.journal)
        self.api._pin.return_value = self.pin
        edits = {"totalCount": 1, "nodes": [{"editor": {"id": "not-app"}, "deletedAt": None}],
                 "pageInfo": {"hasNextPage": False}}
        self.api.graphql.return_value = {"node": {"userContentEdits": edits}}
        with self.assertRaisesRegex(ContractError, "non-App"):
            self.api._verify_cursor("P", [current], self.journal)

    def test_interrupted_advance_has_no_authority(self):
        empty = self.row(None)
        advanced = self.row(digest(self.event))
        self.api.request = Mock(side_effect=[empty, advanced, advanced])
        self.api._advance_cursor("P", [empty], self.journal, self.event)
        self.assertEqual(self.api.request.call_args_list[1].kwargs["method"], "PATCH")
        self.api.request = Mock(return_value=advanced)
        with self.assertRaisesRegex(ContractError, "does not match"):
            self.api._verify_cursor("P", [advanced], self.journal)
