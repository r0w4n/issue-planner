"""Authenticated, hash-linked attempt, staging and generation records."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace

from .contract import (
    HEX, KEY, SHA, ContractError, criterion_id, decode_record, digest, encode_record, fields,
    integer, node_id, require, text, token, validate_proposal,
)
from .validator import Generation


KIND = "journal"
PREFIX = "<!-- issue-planner:v1:journal\n"


@dataclass
class Attempt:
    generation: Generation
    readiness: dict
    source: dict
    base: str
    parent_blockers: tuple
    budget_reserved: bool = False
    stage_digest: str | None = None
    stage: dict | None = None
    children: dict = field(default_factory=dict)
    edges: dict = field(default_factory=dict)
    manifest: dict | None = None
    invalidation_comment: str | None = None
    corrected_proposal: dict | None = None

    @property
    def publication_proposal(self):
        return self.corrected_proposal if self.corrected_proposal is not None else self.stage["proposal"]

    def blockers(self, item):
        return tuple(self.children[key] for key in item["depends_on"]) if item["depends_on"] else self.parent_blockers


@dataclass
class Journal:
    repository: str
    parent: str
    publisher: dict
    attempts: list[Attempt] = field(default_factory=list)
    records: list[str] = field(default_factory=list)

    @property
    def current(self):
        return self.attempts[-1] if self.attempts else None

    @property
    def history(self):
        return tuple(attempt.generation for attempt in self.attempts)

    def event(self, number, action, data):
        return {
            "repository": self.repository, "parent": self.parent, "publisher": self.publisher,
            "previous": self.records[-1] if self.records else None, "generation": number,
            "action": action, "data": data,
        }

    def apply(self, event):
        fields(event, "repository", "parent", "publisher", "previous", "generation", "action", "data")
        generation = event["generation"]
        integer(generation)
        action = event["action"]
        data = event["data"]
        require(event == self.event(generation, action, data), "broken or copied planning journal")
        attempt = self.current
        if action == "attempt":
            require(generation == len(self.attempts) + 1
                    and (attempt is None or attempt.generation.invalidated),
                    "overlapping planning generations")
            self.attempts.append(_attempt(generation, data))
        else:
            require(attempt is not None and generation == attempt.generation.number
                    and not attempt.generation.invalidated, "write after generation invalidation")
            _transition(attempt, action, data)
        self.records.append(digest(event))

    def body(self, number, action, data):
        return encode_record(KIND, self.event(number, action, data))


def _attempt(generation, data):
    fields(data, "readiness", "source", "revision", "base", "parent_blockers")
    fields(data["source"], "title", "body", "amendments", "answers")
    token(data["revision"], HEX)
    token(data["base"], SHA)
    fields(data["readiness"], "owner", "method", "evidence", "period", "decision")
    integer(data["readiness"]["owner"])
    require(data["readiness"]["method"] in ("owner_confirmation", "authenticated_transition",
                                           "clarification"), "unknown readiness method")
    for key in ("evidence", "period"):
        token(data["readiness"][key], HEX)
    if data["readiness"]["decision"] is not None:
        decision = data["readiness"]["decision"]
        fields(decision, "evidence", "children")
        token(decision["evidence"], HEX)
        require(type(decision["children"]) is list, "owner decision must list the retained children")
        for child in decision["children"]:
            node_id(child)
        require(len(set(decision["children"])) == len(decision["children"]), "duplicate retained child")
    blockers = data["parent_blockers"]
    require(type(blockers) is list, "invalid parent blockers")
    for blocker in blockers:
        node_id(blocker)
    require(len(set(blockers)) == len(blockers), "duplicate parent blocker")
    return Attempt(
        Generation(generation, digest(data["source"]), data["revision"], None),
        data["readiness"], data["source"], data["base"], tuple(blockers),
    )


def _transition(attempt, action, data):
    generation = attempt.generation
    if action == "reserve":
        fields(data)
        require(not attempt.budget_reserved, "expenditure reservation already exists")
        attempt.budget_reserved = True
    elif action == "stage_intent":
        fields(data, "digest")
        token(data["digest"], HEX)
        require(attempt.budget_reserved and attempt.stage_digest is None, "invalid staging intent")
        attempt.stage_digest = data["digest"]
    elif action == "stage":
        fields(data, "proposal", "paths")
        require(attempt.stage is None and attempt.stage_digest == digest(data),
                "staging record missing integrity evidence")
        attempt.stage = data
        attempt.generation = replace(generation, proposal=digest(data["proposal"]))
    elif action == "stage_correction":
        attempt.corrected_proposal = _correct_stage(attempt, data)
        attempt.generation = replace(generation, proposal=digest(attempt.corrected_proposal))
    elif action in ("child_intent", "child_found"):
        _child_transition(attempt, action, data)
    elif action in ("edge_intent", "edge_found"):
        fields(data, "issue", "blocker")
        edge = (data["issue"], data["blocker"])
        require(attempt.manifest is None and edge[0] in attempt.children.values(),
                "dependency operation outside staged children")
        node_id(edge[1])
        require(attempt.edges.get(edge) is (None if action == "edge_intent" else False),
                "duplicate dependency intent or unexpected receipt")
        attempt.edges[edge] = action == "edge_found"
    elif action == "manifest_intent":
        fields(data, "manifest")
        require(attempt.stage is not None and generation.manifest_digest is None,
                "invalid manifest intent")
        attempt.manifest = data["manifest"]
        attempt.generation = replace(generation, manifest_digest=digest(attempt.manifest))
    elif action == "manifest_found":
        fields(data, "comment_id")
        node_id(data["comment_id"])
        require(generation.manifest_digest is not None and generation.manifest_id is None,
                "invalid manifest receipt")
        attempt.generation = replace(generation, manifest_id=data["comment_id"])
    elif action == "invalidate":
        fields(data, "reason")
        require(data["reason"] in (
            "requirements", "readiness", "owner_replan", "parent_closed", "relationships",
        ), "unknown generation invalidation reason")
        attempt.generation = replace(generation, invalidated=True)
    else:
        raise ContractError("unknown planning journal event")


def _correct_stage(attempt, data):
    fields(data, "comment", "proposal", "dependencies", "validation")
    node_id(data["comment"])
    require(attempt.stage is not None and attempt.manifest is None and attempt.corrected_proposal is None,
            "correction requires an unpublished, uncorrected stage")
    proposal = deepcopy(attempt.stage["proposal"])
    require(proposal["outcome"] == "split" and data["proposal"] == digest(proposal),
            "correction does not match the staged split")
    slices = {item["key"]: item for item in proposal["slices"]}
    require(attempt.children.keys() == slices.keys() and all(attempt.children.values()),
            "correction requires every staged child receipt")
    dependencies, validation = data["dependencies"], data["validation"]
    require(type(dependencies) is dict and type(validation) is dict and (dependencies or validation)
            and (dependencies.keys() | validation.keys()) <= slices.keys(), "invalid staged correction")
    for key, additions in dependencies.items():
        existing = slices[key]["depends_on"]
        require(type(additions) is dict and additions and not existing.keys() & additions.keys(),
                "correction can only add dependencies")
        existing.update(additions)
    for key, entry in validation.items():
        fields(entry, "criterion", "evidence")
        text(entry["criterion"], generated=True)
        identifier = criterion_id("derived", entry["criterion"])
        require(all(item["text"] != entry["criterion"] for item in proposal["criteria"]),
                "correction can only add new validation criteria")
        proposal["criteria"].append({"id": identifier, "text": entry["criterion"]})
        proposal["coverage"][identifier] = {"owner": key, "contributors": [], "evidence": entry["evidence"]}
    validate_proposal(proposal, attempt.source, set(attempt.stage["paths"]))
    wanted = {(attempt.children[key], blocker) for key, item in slices.items() for blocker in attempt.blockers(item)}
    require(attempt.edges.keys() <= wanted, "correction would remove a recorded dependency")
    return proposal


def _child_transition(attempt, action, data):
    fields(data, "key", "issue") if action == "child_found" else fields(data, "key")
    key = data["key"]
    token(key, KEY)
    require(attempt.stage is not None
            and key in {item["key"] for item in attempt.stage["proposal"].get("slices", ())}
            and attempt.manifest is None, "child operation outside the staged proposal")
    if action == "child_intent":
        require(key not in attempt.children, "duplicate child write intent")
        attempt.children[key] = None
        return
    require(key in attempt.children and attempt.children[key] is None, "child receipt without unique intent")
    node_id(data["issue"])
    require(data["issue"] not in attempt.children.values(), "issue reused across slice identities")
    attempt.children[key] = data["issue"]


def load_journal(repository, parent, publisher, comments):
    journal = Journal(repository, parent, publisher)
    successors = {}
    for comment in comments:
        if not comment.body.startswith(PREFIX):
            continue
        if comment.author_id != publisher["bot_id"] or comment.app_id != publisher["app_id"]:
            continue
        require(not comment.edited, "trusted planning journal record was edited")
        event = decode_record(comment.body, KIND)
        require(type(event) is dict and "previous" in event, "invalid journal event")
        previous = event["previous"]
        if previous is not None:
            token(previous, HEX)
        require(previous not in successors, "forked planning journal")
        successors[previous] = (event, comment.id)
    previous = None
    while previous in successors:
        event, comment_id = successors.pop(previous)
        journal.apply(event)
        if event["action"] == "invalidate":
            journal.current.invalidation_comment = comment_id
        previous = journal.records[-1]
    require(not successors, "planning journal is missing a predecessor")
    return journal
