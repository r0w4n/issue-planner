import json
import subprocess
import sys
import unittest
from dataclasses import asdict, replace

from issue_planner.contract import (
    MARKER, ContractError, canonical, decode_record, digest, encode_record, issue_contract,
    owner_criteria, requirements, slice_identity, strict_json, validate_manifest, validate_proposal,
)
from issue_planner.validator import Comment, Generation, Issue, Snapshot, validate


PUBLISHER = {"app_id": 21, "bot_id": 22, "installation_id": 23}
SOURCES = requirements("Plan example", "## Acceptance Criteria\n- [ ] Example works")
CRITERIA = [{"id": key, "text": text} for key, text in owner_criteria(SOURCES).items()]
COVERAGE = {
    CRITERIA[0]["id"]: {"owner": "second", "contributors": ["first"], "evidence": "Tests pass"}
}
COMPLETION = {"integration_criterion": CRITERIA[0]["id"]}


def proposal():
    def part(key, depends_on):
        return {
            "key": key, "title": f"Deliver {key}", "outcome": f"{key} works",
            "acceptance": ["Example works"], "validation": "Run unit tests", "paths": ["app.py"],
            "depends_on": depends_on, "constraints": [], "exclusions": [],
        }

    return {
        "outcome": "split", "criteria": CRITERIA, "coverage": COVERAGE,
        "completion": COMPLETION,
        "slices": [part("first", {}), part("second", {"first": "Uses first behaviour"})],
    }


def published():
    parent = Issue("P", "R", SOURCES["title"], SOURCES["body"], "open", ("B",), ("C1", "C2"))
    blocker = Issue("B", "R", "Blocker", "", "open")
    issues = {"P": parent, "B": blocker}
    children = []
    for key, issue_id, blockers in [("first", "C1", ("B",)), ("second", "C2", ("C1",))]:
        identity = slice_identity("R", "P", 1, key)
        title = f"Deliver {key}"
        body = f"Work\n\n{MARKER}child:{identity} -->"
        issues[issue_id] = Issue(issue_id, "R", title, body, "open", blockers, parent="P", author_id=22)
        children.append({
            "key": key, "issue": issue_id, "identity": identity,
            "content": digest(issue_contract(title, body)), "blocked_by": list(blockers),
        })
    manifest = {
        "version": 1, "repository": "R", "parent": "P", "publisher": PUBLISHER,
        "requirements": digest(SOURCES), "generation": 1, "proposal": digest(proposal()),
        "base": "a" * 40, "outcome": "split", "parent_blockers": ["B"],
        "criteria": CRITERIA, "coverage": COVERAGE, "completion": COMPLETION, "children": children,
    }
    record = Comment("comment", 22, 21, False, encode_record("manifest", manifest))
    generation = Generation(1, digest(SOURCES), "revision", digest(proposal()), digest(manifest), "comment")
    return Snapshot("R", "P", PUBLISHER, SOURCES, "revision", False, issues, (record,), (generation,), True)


class ContractTests(unittest.TestCase):
    def test_canonical_bytes_and_digest(self):
        self.assertEqual(canonical({"z": "é\n", "a": [1, "<"]}), b'{"a":[1,"<"],"z":"\xc3\xa9\\n"}')
        self.assertEqual(digest({"a": 1}), "015abd7f5cc57a2dd94b7590f04ad8084273905ee33ec5cebeae62276a97f862")
        self.assertEqual(requirements("Title", "a\r\nb\r", ["x\r"]), requirements("Title", "a\nb\n", ["x\n"]))
        self.assertNotEqual(requirements("Title", "a "), requirements("Title", "a"))

    def test_requirements_extraction_is_stable_and_skips_examples(self):
        criteria = owner_criteria(requirements("T", """```md
- [ ] Not a real criterion
```
## Acceptance criteria
- First
- [x] Second
## Constraints
- Not a list item for acceptance
- [ ] Second
""", ["- [ ] Third"]))
        self.assertEqual(list(criteria.values()), ["First", "Second", "Second", "Third"])
        self.assertEqual(len(criteria), 4)

    def test_record_format_is_canonical_bounded_and_escapes_markdown(self):
        value = {"body": "-->\n@owner"}
        record = encode_record("manifest", value)
        self.assertEqual(record.count("-->"), 1)
        self.assertEqual(decode_record(record, "manifest"), value)
        for invalid in ('{"z": 1,"z": 2}', '{"z": NaN}', '{"z": 1e400}'):
            with self.assertRaises(ContractError):
                strict_json(invalid)
        with self.assertRaises(ContractError):
            decode_record(record + "\n", "manifest")
        with self.assertRaises(ContractError):
            encode_record("manifest", {"body": "a" * 60_000})

    def test_proposal_rejects_unknown_fields_roles_and_references(self):
        validate_proposal(proposal(), SOURCES, {"app.py"})
        for key, value in [
            ("labels", ["ai-task"]), ("title", "Ask @someone"), ("title", "<!-- marker -->"),
            ("title", "Fixes example/repo#10"), ("title", "Fixes: #12"),
            ("outcome", "Closes: #13"), ("paths", ["../runner-file"]),
            ("depends_on", {"second": "Creates an invalid cycle"}),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ContractError):
                bad = proposal()
                bad["slices"][0][key] = value
                validate_proposal(bad, SOURCES, {"app.py"})
        bad = proposal()
        bad["criteria"] = []
        with self.assertRaisesRegex(ContractError, "owner-stated"):
            validate_proposal(bad, SOURCES, {"app.py"})

    def test_manifest_schema_rejects_bool_and_unknown_versions(self):
        manifest = decode_record(published().comments[0].body, "manifest")
        validate_manifest(manifest)
        for version in [True, 0, 2]:
            with self.assertRaisesRegex(ContractError, "unsupported"):
                validate_manifest({**manifest, "version": version})


class ValidatorTests(unittest.TestCase):
    def test_validity_and_readiness_are_separate(self):
        snapshot = published()
        result = validate(snapshot)
        self.assertEqual(result.validity, "valid")
        self.assertEqual(result.readiness, {"C1": "blocked", "C2": "blocked"})
        for state, expected in [("completed", "ready"), ("not_planned", "held"), ("duplicate", "held")]:
            issues = {**snapshot.issues, "B": replace(snapshot.issues["B"], state=state)}
            result = validate(replace(snapshot, issues=issues))
            self.assertEqual(result.validity, "valid")
            self.assertEqual(result.readiness["C1"], expected)

    def test_no_authority_without_manifest_even_when_children_exist(self):
        snapshot = published()
        pending = replace(snapshot.history[0], manifest_id=None)
        result = validate(replace(snapshot, comments=(), history=(pending,)))
        self.assertEqual(result.validity, "unpublished")
        self.assertFalse(result.authorised)

    def test_manifest_tampering_and_missing_manifest(self):
        snapshot = published()
        record = snapshot.comments[0]
        for comments in [
            (), (replace(record, edited=True),), (replace(record, app_id=99),),
            (record, replace(record, id="duplicate")), (replace(record, id="copied"),),
        ]:
            with self.subTest(comments=comments):
                result = validate(replace(snapshot, comments=comments))
                self.assertEqual(result.validity, "invalid")
                self.assertFalse(result.authorised)

    def test_older_manifest_cannot_become_current(self):
        snapshot = published()
        previous = replace(snapshot.history[0], invalidated=True)
        newest = Generation(2, digest(SOURCES), "revision", "b" * 64, "c" * 64, "deleted")
        for history in [(previous,), (previous, newest), (previous, replace(newest, manifest_id=None))]:
            result = validate(replace(snapshot, history=history))
            self.assertIn(result.validity, ("superseded", "invalid", "unpublished"))
            self.assertFalse(result.authorised)

    def test_changed_child_membership_dependencies_and_external_cycle(self):
        snapshot = published()
        for issue_id, changes, reason in [
            ("C1", {"body": "edited"}, "content digest"),
            ("C1", {"blocked_by": ()}, "graph mismatch"),
            ("P", {"children": ("C1", "C2", "manual")}, "membership"),
            ("B", {"blocked_by": ("C2",)}, "dependency cycle"),
            ("B", {"repository": "another repo"}, "cross-repository"),
        ]:
            issues = {**snapshot.issues, issue_id: replace(snapshot.issues[issue_id], **changes)}
            result = validate(replace(snapshot, issues=issues))
            self.assertEqual(result.validity, "invalid")
            self.assertIn(reason, result.reason)
            self.assertFalse(result.authorised)

    def test_req_rollback_and_discussion(self):
        snapshot = published()
        comment = Comment("discussion", 123, None, False, "Ordinary discussion")
        self.assertEqual(validate(replace(snapshot, comments=(*snapshot.comments, comment))).validity, "valid")
        self.assertEqual(validate(replace(snapshot, revision="A to B to A")).validity, "invalid")

    def test_runner_prints_failure_and_returns_nonzero(self):
        snapshot = replace(published(), withdrawn=True)
        result = subprocess.run(
            [sys.executable, "-m", "issue_planner", "validate-snapshot"],
            input=json.dumps(asdict(snapshot)), capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("withdrawn", result.stderr)
        self.assertEqual(json.loads(result.stdout)["authorised"], [])
