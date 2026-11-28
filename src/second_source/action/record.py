"""The record comment: one comment per agent pull request that keeps the verdicts and their
evidence after GitHub deletes its own copy.

Since October 2026 GitHub deletes check runs, workflow runs and commit statuses after the
repository's retention period (at most 90 days on public repositories), and the Action's check
run goes with them. Pull request comments are kept. So the Action writes, and then edits in
place, one comment that holds:

- the readable report (the check run's table and "Evidence at a glance"), and
- a hidden, versioned machine record: the report as JSON (verdicts with each check's
  inputs hash) and a compact snapshot of the evidence records, compressed and encoded.

What this record is, and is not (stage S0 in the long-term study): it is *consistent* (the
verdicts follow from the stored evidence, which a later version can replay) but not signed. A
repository writer can edit the comment, and the documentation says so.

Safety: only a comment written by GitHub Actions (``github-actions[bot]``) that starts with our
marker is ever edited, the same rule as the check run, so a look-alike comment written by
someone else is ignored. An older report never replaces a newer one. GitHub does not start
workflows for events caused by the Action's own token, so the comment cannot trigger a run.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from datetime import datetime
from typing import Any

from second_source import __version__
from second_source.action.publish import CLOCK_SKEW, Outcome, summary_markdown
from second_source.core.model import Result
from second_source.packs import coding
from second_source.pipeline import PullRequestReport
from second_source.report.render import evidence_snapshot, to_json
from second_source.sources.github.client import GitHubClient

RECORD_FORMAT = "second-source-record/1"
COMMENT_MARKER = "<!-- second-source:comment"
RECORD_START = "<!-- second-source:record v1 "
RECORD_END = " -->"
BOT_LOGIN = "github-actions[bot]"
MAX_COMMENT = 65_000  # GitHub limits a comment body to 65,536 characters
MAX_RECORD = 4 << 20  # bytes a decoded record may inflate to
_HEADER = re.compile(r"^<!-- second-source:comment checked_at=(\S+) -->")
_RECORD = re.compile(r"<!-- second-source:record v1 sha256:([0-9a-f]{64}) ([A-Za-z0-9_=-]+) -->")
RETENTION_NOTE = (
    "GitHub deletes check runs and workflow runs after the repository's retention period "
    "(at most 90 days on public repositories), and this PR's check goes with them. This "
    "comment keeps the verdicts and the evidence they came from."
)


def build_record(report: PullRequestReport) -> dict[str, Any]:
    """The machine record: what was checked, with which code, against which evidence."""
    return {
        "format": RECORD_FORMAT,
        "tool_version": __version__,
        "pack_version": coding.load().version,
        "head_sha": report.head_sha,
        "report": to_json(report),
        "evidence": evidence_snapshot(report),
    }


def encode_record(record: dict[str, Any]) -> str:
    """``sha256:<hex of the JSON> <url-safe base64 of the zlib-compressed JSON>``."""
    raw = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    digest = hashlib.sha256(raw).hexdigest()
    packed = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii")
    return f"sha256:{digest} {packed}"


def decode_record(comment: str) -> dict[str, Any] | None:
    """The record in a comment body, or None when there is none or it does not match its hash.

    The hash detects damage, not tampering: whoever can edit the comment can recompute it.
    """
    found = _RECORD.search(comment)
    if found is None:
        return None
    inflate = zlib.decompressobj()
    try:
        # Bounded: a comment anyone could have written must not inflate without limit.
        raw = inflate.decompress(base64.urlsafe_b64decode(found.group(2)), MAX_RECORD)
    except (ValueError, zlib.error):
        return None
    if inflate.unconsumed_tail or hashlib.sha256(raw).hexdigest() != found.group(1):
        return None
    record = json.loads(raw)
    return record if isinstance(record, dict) else None


def comment_body(report: PullRequestReport, outcome: Outcome) -> str:
    header = f"{COMMENT_MARKER} checked_at={report.checked_at.isoformat()} -->"
    readable = f"### Second Source: {outcome.title}\n\n{summary_markdown(report)}"
    footer = f"\n\n<sub>{RETENTION_NOTE}</sub>"
    record = f"\n{RECORD_START}{encode_record(build_record(report))}{RECORD_END}"
    body = f"{header}\n{readable}{footer}{record}"
    if len(body) > MAX_COMMENT:
        # Too large to keep whole (a PR with hundreds of evidence records): keep the readable
        # part and say so, rather than fail or cut the record mid-way.
        footer = f"\n\n<sub>{RETENTION_NOTE} The evidence was too large to keep here.</sub>"
        body = f"{header}\n{readable}"[: MAX_COMMENT - len(footer)] + footer
    return body


def worth_a_comment(report: PullRequestReport, outcome: Outcome) -> bool:
    """A settled verdict on at least one claim the agent wrote. While CI is still awaited the
    check run shows progress, and a PR whose only claim is the implicit "the merge holds" has
    nothing to keep beyond what GitHub keeps (its merge and any revert are permanent)."""
    if outcome.status != "completed":
        return False
    written = [claim for claim in report.claims if claim.origin != "merge"]
    return any(report.verdict_for(claim).result is not Result.PENDING for claim in written)


def _shown_at(comment: dict[str, Any]) -> datetime | None:
    found = _HEADER.match(str(comment.get("body") or ""))
    if found is None:
        return None
    try:
        shown = datetime.fromisoformat(found.group(1))
    except ValueError:
        return None
    return shown if shown.tzinfo is not None else None


def publish_comment(
    client: GitHubClient,
    report: PullRequestReport,
    outcome: Outcome,
    *,
    now: datetime,
) -> int | None:
    """Create or update the record comment; return its id, or None when nothing was written."""
    if not worth_a_comment(report, outcome):
        return None
    base = f"/repos/{report.ref.owner}/{report.ref.repo}/issues"
    body = comment_body(report, outcome)
    comments = client.get_paginated(f"{base}/{report.ref.number}/comments", {"per_page": 100})
    ours = [
        c
        for c in comments
        if (c.get("user") or {}).get("login") == BOT_LOGIN
        and str(c.get("body") or "").startswith(COMMENT_MARKER)
    ]
    if not ours:
        created = client.post(f"{base}/{report.ref.number}/comments", {"body": body})
        return int(created["id"])
    comment = ours[0]
    shown = _shown_at(comment)
    if shown is not None and report.checked_at < shown <= now + CLOCK_SKEW:
        return int(comment["id"])  # a newer report is already shown
    if _without_header(str(comment.get("body") or "")) == _without_header(body):
        return int(comment["id"])  # nothing changed: no edit, no notification
    client.patch(f"{base}/comments/{comment['id']}", {"body": body})
    return int(comment["id"])


def _without_header(body: str) -> str:
    """The body without the first line (its time) and the record's hash and data, which change
    on every run because the record holds ``checked_at``: compare what a reader sees."""
    return _RECORD.sub("", body.split("\n", 1)[-1])
