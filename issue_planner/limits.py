"""Single source of planning limits; see `python -m issue_planner.limits`."""

import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Limits:
    model_calls: int = 20
    tool_calls: int = 24
    repository_bytes: int = 300_000
    tool_read_bytes: int = 15_000
    search_file_bytes: int = 4_000
    search_scan_bytes: int = 48_000
    search_scan_files: int = 24
    search_hits: int = 10
    search_excerpt: int = 180
    search_query: int = 100
    tree_paths: int = 8_000
    tree_bytes: int = 2_000_000
    no_progress_calls: int = 3
    proposal_corrections: int = 1
    inactivity_seconds: int = 35
    wall_seconds: int = 260
    model_output_tokens_per_call: int = 6_000
    aggregate_output_tokens: int = 30_000
    aggregate_input_units: int = 420_000
    provider_framing_units: int = 2_048
    stream_bytes: int = 650_000
    stream_line_bytes: int = 160_000
    proposal_bytes: int = 46_000
    estimated_microdollars: int = 65_000


LIMITS = Limits()
MODEL = "opencode-go/subq-savant-1.5"
ENDPOINT = "https://opencode.ai/inference/go/openai/v1/responses"
# Microdollars per million input/output tokens, with headroom over list price.
PRICE_PER_MILLION = (110_000, 550_000)

if __name__ == "__main__":
    print(json.dumps({"model": MODEL, **asdict(LIMITS), "automated_attempts_per_request": 1,
                      "price_microdollars_per_million": PRICE_PER_MILLION}, indent=2))
