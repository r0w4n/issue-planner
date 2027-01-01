"""Check the repository-scale canary without requiring exact model prose."""

import os
import sys

from issue_planner.contract import ContractError, require, strict_json


def assess(proposal):
    require(proposal["outcome"] == "split" and 2 <= len(proposal["slices"]) <= 5,
            "expected independently deliverable formatting slices")
    paths = {path for item in proposal["slices"] for path in item["paths"]}
    require({"src/click/formatting.py", "tests/unit/test_formatting/test_HelpFormatter.py"} <= paths,
            "expected formatter implementation and direct unit test paths")
    integration = proposal["completion"]["integration_criterion"]
    require(integration is not None, "missing integration validation")
    owner = proposal["coverage"][integration]["owner"]
    integration_slice = next(item for item in proposal["slices"] if item["key"] == owner)
    require(bool(integration_slice["depends_on"]), "integration slice is missing its prerequisite")
    require("tests/test_formatting.py" in integration_slice["paths"],
            "integration slice is missing CLI formatting test path")
    require(all(item["acceptance"] and item["validation"] for item in proposal["slices"]),
            "each slice must include expected verification")


if __name__ == "__main__":
    try:
        proposal = strict_json(os.environ.get("PLANNER_PROPOSAL", ""))
        assess(proposal)
        print("Calibration quality verified: implementation and test paths, bounded slices, "
              "per-slice validation, and sequenced integration evidence.")
        for item in proposal["slices"]:
            print(f"Slice: {item['title']}")
    except (ContractError, KeyError, TypeError, StopIteration) as error:
        reason = str(error) if isinstance(error, ContractError) else "malformed calibration proposal"
        print(f"calibration: {reason}", file=sys.stderr)
        sys.exit(1)
