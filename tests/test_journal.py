import unittest
from dataclasses import replace

from issue_planner.contract import ContractError, digest
from issue_planner.journal import Journal, load_journal
from issue_planner.validator import Comment
from test_contract import PUBLISHER, SOURCES, proposal


def attempt_data():
    return {
        "readiness": {
            "owner": 123, "method": "owner_confirmation",
            "period": "b" * 64, "evidence": "c" * 64, "decision": None,
        },
        "source": SOURCES, "revision": "d" * 64, "base": "e" * 40,
        "parent_blockers": ["B"],
    }


def append(journal, action, data, number=1):
    body = journal.body(number, action, data)
    journal.apply(journal.event(number, action, data))
    return Comment(f"event-{len(journal.records)}", 22, 21, False, body)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.journal = Journal("R", "P", PUBLISHER)
        self.event = append(self.journal, "attempt", attempt_data())

    def test_attempt_and_expenditure_exist_independent_of_proposal(self):
        spent = append(self.journal, "reserve", {})
        journal = load_journal("R", "P", PUBLISHER, [spent, self.event])
        self.assertTrue(journal.current.budget_reserved)
        self.assertEqual(journal.current.readiness, attempt_data()["readiness"])
        self.assertIsNone(journal.current.stage)
        with self.assertRaisesRegex(ContractError, "already exists"):
            append(journal, "reserve", {})

    def test_missing_or_corrupt_staging_is_detectable(self):
        append(self.journal, "reserve", {})
        stage = {"proposal": proposal(), "paths": ["app.py"]}
        append(self.journal, "stage_intent", {"digest": digest(stage)})
        self.assertIsNotNone(self.journal.current.stage_digest)
        self.assertIsNone(self.journal.current.stage)
        with self.assertRaisesRegex(ContractError, "integrity"):
            append(self.journal, "stage", {**stage, "paths": []})
        append(self.journal, "stage", stage)
        self.assertEqual(self.journal.current.stage, stage)

    def test_stage_correction_rejects_wrong_proposal_cycles_and_manifest_intent(self):
        append(self.journal, "reserve", {})
        stage = {"proposal": proposal(), "paths": ["app.py"]}
        append(self.journal, "stage_intent", {"digest": digest(stage)})
        append(self.journal, "stage", stage)
        for key, issue in (("first", "C1"), ("second", "C2")):
            append(self.journal, "child_intent", {"key": key})
            append(self.journal, "child_found", {"key": key, "issue": issue})
        correction = {
            "comment": "owner-command", "proposal": digest(stage["proposal"]),
            "dependencies": {}, "validation": {"first": {"criterion": "Verify manually", "evidence": "Record results"}},
        }
        with self.assertRaisesRegex(ContractError, "does not match"):
            append(self.journal, "stage_correction", {**correction, "proposal": "b" * 64})
        with self.assertRaisesRegex(ContractError, "dependency cycle"):
            append(self.journal, "stage_correction", {
                **correction, "dependencies": {"first": {"second": "A circular dependency"}},
            })
        append(self.journal, "manifest_intent", {"manifest": {"outcome": "split"}})
        with self.assertRaisesRegex(ContractError, "requires an unpublished"):
            append(self.journal, "stage_correction", correction)
        self.assertEqual(self.journal.current.stage, stage)
        self.assertIsNone(self.journal.current.corrected_proposal)

    def test_generation_is_monotonic_and_invalidation_cannot_be_undone(self):
        with self.assertRaisesRegex(ContractError, "overlapping"):
            append(self.journal, "attempt", attempt_data(), number=2)
        append(self.journal, "invalidate", {"reason": "requirements"})
        with self.assertRaisesRegex(ContractError, "after generation invalidation"):
            append(self.journal, "reserve", {})
        append(self.journal, "attempt", attempt_data(), number=2)
        self.assertTrue(self.journal.history[0].invalidated)
        self.assertEqual(self.journal.history[1].number, 2)

    def test_journal_fails_closed_on_forks_edits_copies_and_gaps(self):
        spent = append(self.journal, "reserve", {})
        for parent, events, reason in [
            ("P", [spent], "missing a predecessor"),
            ("P", [replace(self.event, edited=True)], "edited"),
            ("P", [self.event, replace(self.event, id="copy")], "forked"),
            ("other-parent", [self.event, spent], "copied"),
        ]:
            with self.subTest(parent=parent, reason=reason), self.assertRaisesRegex(ContractError, reason):
                load_journal("R", parent, PUBLISHER, events)
