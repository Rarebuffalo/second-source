"""Fresh agent pull requests from GitHub search, for benchmark run 3.

Run 2 drew from AIDev, whose pull requests were months old: GitHub had already deleted the CI
runs of most of them, so "tests pass" could rarely be checked. Run 3 checks pull requests a few
days after they were opened, while the evidence exists, and keeps compact snapshots because
GitHub deletes check runs, workflow runs and commit statuses after at most 90 days on public
repositories (since October 2026).

Search only proposes candidates. Its text queries match loosely ("Generated with Claude Code"
matches any body containing those words), so the check's own agent detection decides: a result
whose detected agent differs from ``dataset_agent`` is not counted for that agent.

Sampling, per agent and day: a few random hours of the day (seeded), the first page of
candidates in each (or the whole day, for an agent with too few), shuffled, at most one pull
request per repository, excluding this project's own repositories. The sample header records
the queries, the hours and the shortfall, so a day's draw can be audited and repeated while
search still returns the same pull requests.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from second_source import __version__
from second_source.benchmark.aidev import AidevPullRequest, repo_of
from second_source.benchmark.redact import redact_secrets
from second_source.benchmark.sample import Sample
from second_source.sources.github.client import GitHubClient, RateLimited

# Candidate queries per agent, measured on 2026-11-26 (public PRs created that day):
# copilot 28, devin 2,087, cursor 1,262, codex 41,901 (branch-name text match), Claude Code
# 267,236 (word match). No query found Jules pull requests; it is left out and reported.
AGENT_QUERIES: dict[str, str] = {
    "claude_code": '"Generated with Claude Code" in:body',
    "codex": "head:codex",
    "copilot": "author:app/copilot-swe-agent",
    "cursor": "author:app/cursor",
    "devin": "author:app/devin-ai-integration",
}
OWN_OWNERS = frozenset({"rarebuffalo"})
HOURS_PER_AGENT = 4
PAGE_SIZE = 50
# Search's default "best match" order put open PRs first: in sampler 1 every Claude Code PR and
# 73% of Cursor PRs were open (accuracy-methodology-1, 2026-12-05). Ordering by creation time
# within the hour is unrelated to whether a PR was later merged or closed.
SEARCH_ORDER = {"sort": "created", "order": "asc"}
SAMPLER_VERSION = 2
SEARCH_PACE_SECONDS = 2.5
SEARCH_BACKOFF_SECONDS = 65
SEARCH_RETRIES = 3
# GitHub allows 30 search requests a minute; one day's draw uses at most
# len(AGENT_QUERIES) * (HOURS_PER_AGENT + 1) = 25, so callers wait a minute between days.
SEARCHES_PER_DAY = len(AGENT_QUERIES) * (HOURS_PER_AGENT + 1)


def discover(
    client: GitHubClient,
    day: date,
    *,
    per_agent: int,
    seed: int,
    agents: list[str] | None = None,
    exclude: set[str] | frozenset[str] = frozenset(),
    sleep: Callable[[float], None] = time.sleep,
) -> Sample:
    """Draw up to ``per_agent`` public agent PRs created on ``day`` for each agent.

    ``exclude`` holds URLs already drawn (earlier days' samples), so no PR is checked twice.
    """
    chosen = agents or sorted(AGENT_QUERIES)
    unknown = sorted(set(chosen) - set(AGENT_QUERIES))
    if unknown:
        raise ValueError(f"no search query for agents: {', '.join(unknown)}")
    rng = random.Random(f"{seed}:{day.isoformat()}")
    rows: list[AidevPullRequest] = []
    hours_used: dict[str, list[int]] = {}
    shortfall: dict[str, int] = {}
    seen_repos: set[str] = set()
    for agent in chosen:
        hours = sorted(rng.sample(range(24), HOURS_PER_AGENT))
        hours_used[agent] = hours
        candidates: list[dict[str, Any]] = []
        for hour in hours:
            candidates.extend(_search(client, AGENT_QUERIES[agent], day, hour, sleep))
        if len({repo_of(c.get("html_url") or "") for c in candidates}) < 2 * per_agent:
            # A low-volume agent (Copilot: about 28 public PRs a day) has too few repositories
            # in a few hours; search the whole day instead.
            candidates = _search(client, AGENT_QUERIES[agent], day, None, sleep)
            hours_used[agent] = []
        rng.shuffle(candidates)
        taken = 0
        for item in candidates:
            if taken >= per_agent:
                break
            url = item.get("html_url") or ""
            if not url or url in exclude:
                continue
            repo = repo_of(url)
            if repo in seen_repos or repo.split("/")[0] in OWN_OWNERS:
                continue
            seen_repos.add(repo)
            rows.append(_row(item, agent))
            taken += 1
        if taken < per_agent:
            shortfall[agent] = per_agent - taken
    header = {
        "source": "github_search",
        "sampler": SAMPLER_VERSION,
        "day": day.isoformat(),
        "seed": seed,
        "per_agent": per_agent,
        "queries": {agent: AGENT_QUERIES[agent] for agent in chosen},
        "hours": hours_used,
        "shortfall": shortfall,
        "max_per_repo": 1,
        "tool_version": __version__,
    }
    return Sample(header=header, rows=tuple(rows), shortfall=shortfall)


def _search(
    client: GitHubClient,
    query: str,
    day: date,
    hour: int | None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """One page of candidates created in that hour of ``day``, or on the whole day."""
    if hour is None:
        window = day.isoformat()
    else:
        window = f"{day.isoformat()}T{hour:02d}:00:00Z..{day.isoformat()}T{hour:02d}:59:59Z"
    q = f"is:pr is:public created:{window} {query}"
    # GitHub allows 30 searches a minute (and fewer when other searches share the token), so
    # pace every search and wait out a limit instead of failing the day: the daily job failed
    # this way from 2026-12-01 to 12-03.
    for attempt in range(SEARCH_RETRIES + 1):
        sleep(SEARCH_PACE_SECONDS)
        try:
            body = client.get("/search/issues", {"q": q, "per_page": PAGE_SIZE, **SEARCH_ORDER})
            break
        except RateLimited:
            if attempt == SEARCH_RETRIES:
                raise
            sleep(SEARCH_BACKOFF_SECONDS)
    items = body.get("items", []) if isinstance(body, dict) else []
    return [item for item in items if isinstance(item, dict) and "pull_request" in item]


def _row(item: dict[str, Any], agent: str) -> AidevPullRequest:
    pull = item.get("pull_request") or {}
    return AidevPullRequest(
        url=item["html_url"],
        agent=agent,
        title=redact_secrets(item.get("title") or ""),
        body=redact_secrets(item.get("body") or ""),
        state=item.get("state") or "",
        created_at=item.get("created_at"),
        merged_at=pull.get("merged_at"),
        id=str(item.get("id") or ""),
    )


def day_to_collect(today: date, age_days: int) -> date:
    """The creation day checked today: old enough for CI to have run, young enough that its
    evidence is complete."""
    return today - timedelta(days=age_days)
