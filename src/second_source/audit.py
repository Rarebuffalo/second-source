"""``second-source audit owner/repo``: check a repository's recent agent pull requests at once.

The repository-level view: which agent PRs made claims, how many were verified, contradicted or
could not be checked, and why. It answers "what would Second Source have said here?" without
installing anything, and it reads only what GitHub still keeps: CI evidence older than the
repository's retention period (at most 90 days on public repositories) is gone, so those claims
come out unverifiable.

Counts follow the check run and the benchmark: only claims the agent wrote (not the implicit
"the merge holds") with high confidence; low-confidence claims are counted apart.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from second_source.action.sweep import recent_pull_requests
from second_source.core.model import Claim, Result
from second_source.pipeline import DIGEST_EVIDENCE, PullRequestReport, check_pull_request
from second_source.report.render import PENDING_TEXT, REASON_TEXT, printable, rows, to_json
from second_source.sources.github.client import GitHubClient, GitHubError, RateLimited
from second_source.sources.github.source import GitHubSource, PullRequestNotFound

DEFAULT_DAYS = 30
DEFAULT_LIMIT = 20
MAX_LIMIT = 200
_ORDER = (Result.VERIFIED, Result.CONTRADICTED, Result.UNVERIFIABLE, Result.PENDING)


def counted(claim: Claim) -> bool:
    """A claim the agent wrote, found with high confidence."""
    return claim.origin != "merge" and claim.attributes.get("confidence", "high") == "high"


@dataclass
class Audit:
    repository: str
    days: int
    reports: list[PullRequestReport] = field(default_factory=list)
    found: int = 0  # agent PRs in the window, before the limit
    errors: list[str] = field(default_factory=list)
    stopped: str = ""  # why the audit stopped early (a rate limit), if it did

    def verdicts(self) -> Counter[Result]:
        return Counter(
            report.verdict_for(claim).result
            for report in self.reports
            for claim in report.claims
            if counted(claim)
        )

    def low_confidence(self) -> int:
        return sum(
            1
            for report in self.reports
            for claim in report.claims
            if claim.origin != "merge" and not counted(claim)
        )

    def reasons(self, result: Result = Result.UNVERIFIABLE) -> Counter[str]:
        """The reasons behind claims with ``result`` (why they could not be checked, or what
        they wait for), across all PRs, in words."""
        return Counter(
            _reason_text(claim.type, reason, result)
            for report in self.reports
            for claim in report.claims
            if counted(claim) and report.verdict_for(claim).result is result
            for reason in report.verdict_for(claim).reasons
        )

    @property
    def contradicted(self) -> bool:
        return self.verdicts()[Result.CONTRADICTED] > 0


def run_audit(
    client: GitHubClient,
    repository: str,
    *,
    days: int = DEFAULT_DAYS,
    limit: int = DEFAULT_LIMIT,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    progress: Callable[[str], None] = lambda _line: None,
) -> Audit:
    """Check up to ``limit`` agent PRs updated in the last ``days`` days, newest first.

    A rate limit stops the audit and keeps what was checked; any other error skips one PR.
    """
    audit = Audit(repository, days)
    refs = recent_pull_requests(client, repository, now=now(), days=days, only_agents=True)
    audit.found = len(refs)
    for index, ref in enumerate(refs[:limit], start=1):
        progress(f"checking {ref} ({index} of {min(limit, len(refs))})")
        try:
            report = check_pull_request(ref, GitHubSource(client), extra_evidence=DIGEST_EVIDENCE)
        except RateLimited:
            audit.stopped = f"GitHub's rate limit was reached at {ref}"
            break
        except (PullRequestNotFound, GitHubError) as error:
            audit.errors.append(f"{ref}: {error}")
            continue
        if report.rate_limited:
            audit.stopped = f"GitHub's rate limit was reached at {ref}"
            break
        audit.reports.append(report)
    return audit


def _reason_text(claim_type: str, reason: str, result: Result) -> str:
    if result is Result.PENDING and (claim_type, reason) in PENDING_TEXT:
        return PENDING_TEXT[(claim_type, reason)]
    return REASON_TEXT.get(reason, reason)


def _counts_line(counts: Counter[Result]) -> str:
    parts = [f"{counts[r]} {r.value.lower()}" for r in _ORDER if counts[r]]
    return ", ".join(parts) if parts else "none"


def _pr_line(report: PullRequestReport) -> str:
    counts = Counter(report.verdict_for(c).result for c in report.claims if counted(c))
    agent = report.agent.agent if report.agent else "unknown"
    shown = _counts_line(counts) if counts else "no claims"
    return f"  #{report.ref.number:<6} {agent:<12} {shown}"


def to_text(audit: Audit) -> str:
    lines = [
        f"Second Source audit of {audit.repository}: agent pull requests updated in the last "
        f"{audit.days} days",
        "",
    ]
    if not audit.found:
        lines.append("No agent pull requests found in that window.")
        return "\n".join(lines)
    shown = len(audit.reports)
    more = f" (the newest {shown} of {audit.found})" if audit.found > shown else ""
    lines.append(f"Checked {shown} agent pull request(s){more}:")
    lines += [_pr_line(report) for report in audit.reports]

    counts = audit.verdicts()
    total = sum(counts.values())
    lines += ["", f"Claims: {total} ({_counts_line(counts)})."]
    if low := audit.low_confidence():
        lines.append(f"Not counted: {low} low-confidence claim(s).")

    # Rows collapse repeated statements, so they are filtered by what they show: contradicted,
    # not the implicit merge claim, not low confidence (rows() marks those in the label).
    contradicted = [
        (report, row)
        for report in audit.reports
        for row in rows(report)
        if row.result is Result.CONTRADICTED
        and row.claim_type != "MERGE_HOLDS"
        and not row.label.endswith("(low confidence)")
    ]
    if contradicted:
        lines += ["", "Contradicted (check each one; open an issue if a verdict is wrong):"]
        for report, row in contradicted:
            url = report.episode.attributes.get("url") or str(report.ref)
            lines.append(f"  {printable(row.label)}: {printable(row.why)}")
            lines.append(f"    {url}")

    if reasons := audit.reasons():
        lines += ["", "Why claims could not be checked:"]
        for reason, count in reasons.most_common(5):
            lines.append(f"  {count:>4}  {reason}")
    if waiting := audit.reasons(Result.PENDING):
        lines += ["", "Still pending (decided later; the Action keeps watching):"]
        for reason, count in waiting.most_common(5):
            lines.append(f"  {count:>4}  {reason}")

    if audit.stopped:
        lines += ["", f"Stopped early: {audit.stopped}. Run again later for the rest."]
    if audit.errors:
        lines += ["", f"Could not check {len(audit.errors)} PR(s):"]
        lines += [f"  {printable(error)}" for error in audit.errors[:5]]
    lines += [
        "",
        "GitHub deletes CI runs after the repository's retention period (at most 90 days on",
        "public repositories), so older claims cannot be checked any more. To check every agent",
        "pull request while its evidence exists, and keep the result: uvx second-source init",
    ]
    return "\n".join(lines)


def to_json_document(audit: Audit) -> dict[str, Any]:
    counts = audit.verdicts()
    return {
        "repository": audit.repository,
        "days": audit.days,
        "agent_pull_requests_found": audit.found,
        "checked": len(audit.reports),
        "claims": {r.value: counts[r] for r in _ORDER},
        "low_confidence_claims": audit.low_confidence(),
        "unverifiable_reasons": dict(audit.reasons().most_common()),
        "pending_reasons": dict(audit.reasons(Result.PENDING).most_common()),
        "stopped": audit.stopped or None,
        "errors": audit.errors,
        "pull_requests": [to_json(report) for report in audit.reports],
    }


def parse_repository(text: str) -> str:
    """``owner/repo`` or a GitHub repository URL, as ``owner/repo``."""
    value = text.strip().removesuffix("/").removesuffix(".git")
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if value.lower().startswith(prefix):
            value = value[len(prefix) :]
    parts = value.split("/")
    ok = len(parts) == 2 and all(
        part and all(ch.isalnum() or ch in "-_." for ch in part) for part in parts
    )
    if not ok:
        raise ValueError(f"not a repository: {text!r} (expected owner/repo)")
    return f"{parts[0]}/{parts[1]}"
