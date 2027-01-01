import json
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace

from issue_planner.contract import ContractError, digest
from issue_planner.journal import load_journal
from issue_planner.protocol import AmbiguousWrite, Live, Planner
from issue_planner.validator import Comment, Issue, Snapshot, validate
from test_contract import PUBLISHER, SOURCES, proposal
from test_journal import attempt_data


class RunnerLost(BaseException):
    pass


class GitHubFixture:
    def __init__(self):
        self.lock = threading.Lock()
        self.source = SOURCES
        self.comments = []
        self.issues = {
            "P": Issue("P", "R", SOURCES["title"], SOURCES["body"], "open", ("B",)),
            "B": Issue("B", "R", "Existing blocker", "", "open"),
        }
        self.writes = []
        self.after_write = lambda _: None
        self.ready = True
        self.active = False
        self.withdrawn = False
        self.period = attempt_data()["readiness"]["period"]
        self.revision = attempt_data()["revision"]
        self.complete = True
        self.child_read_visible = True

    @contextmanager
    def exclusive(self):
        with self.lock:
            yield

    def read(self):
        return Live(Snapshot(
            "R", "P", PUBLISHER, self.source, self.revision, self.withdrawn, dict(self.issues),
            tuple(self.comments), (), self.complete,
        ), self.ready, self.active, self.period)

    def verdict(self):
        view = self.read().snapshot
        journal = self.journal()
        return validate(replace(view, history=journal.history))

    def journal(self):
        return load_journal("R", "P", PUBLISHER, self.comments)

    def _written(self, name):
        self.writes.append(name)
        self.after_write(name)

    def append_comment(self, body):
        self.comments.append(Comment(f"comment-{len(self.comments) + 1}", 22, 21, False, body))
        name = body.splitlines()[0].split(":")[-1]
        if name == "journal":
            name = json.loads(body.splitlines()[1])["action"]
        self._written(name)

    def create_child(self, title, body):
        number = len(self.issues) + 1
        child = Issue(f"C{number}", "R", title, body, "open", parent="P", author_id=22)
        self.issues[child.id] = child
        parent = self.issues["P"]
        self.issues["P"] = replace(parent, children=(*parent.children, child.id))
        self._written("create_child")

    def find_children(self, identity, *, wait=False):
        if not self.child_read_visible:
            return []
        return [issue for issue in self.issues.values() if issue.body.endswith(f":{identity} -->")]

    def find_child_claims(self, identities):
        return {identity: self.find_children(identity) for identity in identities}

    def add_dependency(self, issue, blocker):
        child = self.issues[issue]
        self.issues[issue] = replace(child, blocked_by=(*child.blocked_by, blocker))
        self._written("add_dependency")


def begin(planner, readiness=None):
    data = attempt_data()
    return planner.begin(data["readiness"] if readiness is None else readiness, data["base"])


def publish(planner):
    return planner.stage_and_publish(1, proposal(), ["app.py"])


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.github = GitHubFixture()
        self.planner = Planner(self.github)

    def test_nothing_authorised_until_manifest_then_no_republication(self):
        def verify_boundary(write):
            if write in ("manifest", "manifest_found"):
                self.assertEqual(self.github.verdict().validity, "valid")
            else:
                self.assertFalse(self.github.verdict().authorised)

        self.github.after_write = verify_boundary
        self.assertTrue(begin(self.planner))
        result = publish(self.planner)
        self.assertEqual(result.validity, "valid")
        self.assertEqual(len(result.authorised), 2)
        writes = self.github.writes[:]
        self.assertFalse(begin(self.planner))
        self.assertEqual(self.planner.stage_and_publish(), result)
        self.assertEqual(self.github.writes, writes)

    def test_clarification_notice_reconciles_lost_response_and_renders_literal_questions(self):
        begin(self.planner)

        def lose_response(_):
            if "## Planning needs your input" in self.github.comments[-1].body:
                raise AmbiguousWrite("lost response")

        self.github.after_write = lose_response
        draft = {"outcome": "needs_clarification", "questions": ["Allow **sharing**?\n1. Scope?"]}
        result = self.planner.stage_and_publish(1, draft)
        self.assertEqual(result.validity, "needs_clarification")
        self.assertFalse(result.authorised)
        self.assertIn("\n1. Allow &#42;&#42;sharing&#42;&#42;? 1. Scope?\n", self.github.comments[-1].body)
        writes = self.github.writes[:]
        self.assertEqual(self.planner.stage_and_publish(), result)
        self.assertEqual(self.github.writes, writes)

    def test_runner_death_between_each_durable_write(self):
        begin(self.planner)
        publish(self.planner)
        expected_writes = self.github.writes[:]
        for boundary, write in enumerate(expected_writes, 1):
            with self.subTest(boundary=boundary, write=write):
                remote = GitHubFixture()
                planner = Planner(remote)

                def kill_runner(_):
                    if len(remote.writes) == boundary:
                        raise RunnerLost()

                remote.after_write = kill_runner
                with self.assertRaises(RunnerLost):
                    begin(planner)
                    publish(planner)
                self.assertEqual(bool(remote.verdict().authorised),
                                 boundary >= expected_writes.index("manifest") + 1)
                remote.after_write = lambda _: None
                resumed = Planner(remote)
                if write == "reserve":
                    self.assertFalse(begin(resumed))
                    with self.assertRaisesRegex(ContractError, "no recoverable staged proposal"):
                        resumed.stage_and_publish()
                elif write == "stage_intent":
                    with self.assertRaisesRegex(ContractError, "no recoverable staged proposal"):
                        resumed.stage_and_publish()
                    self.assertEqual(publish(resumed).validity, "valid")
                elif write in ("child_intent", "edge_intent", "manifest_intent"):
                    count = len(remote.writes)
                    with self.assertRaisesRegex(ContractError, "uncertain"):
                        resumed.stage_and_publish()
                    self.assertEqual(len(remote.writes), count)
                else:
                    if write == "attempt":
                        self.assertTrue(begin(resumed))
                        result = publish(resumed)
                    else:
                        result = resumed.stage_and_publish()
                    self.assertEqual(result.validity, "valid")
                    self.assertEqual(remote.writes, expected_writes)

    def test_ambiguous_create_with_stale_child_read_never_recreates(self):
        begin(self.planner)

        def lose_response(name):
            if name == "create_child":
                self.github.child_read_visible = False
                raise AmbiguousWrite("accepted, response lost")

        self.github.after_write = lose_response
        with self.assertRaisesRegex(ContractError, "child create outcome uncertain"):
            publish(self.planner)
        for _ in range(3):
            with self.assertRaisesRegex(ContractError, "child create outcome uncertain"):
                self.planner.stage_and_publish()
        self.assertEqual(self.github.writes.count("create_child"), 1)
        self.github.child_read_visible = True
        self.github.after_write = lambda _: None
        self.assertEqual(self.planner.stage_and_publish().validity, "valid")
        self.assertEqual(self.github.writes.count("create_child"), 2)

    def test_ambiguous_manifest_response_recovers_once(self):
        begin(self.planner)

        def lose_response(name):
            if name == "manifest":
                raise AmbiguousWrite("accepted, response lost")

        self.github.after_write = lose_response
        self.assertEqual(publish(self.planner).validity, "valid")
        self.assertEqual(self.github.writes.count("manifest"), 1)

    def test_withdrawal_and_request_edit_before_and_during_manifest(self):
        for boundary in ("create_child", "manifest_intent", "manifest"):
            with self.subTest(boundary=boundary):
                self.setUp()
                begin(self.planner)

                def withdraw(name):
                    if name == boundary:
                        self.github.withdrawn = True
                        self.github.ready = False

                self.github.after_write = withdraw
                with self.assertRaisesRegex(ContractError, "invalidated: readiness|withdrawn"):
                    publish(self.planner)
                self.assertEqual("manifest" in self.github.writes, boundary == "manifest")
                self.assertFalse(self.github.verdict().authorised)
                self.assertEqual(self.github.issues["P"].body, SOURCES["body"])

    def test_requirements_edit_racing_manifest_commit_is_invalidated_irreversibly(self):
        begin(self.planner)

        def edit(name):
            if name == "manifest":
                self.github.issues["P"] = replace(self.github.issues["P"], body="Edited requirement")
                self.github.source = {**SOURCES, "body": "Edited requirement"}
                self.github.revision = "f" * 64
                self.assertEqual(self.github.verdict().validity, "invalid")

        self.github.after_write = edit
        with self.assertRaisesRegex(ContractError, "invalidated: requirements"):
            publish(self.planner)
        self.github.issues["P"] = replace(self.github.issues["P"], body=SOURCES["body"])
        self.github.source = SOURCES
        self.github.revision = attempt_data()["revision"]
        self.assertEqual(self.github.verdict().validity, "superseded")

    def test_changed_original_contract_invalidates_no_split(self):
        begin(self.planner)
        base = proposal()
        criterion = base["criteria"][0]["id"]
        small = {
            "outcome": "no_split", "criteria": base["criteria"],
            "coverage": {criterion: {"owner": "parent", "contributors": [], "evidence": "Tests pass"}},
            "completion": {"integration_criterion": None},
        }
        result = self.planner.stage_and_publish(1, small)
        self.assertEqual(result.authorised, ("P",))
        self.github.source = {**SOURCES, "amendments": ["Change observable output"]}
        self.assertEqual(self.github.verdict().validity, "invalid")
        self.assertFalse(self.github.verdict().authorised)

    def test_manual_children_and_inaccessible_graph_hold(self):
        self.github.issues["P"] = replace(self.github.issues["P"], children=("manual",))
        with self.assertRaisesRegex(ContractError, "existing children"):
            begin(self.planner)
        self.assertFalse(self.github.writes)
        self.github.complete = False
        with self.assertRaisesRegex(ContractError, "incomplete"):
            begin(self.planner)

    def test_concurrent_runs_serialise_and_reuse_generation(self):
        entered = threading.Event()
        second_started = threading.Event()
        resume = threading.Event()
        failures = []
        results = []
        begin(self.planner)

        def pause(name):
            if name == "create_child" and not entered.is_set():
                entered.set()
                if not resume.wait(2):
                    raise RuntimeError("timed out waiting for concurrent test run")

        def run(second=False):
            try:
                if second:
                    second_started.set()
                results.append(publish(Planner(self.github)))
            except Exception as error:
                failures.append(error)

        self.github.after_write = pause
        first = threading.Thread(target=run)
        first.start()
        self.assertTrue(entered.wait(2))
        second = threading.Thread(target=run, args=(True,))
        second.start()
        self.assertTrue(second_started.wait(2))
        resume.set()
        first.join(2)
        second.join(2)
        self.assertFalse(failures)
        self.assertEqual([result.generation for result in results], [1, 1])
        self.assertEqual(self.github.writes.count("create_child"), 2)
        self.assertEqual(self.github.writes.count("manifest"), 1)

    def test_supersession_requires_owner_for_published_plan_and_rejects_stale_run(self):
        begin(self.planner)
        first = publish(self.planner)
        self.github.source = {**SOURCES, "amendments": ["New requirement"]}
        self.github.revision = "f" * 64
        self.github.issues["P"] = replace(self.github.issues["P"], children=())
        with self.assertRaisesRegex(ContractError, "explicit owner replan"):
            begin(self.planner)
        self.assertEqual(self.github.verdict().validity, "superseded")
        self.github.source = SOURCES
        self.github.revision = "1" * 64
        self.assertFalse(self.github.verdict().authorised)
        readiness = attempt_data()["readiness"]
        readiness["decision"] = {"evidence": digest("signed owner decision"), "children": list(first.authorised)}
        self.assertTrue(begin(self.planner, readiness))
        with self.assertRaisesRegex(ContractError, "superseded generation"):
            publish(self.planner)
        self.assertEqual(self.planner.stage_and_publish(2, proposal(), ["app.py"]).generation, 2)
        self.github.comments = [comment for comment in self.github.comments
                                if comment.id != self.github.journal().current.generation.manifest_id]
        self.assertFalse(self.github.verdict().authorised)

    def test_clarification_can_resume_with_revised_requirements_while_ready(self):
        begin(self.planner)
        result = self.planner.stage_and_publish(1, {
            "outcome": "needs_clarification", "questions": ["Which output is required?"],
        })
        self.assertEqual(result.validity, "needs_clarification")
        self.assertFalse(result.authorised)
        self.assertFalse(begin(self.planner))
        self.github.source = {**SOURCES, "answers": ["Use standard output"]}
        self.github.revision = "f" * 64
        readiness = {**attempt_data()["readiness"], "method": "clarification"}
        self.assertTrue(begin(self.planner, readiness))
        self.assertEqual(self.planner.stage_and_publish(2, proposal(), ["app.py"]).validity, "valid")
