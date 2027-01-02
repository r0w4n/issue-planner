"""Bounded GitHub reads and one-shot writes for a single installation."""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import nullcontext
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .contract import (
    MARKER, ContractError, decode_record, digest, encode_record, fields, require, requirements,
    strict_json,
)
from .journal import PREFIX, load_journal
from .protocol import AmbiguousWrite, Live
from .validator import Comment, Issue, Snapshot


PAGE_SIZE = 100
MAX_PAGES = 10
MAX_RESPONSE_BYTES = 8_000_000
API_TIMEOUT_SECONDS = 10
MAX_GRAPH_ISSUES = 100
COMMENT_BATCH_SIZE = 25
RECOVERY_READ_DELAYS = (0, 1, 2, 4, 8)
AMEND = "/planner amend"
ANSWER = re.compile(r"/planner answer ([1-9][0-9]*)")
CHILD_MARKER = re.compile(re.escape(f"{MARKER}child:") + r"[0-9a-f]{64} -->$")
CURSOR = f"{MARKER}cursor\n"
NODE_DETAILS = """
id number title body state stateReason(enableDuplicate: true)
repository { id }
author { login }
parent { id }
subIssues(first:100) { totalCount nodes { id } pageInfo { hasNextPage } }
blockedBy(first:100) { totalCount nodes { id } pageInfo { hasNextPage } }
"""
EDITS = "userContentEdits(first:100) { totalCount nodes { id editor { login } deletedAt diff } pageInfo { hasNextPage } }"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ContractError("unexpected GitHub API redirect")


class GitHub:
    def __init__(self, token, repository, number, owner, todo, app, installation, slug, *, read_only=False):
        require(bool(token), "missing GitHub read token" if read_only else "missing planner App installation token")
        require(re.fullmatch(r"[\w.-]+/[\w.-]+", repository), "invalid GitHub repository")
        require(type(number) is int and number > 0, "invalid issue number")
        self.token = token
        self.repo_path = f"/repos/{repository}"
        self.number = number
        self.owner = owner
        self.todo = todo
        self.read_only = read_only
        self.opener = build_opener(NoRedirect())
        repository_object = self.request(self.repo_path)
        require(repository_object["owner"]["type"] == "User" and repository_object["owner"]["id"] == owner,
                "repository is not owned by the configured immutable user")
        self.repository = repository_object["node_id"]
        self.default_branch = repository_object["default_branch"]
        require(re.fullmatch(r"[a-z0-9-]{1,100}", slug), "invalid GitHub App slug")
        # The pinned token action authenticated this App ID against the
        # repository installation and supplied its immutable installation ID.
        bot = self.request(f"/users/{quote(slug + '[bot]', safe='')}")
        require(bot["type"] == "Bot", "publisher identity is not a GitHub App bot")
        self.bot_node = bot["node_id"]
        if not read_only:
            scope = self.request("/installation/repositories?per_page=2")
            require(scope["total_count"] == 1
                    and {item["node_id"] for item in scope["repositories"]} == {self.repository},
                    "planner App token is not scoped to this repository")
        self.publisher = {"app_id": app, "bot_id": bot["id"], "installation_id": installation}

    def request(self, path, data=None, *, write=False, method=None):
        require(not write or not self.read_only, "validator cannot write GitHub state")
        method = method or ("POST" if data is not None else "GET")
        request = Request(
            "https://api.github.com" + path, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
                "User-Agent": "issue-planner", "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-cache",
            },
        )
        try:
            with self.opener.open(request, timeout=API_TIMEOUT_SECONDS) as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            if write and error.code >= 500:
                raise AmbiguousWrite("GitHub returned a server error after a write") from None
            raise ContractError(f"GitHub API returned HTTP {error.code}") from None
        except (TimeoutError, OSError, URLError):
            failure = AmbiguousWrite if write else ContractError
            raise failure("GitHub API transport failed") from None
        require(len(payload) <= MAX_RESPONSE_BYTES, "GitHub API response exceeds read limit")
        try:
            return strict_json(payload)
        except ContractError:
            if write:
                raise AmbiguousWrite("GitHub returned an unreadable write response") from None
            raise

    def graphql(self, query, variables, *, write=False):
        result = self.request("/graphql", {"query": query, "variables": variables}, write=write)
        if result.get("errors") or not result.get("data"):
            failure = AmbiguousWrite if write else ContractError
            raise failure("GitHub GraphQL request failed or returned partial data")
        return result["data"]

    def pages(self, path):
        join = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            entries = self.request(f"{path}{join}per_page={PAGE_SIZE}&page={page}")
            require(type(entries) is list, "invalid GitHub list response")
            yield from entries
            if len(entries) < PAGE_SIZE:
                return
        raise ContractError("GitHub list pagination exceeds the safe read limit")

    @property
    def issue_path(self):
        return f"{self.repo_path}/issues/{self.number}"

    def default_sha(self):
        ref = quote(self.default_branch, safe="")
        return self.request(f"{self.repo_path}/commits/{ref}")["sha"]

    def tracked_paths(self, base):
        tree = self.request(f"{self.repo_path}/git/trees/{quote(base, safe='')}?recursive=1")
        require(tree.get("truncated") is False, "base Git tree is incomplete")
        return {node["path"] for node in tree["tree"]
                if node["type"] == "blob" and node["mode"] in ("100644", "100755")}

    def exclusive(self):
        # The reusable workflow's repository-wide concurrency covers all parent operations.
        return nullcontext()

    def _issue_node(self, identifier):
        result = self.graphql(
            f"query($id:ID!) {{ node(id:$id) {{ ... on Issue {{ {NODE_DETAILS} }} }} }}",
            {"id": identifier},
        )["node"]
        require(result and result.get("id") == identifier, "issue relationship points to an unreadable issue")
        return result

    def _connections(self, raw):
        return _ids(raw["blockedBy"]), _ids(raw["subIssues"])

    def _as_issue(self, raw, author_id=None):
        blockers, children = self._connections(raw)
        reason = raw["stateReason"]
        state = "open" if raw["state"] == "OPEN" else (reason or "unknown").lower()
        return Issue(
            raw["id"], raw["repository"]["id"], raw["title"], raw["body"] or "", state,
            blockers, children, (raw["parent"] or {}).get("id"), author_id,
        )

    def _read_comment_authorities(self, rows):
        trusted_ids = [
            row["node_id"] for row in rows if (row.get("user") or {}).get("id") == self.publisher["bot_id"]
        ]
        edits = {}
        for start in range(0, len(trusted_ids), COMMENT_BATCH_SIZE):
            ids = trusted_ids[start:start + COMMENT_BATCH_SIZE]
            nodes = self.graphql(
                """query($ids:[ID!]!) { nodes(ids:$ids) { ... on IssueComment {
                  id body lastEditedAt userContentEdits(first:1) { totalCount } } } }""",
                {"ids": ids},
            )["nodes"]
            require(all(node and "id" in node for node in nodes)
                    and {node["id"] for node in nodes} == set(ids) and len(nodes) == len(ids),
                    "trusted comment edit history is unreadable")
            edits.update({node["id"]: node for node in nodes})
        result = []
        for row in rows:
            identifier = row["node_id"]
            app = row.get("performed_via_github_app") or {}
            user = row.get("user") or {}
            edited = row["created_at"] != row["updated_at"]
            history = edits.get(identifier)
            if history is not None:
                require(history["body"] == row["body"], "trusted comment changed during read")
                edited = edited or history["lastEditedAt"] is not None or history["userContentEdits"]["totalCount"] > 0
            result.append(Comment(identifier, user.get("id"), app.get("id"), edited, row["body"]))
        return result

    def _cursor_value(self, identifier, head):
        return {"repository": self.repository, "parent": identifier,
                "publisher": self.publisher, "head": head}

    def _pin(self, identifier):
        node = self.graphql(
            """query($id:ID!) { node(id:$id) { ... on Issue {
              pinnedIssueComment { issueComment { id fullDatabaseId } }
            } } }""", {"id": identifier},
        )["node"]
        require(node is not None, "pinned journal cursor is unreadable")
        relation = node["pinnedIssueComment"]
        return None if relation is None else relation["issueComment"]

    def _trusted_cursor(self, raw, identifier):
        require((raw["user"] or {}).get("id") == self.publisher["bot_id"]
                and (raw.get("performed_via_github_app") or {}).get("id") == self.publisher["app_id"],
                "journal cursor is not authored by the configured App")
        value = decode_record(raw["body"], "cursor")
        fields(value, "repository", "parent", "publisher", "head")
        require(value == self._cursor_value(identifier, value["head"]), "copied journal cursor")
        history = self.graphql(
            """query($id:ID!) { node(id:$id) { ... on IssueComment {
              userContentEdits(first:100) {
                totalCount nodes { editor { ... on Node { id } } deletedAt } pageInfo { hasNextPage }
              }
            } } }""", {"id": raw["node_id"]},
        )["node"]
        require(history is not None, "cursor edit history is unreadable")
        edits = _nodes(history["userContentEdits"])
        require(raw.get("created_at") == raw.get("updated_at") or edits,
                "cursor edit history is incomplete")
        require(all((edit["editor"] or {}).get("id") == self.bot_node and edit["deletedAt"] is None
                    for edit in edits), "journal cursor has a non-App or obscured edit")
        return value

    def _verify_cursor(self, identifier, rows, journal):
        expected = journal.records[-1] if journal.records else None
        candidates = [
            row for row in rows if row["body"].startswith(CURSOR)
            and (row["user"] or {}).get("id") == self.publisher["bot_id"]
        ]
        require(len(candidates) <= 1, "multiple journal cursors")
        pinned = self._pin(identifier)
        if not pinned or not candidates or pinned["id"] != candidates[0]["node_id"]:
            require(expected is None, "trusted journal cursor is missing or no longer pinned")
            return pinned, candidates[0] if candidates else None
        raw = self.request(f"{self.repo_path}/issues/comments/{int(pinned['fullDatabaseId'])}")
        require(raw["node_id"] == pinned["id"], "pinned journal cursor identity mismatch")
        require(self._trusted_cursor(raw, identifier)["head"] == expected, "journal does not match its pinned cursor")
        return pinned, raw

    def _advance_cursor(self, identifier, rows, journal, event):
        pinned, cursor = self._verify_cursor(identifier, rows, journal)
        if cursor is None:
            require(pinned is None, "owner's existing pinned comment requires reconciliation")
            body = encode_record("cursor", self._cursor_value(identifier, None))
            cursor = self.request(f"{self.issue_path}/comments", {"body": body}, write=True)
        if pinned is None:
            require(self._trusted_cursor(cursor, identifier)["head"] is None,
                    "unpinned nonempty journal cursor requires reconciliation")
            self.graphql(
                """mutation($id:ID!) { pinIssueComment(input:{issueCommentId:$id}) {
                  issueComment { id }
                } }""", {"id": cursor["node_id"]}, write=True,
            )
            pinned = self._pin(identifier)
        require(pinned and pinned["id"] == cursor["node_id"], "cannot replace an existing pinned comment")
        wanted = self._cursor_value(identifier, digest(event))
        path = f"{self.repo_path}/issues/comments/{int(pinned['fullDatabaseId'])}"
        self.request(path, {"body": encode_record("cursor", wanted)}, write=True, method="PATCH")
        actual = self.request(path)
        require(actual["node_id"] == pinned["id"] and self._trusted_cursor(actual, identifier) == wanted,
                "journal cursor advance could not be confirmed")

    def _requirements(self, parent, comment_rows, journal, records):
        history = self.graphql(
            f"""query($id:ID!) {{ node(id:$id) {{ ... on Issue {{
              lastEditedAt {EDITS} closedByPullRequestsReferences(first:1,includeClosedPrs:false) {{
                totalCount
              }} }} }} }}""", {"id": parent["node_id"]},
        )["node"]
        require(history is not None, "issue requirements history unavailable")
        edits = _nodes(history["userContentEdits"])
        revisions = []
        for edit in edits:
            if (edit["editor"] or {}).get("login") is not None:
                user = self.request(f"/users/{quote(edit['editor']['login'], safe='')}")
                require(user["id"] == self.owner, "non-owner requirements edit requires reconciliation")
            require(edit["deletedAt"] is None and edit["editor"] is not None and edit["diff"] is not None,
                    "requirements edit history is obscured")
            revisions.append(edit["id"])
        require(history["lastEditedAt"] is None or revisions,
                "requirements edit history is incomplete")
        amendments = []
        answers = []
        revisions.append(history["lastEditedAt"])
        hold = False
        trusted_clarifications = {}
        answer_context = {}
        authorities = {comment.id: comment for comment in records}
        positions = {row["node_id"]: (row["created_at"], row["id"]) for row in comment_rows}
        for row in comment_rows:
            if not row["body"].startswith(f"{MARKER}manifest\n"):
                continue
            authority = authorities[row["node_id"]]
            if (authority.author_id != self.publisher["bot_id"] or authority.app_id != self.publisher["app_id"]
                    or authority.edited):
                continue
            manifest = decode_record(row["body"], "manifest")
            number = manifest["generation"]
            if (type(number) is int and 1 <= number <= len(journal.attempts)
                    and manifest["outcome"] == "needs_clarification"
                    and digest(manifest) == journal.attempts[number - 1].generation.manifest_digest):
                require(number not in trusted_clarifications, "duplicate clarification manifest")
                attempt = journal.attempts[number - 1]
                closed = positions[attempt.invalidation_comment] if attempt.invalidation_comment else None
                trusted_clarifications[number] = (positions[row["node_id"]], closed, manifest["questions"])
        for row in sorted(comment_rows, key=lambda item: positions[item["node_id"]]):
            if (row["user"] or {}).get("id") != self.owner:
                continue
            head, _, body = row["body"].partition("\n")
            head = head.removesuffix("\r")
            match = ANSWER.fullmatch(head)
            if head not in (AMEND, "/planner hold", "/planner release") and not match:
                continue
            if match:
                number = int(match[1])
                require(number in trusted_clarifications, "owner answer does not reference a clarification generation")
                issued, closed, questions = trusted_clarifications[number]
                position = positions[row["node_id"]]
                require(issued < position, "owner answer precedes its clarification")
                # Retain answers posted while the generation was current. A
                # later reply cannot affect the successor's requirements.
                if closed is not None and position >= closed:
                    continue
            self._require_fresh_owner_command(row)
            if head in ("/planner hold", "/planner release"):
                hold = head == "/planner hold"
                continue
            require(bool(body.strip()), "empty owner amendment or answer")
            if match:
                context = answer_context.setdefault(number, {
                    "generation": number, "questions": questions, "answer_indexes": [],
                })
                context["answer_indexes"].append(len(answers))
                answers.append(body)
            else:
                amendments.append(body)
            revisions.append(row["node_id"])
        sources = requirements(parent["title"], parent["body"], amendments, answers)
        active = hold or history["closedByPullRequestsReferences"]["totalCount"] > 0
        return sources, digest(revisions), active, tuple(answer_context.values())

    def _require_fresh_owner_command(self, row):
        require(row["created_at"] == row["updated_at"], "edited owner command requires a fresh comment")
        history = self.graphql(
            """query($id:ID!) { node(id:$id) { ... on IssueComment {
              lastEditedAt userContentEdits(first:1) { totalCount }
            } } }""", {"id": row["node_id"]},
        )["node"]
        require(history is not None and history["lastEditedAt"] is None
                and history["userContentEdits"]["totalCount"] == 0, "edited owner command requires a fresh comment")

    def stage_correction(self, generation):
        matching = []
        for row in self.pages(f"{self.issue_path}/comments"):
            command, _, body = row["body"].partition("\n")
            if (command.removesuffix("\r") == f"/planner repair-stage {generation}"
                    and (row["user"] or {}).get("id") == self.owner):
                matching.append((row, body))
        require(len(matching) <= 1, "multiple owner corrections for this stage")
        if not matching:
            return None
        row, body = matching[0]
        self._require_fresh_owner_command(row)
        correction = strict_json(body)
        fields(correction, "proposal", "dependencies", "validation")
        return {**correction, "comment": row["node_id"]}

    def read(self):
        parent = self.request(self.issue_path)
        require("pull_request" not in parent and parent["user"]["id"] == self.owner,
                "only owner-authored issues can be planned")
        identifier = parent["node_id"]
        rows = list(self.pages(f"{self.issue_path}/comments"))
        records = self._read_comment_authorities([
            row for row in rows if row["body"].startswith("<!-- issue-planner:") and not row["body"].startswith(CURSOR)
        ])
        journal = load_journal(self.repository, identifier, self.publisher, records)
        self._verify_cursor(identifier, rows, journal)
        sources, revision, active, clarification_answers = self._requirements(parent, rows, journal, records)
        pending = [identifier]
        issues = {}
        while pending:
            key = pending.pop()
            if key in issues:
                continue
            require(len(issues) < MAX_GRAPH_ISSUES, "native dependency graph exceeds the safe read limit")
            raw = self._issue_node(key)
            require(raw["repository"]["id"] == self.repository, "cross-repository dependency or hierarchy")
            rest = parent if key == identifier else self.request(f"{self.repo_path}/issues/{raw['number']}")
            require(rest["node_id"] == key, "GitHub issue identity changed between reads")
            issue = self._as_issue(raw, (rest["user"] or {}).get("id"))
            require(rest["title"] == issue.title and (rest["body"] or "") == issue.body
                    and (rest["state"] == "open") == (issue.state == "open"),
                    "live issue changed during state collection")
            issues[key] = issue
            pending.extend(issue.blocked_by)
            if key == identifier:
                pending.extend(issue.children)
        current = self.request(self.issue_path)
        require(all(parent.get(key) == current.get(key) for key in
                    ("node_id", "title", "body", "status", "state", "assignees", "updated_at", "comments")),
                "live parent changed during state collection")
        status = parent.get("status")
        todo = status is not None and status["id"] == self.todo
        withdrawn = status is None or status["category"] == "backlog"
        # Confirmation acts on the live state this run reads. The platform's
        # updated_at is neither a transition ID nor a reliable replay fence.
        period = digest([self.repository, identifier, self.todo])
        return Live(Snapshot(
            self.repository, identifier, self.publisher, sources, revision, withdrawn,
            issues, tuple(records), journal.history, True, clarification_answers,
        ), todo and parent["state"] == "open", active, period)

    def append_comment(self, body):
        if body.startswith(PREFIX):
            identifier = self.request(self.issue_path)["node_id"]
            rows = list(self.pages(f"{self.issue_path}/comments"))
            records = self._read_comment_authorities([row for row in rows if row["body"].startswith(PREFIX)])
            journal = load_journal(self.repository, identifier, self.publisher, records)
            event = decode_record(body, "journal")
            require(event["previous"] == (journal.records[-1] if journal.records else None),
                    "journal has advanced before append")
            self._advance_cursor(identifier, rows, journal, event)
        return self.request(f"{self.issue_path}/comments", {"body": body}, write=True)

    def create_child(self, title, body):
        identifier = self.request(self.issue_path)["node_id"]
        return self.graphql(
            """mutation($input:CreateIssueInput!) { createIssue(input:$input) { issue { id } } }""",
            {"input": {"repositoryId": self.repository, "parentIssueId": identifier, "title": title, "body": body}},
            write=True,
        )

    def find_children(self, identity, *, wait=False):
        marker = f"{MARKER}child:{identity} -->"
        for delay in RECOVERY_READ_DELAYS if wait else (0,):
            if delay:
                time.sleep(delay)
            matches = self._scan_children(marker)
            if matches:
                return matches
        return []

    def _scan_children(self, marker):
        return self._scan_child_markers([marker])[marker]

    def find_child_claims(self, identities):
        markers = {identity: f"{MARKER}child:{identity} -->" for identity in identities}
        claims = self._scan_child_markers(markers.values())
        return {identity: claims[marker] for identity, marker in markers.items()}

    def _scan_child_markers(self, markers):
        matches = {marker: [] for marker in markers}
        # Neither a creator-filtered listing nor native membership alone is a
        # complete recovery lookup. Merge complete repository and native reads;
        # the latter can expose a new child before the issue listing catches up.
        path = f"{self.repo_path}/issues?state=all&sort=created&direction=desc"
        rows = {row["node_id"]: row for row in self.pages(path)}
        for row in self.pages(f"{self.issue_path}/sub_issues"):
            rows[row["node_id"]] = row
        for row in rows.values():
            if "pull_request" in row or (row["user"] or {}).get("id") != self.publisher["bot_id"]:
                continue
            identifier = row["node_id"]
            found = {marker for marker in matches if marker in (row["body"] or "")}
            missing = matches.keys() - found
            if missing:
                raw = self.graphql(
                    f"query($id:ID!) {{ node(id:$id) {{ ... on Issue {{ {EDITS} }} }} }}",
                    {"id": identifier},
                )["node"]
                require(raw is not None, "possible staged child's edit history is unreadable")
                edits = _nodes(raw["userContentEdits"])
                require(all(edit["deletedAt"] is None and edit["diff"] is not None for edit in edits),
                        "possible staged child's edit history is obscured")
                found.update(marker for marker in missing if any(marker in edit["diff"] for edit in edits))
            if found:
                issue = self._as_issue(self._issue_node(identifier), row["user"]["id"])
                for marker in found:
                    matches[marker].append(issue)
        return matches

    def add_dependency(self, issue, blocker):
        return self.graphql(
            """mutation($issue:ID!,$blocker:ID!) { addBlockedBy(input:{
              issueId:$issue, blockingIssueId:$blocker
            }) { issue { id } } }""", {"issue": issue, "blocker": blocker}, write=True,
        )


def _nodes(connection):
    nodes = connection["nodes"]
    require(not connection["pageInfo"]["hasNextPage"] and len(nodes) == connection["totalCount"]
            and all(node is not None for node in nodes),
            "GitHub relationship or edit history is incomplete or exceeds the read limit")
    return nodes


def _ids(connection):
    return tuple(node["id"] for node in _nodes(connection))


def environment_github(number):
    def identity(name):
        value = os.environ.get(name, "")
        require(value.isascii() and value.isdecimal() and 0 < len(value) <= 20 and int(value) > 0,
                f"missing or invalid {name}")
        return int(value)

    owner = identity("PLANNER_OWNER_ID")
    todo = identity("PLANNER_TODO_ID")
    app = identity("PLANNER_APP_ID")
    installation = identity("PLANNER_INSTALLATION_ID")
    return GitHub(
        os.environ.get("PLANNER_APP_TOKEN"), os.environ.get("GITHUB_REPOSITORY", ""), number,
        owner, todo, app, installation, os.environ.get("PLANNER_APP_SLUG", ""),
    )
