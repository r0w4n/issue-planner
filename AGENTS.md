# issue-planner agent instructions

Local agents only. No central/workflow agent ever works in this repository.

## What this repo is

A reusable GitHub workflow plus a bounded planning agent that decomposes a ready issue into deliverable native sub-issues with native dependencies, or stamps it no-split, or asks for clarification. It is standalone by design: it owns planning state (validity and publication of planning contracts) and is deliberately ignorant of admission, WIP and delivery state. Do not add delivery knowledge, opt-in behaviour switches, or consumer-specific logic here.

Issue #1 is the authoritative spec and the single source of truth for the contract. The README is the consumer contract, including consumer obligations. This file does not restate the spec; if anything here appears to conflict with issue #1, the issue wins and this file should be corrected. Behaviour changes update issue #1 and the README together.

## Invariants

- Never claim a planner guarantee over delivery behaviour the planner cannot observe or enforce; consumers enforce plan validity.
- Fail closed. Where safety and progress conflict (ambiguous writes, unproven readiness, invalid state), choose safety and surface a legible diagnostic.
- Bounded everything: model exploration, retries and expenditure have finite documented limits that reconciliation cannot reset.
- Native GitHub first: native sub-issues, native dependencies, GitHub-maintained Actions before custom code, no third-party Marketplace Actions.

## Local lifecycle

You are already in the working directory. Create a git worktree on a new branch from `main`; pull first. Work only in that worktree. One branch, commits per step; grouped work is a single branch, never individual PRs, never stacked PRs or merges.

Run the repo test suite after meaningful changes. Every bug fix needs a regression test that fails before and passes after, including runner-level tests: a unit pass that never exercises the workflow exit path is not evidence. Testing levels and canary evidence requirements are defined in issue #1; link canary evidence in the PR.

Run your own code-review function on the diff before pushing. Do not merely highlight the issues it finds: fix them, then re-run the review, and repeat until clean. Know your gate: once the PR is open, Savant 1.5 peer-reviews it as a required check against the linked issue. Do not push code that will not pass that review. Automatically watch the peer review, address comments, and rinse-repeat until the issue is closed.

When local review passes and tests are green, push to origin and open one PR against `main` linking the issue, with check results in the PR body. Never push to `main`, never force-push, never bypass hooks or protections.

## Merge authority (standing)

Implementing agents may merge their own ordinary PRs once peer review on the exact current head says mergeable, required CI is green on that head, and no unresolved threads remain. A reviewer agent may merge or arm auto-merge on PRs it reviewed to completion on the exact head, never its own work. Protected `.github/` and trust-boundary changes always come to the owner. Report each merge with PR title and link.

## Cleanup and report

Once the PR is open and the branch pushed, delete the worktree; leave no stray branches, worktrees or uncommitted changes. Report summary, files changed, checks actually run including failures, branch, PR URL, and state explicitly that `main` was not pushed directly. Report honestly what you could not verify; distinguish merged from visibly working on the canary.

Every PR that fully completes an issue must carry a closing keyword in its body — Fixes #<n> (or Closes/Resolves) — so GitHub auto-closes the issue on merge. A PR completing several issues lists a keyword per issue. Partial or preparatory work uses a non-closing reference instead, so the issue stays open until its acceptance criteria are met. Linking without a keyword leaves implemented issues open.
