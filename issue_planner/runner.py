"""GitHub Actions entry point for hosted readiness feasibility and preflight."""

import json
import os
import re
import signal
import sys

from .contract import ContractError, digest, node_id, require, strict_json
from .github import CHILD_MARKER, environment_github
from .planning import confirm, diagnostic, emit, log_verdict
from .protocol import Planner
from .validator import validate


RUNNER_SECONDS = 240


def positive(value, label):
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value):
        return int(value)
    require(type(value) is int and 0 < value < 10**20, f"missing or invalid {label}")
    return value


def status_id(value):
    return positive(value.get("id"), "status ID") if isinstance(value, dict) else None


def evidence(event, parent):
    payload_issue = event.get("issue", {})
    changes = event.get("changes") or {}
    previous = (changes.get("status") or {}).get("from")
    timestamp = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")

    def observed_time(value):
        return value if isinstance(value, str) and timestamp.fullmatch(value) else None

    return {
        "previous_status_id": status_id(previous),
        "destination_status_id": status_id(event.get("status")),
        "event_issue_status_id": status_id(payload_issue.get("status")),
        "live_status_id": status_id(parent.get("status")),
        "actor_id": positive(event.get("sender", {}).get("id"), "event actor ID"),
        "event_assignee_count": len(payload_issue.get("assignees") or []),
        "live_assignee_count": len(parent.get("assignees") or []),
        "event_issue_updated_at": observed_time(payload_issue.get("updated_at")),
        "live_issue_updated_at": observed_time(parent.get("updated_at")),
        "state_changed": "state" in changes or "state_reason" in changes,
        "status_change_fields": sorted(
            set(event) & {"status", "changes", "transition_id", "transition", "delivery_id", "timestamp"}
        ),
    }


def dispatch(event_name, event, env, connect=None, write_ticket=None):
    connect = environment_github if connect is None else connect
    write_ticket = emit if write_ticket is None else write_ticket
    owner = positive(env.get("PLANNER_OWNER_ID"), "owner user ID")
    todo = positive(env.get("PLANNER_TODO_ID"), "Todo status ID")
    actor = event.get("sender", {}).get("id")
    if event_name == "issues":
        require(event.get("action") == "status_changed", "unexpected issues action")
        original = event.get("issue") or {}
        if original.get("pull_request") or original.get("user", {}).get("id") != owner:
            print("Ignored: not an owner-authored issue")
            return
        number = positive(original.get("number"), "issue number")
        command = "observe"
    elif event_name == "workflow_dispatch":
        if actor != owner:
            print("Ignored: dispatch sender is not the configured owner")
            return
        number = positive(event["inputs"].get("issue_number"), "issue number")
        command = event["inputs"].get("command")
        require(command in ("confirm", "inspect", "recover", "replan"), "unsupported owner dispatch command")
    else:
        raise ContractError("unsupported workflow trigger")

    github = connect(number)
    # A connection only authenticates the App; it does not establish that the
    # requested issue is an owner-authored planning parent. Never write a
    # diagnostic to an unvalidated PR, non-owner issue, or generated child.
    try:
        parent = github.request(github.issue_path)
        if "pull_request" in parent or (parent.get("user") or {}).get("id") != owner:
            print("Ignored: live issue is not owner-authored")
            return
        if CHILD_MARKER.search(parent.get("body") or ""):
            print("Ignored: generated child")
            return
        if command == "observe":
            require((event.get("issue") or {}).get("node_id") == parent.get("node_id"),
                    "issue identity differs from event")
    except (ContractError, OSError, ValueError, KeyError, TypeError, AttributeError):
        print("issue-planner: issue diagnostic unavailable before live target validation", file=sys.stderr)
        raise
    try:
        _dispatch_connected(github, parent, command, event, env, owner, todo, actor, write_ticket)
    except (ContractError, OSError, ValueError, KeyError, TypeError, AttributeError):
        run = env.get("GITHUB_RUN_ID")
        safe_run = int(run) if isinstance(run, str) and re.fullmatch(r"[1-9][0-9]{0,19}", run) else None
        signal.alarm(10)
        try:
            diagnostic(github, safe_run, "planning requires reconciliation")
        finally:
            signal.alarm(0)
        raise


def _dispatch_connected(github, parent, command, event, env, owner, todo, actor, write_ticket):
    require(env.get("GITHUB_REF") == f"refs/heads/{github.default_branch}", "caller must run on the default branch")
    planner = Planner(github)
    if command == "observe":
        facts = evidence(event, parent)
        print("Native status evidence: " + json.dumps(facts, sort_keys=True))
        if parent.get("status") is None or parent["status"]["category"] == "backlog" or parent.get("state_reason") in (
            "not_planned", "duplicate",
        ):
            reason = planner.reconcile_invalidation()
            print(f"Readiness unavailable; {reason or 'no current attempt to invalidate'}")
        elif actor != owner or facts["destination_status_id"] != todo or facts["live_status_id"] != todo:
            print("Ignored: not an authorised transition to the configured live Todo status")
        elif facts["previous_status_id"] is None or facts["state_changed"]:
            print("Held: initial or reopening transition requires owner confirmation")
        elif facts["event_assignee_count"] or facts["live_assignee_count"]:
            print("Held: assignment may have caused the transition; owner confirmation required")
        else:
            print("Held: native transition currency is unproven; owner confirmation required")
        return

    live = github.read()
    if command == "inspect" or positive(env.get("GITHUB_RUN_ATTEMPT"), "run attempt") != 1:
        reason = planner.reconcile_invalidation()
        if reason:
            print(f"Generation invalidated: {reason}")
            live = github.read()
        result = validate(live.snapshot)
        print(f"{result.validity}: {result.reason}")
        require(result.validity != "invalid", result.reason)
        return

    if command == "recover":
        require(live.ready, "owner recovery requires a live open issue in the configured Todo status")
        log_verdict(planner.stage_and_publish(recover=True))
        return
    run = positive(env.get("GITHUB_RUN_ID"), "run ID")
    decision = None
    if command == "replan":
        children = (event["inputs"].get("retained_children") or "").split()
        require(len(children) <= 8 and len(children) == len(set(children)), "invalid retained child list")
        for child in children:
            node_id(child)
        decision = {"evidence": digest([live.snapshot.parent, owner, run, sorted(children)]), "children": sorted(children)}
    initial = planner._read()
    require(initial[0].snapshot.revision == live.snapshot.revision
            and initial[0].snapshot.sources == live.snapshot.sources,
            "requirements changed while recording readiness")
    ticket = confirm(github, owner, run, decision=decision, initial=initial)
    if ticket is not None:
        write_ticket("ticket", ticket)


def main():
    def expire(*_):
        raise ContractError("internal workflow wall-clock limit exceeded")

    signal.signal(signal.SIGALRM, expire)
    signal.alarm(RUNNER_SECONDS)
    try:
        with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
            raw = stream.read(2_000_001)
        require(len(raw) <= 2_000_000, "GitHub event exceeds the safe read limit")
        dispatch(os.environ["GITHUB_EVENT_NAME"], strict_json(raw), os.environ)
    except ContractError as error:
        print(f"issue-planner: {error}", file=sys.stderr)
        print("See the job log for this failure.", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        print("issue-planner: GitHub event, configuration or live API data is missing or malformed", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
