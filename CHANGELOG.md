# Changelog

All notable changes to Second Source. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Before 1.0, a minor version may change behaviour;
the GitHub Action is used through the moving major tag (`@v0`), which `second-source init`
writes for you.

## [Unreleased]

Upgrading: since 2 December 2026 GitHub blocks `pull_request_target` by default in public
repositories that have no Actions event policy. Change `pull_request_target:` to `pull_request:` in
`.github/workflows/second-source.yml` and add the fork condition to the job's `if:`, or run
`second-source init --force` (it keeps nothing you changed by hand). Until then the Action
still runs when CI finishes and daily.

### Added
- `second-source audit owner/repo`: checks a repository's recent agent pull requests (by
  default those updated in the last 30 days, at most 20) and summarises the verdicts and the
  reasons claims could not be checked. `--json` prints every report.
- CI steps: when no CI job matches a "tests pass", "build succeeds" or "lint passes" claim by
  name, the steps of the commit's GitHub Actions jobs are read (one request per workflow run,
  at most 6 per pull request), so a job named `verify` that runs "Run npm test" counts. Steps
  that set up, install, cache, upload or clean up never count. Steps can only verify
  (`ALL_MATCHING_CI_STEPS_PASSED`); a failed step gives unverifiable (`CI_STEP_FAILED`),
  never contradicted. Claims with a job matching by name are judged as before.
- `bench summarize` reports why PRs could not be checked, per claim type and reason.

### Changed
- Claim reading, from a hand audit of all 181 verified claims in run 3: struck-through text
  (`~~…~~`) is withdrawn; instructions under a checklist heading ("Update the CHANGELOG") are
  not claims; "a test passed one" (an argument) and "passed 62 tests covering …" (a run) are no
  longer tests-pass and tests-added claims; "change" and "new" no longer make a sentence that
  names a docs file into a docs claim.
- A docs claim that names files is verified only when one of them changed
  (`NAMED_DOC_NOT_CHANGED` otherwise). Data files (JSON, YAML, CSV…) and prompt files
  (`prompts/`) are not documentation, even under `docs/`.
- `init` writes a workflow on `pull_request` instead of `pull_request_target`. A fork's pull
  request is checked when its CI finishes: a CI run on a fork's branch now finds its pull
  request by branch and commit.
- The record comment is one line, with the details folded, when there is nothing to flag:
  claims verified or still pending, no caution, no dispute.
- A CI job that passed and then failed on the same commit is flaky: the claim is unverifiable
  (`CI_JOB_FLAKY`), not contradicted. Every attempt of a job is now read, not only the latest.
- Failures in only some variants of a matrix job whose other variants passed make the claim
  unverifiable (`CI_FAILED_SOME_VARIANTS`); a job failing in every variant still contradicts.
- A CI job that failed while setting up (checkout, toolchain, installing dependencies) never
  ran its checks: the claim is unverifiable (`CI_FAILED_IN_SETUP`), not contradicted. The steps
  of up to 6 failed GitHub Actions jobs per PR are read, one API request each.
- CI held for a maintainer's approval is reported as such (`CI_AWAITING_APPROVAL`), not as "no
  CI ran".
- `bench discover` orders search results by creation time; the default order put open PRs
  first.

## [0.6.0] - 2026-11-29

Upgrading: workflows on `@v0` get this release on their next run. Agent pull requests with a
settled claim then get the record comment (new comments only on PRs open or closed in the last
7 days, at most 20 a run); set `comment: false` to keep the old behaviour. Workflows pinned to
a commit SHA keep 0.5.1 until the pin is changed.

### Added
- The record comment: one comment per agent PR, edited in place, keeps the verdicts and a
  compact copy of their evidence after GitHub deletes the check run (at most 90 days on public
  repositories). Uses the existing `issues: write`; switch off with `comment: false`.
- `test-jobs`, `build-jobs` and `lint-jobs` Action inputs: declare CI jobs whose names do not
  say "test", "build" or "lint" (shell wildcards, at most 20 patterns). A pattern also
  covers a matrix job: `check` matches "check (3.12)".
- A new unverifiable reason, "no CI job matched this claim, and another CI job failed"; the
  row names the failed jobs. Never a contradiction.
- `second-source bench discover`: samples fresh public agent PRs from GitHub search for
  benchmark run 3, so they are checked while GitHub still has their CI runs.
- `second-source check` prints "Evidence at a glance", and its JSON has
  `evidence_at_a_glance`, as the Action's check did.

### Changed
- Instructions and requirements are not claims: "Ensure all tests pass before merging",
  "Expected: all tests pass", "Tests must pass".
- Identical claims are shown once, with how often they were made; the check title counts every
  claim shown, as the table does.
- CI job names are shown as code: a fork controls them.
- A commit status of `error` (CI could not run) no longer counts as a failed job.
- `coding.ci_result` 2.0.0: re-scored benchmark runs do not compare it with 1.x verdicts.

- The documentation was rewritten: a README with a logo, a quickstart, references for the
  Action and the CLI, how it works, accuracy, the security model, troubleshooting and an FAQ.

### Fixed
- A check run only on the files the change touched ("lint passed on the touched files") is a
  claim about part of the checks: a CI failure makes it unverifiable, not contradicted.
- `second-source init` no longer lists a workflow that runs only on tag pushes as CI.
- Long runs of Unicode spaces no longer make claim extraction slow.

## [0.5.1] - 2026-11-27

### Changed
- The Action is listed on the GitHub Marketplace as "Second Source Claim Check": Marketplace
  names must be unique, and a GitHub account named second-source exists. Workflows, `@v0`
  and the "Second Source" check run are unchanged.

## [0.5.0] - 2026-11-26

The first public release: a beta. Interfaces may change before 1.0.

### Added
- Engine: claims → evidence → YAML + CEL checks → verdicts (VERIFIED, CONTRADICTED, PENDING,
  UNVERIFIABLE), with reasons and an input hash per check. No AI model decides a verdict.
- Coding pack: "tests pass", "build succeeds", "lint passes", "tests added", "docs updated",
  "fixes #N" (closed, and stayed closed), "deployed", and "the merge holds" (not reverted).
- Integrity guards: a verified claim is withdrawn when the PR skips tests, weakens its test
  command or lowers a coverage gate; cautions for CI-config changes, removed tests and lint
  suppressions. Guards never contradict.
- CLI: `second-source check <PR URL>`, `second-source init`, and `second-source bench`
  (sample, run, summarize, facts, rescore) for the Agent Claim Truth benchmark.
- GitHub Action: one check run per PR, updated as CI finishes; daily durability sweep;
  `/second-source recheck` and `/second-source dispute` commands. Advice by default: never
  fails a check unless `fail-on-contradiction` is set.
- Benchmark run 2 findings (docs/benchmark.md, "Run 2 findings").

- Every check ends with "Evidence at a glance" (CI on the head commit, what the change touched,
  merge and revert state), also on PRs that make no claims; reasons are shown in words.
- `ignore-claims` input to switch off claim types a repository finds noisy.

### Fixed (from the pre-launch review)
- A claim no longer shows "Waiting for CI" for hours when the commit's CI finished without a
  matching job, or has no CI at all; it does wait while GitHub Actions workflows on the commit
  are queued, waiting on `needs:` jobs or held for approval (Copilot and fork PRs).
- An older report no longer replaces a newer check run when runs on one PR overlap; CI
  re-checks share the PR's concurrency group, comment commands are never dropped from the
  queue, and one wait budget covers a whole run, within the job's timeout.
- The daily sweep keeps API requests for PR events, starts at a different PR each day, and
  stops at the rate limit instead of failing; a report cut short by the rate limit is never
  published.
- `second-source init` writes the Action tag that matches its own version (`@v0`).

### Fixed (from live testing on a sandbox repository)
- A CI job GitHub reports with a conclusion but a stale `in_progress` status counts as finished.
- A check is grey, titled "(a CI job failed)", when CI failed behind a claim that is only
  unverifiable ("tests pass locally", a partial run, a failure on one of two commits).
- Watched claims say what is watched: "issue closed; watching for a reopen", "not reverted so
  far; watching for a revert".
- The daily sweep finds agent PRs known only from a commit trailer.

- "Fixes #N" is never contradicted in the minutes before GitHub closes the issue after the
  merge (the durability check lacked the close tolerance).

### Security (independent security review before release)
- The Action installs only its hash-locked dependencies and runs from source; it no longer
  builds itself, which fetched an unpinned build backend while the write token was present.
- PR text can no longer stall a run (linear-time cleaning, bounded patterns, a 20,000-character
  read per text), crash it (bounded numbers, a per-PR catch-all), or spend the repository's API
  quota (at most 20 issue references, 8 CI commits and 4 deploy commits per PR; beyond that the
  claims are unverifiable).
- PR text is shown inert: quotes are code spans in the check table, control characters are
  stripped in terminal output, and the dispute reply never repeats the commenter's words and is
  posted once per PR. The report link is no longer prefilled with a possibly private PR.
- Only a check run created by GitHub Actions is updated, and a future report time is ignored, so
  a look-alike check cannot freeze the real one.
- The CLI cache never stores diff patches, and its files are owner-only. Caches written by
  earlier versions may hold patches: delete `~/.cache/second-source` to remove them.
- The token is never sent to a pagination link off the API host; the job summary stays under
  GitHub's 1 MiB limit.
- The Action pins `astral-sh/setup-uv` to a commit and uv to an exact version whose checksum
  that release bundles, and keeps setup-uv's dependency cache off (it can be poisoned on
  `pull_request_target` and `workflow_run`).
