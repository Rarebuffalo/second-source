"""Tests for `second-source audit` (audit.py and the CLI command)."""

import io
import json
from datetime import UTC, datetime

import httpx
import pytest

from second_source import audit
from second_source.cli.main import EXIT_CONTRADICTED, EXIT_ERROR, EXIT_OK, main
from second_source.core.model import Result
from second_source.sources.github.auth import TokenResult
from second_source.sources.github.client import GitHubClient

NOW = datetime(2026, 11, 21, tzinfo=UTC)
LISTING = "/repos/Octo/App/pulls"
SAYS_TESTS_PASS = "Fix the parser.\n\nAll tests pass."


def listing(fake_github, updated="2026-11-20T12:00:00Z", body=None, **overrides):
    """The fixture PR 7 (a Codex PR), listed as updated at ``updated``; a human PR next to it."""
    pull = {**fake_github.BASE_ROUTES["/repos/Octo/App/pulls/7"], "updated_at": updated}
    if body is not None:
        pull["body"] = body
        overrides["/repos/Octo/App/pulls/7"] = pull
    human = {
        "number": 5,
        "updated_at": updated,
        "user": {"login": "alice", "type": "User"},
        "head": {"ref": "fix-typo"},
        "body": "Fix a typo.",
    }
    return fake_github({LISTING: [pull, human], "/repos/Octo/App/pulls/5/commits": [], **overrides})


def client(fake):
    return GitHubClient(transport=httpx.MockTransport(fake), sleep=lambda _s: None)


def test_an_audit_checks_the_agent_prs_and_counts_their_claims(fake_github):
    fake = listing(fake_github)
    result = audit.run_audit(client(fake), "Octo/App", days=30, now=lambda: NOW)
    assert result.found == 1 and [r.ref.number for r in result.reports] == [7]
    counts = result.verdicts()
    assert counts[Result.VERIFIED] >= 1 and counts[Result.CONTRADICTED] == 0
    # The implicit merge claim and low-confidence claims are not counted.
    report = result.reports[0]
    assert sum(counts.values()) == sum(1 for c in report.claims if audit.counted(c))
    text = audit.to_text(result)
    assert "Checked 1 agent pull request(s):" in text and "#7" in text and "codex" in text
    assert "uvx second-source init" in text


def test_a_contradiction_is_listed_with_its_link(fake_github):
    failing = {
        "total_count": 1,
        "check_runs": [{"id": 9, "name": "pytest", "status": "completed", "conclusion": "failure"}],
    }
    fake = listing(
        fake_github,
        body=SAYS_TESTS_PASS,
        **{
            "/repos/Octo/App/commits/c1/check-runs": failing,
            "/repos/Octo/App/commits/c2/check-runs": failing,
        },
    )
    result = audit.run_audit(client(fake), "Octo/App", days=30, now=lambda: NOW)
    assert result.contradicted
    text = audit.to_text(result)
    assert "Contradicted" in text and "Tests pass" in text
    assert "https://github.com/Octo/App/pull/7" in text


def test_older_prs_and_the_limit_are_respected(fake_github):
    fake = listing(fake_github, updated="2026-09-01T00:00:00Z")
    result = audit.run_audit(client(fake), "Octo/App", days=30, now=lambda: NOW)
    assert result.found == 0 and "No agent pull requests" in audit.to_text(result)
    fake = listing(fake_github)
    result = audit.run_audit(client(fake), "Octo/App", days=30, limit=0, now=lambda: NOW)
    assert result.found == 1 and result.reports == []


def test_a_rate_limit_stops_the_audit_and_keeps_what_was_checked(fake_github):
    limited = httpx.Response(
        403, json={"message": "API rate limit exceeded"}, headers={"x-ratelimit-remaining": "0"}
    )
    fake = listing(fake_github, **{"/repos/Octo/App/pulls/7": limited})
    result = audit.run_audit(client(fake), "Octo/App", days=30, now=lambda: NOW)
    assert result.reports == [] and "rate limit" in result.stopped
    assert "Stopped early" in audit.to_text(result)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("octo/app", "octo/app"),
        ("https://github.com/Octo/App", "Octo/App"),
        ("github.com/Octo/App.git", "Octo/App"),
        ("https://github.com/Octo/App/", "Octo/App"),
    ],
)
def test_repository_names_are_parsed(text, expected):
    assert audit.parse_repository(text) == expected


@pytest.mark.parametrize("text", ["octo", "octo/app/pull/7", "octo/a b", "../x/y", "/app"])
def test_bad_repository_names_are_refused(text):
    with pytest.raises(ValueError):
        audit.parse_repository(text)


def invoke(fake, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(
        list(argv),
        client_factory=lambda token, cache: client(fake),
        token_resolver=lambda _env: TokenResult(None, "none"),
        env={},
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_the_cli_prints_a_summary_and_json(fake_github):
    # Dated in the future, so the real clock always counts it as recent.
    code, out, err = invoke(
        listing(fake_github, updated="2099-01-01T00:00:00Z"), "audit", "Octo/App"
    )
    assert code == EXIT_OK and "Second Source audit of Octo/App" in out
    assert "no GitHub token found" in err and "checking Octo/App#7" in err
    code, out, _err = invoke(
        listing(fake_github, updated="2099-01-01T00:00:00Z"), "audit", "Octo/App", "--json"
    )
    document = json.loads(out)
    assert document["checked"] == 1 and document["pull_requests"][0]["pull_request"]["ref"]
    assert set(document["claims"]) == {"VERIFIED", "CONTRADICTED", "UNVERIFIABLE", "PENDING"}


def test_the_cli_exit_code_says_whether_anything_was_contradicted(fake_github):
    failing = {
        "total_count": 1,
        "check_runs": [{"id": 9, "name": "pytest", "status": "completed", "conclusion": "failure"}],
    }
    fake = listing(
        fake_github,
        updated="2099-01-01T00:00:00Z",
        body=SAYS_TESTS_PASS,
        **{
            "/repos/Octo/App/commits/c1/check-runs": failing,
            "/repos/Octo/App/commits/c2/check-runs": failing,
        },
    )
    assert invoke(fake, "audit", "Octo/App")[0] == EXIT_CONTRADICTED


@pytest.mark.parametrize(
    "argv",
    [["audit", "not a repo"], ["audit", "o/r", "--days", "0"], ["audit", "o/r", "--limit", "999"]],
)
def test_the_cli_refuses_bad_arguments(fake_github, argv):
    code, _out, err = invoke(fake_github(), *argv)
    assert code == EXIT_ERROR and err.startswith("error:")
