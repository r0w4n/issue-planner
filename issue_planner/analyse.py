"""Analysis job: no publisher token, no consumer code execution."""

import os
import sys

from .contract import ContractError, digest, require
from .exploration import Checkout
from .model import GoModel, deadline, explore
from .planning import checked_ticket, emit


def main():
    model = None
    checkout = None
    try:
        require(os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "analysis cannot rerun a spent reservation")
        require("PLANNER_APP_TOKEN" not in os.environ, "analysis unexpectedly received publisher credentials")
        ticket = checked_ticket(os.environ.get("PLANNER_TICKET", ""))
        require(ticket["run"] == int(os.environ["GITHUB_RUN_ID"]), "analysis ticket is from another run")
        session = digest([ticket["repository"], ticket["parent"], ticket["generation"], ticket["run"]])
        model = GoModel(os.environ.get("PLANNER_MODEL"), os.environ.get("OPENCODE_GO_API_KEY"), session=session)
        with deadline(15, "bounded checkout tree read did not complete"):
            checkout = Checkout(os.environ["PLANNER_CHECKOUT"])
        proposal = explore(model, checkout, ticket["sources"], ticket.get("clarification_answers", ()))
        emit("proposal", proposal)
    except ContractError as error:
        print(f"issue-planner analysis: {error}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        print("issue-planner analysis: malformed proposal, provider response or checkout data", file=sys.stderr)
        return 1
    finally:
        if model is not None and checkout is not None:
            print(f"Analysis: {len(checkout.paths)} tracked readable paths; {len(checkout.inspected)} inspected; "
                  f"{checkout.bytes_read} repository bytes; {checkout.calls} tool calls; {model.calls} model calls; "
                  f"{model.input_used} input and {model.output_used} output tokens; "
                  f"{model.estimated_cost()} microdollars reserved.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
