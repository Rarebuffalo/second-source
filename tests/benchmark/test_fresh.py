from datetime import date

import pytest

from second_source.benchmark import fresh


class FakeSearch:
    """Answers /search/issues with PRs from the repositories named per agent query."""

    def __init__(self, repos_by_query):
        self.repos_by_query = repos_by_query
        self.queries = []

    def get(self, path, params=None):
        assert path == "/search/issues"
        self.queries.append(params["q"])
        for marker, repos in self.repos_by_query.items():
            if marker in params["q"]:
                hour = params["q"].split("T")[1][:2] if "T" in params["q"] else "day"
                return {
                    "items": [
                        {
                            "html_url": f"https://github.com/{repo}/pull/{hour}",
                            "title": "t",
                            "body": "b",
                            "state": "open",
                            "created_at": "2026-11-25T00:00:00Z",
                            "id": 1,
                            "pull_request": {"merged_at": None},
                        }
                        for repo in repos
                    ]
                }
        return {"items": []}


DAY = date(2026, 11, 25)


def test_draws_at_most_one_pr_per_repo_and_reports_the_shortfall():
    client = FakeSearch({"app/devin": ["a/x", "b/y"], "app/cursor": ["a/x", "c/z"]})
    sample = fresh.discover(client, DAY, per_agent=3, seed=1, agents=["devin", "cursor"])
    repos = [row.url.split("/pull/")[0] for row in sample.rows]
    assert len(repos) == len(set(repos)) == 3  # a/x is drawn once across agents
    assert sample.header["shortfall"] == {"cursor": 2, "devin": 1}
    assert all(f"created:{DAY.isoformat()}" in q and "is:public" in q for q in client.queries)
    # Too few candidates in the sampled hours: one more search, over the whole day.
    assert len(client.queries) == 2 * (fresh.HOURS_PER_AGENT + 1)
    assert sample.header["hours"] == {"devin": [], "cursor": []}


def test_the_draw_is_repeatable_and_skips_excluded_and_own_repos():
    client = FakeSearch({"app/devin": ["a/x", "b/y", "rarebuffalo/second-source"]})
    first = fresh.discover(client, DAY, per_agent=5, seed=7, agents=["devin"])
    again = fresh.discover(client, DAY, per_agent=5, seed=7, agents=["devin"])
    assert [r.url for r in first.rows] == [r.url for r in again.rows]
    assert not any("rarebuffalo" in r.url for r in first.rows)
    excluded = fresh.discover(
        client, DAY, per_agent=5, seed=7, agents=["devin"], exclude={first.rows[0].url}
    )
    assert first.rows[0].url not in [r.url for r in excluded.rows]


def test_unknown_agents_are_refused():
    with pytest.raises(ValueError, match="jules"):
        fresh.discover(FakeSearch({}), DAY, per_agent=1, seed=1, agents=["jules"])


def test_the_collected_day_is_age_days_before_today():
    assert fresh.day_to_collect(date(2026, 11, 29), 3) == DAY.replace(day=26)
