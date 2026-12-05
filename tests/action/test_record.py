import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx

from second_source.action import record
from second_source.action.publish import Outcome
from second_source.core.model import Result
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
    assert "### 3 verified" in body and "Evidence at a glance" in body
    kept = record.decode_record(body)
    assert kept["format"] == record.RECORD_FORMAT and kept["head_sha"] == report.head_sha
    assert {c["type"] for c in kept["report"]["claims"]} == {c.type for c in report.claims}
    assert all(check["inputs_hash"] for c in kept["report"]["claims"] for check in c["checks"])
    assert kept["evidence"]  # the records the verdicts came from
    # The data cannot close the hidden HTML comment early.
    assert body.count("-->") == 2


def wrapped(encoded, before="text"):
    return f"{before}\n{record.RECORD_START}{encoded}{record.RECORD_END}"


GOOD = {"format": record.RECORD_FORMAT, "report": {}, "evidence": []}


def test_a_damaged_or_hostile_record_is_refused():
    # Record comment review 1, M6: never an exception, only a valid record or None.
    assert record.decode_record("no record here") is None
    assert record.decode_record(wrapped(record.encode_record(GOOD))) == GOOD
    bomb = record.encode_record({"x": "a" * (record.MAX_RECORD + 10)})
    assert record.decode_record(wrapped(bomb)) is None
    _digest, packed = record.encode_record(GOOD).split(" ")
    assert record.decode_record(wrapped("sha256:" + "0" * 64 + " " + packed)) is None
    # Not the last line, or present twice: a forged record placed earlier is never read.
    forged = record.encode_record({**GOOD, "report": {"forged": True}})
    assert record.decode_record(wrapped(record.encode_record(GOOD)) + "\nmore") is None
    assert record.decode_record(wrapped(record.encode_record(GOOD), wrapped(forged))) is None
    # Valid hash, hostile content: not JSON, nested deep, or not a record.
    import base64
    import hashlib
    import zlib

    def raw(data):
        packed = base64.urlsafe_b64encode(zlib.compress(data)).decode()
        return wrapped(f"sha256:{hashlib.sha256(data).hexdigest()} {packed}")

    assert record.decode_record(raw(b"\xff not json")) is None
    assert record.decode_record(raw(b"[" * 200_000)) is None
    assert record.decode_record(raw(b'{"format": "other"}')) is None
    assert record.decode_record(raw(b'["not", "a", "dict"]')) is None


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
    monkeypatch.setattr(record, "MAX_COMMENT_BYTES", 1_500)
    body = record.comment_body(report, DONE)
    assert len(body.encode()) <= 1_500 and "too large to keep here" in body
    assert record.decode_record(body) is None
    # Cut at a line end only: every backtick fence that opens on a line closes on it.
    for line in body.splitlines():
        assert line.count("`") % 2 == 0, line


def test_a_cut_never_leaves_attacker_text_outside_a_code_span():
    # Record comment review 1, M1: a cut inside a span made "@octocat" and images live.
    row = "| ? | Tests pass | unverifiable | x | body: ` @octocat ![t](https://e.example/p.png) ` |"
    text = "\n".join([row] * 50)
    kept = record._cut_at_lines(text, len(row) * 10 + 37)
    assert kept.endswith("|") and all(line == row for line in kept.splitlines())


def test_a_stale_comment_says_it_is_out_of_date(fake_github):
    # Record comment review 1, M3: a new commit still in CI, or claims removed.
    comments, client, report = setup(fake_github)
    shown = record.comment_body(report, DONE).replace(
        NOW.isoformat(), (NOW - timedelta(hours=1)).isoformat(), 1
    )
    comments, client, report = setup(fake_github, [ours(shown)])
    waiting = Outcome("in_progress", None, "Waiting for CI")
    assert record.publish_comment(client, report, waiting, now=NOW) == 5
    ((method, _path, sent),) = comments.writes
    assert method == "PATCH" and "**Out of date.**" in sent["body"]
    assert sent["body"].startswith(record.COMMENT_MARKER)
    assert sent["body"].count("**Out of date.**") == 1
    # Marking it again changes nothing, so nothing is written.
    comments, client, report = setup(fake_github, [ours(sent["body"])])
    record.publish_comment(client, report, waiting, now=NOW)
    assert comments.writes == []
    # A settled result replaces the note.
    comments, client, report = setup(fake_github, [ours(sent["body"])])
    record.publish_comment(client, report, DONE, now=NOW)
    ((_method, _path, fresh),) = comments.writes
    assert "Out of date" not in fresh["body"]


def test_a_new_commit_with_the_same_verdicts_updates_the_record(fake_github):
    comments, client, report = setup(fake_github)
    shown = record.comment_body(report, DONE).replace(f"`{report.head_sha[:7]}`", "`0000000`")
    comments, client, report = setup(fake_github, [ours(shown)])
    record.publish_comment(client, report, DONE, now=NOW + timedelta(minutes=1))
    assert [w[0] for w in comments.writes] == ["PATCH"]


def test_no_new_comment_when_creation_is_not_allowed(fake_github):
    comments, client, report = setup(fake_github)
    created = []
    assert record.publish_comment(client, report, DONE, now=NOW, allow_create=False) is None
    assert comments.writes == []
    record.publish_comment(client, report, DONE, now=NOW, on_create=lambda: created.append(1))
    assert created == [1]


def test_a_second_concurrent_comment_deletes_itself(fake_github):
    # Record comment review 1, L1: two runs that both found no comment both post one.
    class Racing(Comments):
        def __call__(self, request):
            if request.method == "DELETE":
                self.writes.append(("DELETE", request.url.path, None))
                return httpx.Response(204)
            if request.method == "POST":
                self.writes.append(("POST", request.url.path, json.loads(request.content)))
                self.existing = [
                    ours("<!-- second-source:comment x -->", 3),
                    ours("<!-- second-source:comment y -->", 91),
                ]
                return httpx.Response(201, json={"id": 91})
            return super().__call__(request)

    racing = Racing(fake_github())
    client = GitHubClient(transport=httpx.MockTransport(racing), sleep=lambda _s: None)
    report = check_pull_request(REF, GitHubSource(client, clock=lambda: NOW), now=NOW)
    assert record.publish_comment(client, report, DONE, now=NOW) == 3
    assert [(m, p) for m, p, _b in racing.writes] == [
        ("POST", COMMENTS),
        ("DELETE", "/repos/Octo/App/issues/comments/91"),
    ]


def _only(report, *types, caveats=None):
    """The report with only claims of ``types`` (plus the merge claim), optionally with new
    caveats on them."""
    claims = tuple(c for c in report.claims if c.type in types or c.origin == "merge")
    ids = {c.id for c in claims}
    verdicts = tuple(
        replace(v, caveats=caveats) if caveats is not None else v
        for v in report.verdicts
        if v.claim_id in ids
    )
    return replace(report, claims=claims, verdicts=verdicts)


def test_a_pr_with_nothing_to_flag_gets_a_one_line_comment(fake_github):
    _, _, report = setup(fake_github)
    # Verified (with no caution) and pending claims only.
    quiet = _only(report, "TESTS_PASS", "LINT_OK", "FIXES_ISSUE", caveats=())
    assert record.nothing_to_flag(quiet)
    body = record.comment_body(quiet, DONE)
    assert "**Second Source: 3 verified.**" in body and "### " not in body
    assert "<details><summary>Claims and evidence</summary>" in body
    assert body.count("</details>") == 1
    assert record.decode_record(body)["head_sha"] == report.head_sha
    # A caution, an unverifiable claim or a dispute is shown in full.
    assert not record.nothing_to_flag(_only(report, "TESTS_PASS"))  # NOT_INSPECTED caution
    unverifiable = _only(report, "TESTS_PASS", "LINT_OK", caveats=())
    lint = next(c.id for c in unverifiable.claims if c.type == "LINT_OK")
    unverifiable = replace(
        unverifiable,
        verdicts=tuple(
            replace(v, result=Result.UNVERIFIABLE) if v.claim_id == lint else v
            for v in unverifiable.verdicts
        ),
    )
    assert not record.nothing_to_flag(unverifiable)
    disputed = replace(quiet, labels=("second-source: disputed",))
    assert not record.nothing_to_flag(disputed)
    assert "### 3 verified" in record.comment_body(disputed, DONE)
    # Nothing verified yet: nothing to fold.
    assert not record.nothing_to_flag(_only(report, "FIXES_ISSUE"))


def test_a_cut_quiet_comment_still_closes_its_details(fake_github, monkeypatch):
    _, _, report = setup(fake_github)
    quiet = _only(report, "TESTS_PASS", "LINT_OK", caveats=())
    monkeypatch.setattr(record, "MAX_COMMENT_BYTES", 1_200)
    body = record.comment_body(quiet, DONE)
    assert len(body.encode()) <= 1_200 and "too large to keep here" in body
    assert body.count("<details>") == body.count("</details>") == 1
