"""Bind the analysis and publication handoff to one durable reservation."""

from dataclasses import asdict
import json
import os
import signal
import sys

from .contract import (
    MAX_COMMENT_BYTES, ContractError, SHA, canonical, digest, fields, require, strict_json, token,
    validate_proposal,
)
from .exploration import visible_path
from .github import environment_github
from .protocol import Planner
from .validator import validate


PUBLISH_SECONDS = 380


def diagnostic(github, run, kind):
    body = f"Issue planner run {run}: {kind}. See the workflow job log for the failure reason."
    try:
        comments = github.pages(f"{github.issue_path}/comments")
        if not any(item["body"] == body and (item["user"] or {}).get("id") == github.publisher["bot_id"]
                   for item in comments):
            github.append_comment(body)
    except (ContractError, OSError, ValueError, KeyError, TypeError, AttributeError):
        print("issue-planner: unable to write issue diagnostic", file=sys.stderr)


def emit(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"{name}={json.dumps(value, ensure_ascii=True, separators=(',', ':'))}\n")


def make_ticket(view, attempt, number, run):
    return {
        "issue": number, "run": run, "repository": view.repository, "parent": view.parent,
        "generation": attempt.generation.number, "base": attempt.base,
        "readiness": attempt.readiness["evidence"], "revision": attempt.generation.revision,
        "requirements": attempt.generation.requirements, "sources": attempt.source,
        "clarification_answers": list(view.clarification_answers),
    }


def confirm(github, owner, run, *, decision=None, initial=None):
    planner = Planner(github)
    live, journal, _ = planner._read() if initial is None else initial
    view = live.snapshot
    require(live.ready, "owner confirmation requires an open issue in the configured Todo status")
    attempt = journal.current
    requirements = digest(view.sources)
    method = "owner_confirmation"
    latest_manifest = next((item for item in reversed(journal.attempts) if item.manifest is not None), None)
    if latest_manifest is not None and latest_manifest.manifest["outcome"] == "needs_clarification":
        old = latest_manifest.generation
        if (requirements, view.revision) != (old.requirements, old.revision):
            method = "clarification"
    result = validate(view)
    if decision is None and result.validity in ("valid", "needs_clarification"):
        if result.validity == "needs_clarification":
            planner.stage_and_publish(result.generation)
        print(f"Existing generation {result.generation}: {result.validity}; no inference")
        return None
    require(len(canonical(view.clarification_answers)) <= MAX_COMMENT_BYTES,
            "clarification answer context exceeds ticket size limit")
    evidence = digest([view.repository, view.parent, owner, run, requirements, view.revision, github.todo])
    readiness = {
        "owner": owner, "method": method, "decision": decision,
        "evidence": evidence, "period": live.period,
    }
    base = github.default_sha()
    reserved = planner.begin(readiness, base, expected=(requirements, view.revision))
    if not reserved:
        require(attempt is not None and attempt.stage is not None,
                "earlier inference was interrupted before durable staging; expenditure will not be repeated")
        raise ContractError("existing staged proposal requires an explicit owner recover dispatch")
    updated, journal, _ = planner._read()
    attempt = journal.current
    require(attempt.budget_reserved and attempt.readiness == readiness
            and updated.snapshot.revision == attempt.generation.revision
            and digest(updated.snapshot.sources) == attempt.generation.requirements,
            "reserved inference does not match current requirements or readiness")
    print(f"Owner readiness and one expenditure reservation stored for generation {attempt.generation.number}")
    return make_ticket(updated.snapshot, attempt, github.number, run)


def checked_ticket(raw):
    ticket = strict_json(raw)
    fields(ticket, "issue", "run", "repository", "parent", "generation", "base", "readiness", "revision",
           "requirements", "sources", "clarification_answers")
    token(ticket["base"], SHA)
    require(type(ticket["issue"]) is int and ticket["issue"] > 0, "invalid ticket parent number")
    require(type(ticket["generation"]) is int and ticket["generation"] > 0, "invalid ticket generation")
    require(ticket["requirements"] == digest(ticket["sources"]), "ticket sources do not match requirements")
    return ticket


def publish(github, ticket, raw_proposal, *, run):
    planner = Planner(github)
    live, journal, _ = planner._read()
    attempt = journal.current
    require(ticket["run"] == run and attempt is not None and attempt.budget_reserved
            and ticket == make_ticket(live.snapshot, attempt, github.number, run),
            "publisher ticket is stale or does not match the reserved attempt")
    require(not attempt.generation.invalidated, "reserved generation was invalidated")
    source = attempt.source
    proposal = strict_json(raw_proposal) if raw_proposal else None
    if proposal is not None:
        paths = {path for path in github.tracked_paths(attempt.base) if visible_path(path)}
        validate_proposal(proposal, source, paths)
        used_paths = {path for item in proposal.get("slices", ()) for path in item["paths"]}
    else:
        used_paths = ()
    return planner.stage_and_publish(ticket["generation"], proposal, used_paths)


def log_verdict(result):
    print(json.dumps(asdict(result), sort_keys=True))


def main():
    def expire(*_):
        raise ContractError("publisher wall-clock bound reached")

    signal.signal(signal.SIGALRM, expire)
    signal.alarm(PUBLISH_SECONDS)
    github = None
    run = None
    try:
        ticket = checked_ticket(os.environ.get("PLANNER_TICKET", ""))
        run = int(os.environ["GITHUB_RUN_ID"])
        github = environment_github(ticket["issue"])
        if os.environ.get("PLANNER_ANALYSIS_RESULT") != "success":
            raise ContractError("analysis failed or was interrupted before a proposal was available")
        log_verdict(publish(github, ticket, os.environ.get("PLANNER_PROPOSAL"), run=run))
    except ContractError as error:
        print(f"issue-planner publisher: {error}", file=sys.stderr)
        if github is not None:
            signal.alarm(10)
            diagnostic(github, run, "planning requires reconciliation")
        else:
            print("issue-planner: issue diagnostic unavailable without a publisher connection", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("issue-planner publisher: missing or malformed publisher input", file=sys.stderr)
        if github is not None:
            signal.alarm(10)
            diagnostic(github, run, "planning requires reconciliation")
        else:
            print("issue-planner: issue diagnostic unavailable without a publisher connection", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
