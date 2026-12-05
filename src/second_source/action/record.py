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

Safety (record comment review 1):

- Only a comment written by GitHub Actions (``github-actions[bot]``) that starts with our marker
  is edited, the same rule as the check run. The Action writes comments only with the default
  ``GITHUB_TOKEN`` (see inputs.py): GitHub starts no workflow for events that token causes, and
  another token would post as another account.
- Ordering: the caller writes the comment only when the check run accepted the report (the
  check run's ``external_id`` is the authority), and the comment's own header time is a second
  guard.
- PR text in the comment is inside code spans, and the comment is cut only at line ends, so a
  cut never leaves a span open (``@mentions`` and images in PR text stay inert).
- A comment that went out of date (a new commit, a claim removed) says so at the top.
- The record is decoded only if it is the comment's last line, appears once, matches its hash,
  inflates within a bound and parses as a record; anything else is None, never an exception.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from collections.abc import Callable
from datetime import datetime
from typing import Any

from second_source import __version__
from second_source.action.commands import DISPUTED_LABEL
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
# GitHub limits a comment body to 65,536 characters; budgeting bytes is safe whichever unit it
# counts (record comment review 1, L4).
MAX_COMMENT_BYTES = 65_000
MAX_RECORD = 4 << 20  # bytes a decoded record may inflate to
MAX_DEPTH = 32  # nesting a record may have; real records nest about 6 deep
COMMENT_PAGES = 10  # comments are listed 100 per page
_HEADER = re.compile(r"^<!-- second-source:comment checked_at=(\S+) -->")
_RECORD_ANY = re.compile(r"<!-- second-source:record v1 ")
_RECORD = re.compile(
    r"\n<!-- second-source:record v1 sha256:([0-9a-f]{64}) ([A-Za-z0-9_=-]+) -->\Z"
)
_CHECK_TIME = re.compile(r", checked \d{4}-\d\d-\d\d \d\d:\d\d UTC\.")
_STALE_LINE = re.compile(r"^> \*\*Out of date\.\*\*[^\n]*\n", re.MULTILINE)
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
    """The record in a comment body, or None when it is absent, ambiguous or damaged.

    The record must be the body's last line and appear exactly once, so a forged record placed
    earlier (in quoted text, say) is never read. The hash detects damage, not tampering:
    whoever can edit the comment can recompute it. Read only comments that passed the author
    and marker check.
    """
    found = _RECORD.search(comment)
    if found is None or len(_RECORD_ANY.findall(comment)) != 1:
        return None
    inflate = zlib.decompressobj()
    try:
        # Bounded: a comment anyone could have written must not inflate without limit.
        raw = inflate.decompress(base64.urlsafe_b64decode(found.group(2)), MAX_RECORD)
    except (ValueError, zlib.error):
        return None
    if inflate.unconsumed_tail or hashlib.sha256(raw).hexdigest() != found.group(1):
        return None
    if _depth(raw) > MAX_DEPTH:
        return None  # json.loads would recurse once per level
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("format") != RECORD_FORMAT:
        return None
    if not isinstance(record.get("report"), dict) or not isinstance(record.get("evidence"), list):
        return None
    return record


def _depth(raw: bytes) -> int:
    """Maximum bracket nesting, counting brackets inside strings too (an overestimate, which
    errs towards refusing)."""
    depth = deepest = 0
    for byte in raw:
        if byte in (0x5B, 0x7B):  # [ {
            depth += 1
            deepest = max(deepest, depth)
        elif byte in (0x5D, 0x7D):  # ] }
            depth -= 1
    return deepest


def _cut_at_lines(text: str, budget: int) -> str:
    """Whole lines of ``text`` within ``budget`` bytes. A table row and a code span never span
    lines (code_span removes newlines), so a cut never leaves PR text outside a span."""
    if len(text.encode()) <= budget:
        return text
    kept, used = [], 0
    for line in text.split("\n"):
        size = len(line.encode()) + 1
        if used + size > budget:
            break
        kept.append(line)
        used += size
    return "\n".join(kept)


def nothing_to_flag(report: PullRequestReport) -> bool:
    """At least one claim the agent wrote is verified and the rest are verified or still
    pending, with no caution and no dispute. The comment is then one line with the details
    folded away (R0 market review: noise is the first reason a workflow is removed); anything
    contradicted, unverifiable, cautioned or disputed is shown in full."""
    if DISPUTED_LABEL in report.labels:
        return False
    written = [report.verdict_for(claim) for claim in report.claims if claim.origin != "merge"]
    return (
        any(v.result is Result.VERIFIED for v in written)
        and all(v.result in (Result.VERIFIED, Result.PENDING) for v in written)
        and not any(v.caveats for v in written)
    )


def comment_body(report: PullRequestReport, outcome: Outcome) -> str:
    header = f"{COMMENT_MARKER} checked_at={report.checked_at.isoformat()} -->"
    quiet = nothing_to_flag(report)
    details = summary_markdown(report)
    commit = report.head_sha[:7] if report.head_sha else "unknown"
    when = report.checked_at.strftime("%Y-%m-%d %H:%M UTC")
    stamp = f"\n\n<sub>For commit `{commit}`, checked {when}.</sub>"
    footer = f"\n\n<sub>{RETENTION_NOTE}</sub>"
    record = f"\n{RECORD_START}{encode_record(build_record(report))}{RECORD_END}"

    def readable(text: str) -> str:
        if quiet:
            return (
                f"**Second Source: {outcome.title}.**\n\n<details><summary>Claims and "
                f"evidence</summary>\n\n{text}\n\n</details>"
            )
        return f"### {outcome.title}\n\n{text}"

    body = f"{header}\n{readable(details)}{stamp}{footer}{record}"
    if len(body.encode()) > MAX_COMMENT_BYTES:
        # Too large to keep whole (a PR with hundreds of evidence records): keep the readable
        # part, cut at a line end, and say so, rather than fail or cut the record mid-way. The
        # cut is made inside the folded part, so its closing tag is never cut off.
        footer = f"\n\n<sub>{RETENTION_NOTE} The evidence was too large to keep here.</sub>"
        cut = "\n\n_(truncated)_"
        frame = readable("")
        budget = MAX_COMMENT_BYTES - len(f"{header}\n{frame}{stamp}{footer}{cut}".encode())
        kept = _cut_at_lines(details, budget)
        body = f"{header}\n{readable(kept + (cut if kept != details else ''))}{stamp}{footer}"
    return body


def worth_a_comment(report: PullRequestReport, outcome: Outcome) -> bool:
    """A settled verdict on at least one claim the agent wrote. While CI is still awaited the
    check run shows progress, and a PR whose only claim is the implicit "the merge holds" has
    nothing to keep beyond what GitHub keeps (its merge and any revert are permanent)."""
    if outcome.status != "completed":
        return False
    written = [claim for claim in report.claims if claim.origin != "merge"]
    return any(report.verdict_for(claim).result is not Result.PENDING for claim in written)


def _shown_at(body: str) -> datetime | None:
    found = _HEADER.match(body)
    if found is None:
        return None
    try:
        shown = datetime.fromisoformat(found.group(1))
    except ValueError:
        return None
    return shown if shown.tzinfo is not None else None


def _ours(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Our comments, oldest first."""
    found = [
        c
        for c in comments
        if (c.get("user") or {}).get("login") == BOT_LOGIN
        and str(c.get("body") or "").startswith(COMMENT_MARKER)
    ]
    return sorted(found, key=lambda c: int(c["id"]))


def _out_of_date(body: str, report: PullRequestReport) -> str:
    """``body`` with a line at the top saying it no longer matches the pull request."""
    commit = report.head_sha[:7] if report.head_sha else "a newer commit"
    note = (
        f"> **Out of date.** The pull request changed after this result (now at `{commit}`); "
        "it is updated once a new result is settled.\n"
    )
    first, _, rest = body.partition("\n")
    return f"{first}\n{note}{_STALE_LINE.sub('', rest, count=1)}"


def publish_comment(
    client: GitHubClient,
    report: PullRequestReport,
    outcome: Outcome,
    *,
    now: datetime,
    allow_create: bool = True,
    on_create: Callable[[], None] = lambda: None,
) -> int | None:
    """Create, update or mark out of date the record comment; return its id, or None when there
    is none.

    ``allow_create`` False only edits an existing comment (the caller limits how many new
    comments one run posts, since each notifies the PR's subscribers).
    """
    worth = worth_a_comment(report, outcome)
    base = f"/repos/{report.ref.owner}/{report.ref.repo}/issues"
    listing = f"{base}/{report.ref.number}/comments"
    ours = _ours(client.get_paginated(listing, {"per_page": 100}, max_pages=COMMENT_PAGES))
    if not ours:
        if not (worth and allow_create):
            return None
        created = int(client.post(listing, {"body": comment_body(report, outcome)})["id"])
        on_create()
        return _keep_oldest(client, base, listing, created)
    comment = ours[0]
    current = str(comment.get("body") or "")
    shown = _shown_at(current)
    if shown is not None and report.checked_at < shown <= now + CLOCK_SKEW:
        return int(comment["id"])  # a newer report is already shown
    if worth:
        body = comment_body(report, outcome)
        changed = _without_header(current) != _without_header(body)
    else:
        # Nothing settled to show (a new commit still in CI, or the claims are gone): keep the
        # last result, but say at the top that it no longer matches the PR.
        body = _out_of_date(current, report)
        changed = body != current
    if changed:
        client.patch(f"{base}/comments/{comment['id']}", {"body": body})
    return int(comment["id"])


def _keep_oldest(client: GitHubClient, base: str, listing: str, created: int) -> int:
    """Two runs that both found no comment both post one; the newer one deletes its own, so
    exactly one remains (record comment review 1, L1)."""
    ours = _ours(client.get_paginated(listing, {"per_page": 100}, max_pages=COMMENT_PAGES))
    oldest = int(ours[0]["id"]) if ours else created
    if oldest != created:
        client.delete(f"{base}/comments/{created}")
    return oldest


def _without_header(body: str) -> str:
    """What a reader sees, without the header line (its time), the check time in the commit
    line and the record (which holds ``checked_at``): all change on every run. The commit
    itself is kept, so a new head commit with the same verdicts still updates the record."""
    visible = _RECORD.sub("", body.split("\n", 1)[-1])
    return _CHECK_TIME.sub("", visible)
