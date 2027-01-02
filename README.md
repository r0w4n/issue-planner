# issue-planner

Standalone GitHub issue planner. The contract is specified in [issue #1](https://github.com/r0w4n/issue-planner/issues/1).

## Release status

The workflow observes native readiness, accepts explicit owner confirmation
where transition currency is unproven, and publishes validated plans through
the dedicated App. See the [acceptance issue](https://github.com/r0w4n/issue-planner/issues/1)
for release status.

## Installation

For a user-owned GitHub.com repository, install a dedicated GitHub App with
Issues read/write, Contents read and Metadata read. It does not need Projects
permissions. Set the App ID and private key as repository Actions secrets.
Reserve those credentials for trusted execution. Repository administrators
and principals who can modify trusted workflows or obtain the credentials are
inside the publisher trust boundary. Protect the default branch and workflow
modifications; never run consumer code or model output in the publisher job.
The job checks out this repository at the defining workflow's SHA, without
persisting checkout credentials. The App token is restricted to the caller's
repository; no publisher credentials are passed to analysis.

Use a thin default-branch caller with `issues: [status_changed]` and explicit
`workflow_dispatch` inputs `issue_number` (string), `command` (`confirm`,
`inspect`, `recover` or `replan`) and optional `retained_children` (string).
Pass `owner-id`, `todo-id`, and `model`, and map all three
secrets (`app-id`, `app-private-key`, `opencode-go-api-key`) by name; do not
inherit secrets. No inferred model or fallback is used. Savant on OpenCode Go,
`opencode-go/subq-savant-1.5`, is the sole initial provider/model.
Only analysis receives the provider secret.

After the planner is released, a consumer caller can use:

```yaml
name: Issue planner
on:
  issues:
    types: [status_changed]
  workflow_dispatch:
    inputs:
      issue_number:
        type: string
        required: true
      command:
        type: choice
        options: [confirm, inspect, recover, replan]
        required: true
      retained_children:
        type: string
        description: Former child node IDs to retain after detaching (replan only)
permissions:
  contents: read
jobs:
  plan:
    uses: r0w4n/issue-planner/.github/workflows/plan.yml@main
    with:
      owner-id: ${{ fromJSON(vars.ISSUE_PLANNER_OWNER_ID) }}
      todo-id: ${{ fromJSON(vars.ISSUE_PLANNER_TODO_ID) }}
      model: ${{ vars.ISSUE_PLANNER_MODEL }}
    secrets:
      app-id: ${{ secrets.ISSUE_PLANNER_APP_ID }}
      app-private-key: ${{ secrets.ISSUE_PLANNER_APP_PRIVATE_KEY }}
      opencode-go-api-key: ${{ secrets.OPENCODE_GO_API_KEY }}
```

Read the immutable personal owner ID from the repository owner object. Discover
the exact numeric native Todo ID by comparing an explicitly moved fixture's
live issue REST status with the repository's GraphQL planning statuses. The
central-integration canary fixture is
[#117](https://github.com/r0w4n/central-integration/issues/117): owner `6553343`,
Todo `3` (GraphQL `IS_kgAD`), Backlog `2` (GraphQL `IS_kgAC`). The fixture is
unlabelled and no implementation is requested. The entry in Central that admits
implementation requires an `ai-task` label; do not apply it to the fixture or
its children. Do not run a consumer rollout with overlapping admission.

The isolated repository-scale canary may create a fresh issue in native Todo
without a manual owner move. Its caller uses a separate owner-issued token
restricted to the canary repository with Issues read/write, only for fixture
creation, and checks the returned owner ID, exact title, Todo status ID and
empty labels before handing the issue number to the calibration workflow.
This is the native issue `status` field, not a Projects-board mutation.
GitHub's `GITHUB_TOKEN` can set native status with `issues: write` but creates
bot-authored issues, which the planner correctly rejects. The planner App
does not gain Projects permission or move issues. The original explicit
owner dispatch, single-run attempt, live owner-authored parent and Todo
preflight checks still apply; the reusable canary only accepts a fixture
number from its own verified creation job. Failures leave the fixture
unlabelled and do not authorise work.

Issue events and dispatch discovery use the caller on its default branch.
For canaries the caller pins the planner PR SHA. Switch the installation to
`@main` after the planner merges. Rerunning all jobs can resolve a named
reusable workflow ref again; rerunning an individual or failed job reuses that
reusable workflow commit from the original attempt. Neither rerun establishes
new readiness. A fresh owner `confirm` dispatch can record evidence while the
issue remains in Todo; `inspect` checks existing records and observable
invalidation. `recover` explicitly confirms the current Todo staging attempt
and resumes its durable proposal (or an explicit staged correction described
below). Manual dispatch in the production
caller on a non-default branch is rejected. Reconciliation is owner-dispatched;
there is no scheduled sweep.
The runner attempts a sanitised issue diagnostic for operational failures only
after it has fetched and validated a live owner-authored parent (and checked
the event identity for issue events). Invalid targets
(including pull requests, non-owner issues and generated children) are ignored
without comments even on a non-default branch. If the live target cannot be
validated, the job fails and logs that an issue diagnostic was unavailable;
it never posts to an unvalidated issue.

To replace a published plan, detach and retain all former children before
dispatching `replan` with their immutable node IDs separated by spaces in
`retained_children`. The authenticated dispatch and complete retained child
list are recorded on the new generation. Invalidation is irreversible even
if replacement fails. A repeated confirmation on unchanged requirements does
not repeat inference.

Native status changes can be automatic or stale. In a
[live REST/GraphQL probe of #117](https://github.com/r0w4n/central-integration/issues/117#issuecomment-8250312427),
Todo was visible, but neither issue timeline reported the transition.
A second `Backlog → Todo` period in two serial mutations had the same
`updatedAt` for both mutations. These API observations are not evidence of the
hosted Actions payload. The workflow holds native events for owner confirmation
until transition currency can be proven; matching live status, actor and content
do not prove it. Assignment, null previous state, reopening and transfer do not
establish authority. A visible Backlog or closed-not-planned state invalidates
active readiness. Open PRs surfaced by GitHub's closing-reference connection
and `/planner hold` are observable holds; a fresh owner comment with
`/planner release` clears a command hold, but cannot clear a linked-PR
hold. External and local work are not observable. Existing manual children, a parent
that is itself a sub-issue, and cross-repository dependencies require owner
reconciliation.

Hosted Actions observed the [deliberate transition](https://github.com/r0w4n/central-integration/actions/runs/52945255358/attempts/1)
and the [assignment-induced transition](https://github.com/r0w4n/central-integration/actions/runs/52945538822).
Both delivered previous status `2`, destination `3` and owner actor `6553343`;
assignment also exposed an assignee. Neither payload exposed a transition ID.
The [owner confirmation](https://github.com/r0w4n/central-integration/actions/runs/52945326731)
persisted [App-authored readiness](https://github.com/r0w4n/central-integration/issues/117#issuecomment-8250971151)
and the [withdrawal](https://github.com/r0w4n/central-integration/actions/runs/52945447274)
persisted an irreversible invalidation. [Replaying the first event in the
later Todo period](https://github.com/r0w4n/central-integration/actions/runs/52945255358/attempts/2)
still required confirmation, even with matching actor, live status, content
and assignee count.

If a consumer synchronises a Projects board with native status, the same
native status event is the input. The canary did not exercise a synchronised
Projects board. The planner neither requires Projects permissions nor
subscribes to Projects webhooks.

### Requirements conventions

An owner amendment is a fresh comment whose first line is `/planner amend`
followed by the amendment text. The parent title and body are authoritative,
followed by amendments in creation order, then answers in creation order.
Ordinary discussion and priority changes do not enter the effective requirements.
The owner can post `/planner hold` to pause planning and `/planner release`
to clear that command hold; post each as a fresh, unedited comment. Neither
command enters requirements identity or creates a new inference attempt.
Edited owner commands and non-owner issue edits require reconciliation.

### Answer a clarification

When an unresolved product decision blocks a plan, the App posts a readable
comment on the parent with numbered questions and the next steps. The
machine-readable clarification manifest remains a separate record that
authorises no work.

1. As the configured owner, post a new, unedited comment in the same issue
   thread. Copy the command shown in the current clarification comment (for
   example, `/planner answer 1`) onto the first line of your reply, then answer
   the questions by number on subsequent lines. Post corrections in a new
   comment. Replies posted after that generation was invalidated are ignored;
   earlier answers are retained. Use `/planner amend` to correct an answer from
   a superseded clarification or to revise the requirements instead of replying.
2. Leave the issue in Todo. In Actions, start the planner caller on the default
   branch with this issue number and the `confirm` command. Comments alone do
   not start a run. The new dispatch uses authenticated owner answers and their
   matching questions as planning context.

On unchanged input, `confirm` also surfaces questions from a previously
published clarification that has no readable comment, without another model
call. The comment is identified by the manifest digest and checked by App
authorship and read-back; it grants no publication or delivery authority.

## Model execution and bounds

The preflight job durably binds the exact requirements, base commit and current
owner confirmation to one expenditure reservation before handing an analysis
ticket to the model job. A failed or cancelled analysis consumes that
reservation at the full configured ceiling; actual usage may be unavailable.
A rerun, recovery, or new dispatch on the unchanged request
cannot spend it again. Publication independently validates the ticket, live
state, the proposal, and any named paths against the trusted base Git tree.
It checks out only planner code and receives no model credentials.

Analysis uses streaming OpenCode Go Responses API calls, only literal search
and bounded text reads of regular files tracked at the recorded commit. Searches
check names first, then return bounded content excerpts; file prefixes already
read during a search are cached within the attempt, so distinct searches over
the same bounded sample do not reread or recharge those bytes. The cache is
limited by the same cumulative repository-byte bound, never bypasses tracked
path validation, and a longer focused read still charges newly read bytes.
The model is instructed to look for relevant filenames, narrow content searches,
inspect likely code and direct/CLI tests, and leave a call for its final proposal.
It should proceed with reasonable assumptions recorded in the affected slices'
constraints and leave routine technical decisions to implementers. It asks only
questions about unresolved owner product decisions that block a viable plan.
It cannot run checkout code or shell commands or follow symlinks. The limits for
calls, tool operations, bytes, input, output, estimated expenditure, idle time
and elapsed time are defined in [`limits.py`](issue_planner/limits.py) and
can be printed with `python3 -m issue_planner.limits`. Before each transport,
input reserves serialized request bytes plus protocol headroom as a conservative
token bound; output reserves the full per-call provider maximum. Only an
explicitly completed response with valid provider usage no greater than these
reservations settles that call's input and output to reported token counts.
Interrupted, incomplete or unverifiable responses retain both full
reservations and fail closed; the attempt-level expenditure reservation
remains consumed. The aggregate input/output and per-call ceilings do not
change. Pricing uses conservative rates for this one explicit model;
unknown models/prices, reported usage beyond quota,
and unclean terminal streams fail closed. An identical tool request returns
its cached result with explicit repeat guidance, still consumes one of the
finite tool calls and counts as no progress; it does not reread repository
bytes. An empty search returns fixed feedback to synthesize a proposal from
evidence already gathered or read a known relevant file, not keep searching.
The underlying empty result still counts as a stall, including if repeated;
feedback cannot reset progress or bypass the unchanged three-stall threshold.
A sequence of repeated or empty exploration results fails closed at that bound.
Corrective requests for invalid proposal output count against the existing
reservation and the same call and time limits.
Transport failures are not retried automatically. Provider errors and bounds
appear in the job log without printing prompts, credentials, or raw provider
errors.

Each exploration call that yields a result permanently logs only its fixed tool
type (`search` or `read`), a fixed progress category (`identical-repeat`,
`empty-result`, `already-seen`, or `new-information`), and cumulative tool
calls, consecutive stalled calls, repository bytes read and inspected-path
count. The call that trips the no-progress limit is logged before the failure.
No query, path, result, file content or credential is logged. This is
failure-legibility instrumentation, not temporary debug output or permission
to change the no-progress threshold. [Run 53037208481](https://github.com/r0w4n/central-integration/actions/runs/53037208481)
failed after 15 tool calls and 10 model calls, with 67/234 paths inspected,
178,391/300,000 bytes, 84,284 provider input and 919 output tokens and
$0.009777 reserved. Its log showed only the final no-progress error: the
last three calls lacked new information, but whether they were repeated
requests, empty results or already-seen outputs is unknowable from that run.
The fresh [run 53039221531](https://github.com/r0w4n/central-integration/actions/runs/53039221531)
supplied that trace: calls 1–4 were new-information searches; call 5 was
an empty search; call 6 a new-information read; calls 7–9 were consecutive
empty searches with no new repository bytes, reaching stalled counts 1, 2
and 3. It inspected 43/234 paths, read 121,983 bytes, used 9 tool and 4 model
calls, reported 10,599 input/556 output tokens and $0.001472 reserved.
No identical-repeat or already-seen categories occurred. Since the trace
intentionally omits queries and paths, the cause of each empty match is
unknown; the measured sequence supports adding empty-search steering rather
than relaxing a bound. A fresh hosted canary must verify the effect.

The model-call ceiling first rose from 7 to 12. The pinned 234-path Pallets
Click calibration
[run 53031330997](https://github.com/r0w4n/central-integration/actions/runs/53031330997)
stopped before its eighth provider call at the former ceiling of 7, after
52 inspected files, 151,665 of 300,000 read bytes, 10 tool calls,
35,771 reported input tokens and 520 reported output tokens. Those measurements
showed that the call limit, rather than read, tool, output or expenditure
limits, was the first barrier for the model's incremental exploration. The
intermediate ceiling of 12 allowed five more bounded calls.

The fresh pinned Click [run 53032281554](https://github.com/r0w4n/central-integration/actions/runs/53032281554)
reached 57/234 paths, 15 tool calls and all 12 model calls before exhausting
300,000 repository bytes. It reported 67,750 input and 840 output tokens,
with $0.034526 reserved. Earlier byte-cap runs ended anywhere from one to
twelve calls without a completed proposal, so those observations cannot
justify a credible bytes-to-completion estimate or a new numerical cap.
Caching previously scanned prefixes and steering filename-first exploration
are targeted at repeated broad scans without changing the byte, call, output,
cost, no-progress or time limits at that stage.

The fresh [run 53034505452](https://github.com/r0w4n/central-integration/actions/runs/53034505452)
reached 68/234 paths and 184,825/300,000 repository bytes before its 17th
tool request was rejected at the former 16-call ceiling. It had already used
11 of 12 model calls; provider usage was 89,071 input and 1,015 output tokens,
with $0.044041 reserved against the $0.065 ceiling. Raise tool calls from
16 to **24** to permit eight more bounded exploration requests. Raise model
calls from 12 to **16**, too: only one call remained to receive additional
tool results and produce a final proposal, so a tool-only increase would not
provide enough headroom for the observed incremental exploration. These
values are bounded calibration headroom, not a demonstrated
bytes-to-completion estimate or a quality claim. The 25th tool call and 17th
model call fail closed before the corresponding operation/transport. Repository
bytes, aggregate input/output, cost, wall time, no-progress, repeat handling,
and every other limit remain unchanged. A fresh hosted calibration must
establish whether the model can complete within these bounds.

[Run 53035994954](https://github.com/r0w4n/central-integration/actions/runs/53035994954)
inspected 69/234 paths, read 179,761/300,000 repository bytes and used 18/24
tool calls. Its 16th attempted model call was rejected before transport by the
unchanged 420,000-unit aggregate input bound; completed calls reported 90,485
input and 1,167 output tokens and $0.053055 was reserved against $0.065.
The gap reflects repeated conservative serialization of conversation history,
not demonstrated need for a larger input or cost cap. Settle completed calls'
input reservations to verified provider usage, exactly as with output; before
each request reserve its *full* serialized size plus framing again and check
the same aggregate input and estimated-cost ceilings. Incomplete or
unverifiable calls keep their full reservation. No numerical ceiling, provider
rate, checkout budget, model/tool-call count, or no-progress rule changes.
Fresh hosted quality evidence remains required.

The [self-dispatched Click run 53107497311](https://github.com/r0w4n/central-integration/actions/runs/53107497311)
verified a fresh owner-authored, unlabelled native-Todo fixture, but calibration
stopped before its seventeenth model request at the former 16-call bound.
The last completed response still asked for a read: no proposal was observed,
so completion on one more call is unproven. Its 21 tools included 16 searches
and five reads, with no repeat or three-stall loop. It inspected 69/234 paths,
read 189,371/300,000 bytes, reported 162,310 input and 1,272 output tokens,
and reserved $0.018554 of $0.065. Search is filename-first with up to ten hits
or bounded excerpts; the first 60 alphabetically sorted paths in the initial
prompt are not a relevant-file map. Many later searches added no repository
bytes, but the safe trace omits their queries, so it cannot prove why the
model kept searching. The fixture requests two staged help-formatting slices,
direct formatter tests and CLI tests, not whole-repository comprehension.

To ensure a final answer rather than simply raise a browsing allowance, the
model-call ceiling moves **16 → 20** with a two-call synthesis reserve. At most
18 calls may use tools; the next call has tools disabled and must return a
proposal or clarification, with one final call left for the existing single
schema correction. Further tool requests fail closed. This leaves tool calls
at 24, repository reads at 300,000 bytes, aggregate input/output, estimated
cost, wall/inactivity, repeat and no-progress limits unchanged. The hosted
quality gate now requires both the pinned direct formatter unit-test path and
the CLI-help test path, with the latter owned by the dependent integration
slice, in addition to its existing structure/validation checks. This rejects
some shallow plans but cannot certify semantic completeness; inspect produced
content and do not claim acceptance without a passing fresh hosted canary.

The five unchanged-pin Click calibrations on [planner PR #3](https://github.com/r0w4n/issue-planner/pull/3#issuecomment-8278381654)
passed 0/5 (two malformed/ambiguous JSON outputs, one no-progress hold, one
invalid tool path, one incomplete provider response). The subsequent isolated
Rudiment swing epic [confirmation run 53125995891](https://github.com/r0w4n/Rudiment/actions/runs/53125995891)
failed closed with malformed/ambiguous JSON after 24/24 tool and 19/20 model
calls: 77/629 paths, 285,000/300,000 bytes, 255,651 reported input and
6,408 output tokens, $0.031647 reserved. No proposal or sub-issues were
published. This supports output reliability work, not a numerical cap raise.

The model now receives an explicit [proposal JSON Schema](issue_planner/proposal_schema.py).
Savant's Responses API supports `text.format=json_object`, used for tool-free
synthesis and repair. Strict provider `json_schema` is not relied on because
coverage keys include runtime owner aliases and derived criteria; the
provider's strict subset does not promise dynamic `patternProperties`. The
local schema checker reports a deterministic field path and category, and
the existing contract and independent publisher still validate all references,
scope and policy. Malformed JSON, multiple output segments, structural or
contract failures trigger at most the **existing one correction**: include
the precise local validation error and bounded invalid draft when available,
reuse already inspected evidence, disable tools, and fail closed if the next
answer is invalid or no model call remains. Only fixed categories and
sanitised schema paths are logged, never model text, queries or repository
content. The same 20 model calls, 24 tools, byte/token/cost/time ceilings,
no-progress limit and one attempt per unchanged request remain in force.
The fresh [Rudiment swing confirmation run 53131046499](https://github.com/r0w4n/Rudiment/actions/runs/53131046499)
on pinned planner `284d9d1` passed after one contract correction and published
a [generation-1 split manifest](https://github.com/r0w4n/Rudiment/issues/860#issuecomment-8279957578)
with four unlabelled sub-issues. It inspected 63/629 paths and 245,384/300,000
repository bytes in 23/24 tools and 19/20 model calls, with 279,029 reported
input and 6,438 output tokens; $0.034235 was reserved. The proposal covers
the domain transform, scorer/playhead, metronome and practice UI, but does not
independently assign or test audible playback offsets at metadata defaults;
its new exercise variants also omit the structured exercise-authoring profile.
This verifies hosted publication on a repository-scale fixture, **not** the
separate pinned Click calibration gate or semantic completeness of the plan.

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

For direct GitHub validation, run `validate-issue OWNER/REPO NUMBER` with a
read-capable `GH_TOKEN` and explicitly configured `--owner-id`, `--todo-id`,
`--app-id`, `--installation-id` and `--app-slug`. Supply publisher identities
from your trusted installation configuration. This command does not need a
planner App private key or model secret and cannot publish.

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

## Publication and recovery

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
The live adapter verifies the chain against a pinned App-authored cursor.
Before each new journal event the App advances the cursor to that event's
digest. A missing cursor or mismatched head holds publication and validation;
an older suffix cannot become current by deletion. The cursor occupies the
parent's pinned comment slot, so a pre-existing human pin is held for
reconciliation. An interrupted cursor advance can leave a recoverable
diagnostic rather than a verifiable journal; this revision does not repair it
automatically.

Each child, dependency and manifest write has a preceding read-back-confirmed
intent. Recovery looks up what actually exists, including closed or detached
children and readable edits to identities. No write is repeated when its
outcome is uncertain. This also holds if the runner died immediately after
recording intent, before anyone can prove whether it contacted GitHub. Preserve
orphaned staged children for owner reconciliation; no cleanup adopts or deletes
them. Before publication the publisher verifies the native hierarchy and graph
and revalidates prerequisites after recording manifest intent. A change racing
the final write is checked again by the consumer validator.

Recovery uses recorded child and edge receipts instead of repeating completed
writes. It verifies known child claims in a single complete repository scan
and checks the final set again at publication, including edit history. The
same fresh snapshot that confirms a write intent also revalidates its
prerequisites before the mutation. Publication and recovery time limits stay
bounded; a timeout before the next intent leaves a checkpoint for `recover`.
An intent with an uncertain outcome still requires reconciliation.

In the [Rudiment #880 run](https://github.com/r0w4n/Rudiment/actions/runs/53187243469),
publication timed out after five child receipts and three dependency receipts,
before manifest intent. The five-child deterministic comparison used 38 live
snapshot reads and 12 repository identity scans, down from 48 and 20,
respectively. A read-only replay of the real #880 stage completed recovery
against a simulated publisher, reusing the five children and issuing no writes
on a second recovery. Hosted publication of the corrected manifest still needs
verification.

### Correct a staged split before publication

The owner may add dependencies between existing slices and add acceptance
criteria requiring specified validation evidence. This is only available while
the generation is current, every child creation has a durable receipt, and no
manifest write has been attempted. The owner posts one fresh, unedited comment
with `/planner repair-stage <generation>` on the first line and a JSON object
on the remaining lines:

```json
{
  "proposal": "<digest of the original staged proposal object>",
  "dependencies": {
    "dependent-slice": {"prerequisite-slice": "Why completion is required first"}
  },
  "validation": {
    "prerequisite-slice": {
      "criterion": "Verify the integrated outcome through real practice.",
      "evidence": "Record the result before completing the prerequisite slice."
    }
  }
}
```

Use the stage's slice keys and the SHA-256 canonical JSON digest of its
`proposal` field (see [Manifest v1](#manifest-v1)). Either map may be empty, but
at least one addition is required. Dispatch `recover` while the parent remains
in Todo. The planner journals the correction with the owner's comment ID and
then applies any missing native edges. It keeps the original staging record,
child identities, and issue bodies intact. Added validation is assigned to the
named slice in the manifest; a consumer must require that evidence before
marking the prerequisite complete. Recovery reuses a journalled correction
without more model calls, and does not change labels or admission.

The GitHub adapter's API ceilings are defined in
[`github.py`](issue_planner/github.py); oversized, partial or unprovable
reads stop the workflow with a diagnostic. The workflow preflight has an
internal wall-clock limit defined in [`runner.py`](issue_planner/runner.py).

The model-free hosted publication run recovered a child that GitHub accepted
before it became visible to the first read, then published an
[App-authored manifest](https://github.com/r0w4n/central-integration/issues/121#issuecomment-8251209877).
An independent GitHub validator reported Alpha ready and Beta blocked on
the native edge. In the [cancelled Actions run](https://github.com/r0w4n/central-integration/actions/runs/52946885083),
one child was created and the validator authorised zero work. Explicit
[recovery](https://github.com/r0w4n/central-integration/actions/runs/52947285252)
reused that child and published the [complete generation](https://github.com/r0w4n/central-integration/issues/120#issuecomment-8251312413).
The [negative hosted assertions](https://github.com/r0w4n/central-integration/issues/121#issuecomment-8251645452)
covered a changed child contract, a missing native dependency, and a copied
manifest posted by an unauthorised publisher.

The [real-model analysis on central-integration](https://github.com/r0w4n/central-integration/actions/runs/52949572794/job/163935860008)
inspected 17 tracked files and 65,550 repository bytes in six tool calls and
three streamed model calls. The provider reported 7,275 input tokens and 3,977
output tokens; the conservative reservation for those requests was $0.014012.
The [validated staging record](https://github.com/r0w4n/central-integration/issues/132#issuecomment-8251676626)
sequences the parser, batch classification, and integration verification.
Both implementation slices include their own tests. The completed run produced
the [App-authored manifest](https://github.com/r0w4n/central-integration/issues/132#issuecomment-8251788430);
the independent validator found three authorised children with no labels and
held the dependent slices behind their native blockers.

The fresh [real-model publication run](https://github.com/r0w4n/central-integration/actions/runs/53025306813)
also completed against the small arithmetic checkout: 3 inspected paths,
5,509 repository bytes, 3 tool calls, 2 model calls, 4,017 input and 2,285
output tokens, with $0.008923 conservatively reserved. The
[App-authored manifest](https://github.com/r0w4n/central-integration/issues/140#issuecomment-8263611025)
independently validated three authorised, unlabelled children; only the
unblocked first slice was ready.

The pinned 234-path Pallets Click calibration remains **unverified**, although
the separate 629-path Rudiment swing canary above published a plan. On Click,
[run 53028925863](https://github.com/r0w4n/central-integration/actions/runs/53028925863)
reached 65 inspected files, 285,000 bytes and six model calls, but stopped at
the aggregate output reservation despite only 569 reported output tokens.
The completed-call accounting fix above leaves numeric limits unchanged.
The fresh [run 53030090325](https://github.com/r0w4n/central-integration/actions/runs/53030090325)
passed that earlier bound, then stopped on an identical repeated exploration
request after 65 files, 248,213 bytes, 10 tool calls, six model calls,
47,653 input and 534 output tokens. That run terminated on the first
identical exploration request; the quality gate was not reached. Subsequent
code returns cached results with repeat guidance under the same tool-call
and no-progress bounds. The subsequent five unchanged-pin Click runs also
passed 0/5, as documented above. This Click-specific quality gate remains
release-blocking under issue #1: successful publication on Rudiment and
smaller checkouts does not replace it.

## Development

```sh
python3 -m unittest discover -s tests -v
```
