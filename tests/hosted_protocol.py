"""Model-free hosted exercise, restricted to owner-created test fixtures."""

import json
import os
import signal
import sys
import time
from dataclasses import asdict

from issue_planner.contract import ContractError, digest, owner_criteria, require, strict_json
from issue_planner.github import environment_github
from issue_planner.protocol import Planner
from issue_planner.runner import positive
from issue_planner.validator import validate


FIXTURE_TITLE = "Issue planner fixed protocol canary: "
FIXTURE_BODY = (
    "Isolated planner protocol fixture. No implementation or delivery is requested.\n\n"
    "## Acceptance Criteria\n- Verify the Alpha fixture outcome.\n"
    "- Verify the integrated Beta fixture outcome."
)
RUN_SECONDS = 420
PAUSE_SECONDS = 180


def request(event, env):
    owner = positive(env.get("PLANNER_OWNER_ID"), "owner user ID")
    require(env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and event["sender"]["id"] == owner,
            "fixed protocol requires an explicit owner dispatch")
    command = event["inputs"].get("command")
    require(command in ("fixed-publish", "fixed-interrupt", "fixed-recover", "fixed-validate"),
            "unknown fixed protocol operation")
    require(command == "fixed-validate" or positive(env.get("GITHUB_RUN_ATTEMPT"), "run attempt") == 1,
            "reruns cannot mutate a fixed protocol fixture")
    return owner, positive(event["inputs"].get("issue_number"), "fixture issue number"), command


def proposal(sources):
    criteria = [{"id": identifier, "text": text} for identifier, text in owner_criteria(sources).items()]
    require(len(criteria) == 2, "fixed fixture must have two known criteria")

    def part(name, dependency):
        return {
            "key": name.lower(), "title": f"Verify the {name} fixture record",
            "outcome": f"The {name} fixture record is independently verifiable.",
            "acceptance": [f"Read back the native {name} fixture record."],
            "validation": f"Check the {name} record through the GitHub API.",
            "paths": [], "depends_on": dependency,
            "constraints": ["Planning fixture only."], "exclusions": ["No delivery work."],
        }

    coverage = {
        criteria[0]["id"]: {"owner": "alpha", "contributors": [], "evidence": "Verify Alpha in GitHub."},
        criteria[1]["id"]: {"owner": "beta", "contributors": ["alpha"], "evidence": "Read back the native edge."},
    }
    return {
        "outcome": "split", "criteria": criteria, "coverage": coverage,
        "completion": {"integration_criterion": criteria[1]["id"]},
        "slices": [part("Alpha", {}), part("Beta", {"alpha": "Verify Alpha before Beta integration."})],
    }


def run(event, env, connect=environment_github, pause=time.sleep):
    owner, number, command = request(event, env)
    github = connect(number)
    live = github.read()
    view = live.snapshot
    fixtures = {
        "fixed-publish": ("publication",), "fixed-interrupt": ("cancellation",),
        "fixed-recover": ("publication", "cancellation"), "fixed-validate": ("publication", "cancellation"),
    }
    titles = {FIXTURE_TITLE + kind for kind in fixtures[command]}
    require(view.sources["title"] in titles and view.sources["body"].strip() == FIXTURE_BODY
            and not view.sources["amendments"] and not view.sources["answers"], "not a fixed protocol fixture")
    require(not github.request(github.issue_path)["labels"], "fixture must remain unlabelled")
    if command == "fixed-validate":
        verdict = validate(view)
        print(json.dumps(asdict(verdict), sort_keys=True))
        require(verdict.validity != "invalid", verdict.reason)
        return
    require(live.ready, "fixture must be open in the configured Todo status")
    planner = Planner(github)
    if command == "fixed-recover":
        result = planner.stage_and_publish()
    else:
        readiness = {
            "owner": owner, "method": "owner_confirmation", "decision": None, "period": live.period,
            "evidence": digest([view.repository, view.parent, owner, env["GITHUB_RUN_ID"], view.revision]),
        }
        require(planner.begin(readiness, github.default_sha()), "fixed attempt already reserved; use recovery")
        if command == "fixed-interrupt":
            create_child = github.create_child

            def create_then_pause(title, body):
                create_child(title, body)
                print("Cancellation boundary: GitHub accepted child creation; no receipt or manifest written.")
                pause(PAUSE_SECONDS)
                raise ContractError("expected real GitHub Actions cancellation did not occur")

            github.create_child = create_then_pause
        result = planner.stage_and_publish(1, proposal(view.sources))
    print(json.dumps(asdict(result), sort_keys=True))
    require(result.validity == "valid" and len(result.authorised) == 2, "fixture did not authorise two slices")


def main():
    def expire(*_):
        raise ContractError("fixed canary wall-clock limit exceeded")

    signal.signal(signal.SIGALRM, expire)
    signal.alarm(RUN_SECONDS)
    try:
        with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
            raw = stream.read(2_000_001)
        require(len(raw) <= 2_000_000, "GitHub event exceeds safe read limit")
        event = strict_json(raw)
        if sys.argv[1:] == ["check"]:
            request(event, os.environ)
            positive(os.environ.get("PLANNER_APP_ID"), "planner App ID")
            require(os.environ.get("PLANNER_APP_PRIVATE_KEY"), "planner App private key is missing")
        else:
            run(event, os.environ)
    except ContractError as error:
        print(f"fixed protocol canary: {error}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        print("fixed protocol canary: malformed event, configuration or GitHub data", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
