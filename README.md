# issue-planner

Standalone GitHub issue planner. The contract is specified in [issue #1](https://github.com/r0w4n/issue-planner/issues/1).

## Manifest v1

The manifest is a single comment on the parent, starting with `<!-- issue-planner:v1:manifest`,
followed by LF, one canonical JSON value, LF and `-->`. Encode `<` and `>` in the
JSON as `\u003c` and `\u003e` for this envelope only. Whole comments are limited
to 60,000 UTF-8 bytes; larger records fail instead of being truncated.
Unknown versions cannot authorise work. The executable, closed schemas are
[`validate_manifest` and `validate_proposal`](issue_planner/contract.py).

Canonical JSON is UTF-8 without a BOM, with object keys ordered by Unicode code
point, no insignificant whitespace, and standard JSON string escapes only
(non-ASCII characters are written directly). JSON numbers in the schema are
integers; duplicate keys, non-finite values and extra fields are rejected.
Digests are lowercase SHA-256 hex of those bytes, before the comment escaping.
Normalise CRLF and CR to LF in issue titles, bodies, amendments and answers.
Preserve other characters, whitespace and order. A missing body is the empty
string; do not normalise Unicode or Markdown.

- Requirements digest: `{"title":…,"body":…,"amendments":[…],"answers":[…]}`.
  Each array is in authoritative chronological order. Status, priority,
  discussion, audit metadata and base commit do not enter this digest.
- Content digest: `{"title":…,"body":…}`, including a generated child's exact
  trailing identity marker. The same object represents the original issue for
  `no_split`.
- Slice identity: hash the array `[repository, parent, generation, key]`.
  Repository, parent, dependency and child identifiers are GitHub node IDs.
- Explicit criteria: checklist items and list items under `Acceptance criteria`
  headings, excluding quoted, indented code and fenced code. The ID is
  `owner-` followed by the digest of `[criterion text, occurrence]`, where the
  occurrence of the same text is counted starting at one. Derived criteria use
  `derived-` and occurrence one. Coverage assigns exactly one owner per criterion
  with optional contributing slices and expected evidence. Validation does not
  prove semantic fidelity, deliverability or that the evidence exists.
- Provenance: manifests bind the App ID, App bot user ID, installation ID,
  repository and parent. The validator checks comment attribution separately
  from the JSON. Edited, copied to another parent, duplicate trusted, or
  inconsistent records do not grant authority. An unauthorised record cannot
  invalidate an otherwise valid trusted manifest.

## Reference validator

The Python API `issue_planner.validator.validate(snapshot)` returns a `Verdict`.
The equivalent CLI reads one JSON `Snapshot` from standard input:

```sh
python3 -m issue_planner validate-snapshot < authenticated-snapshot.json
```

`Snapshot`, `Issue`, `Comment`, and `Generation` are defined in
[`validator.py`](issue_planner/validator.py). A snapshot must be collected
directly from GitHub by a trusted reader: resolve the configured publisher's
immutable IDs, verify the authoritative generation history, collect the live
requirements and revision and all comments and relationship pages, and include
the complete transitive same-repository blocker graph. Never accept a snapshot
or completeness assertion from the issue body, an analysis job, or a model.
The snapshot interface is useful for offline verification and test fixtures;
it does not authenticate a JSON file or fetch GitHub data by itself.

Validity is `valid`, `unpublished`, `needs_clarification`, `superseded` or
`invalid`. The CLI prints the verdict as JSON and returns 1 for invalid live
state or 2 for malformed input/usage. A valid manifest supplies the membership
authorised by the plan and separately reports each member `ready`, `blocked`,
`completed` or `held`. Only open and ready members may be admitted. An open
blocker blocks; only confirmed completion releases a dependency. A closed
abandoned or ambiguous blocker holds the dependent for reconciliation.

Consumers enforce validity at admission and claim time. Admit only the
original for `no_split` and listed children for `split`, and suspend outstanding
work and surface active PRs when the parent returns to Backlog or is closed as
not planned. Delivery PRs close their own child only. Close the parent as
completed only after all required children complete without abandonment or
invalidation, all coverage evidence is present, and any required integration
validation has passed.

## Development

The publisher's journal v1 uses separate App-authored comments with a canonical
`journal` envelope and a digest link to the preceding record. It records a
monotonic generation, authenticated readiness, the effective requirements,
baseline blockers, base commit and expenditure reservation, independent of
whether inference finishes. It records the complete checked proposal separately
from publication intent, as well as pre-write child/manifest intents and
receipts. The journal is retained with the parent for audit and recovery.
The validator uses the journal's current generation; it never infers currency
from a manifest's date or presence. Do not edit or delete audit records.
A broken link, fork, edited record or missing referenced proposal holds the
generation. A staging record is never an eligibility record.

```sh
python3 -m unittest discover -s tests -v
```
