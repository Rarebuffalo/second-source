"""``second-source bench``: reproduce the Agent Claim Truth benchmark (docs/benchmark.md).

    second-source bench sample  --per-agent 200 --seed 1 --max-per-repo 3 -o s.jsonl
    second-source bench discover --age-days 3 --per-agent 15 --seed 3 -o day.jsonl  (run 3)
    second-source bench commits s.jsonl -o commits.jsonl [--per-pr 5]
    second-source bench run     s.jsonl -o results.jsonl [--limit 10] [--anonymous]
    second-source bench facts   results.jsonl -o facts.jsonl   (diff counts for old records)
    second-source bench rescore results.jsonl [--facts facts.jsonl] -o rescored.jsonl
    second-source bench summarize results.jsonl -o summary/
    second-source bench golden  cases.jsonl [--split dev|test|all]

Each step reads the previous step's file, so a run can be stopped and resumed at any point.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TextIO

import yaml

from second_source.benchmark import fresh, golden, stats
from second_source.benchmark.aidev import AidevClient, AidevError, repo_of
from second_source.benchmark.aidev_local import ParquetAidev
from second_source.benchmark.rescore import (
    AlreadyRescored,
    fetch_file_facts,
    needs_file_facts,
    rescore_all,
)
from second_source.benchmark.runner import read_results, run_benchmark
from second_source.benchmark.sample import (
    DRAWS_PER_ROW,
    FILTERS,
    draw_sample,
    read_sample,
    write_sample,
)
from second_source.packs import coding
from second_source.packs.coding import diff_facts
from second_source.sources.github.auth import TokenResult
from second_source.sources.github.client import (
    GitHubClient,
    GitHubError,
    NotFound,
    RateLimited,
)
from second_source.sources.github.source import GitHubSource

EXIT_OK = 0
EXIT_ERROR = 2


@dataclass(frozen=True)
class BenchContext:
    """Everything the bench commands touch outside the process, injectable for tests."""

    client_factory: Callable[[str | None, bool], GitHubClient]
    token_resolver: Callable[[Mapping[str, str] | None], TokenResult]
    aidev_factory: Callable[[], AidevClient]
    env: Mapping[str, str] | None
    out: TextIO
    err: TextIO


def add_parser(commands: argparse._SubParsersAction) -> None:
    bench = commands.add_parser("bench", help="run the Agent Claim Truth benchmark")
    steps = bench.add_subparsers(dest="bench_command", required=True)

    sample = steps.add_parser("sample", help="draw an agent-stratified sample from AIDev")
    sample.add_argument("--per-agent", type=int, required=True)
    sample.add_argument("--seed", type=int, required=True)
    sample.add_argument("--filter", choices=sorted(FILTERS), default="merged_with_body")
    sample.add_argument("--agents", help="comma-separated agent names (default: all)")
    sample.add_argument(
        "--exclude-from",
        type=Path,
        action="append",
        default=[],
        help="JSON Lines file whose records' url fields are skipped (repeatable)",
    )
    sample.add_argument(
        "--exclude-repos-from",
        type=Path,
        action="append",
        default=[],
        help="JSON Lines file whose records' repositories are skipped entirely (repeatable)",
    )
    sample.add_argument(
        "--max-per-repo",
        type=int,
        help="at most this many PRs per repository per agent (default: no cap)",
    )
    sample.add_argument(
        "--draws-per-row",
        type=int,
        default=DRAWS_PER_ROW,
        help="rows read per wanted row before an agent's quota gives up (default "
        f"{DRAWS_PER_ROW}; raise it with --parquet, where reads are free)",
    )
    sample.add_argument(
        "--parquet",
        type=Path,
        help="read AIDev from this downloaded pull_request Parquet file instead of the "
        "dataset viewer API (same rows; needs `uv sync --extra local`)",
    )
    sample.add_argument("-o", "--output", type=Path, required=True)

    discover = steps.add_parser(
        "discover", help="sample fresh public agent PRs from GitHub search (run 3)"
    )
    when = discover.add_mutually_exclusive_group(required=True)
    when.add_argument("--day", type=date.fromisoformat, help="creation day, YYYY-MM-DD (UTC)")
    when.add_argument("--age-days", type=int, help="the day this many days before today (UTC)")
    discover.add_argument("--per-agent", type=int, required=True)
    discover.add_argument("--seed", type=int, required=True)
    discover.add_argument("--agents", help="comma-separated agent names (default: all)")
    discover.add_argument(
        "--exclude-from",
        type=Path,
        action="append",
        default=[],
        help="sample files whose PRs must not be drawn again (repeatable)",
    )
    discover.add_argument("-o", "--output", type=Path, required=True)

    commits = steps.add_parser(
        "commits", help="add each sampled PR's commit messages from AIDev (for labelling)"
    )
    commits.add_argument("sample", type=Path)
    commits.add_argument("--per-pr", type=int, default=5, help="first N commits of each PR")
    commits.add_argument("-o", "--output", type=Path, required=True)

    run = steps.add_parser("run", help="check every sampled PR (resumable)")
    run.add_argument("sample", type=Path)
    run.add_argument("-o", "--output", type=Path, required=True)
    run.add_argument("--limit", type=int, help="check at most this many new PRs")
    run.add_argument("--anonymous", action="store_true", help="never use a GitHub token")
    run.add_argument("--no-cache", action="store_true", help="do not use the on-disk cache")

    facts = steps.add_parser(
        "facts", help="re-read diff counts for results whose counts came from other code"
    )
    facts.add_argument("results", type=Path)
    facts.add_argument("-o", "--output", type=Path, required=True)
    facts.add_argument("--no-cache", action="store_true", help="do not use the on-disk cache")

    rescore = steps.add_parser("rescore", help="recompute verdicts offline with the current code")
    rescore.add_argument("results", type=Path)
    rescore.add_argument("--facts", type=Path, help="diff counts from `bench facts`")
    rescore.add_argument("-o", "--output", type=Path, required=True)

    summarize = steps.add_parser("summarize", help="write summary.json and summary.md")
    summarize.add_argument("results", type=Path)
    summarize.add_argument("-o", "--output", type=Path, required=True, help="output directory")

    merge = steps.add_parser(
        "merge-labels", help="merge two labellers' files into golden cases (with adjudications)"
    )
    merge.add_argument("sample", type=Path)
    merge.add_argument("--a", type=Path, action="append", required=True, help="labeller A file")
    merge.add_argument("--b", type=Path, action="append", required=True, help="labeller B file")
    merge.add_argument("--adjudications", type=Path, help="JSON: {url: {expected, reason}}")
    merge.add_argument("-o", "--output", type=Path, required=True)

    rules = steps.add_parser("rules", help="precision of each extraction rule on a golden set")
    rules.add_argument("cases", type=Path)
    rules.add_argument("--split", choices=[golden.DEV, golden.TEST, "all"], default=golden.DEV)
    rules.add_argument("--select", type=Path, help="write the trusted rules to this YAML file")
    rules.add_argument("--min-hits", type=int, default=5)
    rules.add_argument("--min-precision", type=float, default=0.95)

    score = steps.add_parser("golden", help="score extraction against a labelled golden set")
    score.add_argument("cases", type=Path)
    score.add_argument("--split", choices=[golden.DEV, golden.TEST, "all"], default=golden.DEV)
    score.add_argument(
        "--high-confidence",
        action="store_true",
        help="count only claims found by trusted rules (what the benchmark publishes)",
    )


def run_command(args: argparse.Namespace, context: BenchContext) -> int:
    handlers = {
        "sample": _sample,
        "discover": _discover,
        "commits": _commits,
        "run": _run,
        "facts": _facts,
        "rescore": _rescore,
        "summarize": _summarize,
        "golden": _golden,
        "merge-labels": _merge_labels,
        "rules": _rules,
    }
    return handlers[args.bench_command](args, context)


def _sample(args: argparse.Namespace, context: BenchContext) -> int:
    agents = [a.strip() for a in args.agents.split(",")] if args.agents else None
    exclude = {url for path in args.exclude_from for url in _urls_in(path)}
    exclude_repos = {repo_of(url) for path in args.exclude_repos_from for url in _urls_in(path)}
    try:
        source = ParquetAidev(args.parquet) if args.parquet else context.aidev_factory()
        with source as client:
            sample = draw_sample(
                client,
                per_agent=args.per_agent,
                seed=args.seed,
                filter_name=args.filter,
                agents=agents,
                exclude=exclude,
                exclude_repos=exclude_repos,
                max_per_repo=args.max_per_repo,
                draws_per_row=args.draws_per_row,
            )
    except (AidevError, ValueError) as error:
        print(f"error: {error}", file=context.err)
        return EXIT_ERROR
    write_sample(sample, args.output)
    print(f"wrote {len(sample.rows)} pull requests to {args.output}", file=context.out)
    if sample.shortfall:
        print(f"note: not enough matching rows for {sample.shortfall}", file=context.err)
    return EXIT_OK


def _discover(args: argparse.Namespace, context: BenchContext) -> int:
    day = args.day or fresh.day_to_collect(datetime.now(UTC).date(), args.age_days)
    agents = [a.strip() for a in args.agents.split(",")] if args.agents else None
    exclude = {url for path in args.exclude_from if path.exists() for url in _urls_in(path)}
    token = context.token_resolver(context.env)
    if token.token is None:
        print("error: GitHub search needs a token (GITHUB_TOKEN or gh login)", file=context.err)
        return EXIT_ERROR
    try:
        with context.client_factory(token.token, False) as client:
            sample = fresh.discover(
                client,
                day,
                per_agent=args.per_agent,
                seed=args.seed,
                agents=agents,
                exclude=exclude,
            )
    except (GitHubError, ValueError) as error:
        print(f"error: {error}", file=context.err)
        return EXIT_ERROR
    write_sample(sample, args.output)
    print(
        f"wrote {len(sample.rows)} pull requests created {day} to {args.output}", file=context.out
    )
    if sample.shortfall:
        print(f"note: fewer candidates than asked for {sample.shortfall}", file=context.err)
    return EXIT_OK


def _commits(args: argparse.Namespace, context: BenchContext) -> int:
    """One JSON line per sampled PR: url, agent and its first ``--per-pr`` commit messages."""
    sample = read_sample(args.sample)
    missing = [row.url for row in sample.rows if not row.id]
    if missing:
        print(f"error: {len(missing)} rows have no AIDev id; redraw the sample", file=context.err)
        return EXIT_ERROR
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with context.aidev_factory() as client, args.output.open("w", encoding="utf-8") as out:
            for row in sample.rows:
                messages = client.commit_messages(row.id)[: args.per_pr]
                record = {"url": row.url, "agent": row.agent, "commits": messages}
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
    except (AidevError, ValueError) as error:
        print(f"error: {error}", file=context.err)
        return EXIT_ERROR
    print(f"wrote commit messages for {len(sample.rows)} PRs to {args.output}", file=context.out)
    return EXIT_OK


def _urls_in(path: Path) -> set[str]:
    """URLs of the records in a JSON Lines file (a sample's header record has none)."""
    with path.open(encoding="utf-8") as handle:
        records = (json.loads(line) for line in handle if line.strip())
        return {record["url"] for record in records if "url" in record}


def _run(args: argparse.Namespace, context: BenchContext) -> int:
    rows = read_sample(args.sample).rows
    token = TokenResult(None, "none") if args.anonymous else context.token_resolver(context.env)
    if token.token is None:
        print(
            "note: no GitHub token, so only about 10 PRs per hour can be checked", file=context.err
        )
    with context.client_factory(token.token, not args.no_cache) as client:
        summary = run_benchmark(
            rows,
            args.output,
            source=GitHubSource(client),
            limit=args.limit,
            progress=lambda message: print(message, file=context.err),
        )
    print(
        f"checked {summary.checked}, errors {summary.errors}, "
        f"already done {summary.skipped}"
        + (f"; stopped: {summary.stopped}" if summary.stopped else ""),
        file=context.out,
    )
    return EXIT_OK


def _facts(args: argparse.Namespace, context: BenchContext) -> int:
    """Resumable like ``run``: PRs already in the output are skipped; a rate limit stops it."""
    # Facts made by other code are as stale as the snapshot's own; fetch those again.
    done = {
        r["url"]
        for r in (_records(args.output) if args.output.exists() else [])
        if r.get("facts_version") == diff_facts.FACTS_VERSION or "error" in r
    }
    todo = [
        r["url"] for r in read_results(args.results) if needs_file_facts(r) and r["url"] not in done
    ]
    token = context.token_resolver(context.env)
    if token.token is None:
        print("note: no GitHub token, so only about 60 PRs per hour", file=context.err)
    print(f"{len(todo)} PR(s) to re-read, {len(done)} already done", file=context.err)
    fetched = stopped = 0
    with (
        context.client_factory(token.token, not args.no_cache) as client,
        args.output.open("a", encoding="utf-8") as handle,
    ):
        for url in todo:
            try:
                record = fetch_file_facts(client, url)
            except RateLimited:
                stopped = 1
                break
            except NotFound:
                record = {"url": url, "error": "not_found"}
            except GitHubError as error:  # not recorded, so the next run retries it
                print(f"error  {url}: {error}", file=context.err)
                continue
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            fetched += 1
            # Progress on every PR, like `run`: a silent run of thousands of requests looks hung.
            print(f"ok     {fetched}/{len(todo)} {url}", file=context.err)
    left = len(todo) - fetched  # includes PRs that failed and will be retried
    print(
        f"fetched {fetched}, left {left}"
        + ("; stopped: GitHub rate limit reached, run again later" if stopped else ""),
        file=context.out,
    )
    return EXIT_OK


def _rescore(args: argparse.Namespace, context: BenchContext) -> int:
    facts: dict[str, dict] = {}
    if args.facts:
        facts = {
            r["url"]: r
            for r in _records(args.facts)
            if r.get("facts_version") == diff_facts.FACTS_VERSION
        }
    records = read_results(args.results)
    try:
        rescored, mismatches = rescore_all(records, facts, pack_version=coding.load().version)
    except AlreadyRescored as error:
        print(f"error: {error}; re-score the original results file", file=context.err)
        return EXIT_ERROR
    with args.output.open("w", encoding="utf-8") as handle:
        for record in rescored:
            handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
    missing = sum(needs_file_facts(r) and r["url"] not in facts for r in records)
    errors = sum("rescore_error" in r for r in rescored)
    print(
        f"re-scored {len(rescored)} results; {len(facts)} with re-read diff counts, "
        f"{missing} still without them (shown as not inspected); "
        f"{mismatches} claim(s) could not be reproduced (now unverifiable), "
        f"{errors} record(s) could not be rebuilt (RESCORE_ERROR)",
        file=context.out,
    )
    return EXIT_OK


def _summarize(args: argparse.Namespace, context: BenchContext) -> int:
    summary = stats.summarize(read_results(args.results))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (args.output / "summary.md").write_text(stats.to_markdown(summary), encoding="utf-8")
    print(f"wrote summary.json and summary.md to {args.output}", file=context.out)
    return EXIT_OK


def _golden(args: argparse.Namespace, context: BenchContext) -> int:
    cases = golden.load_cases(args.cases)
    if args.split != "all":
        cases = golden.in_split(cases, args.split)
    print(f"{len(cases)} cases ({args.split})", file=context.out)
    print(golden.score(cases, high_only=args.high_confidence).report(), file=context.out)
    return EXIT_OK


def _merge_labels(args: argparse.Namespace, context: BenchContext) -> int:
    """Merge labels; print agreement and every unresolved disagreement for adjudication."""
    rows = [pull.to_dict() for pull in read_sample(args.sample).rows]
    labels_a = {r["url"]: r for path in args.a for r in _records(path)}
    labels_b = {r["url"]: r for path in args.b for r in _records(path)}
    adjudications = (
        json.loads(args.adjudications.read_text(encoding="utf-8")) if args.adjudications else {}
    )
    try:
        result = golden.merge_labels(rows, labels_a, labels_b, adjudications)
    except ValueError as error:
        print(f"error: {error}", file=context.err)
        return EXIT_ERROR
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        for record in result.records:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    print(
        f"exact agreement {result.exact_agreement}/{result.total}; "
        f"wrote {len(result.records)} cases; unresolved {len(result.unresolved)}",
        file=context.out,
    )
    kappas = ", ".join(
        f"{kind} {value:.3f}" if value is not None else f"{kind} n/a"
        for kind, value in result.kappa.items()
    )
    print(f"Cohen's kappa per type: {kappas}", file=context.out)
    for record in result.unresolved:
        summary = {k: record[k] for k in ("url", "labeller_a", "labeller_b", "notes_a", "notes_b")}
        print(json.dumps(summary, ensure_ascii=False), file=context.out)
    return EXIT_OK


def _records(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _rules(args: argparse.Namespace, context: BenchContext) -> int:
    cases = golden.load_cases(args.cases)
    if args.split != "all":
        cases = golden.in_split(cases, args.split)
    print(f"{len(cases)} cases ({args.split})", file=context.out)
    metrics = golden.score_rules(cases)
    print(golden.rules_report(metrics), file=context.out)
    if args.select:
        trusted = golden.select_trusted(
            metrics, min_hits=args.min_hits, min_precision=args.min_precision
        )
        document = {
            "selected_on": {
                "cases": args.cases.name,
                "split": args.split,
                "size": len(cases),
                "min_hits": args.min_hits,
                "min_precision": args.min_precision,
            },
            "trusted": trusted,
        }
        args.select.write_text(
            TRUSTED_HEADER + yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
        )
        print(f"wrote {len(trusted)} trusted rules to {args.select}", file=context.out)
    return EXIT_OK


TRUSTED_HEADER = """\
# Extraction rules trusted for the benchmark: each fired at least min_hits times on the
# selection split with at least min_precision precision. Claims from other rules are kept but
# marked low confidence. Generated by `second-source bench rules --select`; do not edit by hand.
"""
