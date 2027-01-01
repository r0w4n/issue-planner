import unittest
from unittest.mock import Mock, patch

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


class RecoveryReadTests(unittest.TestCase):
    def test_repository_and_native_lists_cover_detached_and_recent_children(self):
        api = GitHub.__new__(GitHub)
        api.repo_path = "/repos/me/repo"
        api.number = 1
        api.publisher = PUBLISHER
        marker = "<!-- issue-planner:v1:child:identity -->"
        api._issue_node = lambda identifier: identifier
        api._as_issue = lambda identifier, author: (identifier, author)

        def row(identifier, body=marker):
            return {"node_id": identifier, "body": body, "user": {"id": PUBLISHER["bot_id"]}}

        initial = [row("attached", "old body"), row("detached")]
        api.pages = Mock(side_effect=[initial, [row("attached")]])
        matches = api._scan_children(marker)
        self.assertEqual(set(matches), {("attached", 22), ("detached", 22)})
        self.assertIn("state=all", api.pages.call_args_list[0].args[0])
        self.assertNotIn("creator=", api.pages.call_args_list[0].args[0])

    def test_empty_post_write_read_retries_reads_only(self):
        api = GitHub.__new__(GitHub)
        api._scan_children = Mock(side_effect=[[], [], ["child"]])
        with patch("issue_planner.github.time.sleep") as wait:
            self.assertEqual(api.find_children("identity", wait=True), ["child"])
        self.assertEqual(api._scan_children.call_count, 3)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [1, 2])

    def test_batch_child_claims_check_live_and_edited_markers_in_one_scan(self):
        api = GitHub.__new__(GitHub)
        api.repo_path = "/repos/me/repo"
        api.number = 1
        api.publisher = PUBLISHER
        rows = [{"node_id": node, "body": body, "user": {"id": PUBLISHER["bot_id"]}}
                for node, body in (("first", "<!-- issue-planner:v1:child:one -->"),
                                   ("second", "<!-- issue-planner:v1:child:two -->"),
                                   ("detached", "edited body"))]
        api.pages = Mock(side_effect=[rows, rows[:2]])
        api.graphql = Mock(side_effect=lambda _, variables: {"node": {"userContentEdits": {
            "totalCount": int(variables["id"] == "detached"),
            "nodes": [{"deletedAt": None, "diff": "<!-- issue-planner:v1:child:one -->"}]
                     if variables["id"] == "detached" else [],
            "pageInfo": {"hasNextPage": False},
        }}})
        api._issue_node = lambda identifier: identifier
        api._as_issue = lambda identifier, _: identifier
        self.assertEqual(api.find_child_claims(["one", "two"]), {"one": ["first", "detached"], "two": ["second"]})
        self.assertEqual(api.pages.call_count, 2)
        self.assertEqual(api.graphql.call_count, 3)

    def test_batch_still_detects_same_second_edits_and_unreadable_comments(self):
        api = GitHub.__new__(GitHub)
        api.publisher = PUBLISHER
        rows = [
            {"node_id": f"M{index}", "user": {"id": 22}, "performed_via_github_app": {"id": 21},
             "created_at": "instant", "updated_at": "instant", "body": f"record {index}"}
            for index in range(3)
        ]
        nodes = [
            {"id": row["node_id"], "body": row["body"], "lastEditedAt": None if index != 1 else "instant",
             "userContentEdits": {"totalCount": 0}}
            for index, row in enumerate(rows)
        ]
        api.graphql = Mock(return_value={"nodes": nodes})
        self.assertEqual([comment.edited for comment in api._read_comment_authorities(rows)], [False, True, False])
        api.graphql.assert_called_once()
        api.graphql.return_value = {"nodes": [*nodes[:2], None]}
        with self.assertRaisesRegex(ContractError, "edit history is unreadable"):
            api._read_comment_authorities(rows)


class StageCorrectionTests(unittest.TestCase):
    def test_owner_and_unedited_command_required_for_exact_generation(self):
        api = GitHub.__new__(GitHub)
        api.repo_path = "/repos/me/repo"
        api.number = 1
        api.owner = 42
        command = {
            "node_id": "owner-command", "user": {"id": api.owner},
            "body": '/planner repair-stage 2\n{"proposal":"staged","dependencies":{},"validation":{}}',
            "created_at": "same-second", "updated_at": "same-second",
        }
        spoof = {**command, "user": {"id": 99}}
        api.pages = Mock(return_value=[spoof, command])
        api.graphql = Mock(return_value={"node": {
            "lastEditedAt": None, "userContentEdits": {"totalCount": 0},
        }})
        self.assertIsNone(api.stage_correction(1))
        api.graphql.assert_not_called()
        self.assertEqual(api.stage_correction(2)["comment"], "owner-command")
        api.graphql.return_value["node"]["userContentEdits"]["totalCount"] = 1
        with self.assertRaisesRegex(ContractError, "edited owner command"):
            api.stage_correction(2)
