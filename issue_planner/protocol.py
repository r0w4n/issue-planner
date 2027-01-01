"""Deterministic publication. Its port performs fresh GitHub reads and one-shot writes."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, replace
from html import unescape

from .contract import (
    MARKER, MAX_COMMENT_BYTES, ContractError, digest, encode_record, issue_contract,
    require, slice_identity, validate_manifest, validate_proposal,
)
from .journal import load_journal
from .validator import Snapshot, _check_history, _manifest_records, _relationship_graph, validate


class AmbiguousWrite(ContractError):
    """A submitted request may have changed GitHub."""


@dataclass(frozen=True)
class Live:
    snapshot: Snapshot
    ready: bool
    active_implementation: bool
    period: str


def child_contract(view, generation, item):
    identity = slice_identity(view.repository, view.parent, generation, item["key"])
    lines = [f"## Outcome\n{item['outcome']}", "## Acceptance criteria"]
    lines.extend(f"- {entry}" for entry in item["acceptance"])
    lines.append(f"## Validation\n{item['validation']}")
    for label, name in (("Locations", "paths"), ("Constraints", "constraints"), ("Exclusions", "exclusions")):
        if item[name]:
            lines.append(f"## {label}")
            lines.extend(f"- {entry}" for entry in item[name])
    if item["depends_on"]:
        lines.append("## Dependencies")
        lines.extend(f"- {key}: {reason}" for key, reason in sorted(item["depends_on"].items()))
    return identity, issue_contract(item["title"], "\n".join(lines) + f"\n\n{MARKER}child:{identity} -->")


def _clarification_notice(manifest):
    def display(question):
        # Keep a model-authored question within one list item, as literal text.
        plain = " ".join("".join(char if char.isprintable() else " " for char in unescape(question)).split())
        return re.sub(r"[\\`*_~!#@\[\]<>|&:/]", lambda match: f"&#{ord(match[0])};", plain)

    questions = "\n".join(f"{index}. {display(question)}"
                          for index, question in enumerate(manifest["questions"], 1))
    body = (
        f"{MARKER}clarification:{digest(manifest)} -->\n"
        "## Planning needs your input\n\n"
        f"Generation {manifest['generation']} is blocked on the decisions below. "
        "No work is authorised by this proposal.\n\n"
        f"{questions}\n\n"
        "**Issue owner:** Post a new comment in this issue thread. On the first line, enter "
        f"`/planner answer {manifest['generation']}`. Below it, answer each question by number. "
        "Post corrections in a new comment rather than editing an answer.\n\n"
        "Keep the issue in **Todo**, then start a fresh run of this repository’s planner caller "
        "from **Actions → Run workflow** on the default branch, with this issue number and "
        "command `confirm`. Posting the answer does not start a run."
    )
    require(len(body.encode()) <= MAX_COMMENT_BYTES, "clarification comment exceeds size limit")
    return body


def _has_clarification_notice(view, body):
    marker = body.partition("\n")[0]
    notices = [comment for comment in view.comments
               if comment.body.partition("\n")[0] == marker
               and comment.author_id == view.publisher["bot_id"]
               and comment.app_id == view.publisher["app_id"]]
    require(len(notices) <= 1 and all(notice.body == body and not notice.edited for notice in notices),
            "clarification comment is duplicated or edited")
    return bool(notices)


class Planner:
    """The exclusive port lock must span every entry point for this parent.

    A port provides read(), exclusive(), append_comment(), create_child(),
    find_children(), find_child_claims(), stage_correction() and add_dependency().
    Non-idempotent writes may never retry inside the port. Complete lookup includes
    closed, detached and edited issues, or raises if the result cannot be established.
    """

    def __init__(self, port):
        self.port = port

    def _read(self):
        live = self.port.read()
        view = live.snapshot
        require(view.complete, "authoritative GitHub data is incomplete")
        journal = load_journal(view.repository, view.parent, view.publisher, view.comments)
        view = replace(view, history=journal.history)
        records, _ = _manifest_records(view)
        _check_history(view, records)
        return replace(live, snapshot=view), journal, records

    def _append(self, journal, generation, action, data):
        _, observed, _ = self._record(journal, generation, action, data)
        return observed

    def _record(self, journal, generation, action, data):
        wanted = journal.event(generation, action, data)
        body = journal.body(generation, action, data)
        trial = deepcopy(journal)
        trial.apply(wanted)
        try:
            self.port.append_comment(body)
        except AmbiguousWrite:
            # An empty read does not authorise moving past a write-ahead record.
            pass
        live, observed, records = self._read()
        require(observed.records == [*journal.records, digest(wanted)],
                "journal write could not be confirmed in GitHub")
        return live, observed, records

    def _record_intent(self, journal, generation, action, data):
        live, observed, records = self._record(journal, generation, action, data)
        self._guard_publication(live, observed)
        return observed, live.snapshot, records

    def _start_guard(self, live):
        view = live.snapshot
        parent = view.issues.get(view.parent)
        require(live.ready and not view.withdrawn, "owner readiness confirmation required")
        require(parent is not None and parent.state == "open", "parent is not open")
        require(not live.active_implementation, "observable active implementation or owner hold")
        require(parent.parent is None, "sub-issues cannot be planned")
        _relationship_graph(view, [view.parent])
        return parent

    def _invalidation(self, live, attempt):
        view = live.snapshot
        parent = view.issues.get(view.parent)
        require(parent is not None, "live parent unavailable")
        if view.revision != attempt.generation.revision or digest(view.sources) != attempt.generation.requirements:
            return "requirements"
        if view.withdrawn or live.period != attempt.readiness["period"]:
            return "readiness"
        if parent.state not in ("open", "completed"):
            return "parent_closed"
        if set(parent.blocked_by) != set(attempt.parent_blockers):
            return "relationships"
        return None

    def _invalidate(self, journal, reason):
        attempt = journal.current
        return self._append(journal, attempt.generation.number, "invalidate", {"reason": reason})

    def begin(self, readiness, base, *, expected=None):
        """Return True only to the invocation that durably reserved inference."""
        return self._authorise(readiness, base, reserve=True, expected=expected)

    def prepare(self, readiness, base, *, expected_requirements, expected_revision):
        """Record owner readiness before a later step is allowed to reserve spend."""
        return self._authorise(
            readiness, base, reserve=False,
            expected=(expected_requirements, expected_revision),
        )

    def _authorise(self, readiness, base, *, reserve, expected=None):
        with self.port.exclusive():
            live, journal, _ = self._read()
            view = live.snapshot
            require(expected is None or expected == (digest(view.sources), view.revision),
                    "requirements changed while recording readiness")
            attempt = journal.current
            if attempt and not attempt.generation.invalidated:
                reason = self._invalidation(live, attempt)
                decision = readiness.get("decision") if readiness else None
                if decision and decision == attempt.readiness["decision"]:
                    decision = None
                if reason or decision:
                    journal = self._invalidate(journal, reason or "owner_replan")
                else:
                    if attempt.budget_reserved:
                        return False
                    if not reserve:
                        return False
                    if readiness != attempt.readiness:
                        journal = self._invalidate(journal, "readiness")
            parent = self._start_guard(live)
            require(readiness is not None and readiness["period"] == live.period,
                    "authenticated current readiness evidence unavailable")
            require(not parent.children, "existing children require owner reconciliation")
            if journal.current is None or journal.current.generation.invalidated:
                self._check_new_attempt(journal, readiness, view)
                data = {
                    "readiness": readiness, "source": view.sources, "revision": view.revision,
                    "base": base, "parent_blockers": sorted(parent.blocked_by),
                }
                journal = self._append(journal, len(journal.attempts) + 1, "attempt", data)
            if reserve:
                self._append(journal, journal.current.generation.number, "reserve", {})
            return True

    def reconcile_invalidation(self):
        """Persist observable invalidation without authorising or spending inference."""
        with self.port.exclusive():
            live, journal, _ = self._read()
            attempt = journal.current
            if attempt and not attempt.generation.invalidated:
                reason = self._invalidation(live, attempt)
                if reason:
                    self._invalidate(journal, reason)
                    return reason
            return None

    @staticmethod
    def _check_new_attempt(journal, readiness, view):
        published = next(
            (item for item in reversed(journal.attempts) if item.generation.manifest_digest is not None),
            None,
        )
        if published:
            clarification = (published.manifest["outcome"] == "needs_clarification"
                             and readiness["method"] == "clarification")
            require(clarification or readiness["decision"] is not None,
                    "existing publication requires explicit owner replan")
            if not clarification:
                expected = sorted(child["issue"] for child in published.manifest.get("children", ()))
                require(sorted(readiness["decision"]["children"]) == expected,
                        "owner decision must account for all former published children")
        for old in journal.attempts:
            if old.budget_reserved and old.generation.requirements == digest(view.sources):
                new_decision = readiness["decision"]
                require(new_decision is not None
                        and all(new_decision != item.readiness["decision"] for item in journal.attempts),
                        "expenditure already reserved for unchanged requirements")

    def stage_and_publish(self, generation=None, proposal=None, paths=(), *, recover=False):
        """Resume a generation or stage one exact proposal from its reserved attempt."""
        with self.port.exclusive():
            live, journal, records = self._read()
            attempt = journal.current
            require(attempt is not None, "no authenticated readiness attempt exists")
            number = attempt.generation.number
            require(generation is None or generation == number, "stale run targets a superseded generation")
            reason = self._invalidation(live, attempt)
            if not attempt.generation.invalidated and reason:
                self._invalidate(journal, reason)
                raise ContractError(f"generation invalidated: {reason}")
            require(not attempt.generation.invalidated, "generation was irreversibly invalidated")
            if number in records:
                return self._finish(live, journal, records[number][0])
            self._start_guard(live)
            require(attempt.budget_reserved, "attempt was interrupted before expenditure reservation")
            if attempt.stage is None:
                require(proposal is not None, "no recoverable staged proposal; inference will not be repeated")
                stage = {"proposal": proposal, "paths": sorted(set(paths))}
                validate_proposal(stage["proposal"], attempt.source, set(stage["paths"]))
                # Prove the entire record fits before writing the stage intent.
                journal.body(number, "stage", stage)
                if attempt.stage_digest is None:
                    journal = self._append(journal, number, "stage_intent", {"digest": digest(stage)})
                require(journal.current.stage_digest == digest(stage), "recovered proposal differs from staging intent")
                journal = self._append(journal, number, "stage", stage)
                attempt = journal.current
            elif proposal is not None:
                require(digest(proposal) == attempt.generation.proposal, "proposal differs from staged proposal")
            validate_proposal(attempt.stage["proposal"], attempt.source, set(attempt.stage["paths"]))
            if recover and attempt.manifest is None and attempt.corrected_proposal is None:
                correction = self.port.stage_correction(number)
                if correction is not None:
                    self._verify_live(journal)
                    journal = self._append(journal, number, "stage_correction", correction)
            return self._publish(journal)

    def _verify_live(self, journal):
        live, observed, records = self._read()
        require(observed.records == journal.records, "authoritative journal changed or read is stale")
        self._guard_publication(live, observed)
        return live.snapshot, records

    def _guard_publication(self, live, observed):
        reason = self._invalidation(live, observed.current)
        if reason:
            self._invalidate(observed, reason)
            raise ContractError(f"generation invalidated: {reason}")
        self._start_guard(live)

    def _publish(self, journal):
        attempt = journal.current
        number = attempt.generation.number
        if attempt.manifest is not None:
            # No response is needed for a write to be possibly committed.
            return self._reconcile_manifest(journal)
        staged_slices = attempt.stage["proposal"].get("slices", ())
        known = [item for item in staged_slices if attempt.children.get(item["key"])]
        if known:
            view, _ = self._verify_live(journal)
            self._verify_child_claims(view, attempt, known)
            for (issue, blocker), received in attempt.edges.items():
                if received:
                    require(blocker in view.issues[issue].blocked_by, "recorded native dependency is missing")
        for item in staged_slices:
            if not journal.current.children.get(item["key"]):
                journal = self._create_or_recover(journal, item)
        for item in journal.current.publication_proposal.get("slices", ()):
            issue = journal.current.children[item["key"]]
            for blocker in sorted(journal.current.blockers(item)):
                if not journal.current.edges.get((issue, blocker)):
                    journal = self._establish_edge(journal, issue, blocker)
        view, _ = self._verify_live(journal)
        manifest = self._make_manifest(view, journal.current)
        if manifest["outcome"] == "needs_clarification":
            _clarification_notice(manifest)
        body = encode_record("manifest", manifest)
        # Revalidate using the fresh snapshot that confirms the durable intent.
        journal, view, records = self._record_intent(journal, number, "manifest_intent", {"manifest": manifest})
        require(number not in records, "manifest appeared before publication")
        require(self._make_manifest(view, journal.current) == manifest, "live plan changed before publication")
        try:
            self.port.append_comment(body)
        except AmbiguousWrite:
            pass
        return self._reconcile_manifest(journal)

    @staticmethod
    def _matching_child(view, matches, contract):
        require(len(matches) <= 1, "multiple issues claim the deterministic child identity")
        if not matches:
            return None
        child = matches[0]
        require(child.repository == view.repository and child.author_id == view.publisher["bot_id"]
                and child.parent == view.parent and child.state == "open" and not child.children
                and issue_contract(child.title, child.body) == contract,
                "staged child was edited, moved, closed or is untrusted")
        return child.id

    def _verify_child_claims(self, view, attempt, slices):
        contracts = {item["key"]: child_contract(view, attempt.generation.number, item) for item in slices}
        claims = self.port.find_child_claims([identity for identity, _ in contracts.values()])
        require(all(attempt.children[key] == self._matching_child(view, claims[identity], contract)
                    for key, (identity, contract) in contracts.items()),
                "live staged child does not match its proposed contract")
        return contracts

    def _create_or_recover(self, journal, item):
        view, _ = self._verify_live(journal)
        attempt = journal.current
        number = attempt.generation.number
        key = item["key"]
        identity, contract = child_contract(view, number, item)
        children = self.port.find_children(identity, wait=key in attempt.children)
        child_id = self._matching_child(view, children, contract)
        if key not in attempt.children:
            require(child_id is None, "unrecorded staged child requires owner reconciliation")
            journal, view, _ = self._record_intent(journal, number, "child_intent", {"key": key})
            self._check_membership(view, journal.current)
            try:
                self.port.create_child(contract["title"], contract["body"])
            except AmbiguousWrite:
                pass
            child_id = self._matching_child(view, self.port.find_children(identity, wait=True), contract)
        require(child_id is not None, f"child create outcome uncertain for slice {key}; no recreation")
        return self._append(journal, number, "child_found", {"key": key, "issue": child_id})

    @staticmethod
    def _check_membership(view, attempt):
        known = {issue for issue in attempt.children.values() if issue is not None}
        live_children = view.issues[view.parent].children
        require(len(live_children) == len(set(live_children)), "duplicate child membership")
        require(known == set(live_children), "unexpected native child membership")

    def _establish_edge(self, journal, issue, blocker):
        view, _ = self._verify_live(journal)
        attempt = journal.current
        present = blocker in view.issues[issue].blocked_by
        edge = (issue, blocker)
        data = {"issue": issue, "blocker": blocker}
        number = attempt.generation.number
        if edge not in attempt.edges:
            require(not present, "unrecorded native dependency requires reconciliation")
            # Verify adding the edge cannot introduce a cycle via existing issues.
            updated = replace(view.issues[issue], blocked_by=(*view.issues[issue].blocked_by, blocker))
            _relationship_graph(replace(view, issues={**view.issues, issue: updated}), [issue])
            journal, view, _ = self._record_intent(journal, number, "edge_intent", data)
            updated = replace(view.issues[issue], blocked_by=(*view.issues[issue].blocked_by, blocker))
            _relationship_graph(replace(view, issues={**view.issues, issue: updated}), [issue])
            try:
                self.port.add_dependency(issue, blocker)
            except AmbiguousWrite:
                pass
            view, _ = self._verify_live(journal)
            present = blocker in view.issues[issue].blocked_by
        require(present, "native dependency is missing or the write outcome is uncertain")
        if journal.current.edges[edge]:
            return journal
        return self._append(journal, number, "edge_found", data)

    def _make_manifest(self, view, attempt):
        self._check_membership(view, attempt)
        proposal = attempt.publication_proposal
        outcome = proposal["outcome"]
        manifest = {
            "version": 1, "repository": view.repository, "parent": view.parent,
            "publisher": view.publisher, "requirements": attempt.generation.requirements,
            "generation": attempt.generation.number, "proposal": attempt.generation.proposal,
            "base": attempt.base, "outcome": outcome, "parent_blockers": list(attempt.parent_blockers),
        }
        if outcome == "needs_clarification":
            manifest["questions"] = proposal["questions"]
        else:
            manifest.update({key: proposal[key] for key in ("criteria", "coverage", "completion")})
        if outcome == "no_split":
            parent = view.issues[view.parent]
            manifest["original"] = issue_contract(parent.title, parent.body)
            manifest["original_digest"] = digest(manifest["original"])
        if outcome == "split":
            contracts = self._verify_child_claims(view, attempt, attempt.stage["proposal"]["slices"])
            children = []
            for item in proposal["slices"]:
                identity, contract = contracts[item["key"]]
                child = view.issues[attempt.children[item["key"]]]
                require(issue_contract(child.title, child.body) == contract
                        and child.state == "open" and not child.children and child.parent == view.parent,
                        "live staged child does not match its proposed contract")
                blockers = sorted(attempt.blockers(item))
                require(set(child.blocked_by) == set(blockers), "child dependency graph mismatch")
                children.append({"key": item["key"], "issue": child.id, "identity": identity,
                                 "content": digest(contract), "blocked_by": blockers})
            _relationship_graph(view, [view.parent, *attempt.children.values()])
            manifest["children"] = children
        validate_manifest(manifest)
        return manifest

    def _reconcile_manifest(self, journal):
        live, observed, records = self._read()
        require(observed.records == journal.records, "authoritative journal changed or read is stale")
        number = journal.current.generation.number
        require(number in records, "manifest write outcome uncertain; no republication")
        reason = self._invalidation(live, observed.current)
        if reason:
            self._invalidate(observed, reason)
            raise ContractError(f"generation invalidated: {reason}")
        return self._finish(live, journal, records[number][0])

    def _finish(self, live, journal, record):
        result = validate(live.snapshot)
        require(result.validity in ("valid", "needs_clarification"), result.reason)
        attempt = journal.current
        if attempt.generation.manifest_id is None:
            journal = self._append(journal, attempt.generation.number, "manifest_found", {"comment_id": record.id})
        if result.validity == "needs_clarification":
            self._surface_clarification(journal)
        return result

    def _surface_clarification(self, journal):
        view, _ = self._verify_live(journal)
        body = _clarification_notice(journal.current.manifest)
        if _has_clarification_notice(view, body):
            return
        try:
            self.port.append_comment(body)
        except AmbiguousWrite:
            # Reconcile the display-only comment by reading it, never by reposting in this run.
            pass
        live, _, _ = self._read()
        require(_has_clarification_notice(live.snapshot, body), "could not confirm the clarification comment")
