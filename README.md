<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.png">
  <img src="docs/assets/logo-light.png" width="340" alt="Second Source">
</picture>
<br/><br/>

[![PyPI](https://img.shields.io/pypi/v/second-source)](https://pypi.org/project/second-source/)
[![CI](https://github.com/Rarebuffalo/second-source/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Rarebuffalo/second-source/actions/workflows/ci.yml)
[![GitHub Marketplace](https://img.shields.io/badge/Marketplace-Second%20Source%20Claim%20Check-2ea44f?logo=github)](https://github.com/marketplace/actions/second-source-claim-check)
[![License](https://img.shields.io/github/license/Rarebuffalo/second-source)](LICENSE)

Second Source checks the claims that AI coding agents make in pull requests against GitHub's
own record. When an agent writes "all tests pass" or "Fixes #123", Second Source looks at the
CI jobs on that commit, the files the PR changed, the issue's state and the branch's history,
and reports which claims hold up. It is deterministic: rules decide every verdict, and no
language model reads the PR.

It runs as a GitHub Action on every agent pull request, or as a command-line tool on any public
PR. It supports Claude Code, Codex, Copilot, Cursor, Devin and Jules.

```text
$ uvx second-source check https://github.com/Rarebuffalo/second-source-sandbox/pull/9

Second Source · Rarebuffalo/second-source-sandbox#9 · https://github.com/Rarebuffalo/second-source-sandbox/pull/9
Agent: claude_code (detected by body_marker: Generated with [Claude Code])
Claims: 1 contradicted

✘ contradicted Tests pass
    said in body: "All tests pass."
    why: a matching CI job failed
    - coding.ci_result: 0 of 1 matching CI jobs passed

Evidence at a glance (from GitHub, whatever was claimed):
- CI on the head commit: 1 passed, 1 failed (test)
- Change: 2 file(s) changed; test files changed
- Not merged

GitHub API requests: 7
```

> [!NOTE]
> Second Source is in beta (0.6). Verdicts are advice by default and never block a merge.
> Interfaces may change before 1.0.

## Quickstart

Check a single pull request from the command line, with
[uv](https://docs.astral.sh/uv/) installed:

```bash
uvx second-source check https://github.com/OWNER/REPO/pull/123
```

To see what Second Source would say about a repository's recent agent pull requests:

```bash
uvx second-source audit OWNER/REPO
```

To check every agent pull request, add the Action to a repository. From the repository's root:

```bash
uvx second-source init
```

This writes `.github/workflows/second-source.yml`, with your CI workflows already listed so
verdicts update when CI finishes. Commit it, and the next agent pull request gets a
"Second Source" check. The [GitHub Action reference](docs/action.md) shows the workflow in full
and explains each input and permission.

## What it checks

| Claim | Checked against |
|---|---|
| Tests pass, build succeeds, lint passes | CI jobs on the commit the claim refers to |
| Tests added, docs updated | The files the pull request changed |
| Fixes an issue | The issue was closed by the merge, and stays closed for 30 days |
| Deployed | GitHub deployment records for the commit |
| The merge holds (every merged PR) | No revert of the merge within 30 days |

Each claim is verified, contradicted, pending or unverifiable. Every check also ends with the
evidence itself (CI on the head commit, what the change touched, merge and revert state), so it
is useful on pull requests that make no claims. See [Claims and verdicts](docs/claims.md).

## Properties

- **Missing evidence is never a contradiction.** A claim is contradicted only when GitHub's
  record clearly disagrees with it, for example when the test job failed on that commit. When
  evidence is missing, expired or ambiguous, the verdict is unverifiable.
- **Deterministic.** Claims are found with rules whose precision is measured on a labelled set
  of real agent pull requests, and checks are small YAML files with [CEL](https://cel.dev)
  expressions. The same evidence always gives the same verdict.
- **Checked while the evidence exists.** Since October 2026, GitHub deletes check runs, workflow
  runs and commit statuses after 90 days by default (at most 90 on public repositories, 400 on
  private ones; [GitHub changelog](https://github.blog/changelog/2026-10-01-actions-retention-now-covers-checks-runs-and-statuses/)),
  so a claim that is not checked when the pull request is made often cannot be checked later. The Action checks at that
  moment and keeps watching merged claims for reverts and reopened issues.
- **Hard to game.** A verification is withdrawn when the same pull request skips tests, weakens
  how CI runs them or lowers a coverage gate.
- **Never runs your code.** The Action never checks out or runs pull request code, treats all
  PR text as untrusted, and needs no secrets. See the
  [security model](docs/security-model.md).

## How it works

```text
pull request ─> detect agent ─> extract claims ─> fetch the evidence those claims need
             ─> run checks (YAML + CEL) ─> verdicts ─> check run, CLI report or JSON
```

The engine knows nothing about code: claims, evidence and checks are generic, and a coding pack
supplies the coding-specific rules. [How it works](docs/how-it-works.md) explains each step.

## Accuracy

Claim extraction is measured on 402 real agent pull requests from the
[AIDev](https://huggingface.co/datasets/hao-li/AIDev) dataset, half of them held out. On the
held-out half, precision is 1.00 for issue references and lint claims and 0.88 for "tests pass"
claims. In a benchmark of 1,175 merged agent pull requests, 2 of the 385 that could still be
checked had a claim that GitHub's record contradicts; most older "tests pass" claims could no
longer be checked because GitHub had deleted the CI runs. [Accuracy](docs/accuracy.md) covers
the method, its limits and the open data.

## Documentation

- New to Second Source: [Quickstart](docs/quickstart.md), then the [FAQ](docs/faq.md)
- Using the Action: [GitHub Action reference](docs/action.md) and
  [Troubleshooting](docs/troubleshooting.md)
- Using the CLI: [CLI reference](docs/cli.md)
- Reading results: [Claims and verdicts](docs/claims.md)
- Choosing a tool: [Compared with other tools](docs/compared.md)
- Security reviewers: [Security model](docs/security-model.md) and [SECURITY.md](SECURITY.md)
- Researchers: [Accuracy](docs/accuracy.md) and the [benchmark method](docs/benchmark.md)
- Contributors: [CONTRIBUTING.md](CONTRIBUTING.md) and the [architecture](docs/ARCHITECTURE.md)

The full index is in [docs/](docs/README.md); release notes are in [CHANGELOG.md](CHANGELOG.md).

## License

Second Source is licensed under [Apache-2.0](LICENSE). The golden set and the benchmark use the
AIDev dataset by Hao Li et al. ([hao-li/AIDev](https://huggingface.co/datasets/hao-li/AIDev)),
licensed CC-BY-4.0; the PR texts in the golden set remain under that licence (see
[NOTICE](NOTICE)).
