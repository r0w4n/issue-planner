"""GitHub Actions entry point for hosted readiness feasibility and preflight."""

import json
import os
import re
import signal
import sys

from .contract import ContractError, digest, require, strict_json
from .github import CHILD_MARKER, environment_github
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


def dispatch(event_name, event, env, connect=environment_github):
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
        require(command in ("confirm", "inspect"), "unsupported owner dispatch command")
    else:
        raise ContractError("unsupported workflow trigger")

    github = connect(number)
    require(env.get("GITHUB_REF") == f"refs/heads/{github.default_branch}", "caller must run on the default branch")
    parent = github.request(github.issue_path)
    if parent.get("pull_request") or parent.get("user", {}).get("id") != owner:
        print("Ignored: live issue is not owner-authored")
        return
    if CHILD_MARKER.search(parent.get("body") or ""):
        print("Ignored: generated child")
        return
    planner = Planner(github)
    if command == "observe":
        facts = evidence(event, parent)
        print("Native status evidence: " + json.dumps(facts, sort_keys=True))
        require(original.get("node_id") == parent.get("node_id"), "issue identity differs from event")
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

    require(live.ready, "owner confirmation requires a live open issue in the configured Todo status")
    run = positive(env.get("GITHUB_RUN_ID"), "run ID")
    requirements = digest(live.snapshot.sources)
    readiness = {
        "owner": owner, "method": "owner_confirmation", "decision": None,
        "evidence": digest([live.snapshot.repository, live.snapshot.parent, owner, run,
                            requirements, live.snapshot.revision, todo]),
        "period": live.period,
    }
    saved = planner.prepare(
        readiness, github.default_sha(), expected_requirements=requirements,
        expected_revision=live.snapshot.revision,
    )
    print("Owner readiness stored before inference" if saved else "Existing readiness attempt retained")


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
        print("See the job log for this failure; no issue diagnostic was written.", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        print("issue-planner: GitHub event, configuration or live API data is missing or malformed", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
