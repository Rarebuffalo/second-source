# Compared with other tools

Several tools check what AI coding agents did, from different angles. This page says what each
one does, from its own documentation, and where it overlaps with Second Source or complements
it. It was checked against each project's README or product page on 5 December 2026; "not
described" means the project's own documentation does not say. If
something here is wrong or out of date, please [open an issue](https://github.com/Rarebuffalo/second-source/issues).

## In one sentence

Second Source reads the claims an agent wrote in its pull request ("all tests pass", "fixes
#12", "added tests"), checks each one against GitHub's own records with fixed rules, says
"unverifiable" rather than "false" when the evidence is missing or ambiguous, and keeps the
verdicts and their evidence in a PR comment after GitHub deletes its CI runs. It never runs your
code and no model decides a verdict.

## The closest tools: checking PR claims against CI

| | Second Source | [COGEXT false-done-check](https://github.com/yaminbinyoosuf/false-done-check) | [testreceipt](https://github.com/amos689/testreceipt) | [agentproof](https://github.com/cig13zs/agentproof) |
|---|---|---|---|---|
| What it reads | The PR body, title, commit messages and comments | The PR description and recent bot comments | Agent PRs' test claims | Signed receipts the agent run produced, then the PR's claims |
| Claims checked | Tests pass, build, lint, tests added, docs updated, fixes an issue, deployed, the merge holds | Tests pass, CI green, build succeeds | Tests pass (whole suite or part of it) | Commands, tests and diffs recorded in a receipt |
| Evidence | GitHub check runs, statuses, workflow runs, changed files, issues, reverts, deployments | Check runs and statuses on the head commit | CI at the claim's commit | Its own receipts |
| When CI fails | Contradicted only when the claim covers the failing job on the claim's commit; unverifiable when the failure was flaky, in only some matrix variants, during setup, or the claim was local or partial | A mismatch comment | Separates whole-suite and partial claims | Not stated in its README |
| After the merge | Keeps watching for reverts and reopened issues | Not described | Not described | Not described |
| Keeps a record after GitHub deletes CI runs | Yes, in a PR comment | Not described | Not described | Its receipts |
| Published numbers | [Benchmark](benchmark.md), with its method and limits | "About 1 in 25" PRs claiming tests pass had a failing check, with linked cases | 0.3% (2 of 644) of 2026 agent PRs claiming tests pass had failing tests | None |
| Form | GitHub Action and CLI, open source (Apache-2.0) | GitHub Action, open source (MIT) | Study, Action and Claude Code hook, open source (MIT) | CLI and GitHub Action, open source (Apache-2.0) |

What we learned from running the same kind of check on about 900 fresh agent PRs: almost every
apparent false claim turned out, on inspection, to be a flaky job, a failure in only some matrix
variants, a job that failed while installing dependencies, or a claim about part of the tests.
A checker that calls these "false" reports CI noise as agent dishonesty. That is why Second
Source reads every attempt of a job, the matrix, and the step a job failed at before it
contradicts anything.

## Supervising the agent while it works

[Canny](https://github.com/qkal/Canny) hooks into Claude Code and Codex CLI, keeps a ledger of
what the agent did, and refuses a "done" when no check has passed since the last edit. Its rule,
"Facts go to code. Judgments go to Jev. Only facts can block.", is the same principle as Second
Source's: no model decides. It acts inside the agent's session, before the pull request;
Second Source acts on the pull request, with the records the platform keeps. They complement
each other.

## Testing the change itself

These tools run the software to find out whether it works. Second Source does not: it checks
whether what the agent *said* matches what CI and GitHub recorded.

- [CodeRabbit Verify](https://docs.coderabbit.ai/verify/pull-requests) writes test scenarios for
  a pull request's changes and runs them against its code in a sandbox, and reports in one PR
  comment. Its automatic runs skip pull requests opened by bots and public repositories on
  GitHub; it can be started by a comment.
- [Antithesis](https://antithesis.com/) and [Workers IO](https://www.ycombinator.com/companies/workers-io)
  run a whole system in a deterministic simulator, inject faults (network, disk, clock,
  scheduling), and reproduce every failure exactly.

If an agent claims "passes under simulation", the record of such a run is evidence Second
Source could check in the future.

## The same idea in customer support

[Pruvz](https://pruvz.ai/) treats an AI agent's report of a business action ("refund
completed") as a claim, reads the system of record (billing, CRM) within a verification window,
keeps unreadable or unfinished observations pending, and stores an evidence packet with the
policy in force. It is a closed, commercial product. Second Source's refunds pack, in
development, applies the same open engine and rules to Stripe refunds.

## Why not ask a model?

A model can read a pull request and say whether its claims sound right, and some tools do. Its
answer is an opinion that can change from one run to the next and cannot be checked later.
Second Source's verdicts come from fixed rules over recorded evidence: the same evidence always
gives the same verdict, and the evidence is kept with it.
