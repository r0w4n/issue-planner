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

## Local agent lifecycle

Local agents only. A request to modify project files authorises this lifecycle without separate routine approval; read-only analysis, planning and review-only requests grant no implementation authority. Explicit user restrictions and actual tool permissions take precedence.

1. **Isolate.** You are already in the working directory. Fetch `origin/main`, then create a dedicated worktree on a new descriptive branch (`feat/<slug>`, `fix/<slug>`, `chore/<slug>`) from `origin/main`. Work only in that worktree. Leave other agents' branches, worktrees and uncommitted work untouched. Grouped work is one branch and one PR with a commit per issue where practical; never stacked PRs or merges.
2. **Implement and validate.** Run the repo checks after meaningful changes. Every bug fix needs a regression test that fails before and passes after, including runner-level tests where the behaviour lives in a workflow exit path. Testing levels and canary evidence requirements are defined in issue #1; link canary evidence in the PR. Diagnose and fix task-related failures autonomously; never claim a failed or unrun check passed.
3. **Self-review gate.** Before every push, run your own code-review function on the final outgoing diff against the linked issue and its acceptance criteria. Fix every confirmed finding, rerun affected checks, and repeat until clean. Know your gate: once the PR is open, Savant 1.5 peer-reviews it as a required check. Do not push code you know would fail that review. Self-review does not replace independent peer review.
4. **Publish.** Push only your own branch to origin (`git push -u origin HEAD:refs/heads/<branch>` after verifying HEAD and branch name) and open one PR against `main` linking the issue, with check results in the PR body. Never push to `main`, never force-push, never bypass hooks or protections. A PR that fully completes an issue carries a closing keyword per issue (`Fixes #<n>`); partial work uses a non-closing reference.
5. **Watch and iterate.** Opening the PR is not the end of the job. Wait for the Savant 1.5 peer-review check and required CI on the exact head. If peer review raises blocking threads, fix them on the same branch, push, and wait for re-review; repeat until the verdict is clean and every thread is resolved. Never resolve a thread you have not positively fixed, and never resolve human threads. If CI fails, diagnose, fix, push and re-check with bounded attempts; report honestly if a failure is not yours.
6. **Land.** When peer review is clean on the exact head, required CI is green and no threads remain unresolved, the gate arms native auto-merge; confirm the PR merged and the linked issue closed via its closing keyword. Protected `.github/` and trust-boundary changes are never yours to merge: stop and report to the owner with PR title and link.
7. **Clean up and report.** After merge is confirmed, delete the worktree and the merged local branch safely; leave no stray branches, worktrees or uncommitted changes. Report summary, files changed, checks actually run including failures, branch, PR title and link, and state explicitly that `main` was not pushed directly. Report honestly what you could not verify; distinguish merged from visibly working.
