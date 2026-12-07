# Working on Second Source (for AI coding agents)

Read CONTRIBUTING.md and docs/ARCHITECTURE.md first; this file only adds what an agent needs.

## Commands

- Set up: `uv sync`, then `git config core.hooksPath .githooks` (the pre-commit gate).
- All checks: `scripts/check.sh` (ruff lint, ruff format check, full test suite).
- One test file: `uv run pytest -q tests/packs/coding/test_extract.py`.
- Golden set (dev split only): `uv run second-source bench golden tests/packs/coding/golden/real/cases.jsonl --split dev`.

## Rules

- The cardinal rule: missing, stale or ambiguous evidence gives UNVERIFIABLE, never
  CONTRADICTED. No model decides a verdict.
- One item at a time: state the check that will prove it before writing the code, keep the
  change small, and commit it on its own.
- Report evidence, not "done": the command you ran and its result, and what you did not check.
- Never weaken, skip or delete a test, or lower a golden-set floor, to make a change pass. Say
  so in the commit message whenever a test changes.
- An extraction change is measured on the whole golden set and, when a benchmark exists, by a
  full re-run compared in both directions (claims gained and claims lost).
- Never tune on the golden test split.
- Never commit anything under `private/`; the pre-commit hook refuses it.
- Never commit, push or print tokens.
