"""Command-line reference validator for authenticated snapshots supplied over stdin."""

import json
import sys
from dataclasses import asdict

from .contract import ContractError, strict_json
from .validator import Comment, Generation, Issue, Snapshot, validate


def main():
    if sys.argv[1:] != ["validate-snapshot"]:
        print("usage: python -m issue_planner validate-snapshot", file=sys.stderr)
        return 2
    try:
        source = strict_json(sys.stdin.buffer.read())
        source["issues"] = {key: Issue(**issue) for key, issue in source["issues"].items()}
        source["comments"] = tuple(Comment(**comment) for comment in source["comments"])
        source["history"] = tuple(Generation(**entry) for entry in source["history"])
        result = validate(Snapshot(**source))
    except (ContractError, KeyError, TypeError, AttributeError):
        print("invalid snapshot input", file=sys.stderr)
        return 2
    print(json.dumps(asdict(result), sort_keys=True))
    if result.validity == "invalid":
        print(result.reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
