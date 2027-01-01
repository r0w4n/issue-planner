import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from issue_planner.contract import ContractError, digest
from issue_planner import planning, runner
from issue_planner.github import GitHub
from issue_planner.runner import dispatch
from test_contract import proposal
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

    def stage_correction(self, generation):
        return None


class ClarificationFixture(ActionsFixture):
    def __init__(self):
        super().__init__()
        self.comment_ids = {}
        self.commands = []
        self.adapter = GitHub.__new__(GitHub)
        self.adapter.owner = OWNER
        self.adapter.publisher = super().read().snapshot.publisher
        self.adapter.graphql = lambda *_: {"node": {
            "lastEditedAt": None,
            "userContentEdits": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
            "closedByPullRequestsReferences": {"totalCount": 0},
        }}

    def row(self, identifier, author, body):
        index = self.comment_ids.setdefault(identifier, len(self.comment_ids) + 1)
        return {"id": index, "node_id": identifier, "user": {"id": author}, "body": body,
                "created_at": "2027-01-01T00:00:00Z", "updated_at": "2027-01-01T00:00:00Z"}

    def comment(self, body, author=OWNER):
        self.commands.append(self.row(f"user-comment-{len(self.commands)}", author, body))

    def read(self):
        live = super().read()
        view = live.snapshot
        rows = [self.row(comment.id, comment.author_id, comment.body) for comment in view.comments]
        sources, revision, active, context = self.adapter._requirements(
            {"node_id": view.parent, "title": view.sources["title"], "body": view.sources["body"]},
            [*rows, *self.commands], self.journal(), view.comments,
        )
        return replace(live, active_implementation=active, snapshot=replace(
            view, sources=sources, revision=revision, clarification_answers=context,
        ))

    def tracked_paths(self, _):
        return {"app.py"}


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

    def test_owner_recover_corrects_staged_edges_and_validation_without_recreating(self):
        staged = proposal()
        staged["slices"][1]["depends_on"] = {}
        staged["coverage"] = {
            key: {**value, "contributors": []} for key, value in staged["coverage"].items()
        }
        self.github.issues["P"] = replace(self.github.issues["P"], blocked_by=())
        self.github.tracked_paths = lambda _: {"app.py"}
        self.dispatch("workflow_dispatch", confirmation())

        def interrupt(name):
            if name == "child_found" and self.github.writes.count("child_found") == 2:
                raise ContractError("simulated publisher timeout")

        self.github.after_write = interrupt
        with self.assertRaisesRegex(ContractError, "simulated publisher timeout"):
            planning.publish(self.github, self.tickets[-1][1], json.dumps(staged), run=721)
        self.github.after_write = lambda _: None
        old_children = dict(self.github.journal().current.children)
        old_bodies = {key: self.github.issues[key].body for key in old_children.values()}
        self.github.stage_correction = lambda generation: {
            "comment": "owner-repair", "proposal": digest(staged),
            "dependencies": {"second": {"first": "Validated practice must finish first"}},
            "validation": {"first": {
                "criterion": "Validate the initial capability through real practice.",
                "evidence": "Record hands-on practice results before completing this slice.",
            }},
        }
        recovery = confirmation()
        recovery["inputs"]["command"] = "recover"
        def interrupt_correction(name):
            if name == "stage_correction":
                raise ContractError("timeout after correction")

        self.github.after_write = interrupt_correction
        with self.assertRaisesRegex(ContractError, "timeout after correction"):
            self.dispatch("workflow_dispatch", recovery, {**ENV, "GITHUB_RUN_ID": "722"})
        self.assertFalse(self.github.verdict().authorised)

        self.github.after_write = lambda _: None
        self.github.stage_correction = lambda _: None
        result = self.dispatch("workflow_dispatch", recovery, {**ENV, "GITHUB_RUN_ID": "723"})
        self.assertIn('"validity": "valid"', result)
        current = self.github.journal().current
        self.assertEqual(current.children, old_children)
        self.assertEqual(self.github.issues[old_children["second"]].blocked_by, (old_children["first"],))
        self.assertEqual({key: self.github.issues[key].body for key in old_children.values()}, old_bodies)
        criterion = next(item for item in current.manifest["criteria"] if "real practice" in item["text"])
        self.assertEqual(current.manifest["coverage"][criterion["id"]]["owner"], "first")
        self.assertEqual(self.github.writes.count("reserve"), 1)
        self.assertEqual(self.github.writes.count("create_child"), 2)
        self.assertEqual(self.github.writes.count("stage_correction"), 1)
        self.assertEqual(self.github.writes.count("manifest"), 1)
        writes = self.github.writes[:]
        self.dispatch("workflow_dispatch", recovery, {**ENV, "GITHUB_RUN_ID": "724"})
        self.assertEqual(self.github.writes, writes)

    def test_clarification_comment_and_owner_answer_round_trip(self):
        self.github = ClarificationFixture()
        self.dispatch("workflow_dispatch", confirmation())
        question = "May the app store results between sessions?"
        draft = {"outcome": "needs_clarification", "questions": [question, "Who can see the results?"]}
        with patch.dict(os.environ, {"PLANNER_TICKET": json.dumps(self.tickets[0][1]),
                                      "GITHUB_RUN_ID": ENV["GITHUB_RUN_ID"],
                                      "PLANNER_ANALYSIS_RESULT": "success", "PLANNER_PROPOSAL": json.dumps(draft)}), \
                patch.object(planning, "environment_github", return_value=self.github), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(planning.main(), 0)
        self.assertIn('"validity": "needs_clarification"', output.getvalue())
        notices = [record.body for record in self.github.comments if "## Planning needs your input" in record.body]
        self.assertEqual(len(notices), 1)
        self.assertIn(f"\n1. {question}\n2. Who can see the results?", notices[0])
        self.assertIn("/planner answer 1", notices[0])
        self.assertIn("`confirm`", notices[0])
        self.assertFalse(self.github.verdict().authorised)

        # Confirm also surfaces a previously published hidden-only clarification,
        # without model spend; repeating it leaves the one notice alone.
        self.github.comments[:] = [comment for comment in self.github.comments if comment.body not in notices]
        bounds = self.github.writes.count("reserve")
        self.github.comment("/planner answer 1\n1. No", author=123)
        self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "722"})
        self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "723"})
        self.assertEqual(len(self.tickets), 1)
        self.assertEqual(self.github.writes.count("reserve"), bounds)
        self.assertEqual(sum("## Planning needs your input" in comment.body for comment in self.github.comments), 1)

        answer = "1. Yes\n2. Only the learner"
        self.github.comment(f"/planner answer 1\n{answer}")
        self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "724"})
        ticket = self.tickets[-1][1]
        self.assertEqual(ticket["generation"], 2)
        self.assertEqual(ticket["sources"]["answers"], [answer])
        self.assertEqual(ticket["clarification_answers"], [
            {"generation": 1, "questions": draft["questions"], "answer_indexes": [0]},
        ])
        self.assertTrue(self.github.ready)
        self.assertFalse(self.github.verdict().authorised)

    def test_stale_clarification_replies_do_not_change_newer_runs_or_a_published_plan(self):
        self.github = ClarificationFixture()
        draft = {"outcome": "needs_clarification", "questions": ["May results be saved?"]}
        self.dispatch("workflow_dispatch", confirmation())
        planning.publish(self.github, self.tickets[-1][1], json.dumps(draft), run=721)

        self.github.comment("/planner answer 1\n1. Yes")
        self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "722"})
        second = self.tickets[-1][1]
        self.assertEqual(second["generation"], 2)
        self.assertEqual(second["sources"]["answers"], ["1. Yes"])

        # The old generation is invalidated already, even without a successor manifest.
        self.github.comment("/planner answer 1\n1. Actually, no")
        followup = {"outcome": "needs_clarification", "questions": ["Who may see saved results?"]}
        planning.publish(self.github, second, json.dumps(followup), run=722)
        self.github.comment("/planner answer 1\n1. Definitely not")
        confirmed = self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "723"})
        self.assertIn("no inference", confirmed)
        self.assertEqual(len(self.tickets), 2)

        self.github.comment("/planner answer 2\n1. Only the learner")
        self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "724"})
        third = self.tickets[-1][1]
        self.assertEqual(third["sources"]["answers"], ["1. Yes", "1. Only the learner"])
        self.assertEqual(third["clarification_answers"], [
            {"generation": 1, "questions": draft["questions"], "answer_indexes": [0]},
            {"generation": 2, "questions": followup["questions"], "answer_indexes": [1]},
        ])
        result = planning.publish(self.github, third, json.dumps(proposal()), run=724)
        self.assertEqual(result.validity, "valid")
        self.github.comment("/planner answer 2\n1. Everyone")
        confirmed = self.dispatch("workflow_dispatch", confirmation(), {**ENV, "GITHUB_RUN_ID": "725"})
        self.assertIn("no inference", confirmed)
        self.assertEqual(self.github.verdict(), result)
        self.assertEqual(len(self.tickets), 3)

    def test_null_or_omitted_retained_children_are_empty_replan_lists(self):
        for value in (None, "omitted"):
            with self.subTest(value=value):
                self.github = ActionsFixture()
                event = confirmation()
                event["inputs"]["command"] = "replan"
                if value != "omitted":
                    event["inputs"]["retained_children"] = value
                self.assertIn("reservation stored", self.dispatch("workflow_dispatch", event))
                self.assertEqual(self.github.journal().current.readiness["decision"]["children"], [])

    def test_runner_failure_after_connection_attempts_sanitised_diagnostic(self):
        self.github.publisher = {"bot_id": 22}
        self.github.pages = lambda path: [
            {"body": comment.body, "user": {"id": comment.author_id}}
            for comment in self.github.comments
        ]
        with tempfile.NamedTemporaryFile(mode="w") as stream:
            json.dump(confirmation(), stream)
            stream.flush()
            env = {**os.environ, **ENV, "GITHUB_EVENT_PATH": stream.name,
                   "GITHUB_EVENT_NAME": "workflow_dispatch"}
            with patch.dict(os.environ, env), patch.object(runner, "environment_github",
                                                           return_value=self.github), \
                    patch.object(runner, "emit"):
                self.assertEqual(runner.main(), 0)
                self.assertEqual(len(self.tickets), 0)
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(runner.main(), 1)
                self.assertIn("expenditure will not be repeated", stderr.getvalue())
                self.assertEqual(len(self.github.comments), 3)
                self.assertEqual(self.github.comments[-1].body,
                                 "Issue planner run 721: planning requires reconciliation. "
                                 "See the workflow job log for the failure reason.")
                self.assertEqual(runner.main(), 1)
                self.assertEqual(len(self.github.comments), 3)

    def test_ignored_event_does_not_write_diagnostic(self):
        with patch.object(runner, "diagnostic") as report:
            self.assertIn("Ignored", self.dispatch("workflow_dispatch", confirmation(123)))
        report.assert_not_called()

    def test_nondefault_dispatch_never_comments_on_unvalidated_target(self):
        targets = (
            {"node_id": "P", "user": {"id": 123}},
            {"node_id": "P", "user": {"id": OWNER}, "pull_request": {"url": "example"}},
            {"node_id": "P", "user": {"id": OWNER}, "pull_request": {}},
            {"node_id": "P", "user": {"id": OWNER},
             "body": "<!-- issue-planner:v1:child:" + "a" * 64 + " -->"},
        )
        with tempfile.NamedTemporaryFile(mode="w") as stream:
            json.dump(confirmation(), stream)
            stream.flush()
            env = {**os.environ, **ENV, "GITHUB_EVENT_PATH": stream.name,
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/topic"}
            for target in targets:
                with self.subTest(target=target):
                    self.github = ActionsFixture()
                    self.github.publisher = {"bot_id": 22}
                    self.github.pages = lambda path: []
                    self.github.request = lambda path: target
                    with patch.dict(os.environ, env), patch.object(runner, "environment_github",
                                                                   return_value=self.github):
                        with contextlib.redirect_stdout(io.StringIO()) as output:
                            self.assertEqual(runner.main(), 0)
                    self.assertIn("Ignored", output.getvalue())
                    self.assertFalse(self.github.comments)
                    self.assertFalse(self.github.writes)

    def test_unreadable_live_target_fails_without_issue_diagnostic(self):
        self.github.request = lambda path: (_ for _ in ()).throw(OSError("unavailable"))
        with tempfile.NamedTemporaryFile(mode="w") as stream:
            json.dump(confirmation(), stream)
            stream.flush()
            env = {**os.environ, **ENV, "GITHUB_EVENT_PATH": stream.name,
                   "GITHUB_EVENT_NAME": "workflow_dispatch"}
            with patch.dict(os.environ, env), patch.object(runner, "environment_github",
                                                           return_value=self.github), \
                    patch.object(runner, "diagnostic") as report, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(runner.main(), 1)
        report.assert_not_called()
        self.assertIn("issue diagnostic unavailable before live target validation", stderr.getvalue())

    def test_mismatched_event_identity_never_diagnoses_different_issue(self):
        event = status_event()
        event["issue"]["node_id"] = "OTHER"
        with patch.object(runner, "diagnostic") as report, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaisesRegex(ContractError, "issue identity differs"):
                self.dispatch("issues", event)
        report.assert_not_called()
        self.assertIn("issue diagnostic unavailable before live target validation", stderr.getvalue())

    def test_diagnostic_write_failure_does_not_hide_original_runner_error(self):
        self.github.pages = lambda path: (_ for _ in ()).throw(OSError("unavailable"))
        with tempfile.NamedTemporaryFile(mode="w") as stream:
            json.dump(confirmation(), stream)
            stream.flush()
            env = {**os.environ, **ENV, "GITHUB_EVENT_PATH": stream.name,
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/topic"}
            with patch.dict(os.environ, env), patch.object(runner, "environment_github",
                                                           return_value=self.github), \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(runner.main(), 1)
        self.assertIn("default branch", stderr.getvalue())
        self.assertIn("unable to write issue diagnostic", stderr.getvalue())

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
