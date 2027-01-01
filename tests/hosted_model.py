"""Reserve the real-model canary using production confirmation and publication."""

import os
import sys

from issue_planner.contract import ContractError, require, strict_json
from issue_planner.github import environment_github
from issue_planner.planning import confirm, emit
from issue_planner.runner import positive


TITLE = "Issue planner real-model canary: signed batch classification"
CALIBRATION_TITLE = "Issue planner real-model canary: repository-scale calibration"
PREFIX = "Planning-only canary fixture. No implementation or delivery is requested by this issue."


def main():
    try:
        with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
            event = strict_json(stream.read(2_000_001))
        owner = positive(os.environ.get("PLANNER_OWNER_ID"), "owner user ID")
        inputs = event.get("inputs") or {}
        automatic = os.environ.get("PLANNER_CANARY_ISSUE", "")
        if automatic:
            require(inputs.get("command") in (None, "self-calibrate", "model-calibrate")
                    and not inputs.get("issue_number"), "automatic canary cannot override an explicit fixture")
        command = "model-calibrate" if automatic else inputs.get("command")
        require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                and os.environ.get("GITHUB_RUN_ATTEMPT") == "1"
                and event["sender"]["id"] == owner and command in ("model-confirm", "model-calibrate"),
                "canary requires an original explicit owner dispatch")
        issue = positive(automatic or inputs.get("issue_number"), "canary issue number")
        github = environment_github(issue)
        parent = github.request(github.issue_path)
        title = TITLE if command == "model-confirm" else CALIBRATION_TITLE
        require(parent["title"] == title and (parent["body"] or "").startswith(PREFIX)
                and not parent["labels"], "not the isolated real-model fixture")
        run = positive(os.environ.get("GITHUB_RUN_ID"), "run ID")
        ticket = confirm(github, owner, run)
        if ticket is not None:
            emit("ticket", ticket)
    except ContractError as error:
        print(f"real-model canary: {error}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        print("real-model canary: malformed event, configuration or GitHub data", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
