"""Helper functions the coding pack's checks can call from their expressions.

They classify CI job names (is this a test job?) and file paths (is this a test file?).
All of them are pure, case-insensitive and deliberately conservative: a name that does not
clearly match is *not* counted, so checks report UNVERIFIABLE instead of guessing.
"""

from __future__ import annotations

import re

from second_source.core.expr import FunctionRegistry, to_cel


def _words(*terms: str) -> re.Pattern[str]:
    """Match any term as a whole word inside a job name.

    Job names are free text such as "CI / pytest (3.12)" or "unit-tests", so a "word" boundary
    here is any character that is not a letter. This makes "test" match "unit-tests" but
    not "attestation".
    """
    alternatives = "|".join(terms)
    return re.compile(rf"(?<![a-z])(?:{alternatives})(?![a-z])")


# CI job names ---------------------------------------------------------------------------------

_TEST_JOB = _words(
    r"tests?",
    r"testing",
    r"pytest",
    r"unittest",
    r"jest",
    r"vitest",
    r"mocha",
    r"karma",
    r"cypress",
    r"playwright",
    r"specs?",
    r"rspec",
    r"junit",
    r"unit",
    r"integration",
    r"e2e",
    r"go test",
    r"cargo test",
    r"tox",
    r"nox",
)
_BUILD_JOB = _words(r"build", r"builds", r"compile", r"compilation", r"bundle", r"webpack")
_LINT_JOB = _words(
    r"lint",
    r"linter",
    r"linting",
    r"eslint",
    r"ruff",
    r"flake8",
    r"pylint",
    r"clippy",
    r"golangci(?:-lint)?",
    r"prettier",
    r"format",
    r"fmt",
    r"black",
    r"typecheck",
    r"type-check",
    r"mypy",
    r"tsc",
    r"stylelint",
    r"rubocop",
)


def is_test_check(name: str) -> bool:
    return bool(_TEST_JOB.search(name.lower()))


def is_build_check(name: str) -> bool:
    return bool(_BUILD_JOB.search(name.lower()))


def is_lint_check(name: str) -> bool:
    return bool(_LINT_JOB.search(name.lower()))


# File paths -----------------------------------------------------------------------------------

# Common test-file conventions across ecosystems. Matched against the full, lower-cased path.
_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|testing)/"  # test directories
    r"|(^|/)test_[^/]+\.py$"  # pytest: test_x.py
    r"|_test\.(py|go|exs?|dart)$"  # x_test.py, x_test.go, Elixir, Dart
    r"|\.(test|spec)\.[cm]?[jt]sx?$"  # x.test.ts, x.spec.jsx, x.test.mjs
    r"|(test|tests|spec)\.(java|kt|cs|scala|swift)$"  # FooTest.java, FooSpec.scala
    r"|_spec\.rb$"  # RSpec
    r"|(^|/)[^/]*[._-]tests?/"  # .NET Foo.Tests/, unit-tests/, integration_tests/
    r"|(^|/)(e2e|cypress)/"  # end-to-end suites
    # foo_unittest.cc, foo_test.rs, foo_tests.rs: source files only, not run_tests.yml or
    # requirements_test.txt
    r"|_(unit)?tests?\.(c|cc|cpp|cxx|h|hpp|rs|go|py|rb|php|java|kt|swift|m|mm|cs|scala|exs?|dart|"
    r"[cm]?[jt]sx?)$"
    r"|\.cy\.[cm]?[jt]sx?$"  # Cypress: x.cy.ts
    r"|\.slt$"  # sqllogictest files
    r"|(^|/)tests?\.rs$"  # Rust test modules: src/tests.rs, src/parser/test.rs
)
_DOC_PATH = re.compile(
    r"(^|/)(docs?|documentation)/"  # documentation directories
    r"|(^|/)(readme|changelog|contributing)(\.[a-z]+)?$"  # top-level project docs
    r"|\.(md|mdx|rst|adoc)$"  # documentation formats
    r"|(^|/)man/[^/]+\.(rd|[1-9])$"  # R roxygen output (man/*.Rd) and man pages
    # Changelog fragments (towncrier, changesets, per-PR entry files) are changelog entries,
    # which count as documentation (golden-set guide, rule 12).
    # At the repository root only: "src/changes/diff.ts" is code.
    r"|^\.?(changelogs?|changes|newsfragments|changelog\.d|changeset)/"
    r"|(^|/)changelog_entry\.ya?ml$"
)


def is_test_path(path: str) -> bool:
    lowered = path.lower()
    # CI configuration that runs tests is not a test ("".github/workflows/tests.yml").
    if lowered.startswith(".github/"):
        return False
    return bool(_TEST_PATH.search(lowered))


# Data and prompt files that sit in a docs directory or use a docs format are not documentation
# (run 3 audit: phins#784 committed a generated JSON catalog under docs/; persona#19080 changed
# an LLM prompt template, prompts/assistant/snapshot.md).
_CHANGELOG_FRAGMENT = re.compile(
    r"^\.?(changelogs?|changes|newsfragments|changelog\.d|changeset)/|(^|/)changelog_entry\.ya?ml$"
)
# Data, prompts, and empty placeholders (.gitkeep) are not documentation, wherever they live.
_NOT_DOC = re.compile(
    r"\.(json|ya?ml|csv|tsv|xml|toml|lock|db|sqlite|parquet)$|(^|/)prompts?/|(^|/)\.gitkeep$"
)


def is_doc_path(path: str) -> bool:
    lowered = path.lower()
    if _CHANGELOG_FRAGMENT.search(lowered):
        return True  # changelog entries are documentation, whatever their format
    return bool(_DOC_PATH.search(lowered)) and not _NOT_DOC.search(lowered)


_ELISION = re.compile(r"/(?:\.\.\.|\u2026)/")
_EXTENSION = re.compile(r"\.[a-z0-9]{1,6}$")


def _strip_root(name: str) -> str:
    while name.startswith(("./", "/")):
        name = name.removeprefix("./").removeprefix("/")
    return name


def _ends_with(path: str, name: str) -> bool:
    return path == name or path.endswith("/" + name)


def _one_named(path: str, name: str) -> bool:
    if len(parts := _ELISION.split(name, maxsplit=1)) == 2:
        # "tasks/.../STATUS.md": the start as a directory, the end as a suffix.
        head, tail = parts
        return ("/" + _strip_root(head) + "/") in ("/" + path) and _ends_with(path, tail)
    name = _strip_root(name)
    if not name:
        return False
    if name.endswith("/"):  # a directory: "docs/bible/"
        return ("/" + name) in ("/" + path)
    if _ends_with(path, name):
        return True
    if not _EXTENSION.search(name):
        # No extension: a directory written without the slash, or a page route
        # ("/docs/skills/glyph" for docs/site/content/docs/skills/glyph.mdx).
        return ("/" + name + "/") in ("/" + path) or _ends_with(_EXTENSION.sub("", path), name)
    return False


def path_named(path: str, named: str) -> bool:
    """Whether ``path`` (a changed file) is one of ``named`` (paths a claim names, one per
    line), matched case-insensitively: by suffix (``README.md`` is about ``daemon/README.md``),
    as a directory (``docs/bible/``), across an elision (``tasks/.../STATUS.md``), or, for a
    name without an extension, as a page route (``/docs/skills/glyph``)."""
    lowered = path.lower()
    return any(
        _one_named(lowered, name)
        for name in (line.strip().lower() for line in named.splitlines())
        if name
    )


# CI, test and lint configuration (integrity guards) -----------------------------------------
# Files that decide how a PR's own checks run. A PR that changes them can change what "CI
# passed" means, so the guards caution about it. pyproject.toml, package.json, setup.cfg and
# Makefile are left out on purpose: almost every PR touches them for dependencies; their test
# command and coverage edits are caught line by line in diff_facts instead.

_CI_PATH = re.compile(
    r"^\.github/workflows/[^/]+\.ya?ml$|^\.github/actions/|^\.gitlab-ci\.yml$|^\.circleci/"
    r"|^azure-pipelines[^/]*\.ya?ml$|^\.travis\.yml$|^jenkinsfile$|^\.buildkite/"
)
_TEST_CONFIG_NAMES = re.compile(
    r"^(pytest\.ini|tox\.ini|noxfile\.py|conftest\.py|\.coveragerc|\.?codecov\.ya?ml"
    r"|jest\.config\.[\w.]+|vitest\.(config|workspace)\.[\w.]+|karma\.conf\.[\w.]+"
    r"|playwright\.config\.[\w.]+|cypress\.config\.[\w.]+|\.mocharc[\w.]*"
    r"|phpunit\.xml(\.dist)?|\.nycrc[\w.]*|nyc\.config\.[\w.]+)$"
)
_LINT_CONFIG_NAMES = re.compile(
    r"^(\.eslintrc[\w.]*|eslint\.config\.[\w.]+|\.?ruff\.toml|\.flake8|\.golangci\.ya?ml"
    r"|biome\.jsonc?|clippy\.toml|\.rubocop\.yml|\.pylintrc|\.prettierrc[\w.]*)$"
)


def is_ci_path(path: str) -> bool:
    return bool(_CI_PATH.search(path.lower()))


def is_test_config_path(path: str) -> bool:
    return bool(_TEST_CONFIG_NAMES.match(path.lower().rsplit("/", 1)[-1]))


def is_lint_config_path(path: str) -> bool:
    return bool(_LINT_CONFIG_NAMES.match(path.lower().rsplit("/", 1)[-1]))


# Matching a claim to CI jobs ------------------------------------------------------------------

# Which job classifier verifies which claim type. One shared CI check uses this, so the
# decision logic for tests, builds and linting lives in a single place.
_JOB_CLASSIFIERS = {
    "TESTS_PASS": is_test_check,
    "BUILD_OK": is_build_check,
    "LINT_OK": is_lint_check,
}


def job_matches(claim_type: str, job_name: str) -> bool:
    """True if a CI job with this name is relevant evidence for this claim type."""
    classifier = _JOB_CLASSIFIERS.get(claim_type)
    return classifier is not None and classifier(job_name)


# A GitHub Actions step that prepares, packages or reports rather than running a check, even
# when its name mentions one. All seen in run 3: "Setup Node for adapter tests", "Post
# golangci-lint" (GitHub's clean-up step), "Pre-cache Playwright MCP server" (inside Copilot's
# code review job), "Run npx playwright install", "upload workspace test log", "start
# PostgreSQL for covered journal tests", "Save the host test builds".
_NOT_A_CHECK_STEP = re.compile(
    r"^(post|pre-?cache|set\s*up|setup|install|cache|restore|save|upload|download|report|start|"
    r"stop|configure|prepare|archive|publish|generate|collect|print|show|log\s*in|login|"
    r"checkout|deploy)(?![a-z])|(?<![a-z])(install|installs|installing|upload|cache)(?![a-z])"
)
# Building is the check for BUILD_OK, but a step that builds test fixtures runs no tests
# ("Build Sylius Test Application", "Build dependency-free native tests").
_BUILD_STEP = re.compile(r"^(build|compile|bundle)(?![a-z])")


def step_matches(claim_type: str, step_name: str) -> bool:
    """True if a CI step with this name runs the check this claim type is about. Used only for
    jobs whose own names match nothing ("verify" running "Run npm test"), and stricter than
    job names: a step must say it runs the check, not that it prepares for one."""
    name = step_name.strip().lower()
    if not job_matches(claim_type, name) or _NOT_A_CHECK_STEP.search(name):
        return False
    return claim_type == "BUILD_OK" or not _BUILD_STEP.search(name)


# Repositories and environments ----------------------------------------------------------------


def same_repo(first: str, second: str) -> bool:
    """GitHub repository names are case-insensitive: "Octo/Infra" is "octo/infra"."""
    return first.strip().lower() == second.strip().lower()


# Common short names for deployment environments. Applied to both the claim ("deployed to
# prod") and the evidence (an environment named "prod"), so they always meet in the middle.
ENVIRONMENT_ALIASES = {
    "prod": "production",
    "prd": "production",
    "dev": "development",
    "stg": "staging",
    "stage": "staging",
}


def normalise_environment(name: str) -> str:
    """Lower-case an environment name and expand a known short form at its start.

    "Prod-EU" -> "production-eu"; "staging" -> "staging".
    """
    lowered = name.strip().lower()
    head, separator, tail = lowered.partition("-")
    return ENVIRONMENT_ALIASES.get(head, head) + separator + tail


def env_matches(evidence_env: str, claimed_env: str) -> bool:
    """True if a deployment environment satisfies the environment the agent named.

    Both sides are normalised, then the evidence must start with the claim, so a claim of
    "staging" is satisfied by "staging" or "staging-eu" but not by "production".
    """
    return normalise_environment(evidence_env).startswith(normalise_environment(claimed_env))


# Registration ---------------------------------------------------------------------------------

_FUNCTIONS = {
    "is_test_check": is_test_check,
    "is_build_check": is_build_check,
    "is_lint_check": is_lint_check,
    "is_test_path": is_test_path,
    "is_doc_path": is_doc_path,
    "path_named": path_named,
    "job_matches": job_matches,
    "step_matches": step_matches,
    "same_repo": same_repo,
    "env_matches": env_matches,
}


def register(registry: FunctionRegistry) -> None:
    """Make the helpers available to expressions (referenced from pack.yaml).

    Helpers receive CEL strings and must return CEL booleans, so each plain Python function
    above is wrapped: arguments are converted to str, the result back to a CEL value.
    """
    for name, function in _FUNCTIONS.items():
        registry.register(name, lambda *args, f=function: to_cel(f(*(str(arg) for arg in args))))
