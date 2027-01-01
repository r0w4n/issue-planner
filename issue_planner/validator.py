"""Read-only reference interpretation of the publication contract."""

from __future__ import annotations

from dataclasses import dataclass, field

from .contract import (
    MARKER, ContractError, acyclic, decode_record, digest, issue_contract, require,
    validate_manifest,
)


@dataclass(frozen=True)
class Comment:
    id: str
    author_id: int
    app_id: int | None
    edited: bool
    body: str


@dataclass(frozen=True)
class Issue:
    id: str
    repository: str
    title: str
    body: str
    state: str
    blocked_by: tuple[str, ...] = ()
    children: tuple[str, ...] = ()
    parent: str | None = None
    author_id: int | None = None


@dataclass(frozen=True)
class Generation:
    """A generation attested by trusted history, independently of manifests."""

    number: int
    requirements: str
    revision: str
    proposal: str | None
    manifest_digest: str | None = None
    manifest_id: str | None = None
    invalidated: bool = False


@dataclass(frozen=True)
class Snapshot:
    """Complete, authenticated live reads; unavailable facts must fail closed."""

    repository: str
    parent: str
    publisher: dict
    sources: dict
    revision: str
    withdrawn: bool
    issues: dict[str, Issue]
    comments: tuple[Comment, ...]
    history: tuple[Generation, ...]
    complete: bool = False
    clarification_answers: tuple = ()


@dataclass(frozen=True)
class Verdict:
    validity: str
    reason: str
    generation: int | None = None
    authorised: tuple[str, ...] = ()
    readiness: dict[str, str] = field(default_factory=dict)
    reconciliation_required: bool = False


def _manifest_records(snapshot):
    records = {}
    forged = False
    for comment in snapshot.comments:
        if not comment.body.startswith("<!-- issue-planner:"):
            continue
        first_line = comment.body.split("\n", 1)[0]
        if not first_line.endswith(":manifest"):
            continue
        if (comment.author_id != snapshot.publisher["bot_id"]
                or comment.app_id != snapshot.publisher["app_id"]):
            forged = True
            continue
        require(not comment.edited, "trusted manifest was edited")
        manifest = decode_record(comment.body, "manifest")
        validate_manifest(manifest)
        require(manifest["repository"] == snapshot.repository and manifest["parent"] == snapshot.parent
                and manifest["publisher"] == snapshot.publisher, "manifest provenance mismatch")
        number = manifest["generation"]
        require(number not in records, "multiple trusted manifests for a generation")
        records[number] = (comment, manifest)
    return records, forged


def _check_history(snapshot, records):
    history = snapshot.history
    require([entry.number for entry in history] == list(range(1, len(history) + 1)),
            "generation history is incomplete")
    require(all(entry.invalidated for entry in history[:-1]), "conflicting current generations")
    require(set(records) <= {entry.number for entry in history}, "manifest has no trusted generation")
    for generation in history:
        record = records.get(generation.number)
        if record is None:
            require(generation.manifest_id is None, "recorded manifest is missing")
            continue
        comment, manifest = record
        require(generation.manifest_digest == digest(manifest)
                and generation.requirements == manifest["requirements"]
                and generation.proposal == manifest["proposal"],
                "manifest differs from its trusted publication intent")
        require(generation.manifest_id in (None, comment.id), "manifest comment identity mismatch")


def _relationship_graph(snapshot, roots):
    issues = snapshot.issues
    graph = {}
    pending = list(roots)
    while pending:
        identifier = pending.pop()
        if identifier in graph:
            continue
        issue = issues.get(identifier)
        require(issue is not None and issue.id == identifier, "dependency data missing or unreadable")
        require(issue.repository == snapshot.repository, "cross-repository dependency")
        blockers = set(issue.blocked_by)
        require(len(issue.blocked_by) == len(blockers), "duplicate live dependency edge")
        graph[identifier] = blockers
        pending.extend(blockers)
    acyclic(graph)


def _readiness(issue, issues):
    if issue.state == "completed":
        return "completed"
    if issue.state != "open":
        return "held"
    blocker_states = {issues[blocker].state for blocker in issue.blocked_by}
    if blocker_states - {"open", "completed"}:
        return "held"
    return "blocked" if "open" in blocker_states else "ready"


def _validate(snapshot):
    require(snapshot.complete is True, "authoritative snapshot is incomplete")
    records, forged = _manifest_records(snapshot)
    _check_history(snapshot, records)
    if not snapshot.history:
        require(not forged, "no authenticated manifest; unauthorised record ignored")
        return Verdict("unpublished", "no planning generation")
    current = snapshot.history[-1]
    number = current.number
    if current.invalidated:
        return Verdict("superseded", "generation irreversibly invalidated", number,
                       reconciliation_required=True)
    require(current.revision == snapshot.revision
            and current.requirements == digest(snapshot.sources),
            "effective requirements or requirements revision changed")
    require(not snapshot.withdrawn, "parent readiness was withdrawn")
    if number not in records:
        if current.manifest_digest is not None:
            return Verdict("unpublished", "manifest write outcome requires reconciliation", number,
                           reconciliation_required=True)
        return Verdict("unpublished", "no manifest for current generation", number)
    _, manifest = records[number]
    issues = snapshot.issues
    parent = issues.get(snapshot.parent)
    require(parent is not None and parent.id == snapshot.parent, "live parent is unavailable")
    require(parent.state in ("open", "completed"), "parent closed without completion")
    require(parent.parent is None, "parent is a sub-issue")
    require(set(parent.blocked_by) == set(manifest["parent_blockers"]), "parent dependency graph mismatch")
    require(issue_contract(parent.title, parent.body)
            == {key: snapshot.sources[key] for key in ("title", "body")},
            "snapshot requirements do not match live parent")
    outcome = manifest["outcome"]
    children = manifest.get("children", [])
    members = {child["issue"] for child in children}
    require(members == set(parent.children) and len(parent.children) == len(members),
            "native child membership mismatch")
    _relationship_graph(snapshot, [parent.id, *members])
    if outcome == "needs_clarification":
        return Verdict("needs_clarification", "owner answers required", number)
    if outcome == "no_split":
        require(issue_contract(parent.title, parent.body) == manifest["original"],
                "original issue contract mismatch")
        authorised = (parent.id,)
    else:
        authorised = tuple(child["issue"] for child in children)
        for child in children:
            issue = issues[child["issue"]]
            require(issue.parent == parent.id and not issue.children, "native child hierarchy mismatch")
            require(issue.author_id == snapshot.publisher["bot_id"], "untrusted child author")
            require(set(issue.blocked_by) == set(child["blocked_by"]), "child dependency graph mismatch")
            require(digest(issue_contract(issue.title, issue.body)) == child["content"],
                    "child content digest mismatch")
            require(issue.body.endswith(f"\n\n{MARKER}child:{child['identity']} -->"),
                    "child identity marker mismatch")
    readiness = {identifier: _readiness(issues[identifier], issues) for identifier in authorised}
    needs_reconciliation = "held" in readiness.values()
    return Verdict("valid", "abandoned or ambiguous work requires reconciliation" if needs_reconciliation
                   else "current manifest verified", number, authorised, readiness, needs_reconciliation)


def validate(snapshot: Snapshot) -> Verdict:
    """Authenticate and check a snapshot without changing any GitHub records."""
    try:
        return _validate(snapshot)
    except (ContractError, KeyError, TypeError, ValueError, AttributeError) as error:
        reason = str(error) if isinstance(error, ContractError) else "invalid authoritative snapshot"
        return Verdict("invalid", reason, reconciliation_required=True)
