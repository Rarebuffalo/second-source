import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx

from second_source.action import record
from second_source.action.publish import Outcome
from second_source.pipeline import check_pull_request
from second_source.sources.github.client import GitHubClient
from second_source.sources.github.source import GitHubSource
from second_source.sources.github.urls import PullRequestRef

REF = PullRequestRef("Octo", "App", 7)
COMMENTS = "/repos/Octo/App/issues/7/comments"
NOW = datetime(2026, 11, 21, tzinfo=UTC)
DONE = Outcome("completed", "success", "3 verified")


class Comments:
    """Wraps the fake GitHub: answers the PR's comment list and records writes."""

    def __init__(self, fake, existing=()):
        self.fake, self.existing, self.writes = fake, list(existing), []

    def __call__(self, request):
        if request.method in ("POST", "PATCH"):
            self.writes.append((request.method, request.url.path, json.loads(request.content)))
            return httpx.Response(201, json={"id": 91})
        if request.url.path == COMMENTS:
            return httpx.Response(200, json=self.existing)
        return self.fake(request)


def setup(fake_github, existing=()):
    comments = Comments(fake_github(), existing)
    client = GitHubClient(transport=httpx.MockTransport(comments), sleep=lambda _s: None)
    report = check_pull_request(REF, GitHubSource(client, clock=lambda: NOW), now=NOW)
    return comments, client, report


def ours(body, comment_id=5):
    return {"id": comment_id, "user": {"login": "github-actions[bot]"}, "body": body}


def test_the_record_round_trips_and_holds_verdicts_and_evidence(fake_github):
    _, _, report = setup(fake_github)
    body = record.comment_body(report, DONE)
    assert body.startswith(record.COMMENT_MARKER)
    assert "### Second Source: 3 verified" in body and "Evidence at a glance" in body
    kept = record.decode_record(body)
    assert kept["format"] == record.RECORD_FORMAT and kept["head_sha"] == report.head_sha
    assert {c["type"] for c in kept["report"]["claims"]} == {c.type for c in report.claims}
    assert all(check["inputs_hash"] for c in kept["report"]["claims"] for check in c["checks"])
    assert kept["evidence"]  # the records the verdicts came from
    # The data cannot close the hidden HTML comment early.
    assert body.count("-->") == 2


def test_a_damaged_or_hostile_record_is_refused():
    assert record.decode_record("no record here") is None
    bomb = record.encode_record({"x": "a" * (record.MAX_RECORD + 10)})
    assert record.decode_record(f"{record.RECORD_START}{bomb}{record.RECORD_END}") is None
    good = record.encode_record({"format": record.RECORD_FORMAT})
    digest, packed = good.split(" ")
    tampered = f"{record.RECORD_START}{'sha256:' + '0' * 64} {packed}{record.RECORD_END}"
    assert record.decode_record(tampered) is None
    assert record.decode_record(f"{record.RECORD_START}{good}{record.RECORD_END}") == {
        "format": record.RECORD_FORMAT
    }


def test_the_comment_is_created_once_then_edited_in_place(fake_github):
    comments, client, report = setup(fake_github)
    assert record.publish_comment(client, report, DONE, now=NOW) == 91
    ((method, path, sent),) = comments.writes
    assert (method, path) == ("POST", COMMENTS)

    older = record.comment_body(report, Outcome("completed", "success", "1 verified"))
    older = older.replace(NOW.isoformat(), (NOW - timedelta(hours=1)).isoformat(), 1)
    comments, client, report = setup(fake_github, [ours(older)])
    assert record.publish_comment(client, report, DONE, now=NOW) == 5
    ((method, path, sent),) = comments.writes
    assert (method, path) == ("PATCH", "/repos/Octo/App/issues/comments/5")
    assert sent["body"].startswith(record.COMMENT_MARKER)


def test_an_unchanged_or_newer_comment_is_left_alone(fake_github):
    comments, client, report = setup(fake_github)
    same = record.comment_body(report, DONE)
    comments, client, report = setup(fake_github, [ours(same)])
    record.publish_comment(client, report, DONE, now=NOW + timedelta(minutes=1))
    assert comments.writes == []

    newer = same.replace(NOW.isoformat(), (NOW + timedelta(minutes=2)).isoformat(), 1)
    newer = newer.replace("3 verified", "4 verified")
    comments, client, report = setup(fake_github, [ours(newer)])
    record.publish_comment(client, report, DONE, now=NOW)
    assert comments.writes == []


def test_a_look_alike_comment_is_never_edited(fake_github):
    _, _, report = setup(fake_github)
    fake = record.comment_body(report, DONE)
    by_someone = {"id": 6, "user": {"login": "mallory"}, "body": fake}
    quoting = ours("Someone said: " + fake, comment_id=8)
    comments, client, report = setup(fake_github, [by_someone, quoting])
    record.publish_comment(client, report, DONE, now=NOW)
    ((method, _path, _sent),) = comments.writes
    assert method == "POST"


def test_no_comment_while_waiting_or_without_claims(fake_github):
    comments, client, report = setup(fake_github)
    waiting = Outcome("in_progress", None, "Waiting for CI")
    assert record.publish_comment(client, report, waiting, now=NOW) is None
    assert comments.writes == []
    # Only the implicit "the merge holds" claim: nothing the agent wrote, so nothing to keep.
    merge_only = replace(report, claims=tuple(c for c in report.claims if c.origin == "merge"))
    assert merge_only.claims
    assert not record.worth_a_comment(merge_only, DONE)
    assert record.worth_a_comment(report, DONE)


def test_an_oversized_record_keeps_the_readable_part(fake_github, monkeypatch):
    _, _, report = setup(fake_github)
    monkeypatch.setattr(record, "MAX_COMMENT", 3_000)
    body = record.comment_body(report, DONE)
    assert len(body) <= 3_000 and "too large to keep here" in body
    assert record.decode_record(body) is None
