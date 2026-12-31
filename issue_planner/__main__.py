"""Read-only reference validator for GitHub and authenticated snapshots."""

import argparse
import json
import os
import sys
from dataclasses import asdict

from .contract import ContractError, strict_json
from .github import GitHub
from .validator import Comment, Generation, Issue, Snapshot, validate


def snapshot_verdict():
    try:
        source = strict_json(sys.stdin.buffer.read())
        source["issues"] = {key: Issue(**issue) for key, issue in source["issues"].items()}
        source["comments"] = tuple(Comment(**comment) for comment in source["comments"])
        source["history"] = tuple(Generation(**entry) for entry in source["history"])
        return validate(Snapshot(**source))
    except (ContractError, KeyError, TypeError, AttributeError) as error:
        raise ContractError("invalid snapshot input") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate-snapshot")
    live = commands.add_parser("validate-issue")
    live.add_argument("repository")
    live.add_argument("issue", type=int)
    for key in ("owner-id", "todo-id", "app-id", "installation-id"):
        live.add_argument(f"--{key}", type=int, required=True)
    live.add_argument("--app-slug", required=True)
    options = parser.parse_args()
    try:
        if options.command == "validate-snapshot":
            result = snapshot_verdict()
        else:
            github = GitHub(
                os.environ.get("GH_TOKEN"), options.repository, options.issue, options.owner_id,
                options.todo_id, options.app_id, options.installation_id, options.app_slug, read_only=True,
            )
            result = validate(github.read().snapshot)
    except (ContractError, KeyError, TypeError, AttributeError, ValueError) as error:
        print(str(error) if isinstance(error, ContractError) else "malformed GitHub validation data", file=sys.stderr)
        return 2
    print(json.dumps(asdict(result), sort_keys=True))
    if result.validity == "invalid":
        print(result.reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
