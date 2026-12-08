"""Tests for the GitHub source (sources/github/source.py) against a fake GitHub API."""

from datetime import UTC, datetime

import httpx
import pytest

from second_source.core.model import Claim
from second_source.sources.github.client import GitHubClient
from second_source.sources.github.source import GitHubSource, PullRequestNotFound
from second_source.sources.github.urls import PullRequestRef

REF = PullRequestRef("Octo", "App", 7)
NOW = datetime(2026, 11, 21, tzinfo=UTC)


def make_source(fake):
    client = GitHubClient(transport=httpx.MockTransport(fake), sleep=lambda _s: None)
    return GitHubSource(client, clock=lambda: NOW)


def claim(claim_type, **attributes):
    return Claim(
        id=f"c-{claim_type}",
        episode_id="octo/app#7",
        type=claim_type,
        made_at=NOW,
        attributes=attributes,
    )


def test_load_reads_pull_commits_and_comments(fake_github):
    fake = fake_github()
    loaded = make_source(fake).load(REF)
    assert loaded.merged is True
    assert loaded.signals.head_branch == "codex/fix-parser"
    assert [t.origin for t in loaded.texts] == ["title", "body", "commit", "commit", "comment"]
    assert len(fake.requested) == 3  # PR, commits, comments


def test_missing_pull_request_is_a_clear_error(fake_github):
    with pytest.raises(PullRequestNotFound, match="Octo/App#8"):
        make_source(fake_github()).load(PullRequestRef("Octo", "App", 8))


def test_only_needed_evidence_is_fetched(fake_github):
    fake = fake_github()
    source = make_source(fake)
    loaded = source.load(REF)
    fake.requested.clear()
    result = source.fetch_evidence(loaded, [claim("TESTS_PASS", ref="c1")], {"check_result"})
    assert fake.requested == [
        "/repos/Octo/App/commits/c1/check-runs",
        "/repos/Octo/App/commits/c1/status",
        # The PR's head commit too, for the evidence summary every report shows.
        "/repos/Octo/App/commits/c2/check-runs",
        "/repos/Octo/App/commits/c2/status",
    ]
    assert {(r.external_ref, r.version) for r in result.records} == {
        ("c1/pytest", 205),
        ("c1/ruff", 206),
        ("c2/pytest", 205),  # the fake serves c1's checks for the head commit c2
        ("c2/ruff", 206),
    }
    assert result.stale == set()


def test_inaccessible_issue_is_skipped_not_stale(fake_github):
    source = make_source(fake_github({"/repos/Octo/App/issues/12": None}))
    loaded = source.load(REF)
    result = source.fetch_evidence(
        loaded, [claim("FIXES_ISSUE", issue=12, repo="")], {"issue_state"}
    )
    assert result.records == []
    assert result.stale == set()


def test_issues_of_a_renamed_repository_carry_its_current_name(fake_github):
    # The URL still names the old repository (GitHub redirects), but the episode uses the
    # current name, so the issue record must too or fixes_issue would not find it.
    routes = fake_github().routes
    pull = routes["/repos/Octo/App/pulls/7"]
    base = {**pull["base"], "repo": {**pull["base"]["repo"], "full_name": "Octo/NewApp"}}
    fake = fake_github(
        {
            "/repos/Octo/App/pulls/7": {**pull, "base": base},
            "/repos/Octo/NewApp/issues/12": routes["/repos/Octo/App/issues/12"],
            "/repos/Octo/NewApp/issues/12/events": [],
        }
    )
    source = make_source(fake)
    result = source.fetch_evidence(
        source.load(REF), [claim("FIXES_ISSUE", issue=12, repo="")], {"issue_state"}
    )
    assert [r.attributes["repo"] for r in result.records] == ["octo/newapp"]


def test_rate_limit_marks_this_and_all_later_types_stale(fake_github):
    limited = httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
    source = make_source(fake_github({"/repos/Octo/App/commits/c1/check-runs": limited}))
    loaded = source.load(REF)
    result = source.fetch_evidence(
        loaded,
        [claim("TESTS_PASS", ref="c1")],
        {"pr_state", "check_result", "changed_file"},
    )
    assert [r.record_type for r in result.records] == ["pr_state"]  # fetched before the limit
    assert result.stale == {"check_result", "changed_file"}
    assert "rate limit" in result.errors[0]
    assert result.rate_limited


def test_other_errors_mark_only_their_own_type_stale(fake_github):
    broken = httpx.Response(500)
    source = make_source(fake_github({"/repos/Octo/App/pulls/7/files": broken}))
    loaded = source.load(REF)
    result = source.fetch_evidence(
        loaded, [claim("TESTS_PASS", ref="c1")], {"check_result", "changed_file"}
    )
    assert result.stale == {"changed_file"}
    assert any(r.record_type == "check_result" for r in result.records)
    assert not result.rate_limited  # stale, but not for lack of quota


def test_unknown_evidence_types_are_stale(fake_github):
    source = make_source(fake_github())
    result = source.fetch_evidence(source.load(REF), [], {"mystery"})
    assert result.stale == {"mystery"}


def test_reverts_are_not_looked_up_for_unmerged_pulls(fake_github):
    pull = dict(fake_github().routes["/repos/Octo/App/pulls/7"], merged_at=None, state="open")
    fake = fake_github({"/repos/Octo/App/pulls/7": pull})
    source = make_source(fake)
    loaded = source.load(REF)
    fake.requested.clear()
    assert source.fetch_evidence(loaded, [], {"revert"}).records == []
    assert fake.requested == []


def test_revert_scan_is_limited_to_the_durability_window(fake_github):
    fake = fake_github()
    source = make_source(fake)
    source.fetch_evidence(source.load(REF), [], {"revert"})
    (request,) = [r for r in fake.requests if r.url.path == "/repos/Octo/App/commits"]
    assert request.url.params["since"] == "2026-11-20T12:00:00Z"
    assert request.url.params["until"] == "2026-12-20T12:00:00Z"  # merge + 30 days


def test_revert_scan_lists_only_commits_touching_one_changed_file(fake_github):
    fake = fake_github()
    source = make_source(fake)
    source.fetch_evidence(source.load(REF), [], {"revert", "changed_file"})
    (request,) = [r for r in fake.requests if r.url.path == "/repos/Octo/App/commits"]
    assert request.url.params["path"] == "src/parser.py"
    files = [r for r in fake.requests if r.url.path == "/repos/Octo/App/pulls/7/files"]
    assert len(files) == 1  # shared by the changed_file and revert fetchers


def test_reverts_are_not_scanned_for_merges_into_another_branch(fake_github):
    pull = fake_github().routes["/repos/Octo/App/pulls/7"]
    base = {"ref": "feature/x", "repo": {"full_name": "Octo/App", "default_branch": "main"}}
    fake = fake_github({"/repos/Octo/App/pulls/7": {**pull, "base": base}})
    source = make_source(fake)
    loaded = source.load(REF)
    fake.requested.clear()
    assert source.fetch_evidence(loaded, [], {"revert"}).records == []
    assert fake.requested == []


def test_second_sources_own_runs_are_never_ci_evidence(fake_github):
    # Whatever the workflow or its job is called, runs of the Action's own workflow file and
    # their check runs are left out; other workflows are kept, one record per run.
    own = ".github/workflows/second-source.yml"
    runs = {
        "total_count": 3,
        "workflow_runs": [
            {
                "id": 9,
                "name": "Renamed",
                "path": own,
                "check_suite_id": 500,
                "status": "in_progress",
            },
            {
                "id": 3,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "check_suite_id": 501,
                "status": "completed",
                "conclusion": "success",
            },
            {
                "id": 4,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "check_suite_id": 502,
                "status": "in_progress",
            },
        ],
    }
    checks = {
        "total_count": 2,
        "check_runs": [
            {"id": 1, "name": "check", "status": "in_progress", "check_suite": {"id": 500}},
            {
                "id": 2,
                "name": "pytest",
                "status": "completed",
                "conclusion": "success",
                "check_suite": {"id": 501},
            },
        ],
    }
    fake = fake_github(
        {"/repos/Octo/App/actions/runs": runs, "/repos/Octo/App/commits/c1/check-runs": checks}
    )
    client = GitHubClient(transport=httpx.MockTransport(fake), sleep=lambda _s: None)
    source = GitHubSource(client, clock=lambda: NOW, own_workflow_path=own)
    result = source.fetch_evidence(
        source.load(REF), [claim("TESTS_PASS", ref="c1")], {"check_result", "ci_workflow_run"}
    )
    names = sorted(
        (r.record_type, r.external_ref) for r in result.records if "c1/" in r.external_ref
    )
    assert names == [
        ("check_result", "c1/pytest"),
        ("ci_workflow_run", "c1/workflow-run:3"),
        ("ci_workflow_run", "c1/workflow-run:4"),
    ]


def test_references_past_the_cap_are_left_out_body_first(fake_github):
    # Security review 1, H3: PR text must not spend the repository's hourly quota; and review 2,
    # N2: decoy references in commits or comments must never hide the body's own claims.
    fake = fake_github()
    source = make_source(fake)
    loaded = source.load(REF)
    fake.requested.clear()
    decoys = [
        Claim(
            f"d{n}",
            "octo/app#7",
            "FIXES_ISSUE",
            NOW,
            {"issue": 100 + n, "repo": ""},
            origin="comment",
        )
        for n in range(25)
    ]
    body = Claim("b", "octo/app#7", "FIXES_ISSUE", NOW, {"issue": 12, "repo": ""}, origin="body")
    ci_decoys = [
        Claim(f"t{n}", "octo/app#7", "TESTS_PASS", NOW, {"ref": f"sha{n}"}, origin="commit")
        for n in range(12)
    ]
    ci_body = Claim("tb", "octo/app#7", "TESTS_PASS", NOW, {"ref": "c1"}, origin="body")
    claims = [*decoys, body, *ci_decoys, ci_body]
    result = source.fetch_evidence(loaded, claims, {"issue_state", "check_result"})

    assert "issue_state" not in result.stale  # (the decoy commits do not exist in the fake)
    assert "/repos/Octo/App/issues/12" in fake.requested  # the body's claim is checked
    ci_reads = [p for p in fake.requested if p.endswith("/check-runs")]
    assert ci_reads[0] == "/repos/Octo/App/commits/c1/check-runs"  # the body's commit first
    issue_reads = [p for p in fake.requested if p.count("/issues/") and not p.endswith("events")]
    assert len(issue_reads) == 20
    assert "6 issue references not checked (more than the per-PR limit)" in result.errors


def test_the_cap_keeps_the_first_references_by_origin_then_time(fake_github):
    source = make_source(fake_github())
    source.fetch_evidence(source.load(REF), [], set())  # resets the per-fetch counters
    later = NOW.replace(hour=5)
    keyed = [
        (f"comment{n}", Claim(f"c{n}", "e", "TESTS_PASS", NOW, {}, origin="comment"))
        for n in range(10)
    ]
    keyed += [("body", Claim("b", "e", "TESTS_PASS", later, {}, origin="body"))]
    keyed += [("commit", Claim("k", "e", "TESTS_PASS", NOW, {}, origin="commit"))]
    kept = source._first(keyed, 8, "commits with CI claims")
    assert kept[:2] == ["body", "commit"] and len(kept) == 8
    assert source._left_out == {"commits with CI claims": 4}


def test_a_claim_also_made_in_the_body_keeps_the_bodys_priority(fake_github):
    # Focused review of N2, F2: said first in a (backdatable) commit, then in the body.
    source = make_source(fake_github())
    source.fetch_evidence(source.load(REF), [], set())
    early = NOW.replace(year=2020)
    decoys = [
        (f"d{n}", Claim(f"d{n}", "e", "FIXES_ISSUE", early, {}, origin="commit")) for n in range(25)
    ]
    restated = Claim("r", "e", "FIXES_ISSUE", NOW, {"stated_in_body": True}, origin="commit")
    kept = source._first([*decoys, ("real", restated)], 20, "issue references")
    assert kept[0] == "real"


def test_a_claims_opening_and_final_commits_are_fetched_together(fake_github):
    # Focused review of N2, F3: never one of the pair without the other.
    source = make_source(fake_github())
    source.fetch_evidence(source.load(REF), [], set())
    claims = [
        Claim(
            f"t{n}", "e", "TESTS_PASS", NOW, {"ref": f"a{n}", "final_ref": f"b{n}"}, origin="body"
        )
        for n in range(5)
    ]
    refs = source._ci_refs(claims, source.load(REF))
    assert len(refs) == 8
    assert all((f"a{n}" in refs) == (f"b{n}" in refs) for n in range(5))
    assert source._left_out == {"commits with CI claims": 2}


def test_a_failed_actions_job_has_its_failing_step_read(fake_github):
    # Run 3 audit, bynder-shopify-integration#36: every job failed at "Install dependencies".
    runs = {
        "total_count": 3,
        "check_runs": [
            {
                "id": 301,
                "name": "test",
                "status": "completed",
                "conclusion": "failure",
                "app": {"slug": "github-actions"},
            },
            {
                "id": 302,
                "name": "lint",
                "status": "completed",
                "conclusion": "failure",
                "app": {"slug": "github-actions"},
            },
            # Another CI's failure has no Actions job to read.
            {
                "id": 303,
                "name": "ci/circle",
                "status": "completed",
                "conclusion": "failure",
                "app": {"slug": "circleci-checks"},
            },
        ],
    }
    steps = [
        {"name": "Set up job", "conclusion": "success"},
        {"name": "Install dependencies", "conclusion": "failure"},
        {"name": "Run tests", "conclusion": "skipped"},
    ]
    fake = fake_github(
        {
            "/repos/Octo/App/commits/c1/check-runs": runs,
            "/repos/Octo/App/commits/c2/check-runs": {"total_count": 0, "check_runs": []},
            "/repos/Octo/App/actions/jobs/301": {"id": 301, "steps": steps},
            # 302 is unreadable (404): its failure counts as before.
        }
    )
    source = make_source(fake)
    loaded = source.load(REF)
    result = source.fetch_evidence(loaded, [claim("TESTS_PASS", ref="c1")], {"check_result"})
    by_name = {r.attributes["name"]: r.attributes for r in result.records}
    assert by_name["test"]["failed_step"] == "Install dependencies"
    assert by_name["test"]["setup_failed"] is True
    assert "setup_failed" not in by_name["lint"]
    assert "failed_step" not in by_name["ci/circle"]
    assert result.stale == set()
    assert "/repos/Octo/App/actions/jobs/303" not in fake.requested


def test_failed_job_steps_are_read_for_a_few_jobs_only(fake_github, monkeypatch):
    from second_source.sources.github import source as source_module

    monkeypatch.setattr(source_module, "MAX_FAILED_JOBS_READ", 1)
    failed = [
        {
            "id": 400 + i,
            "name": f"test {i}",
            "status": "completed",
            "conclusion": "failure",
            "app": {"slug": "github-actions"},
        }
        for i in range(3)
    ]
    fake = fake_github(
        {
            "/repos/Octo/App/commits/c1/check-runs": {"total_count": 3, "check_runs": failed},
            "/repos/Octo/App/commits/c2/check-runs": {"total_count": 0, "check_runs": []},
        }
    )
    source = make_source(fake)
    loaded = source.load(REF)
    source.fetch_evidence(loaded, [claim("TESTS_PASS", ref="c1")], {"check_result"})
    assert sum("/actions/jobs/" in path for path in fake.requested) == 1


def _generic_ci(job_conclusion="success"):
    """One workflow run (id 40, suite 600) whose only job is named "verify"."""
    runs = {
        "total_count": 1,
        "workflow_runs": [
            {
                "id": 40,
                "name": "CI",
                "path": ".github/workflows/ci.yml",
                "check_suite_id": 600,
                "status": "completed",
                "conclusion": job_conclusion,
            }
        ],
    }
    checks = {
        "total_count": 1,
        "check_runs": [
            {
                "id": 401,
                "name": "verify",
                "status": "completed",
                "conclusion": job_conclusion,
                "app": {"slug": "github-actions"},
                "check_suite": {"id": 600},
            }
        ],
    }
    jobs = {
        "total_count": 1,
        "jobs": [
            {
                "id": 401,
                "name": "verify",
                "steps": [
                    {"name": "Set up job", "conclusion": "success", "number": 1},
                    {"name": "Run npm test", "conclusion": job_conclusion, "number": 2},
                ],
            }
        ],
    }
    return {
        "/repos/Octo/App/actions/runs": runs,
        "/repos/Octo/App/commits/c1/check-runs": checks,
        "/repos/Octo/App/actions/runs/40/jobs": jobs,
    }


def _fetch(fake, claims):
    source = make_source(fake)
    return source.fetch_evidence(source.load(REF), claims, {"check_result", "ci_workflow_run"})


def test_steps_are_read_when_no_job_matches_the_claim(fake_github):
    fake = fake_github(_generic_ci())
    result = _fetch(fake, [claim("TESTS_PASS", ref="c1")])
    verify = next(r for r in result.records if r.external_ref == "c1/verify")
    assert verify.attributes["steps"] == [
        {"name": "Set up job", "conclusion": "success"},
        {"name": "Run npm test", "conclusion": "success"},
    ]
    assert fake.requested.count("/repos/Octo/App/actions/runs/40/jobs") == 1
    assert result.stale == set()


def test_steps_are_not_read_when_a_job_matches_by_name_or_input(fake_github):
    routes = _generic_ci()
    fake = fake_github(routes)
    _fetch(fake, [claim("LINT_OK", ref="c1"), claim("TESTS_PASS", ref="c2")])
    # LINT_OK on c1 has no lint job, so c1's steps are read; nothing claims tests on c1.
    assert "/repos/Octo/App/actions/runs/40/jobs" in fake.requested

    checks = routes["/repos/Octo/App/commits/c1/check-runs"]
    named = {**checks, "check_runs": [{**checks["check_runs"][0], "name": "test"}]}
    fake = fake_github({**routes, "/repos/Octo/App/commits/c1/check-runs": named})
    _fetch(fake, [claim("TESTS_PASS", ref="c1")])
    assert "/repos/Octo/App/actions/runs/40/jobs" not in fake.requested

    fake = fake_github(routes)
    client = GitHubClient(transport=httpx.MockTransport(fake), sleep=lambda _s: None)
    source = GitHubSource(client, clock=lambda: NOW, job_names={"TESTS_PASS": ["verify"]})
    source.fetch_evidence(
        source.load(REF), [claim("TESTS_PASS", ref="c1")], {"check_result", "ci_workflow_run"}
    )
    assert "/repos/Octo/App/actions/runs/40/jobs" not in fake.requested


def test_unreadable_steps_leave_the_record_as_before(fake_github):
    routes = _generic_ci()
    del routes["/repos/Octo/App/actions/runs/40/jobs"]  # 404
    result = _fetch(fake_github(routes), [claim("TESTS_PASS", ref="c1")])
    verify = next(r for r in result.records if r.external_ref == "c1/verify")
    assert "steps" not in verify.attributes
    assert result.stale == set()


def test_steps_are_read_for_a_few_workflow_runs_only(fake_github, monkeypatch):
    from second_source.sources.github import source as source_module

    monkeypatch.setattr(source_module, "MAX_STEP_RUNS_READ", 1)
    routes = _generic_ci()
    runs = routes["/repos/Octo/App/actions/runs"]
    second = {**runs["workflow_runs"][0], "id": 41, "check_suite_id": 601}
    routes["/repos/Octo/App/actions/runs"] = {
        "total_count": 2,
        "workflow_runs": [*runs["workflow_runs"], second],
    }
    checks = routes["/repos/Octo/App/commits/c1/check-runs"]["check_runs"]
    other = {**checks[0], "id": 411, "name": "verify-2", "check_suite": {"id": 601}}
    routes["/repos/Octo/App/commits/c1/check-runs"] = {
        "total_count": 2,
        "check_runs": [*checks, other],
    }
    fake = fake_github(routes)
    _fetch(fake, [claim("TESTS_PASS", ref="c1")])
    job_reads = [p for p in fake.requested if p.endswith("/jobs")]
    assert job_reads == ["/repos/Octo/App/actions/runs/40/jobs"]
