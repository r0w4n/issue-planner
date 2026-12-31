# issue-planner agent instructions

Local agents only. No central/workflow agent ever works in this repository: it is the standalone issue planner, deliberately ignorant of admission, WIP and delivery state. Do not add delivery knowledge, opt-in switches, or consumer-specific logic here.

## What this repo is

A reusable GitHub workflow plus a bounded planning agent that decomposes a ready issue into deliverable native sub-issues with native dependencies, or stamps it no-split, or asks for clarification. Issue #1 is the authoritative spec; the README is the consumer contract. Behaviour changes must update both if the contract moves.

## Hard contract (do not weaken)

- Planning happens at readiness (owner moves issue Backlog -> Todo), against the current codebase, never at filing time. The parent is a container and is never itself admitted for implementation once split.
- Three outcomes only: `no_split`, `split`, `needs_clarification`. Infrastructure/provider failures are separate from clarification and fail closed: parent untouched, reason in job log and on the issue, never silent.
- Staged publication: children are created harmless (no admission labels), dependencies established, everything read back and verified, and the trusted plan manifest on the parent published last. Before the manifest, nothing is eligible. Retries reconcile existing children by stable identity; never blindly retry a create, never duplicate sub-issues.
- Slices: normally 2-5, hard maximum 8, one nesting level, no minimum size, no recursive automatic planning. Each slice independently deliverable without breaking the codebase; application enhanced slice by slice; feature-flag hiding permitted but not ideal. Every parent acceptance criterion has exactly one accountable verification owner; multiple contributing slices allowed. Identify overlapping change areas and sequence where collision risk is significant.
- Native sub-issues and native blocked-by dependencies only; never the `[#123]` title convention. Same-repository dependencies for v1; no cycles or self-dependencies.
- Bounded exploration: maximum model calls, tool calls, cumulative bytes, input/output/wall-clock/cost budgets, repeated-read detection, no-progress termination. Streaming provider responses from day one; real-repository limits, not toy ones. Analysis job read-only with model credentials; publication job narrow issue-write, no model credentials, no repository or model-generated code execution. No arbitrary shell for the planning model. Schema-validate the full proposal deterministically before any write; model output never controls labels, priority, authorisation or workflow execution.
- Events created with `GITHUB_TOKEN` do not trigger further workflows. Publication that must wake downstream automation uses a GitHub App token; caller passes model and secrets explicitly, no defaults, no fallback, no `secrets: inherit`. Thin caller only; no opt-in switches — once installed it is functional or it is not.
- Idempotent reruns: identical trigger after a completed plan reuses it with zero inference; interrupted publication resumes; parent edited during inference discards the stale result.
- Generated PRs close their own child issue, never the parent. Parent completion requires every child completed plus its completion evidence; child completion alone is not feature completion.

## Local lifecycle

You are already in the working directory. Create a git worktree on a new branch from `main`; pull first. Work only in that worktree. One branch, commits per step; grouped work is a single branch, never individual PRs, never stacked PRs or merges.

Run the repo test suite after meaningful changes. Every bug fix needs a regression test that fails before and passes after, including runner-level tests: a unit pass that never exercises the workflow exit path is not evidence. Canary evidence on central-integration is the acceptance test for contract changes; link it in the PR. Fault-injection between every GitHub write is release-blocking coverage, not polish.

Run your own code-review function on the diff before pushing. Do not merely highlight the issues it finds: fix them, then re-run the review, and repeat until clean. Know your gate: once the PR is open, Savant 1.5 peer-reviews it as a required check against the linked issue. Do not push code that will not pass that review. Automatically watch the peer review, address comments, and rinse-repeat until the issue is closed.

When local review passes and tests are green, push to origin and open one PR against `main` linking the issue, with check results in the PR body. Never push to `main`, never force-push, never bypass hooks or protections.

## Merge authority (standing)

Implementing agents may merge their own ordinary PRs once peer review on the exact current head says mergeable, required CI is green on that head, and no unresolved threads remain. A reviewer agent may merge or arm auto-merge on PRs it reviewed to completion on the exact head, never its own work. Protected `.github/` and trust-boundary changes always come to the owner. Report each merge with PR title and link.

## Cleanup and report

Once the PR is open and the branch pushed, delete the worktree; leave no stray branches, worktrees or uncommitted changes. Report summary, files changed, checks actually run including failures, branch, PR URL, and state explicitly that `main` was not pushed directly. Report honestly what you could not verify; distinguish merged from visibly working on the canary.

Every PR that fully completes an issue must carry a closing keyword in its body — Fixes #<n> (or Closes/Resolves) — so GitHub auto-closes the issue on merge. A PR completing several issues lists a keyword per issue. Partial or preparatory work uses a non-closing reference instead, so the issue stays open until its acceptance criteria are met. Linking without a keyword leaves implemented issues open.
