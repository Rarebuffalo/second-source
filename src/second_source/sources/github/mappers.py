"""Pure functions that turn GitHub API JSON into Second Source objects.

No network and no clock: given the same JSON they always return the same result, so they
are tested exhaustively with fixtures. The shapes produced here are the coding pack's evidence
contract (docs/packs/coding.md); keep the two in sync.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from second_source.core.model import Episode, Evidence
from second_source.packs.coding import diff_facts
from second_source.packs.coding.detection import PullRequestSignals
from second_source.packs.coding.extract import TextSource

Json = dict[str, Any]


def parse_time(value: str | None) -> datetime | None:
    """GitHub timestamps look like ``2026-11-20T09:00:00Z``; return an aware datetime."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _required_time(value: str | None, field: str) -> datetime:
    parsed = parse_time(value)
    if parsed is None:
        raise ValueError(f"GitHub response is missing {field}")
    return parsed


def _without_none(values: dict[str, Any]) -> dict[str, Any]:
    """Drop missing values: the contract expresses "no value" as an absent key."""
    return {key: value for key, value in values.items() if value is not None}


# ---- the pull request itself -----------------------------------------------------------------


def episode_from_pull(pull: Json, agent: str) -> Episode:
    repo = pull["base"]["repo"]["full_name"]
    return Episode(
        id=f"{repo.lower()}#{pull['number']}",
        kind="pull_request",
        agent=agent,
        opened_at=_required_time(pull.get("created_at"), "created_at"),
        closed_at=parse_time(pull.get("closed_at")),
        attributes=_without_none(
            {
                "repo": repo.lower(),
                "number": pull["number"],
                "url": pull.get("html_url"),
                "head_branch": pull["head"].get("ref"),
                "base_branch": pull["base"].get("ref"),
            }
        ),
    )


def signals_from_pull(pull: Json, commits: Sequence[Json]) -> PullRequestSignals:
    """What agent detection looks at: author, branch, body and commit messages."""
    return PullRequestSignals(
        author_login=(pull.get("user") or {}).get("login", ""),
        head_branch=pull["head"].get("ref") or "",
        body=pull.get("body") or "",
        commit_messages=tuple(commit["commit"].get("message") or "" for commit in commits),
    )


def pr_state_evidence(pull: Json, observed_at: datetime) -> Evidence:
    merged = bool(pull.get("merged_at"))
    return Evidence(
        record_type="pr_state",
        external_ref=str(pull["number"]),
        observed_at=observed_at,
        attributes=_without_none(
            {
                "state": pull.get("state"),
                "merged": merged,
                "merged_at": parse_time(pull.get("merged_at")),
                "merge_sha": pull.get("merge_commit_sha") if merged else None,
                # GitHub closes linked issues only for merges into the default branch.
                "base_ref": (pull.get("base") or {}).get("ref"),
                "default_branch": ((pull.get("base") or {}).get("repo") or {}).get(
                    "default_branch"
                ),
            }
        ),
    )


# ---- texts and the commit each one refers to -------------------------------------------------


def _commit_time(commit: Json) -> datetime | None:
    details = commit["commit"]
    return parse_time((details.get("committer") or {}).get("date")) or parse_time(
        (details.get("author") or {}).get("date")
    )


def ref_at(commits: Sequence[Json], when: datetime, fallback: str | None) -> str | None:
    """The newest commit dated at or before ``when``; otherwise the first commit.

    Commit dates can mislead after rebases; see docs/sources/github.md section 3.
    """
    dated = [(time, commit["sha"]) for commit in commits if (time := _commit_time(commit))]
    earlier = [item for item in dated if item[0] <= when]
    if earlier:
        return max(earlier)[1]
    if commits:
        return commits[0]["sha"]
    return fallback


def texts_from_pull(
    pull: Json, commits: Sequence[Json], comments: Sequence[Json]
) -> list[TextSource]:
    """Every text the agent wrote on the PR: title, body, commit messages, own comments."""
    opened_at = _required_time(pull.get("created_at"), "created_at")
    head_sha = pull["head"].get("sha")
    pr_ref = ref_at(commits, opened_at, head_sha)
    author = (pull.get("user") or {}).get("login")

    # Title and body can be edited after the PR opens; what we read is their latest version.
    final_ref = head_sha if head_sha and head_sha != pr_ref else None
    final_at = None
    if final_ref:
        head = next((commit for commit in commits if commit["sha"] == final_ref), None)
        final_at = (_commit_time(head) if head else None) or opened_at
    texts = [
        TextSource("title", pull.get("title") or "", opened_at, pr_ref, final_ref, final_at),
        TextSource("body", pull.get("body") or "", opened_at, pr_ref, final_ref, final_at),
    ]
    for commit in commits:
        written_at = _commit_time(commit) or opened_at
        texts.append(
            TextSource("commit", commit["commit"].get("message") or "", written_at, commit["sha"])
        )
    for comment in comments:
        # Only the PR author's comments are the agent's claims; reviewers' words are not.
        if (comment.get("user") or {}).get("login") != author:
            continue
        written_at = _required_time(comment.get("created_at"), "comment created_at")
        texts.append(
            TextSource(
                "comment",
                comment.get("body") or "",
                written_at,
                ref_at(commits, written_at, head_sha),
            )
        )
    return [text for text in texts if text.text.strip()]


# ---- CI results ------------------------------------------------------------------------------


# A matrix job is named after its job with the matrix values appended: "check (3.12, ubuntu)".
_MATRIX_SUFFIX = re.compile(r"\s*\([^()]*\)$")
# A GitHub Actions step that prepares the job rather than running the project's checks. When
# a job fails at such a step, its tests, build or lint never ran, so the failure says nothing
# about the claim (run 3 audit, bynder-shopify-integration#36: "Install dependencies" failed
# in every job, on a PR that changed no package files).
_SETUP_STEP = re.compile(
    r"^(set\s*up|setup|checkout|run actions/(checkout|setup-|cache)|run [\w.-]+/[\w.-]*setup"
    r"|install|restore|cache|download|log\s*in|login|configure|prepare|initiali[sz]e)"
    r"|\bdependenc",
    re.IGNORECASE,
)
_CHECK_WORD = re.compile(
    r"\b(tests?|pytest|jest|vitest|mocha|spec|e2e|build|compile|lint|check|typecheck|format)\b",
    re.IGNORECASE,
)
MAX_STEP_NAME = 100


def is_setup_step(name: str) -> bool:
    """Whether a failed step's name says it prepares the job (checkout, toolchain, install,
    cache) and does not also run a check ("Install and test" is not setup). A misnamed step
    can only make a claim unverifiable, never contradicted."""
    return bool(_SETUP_STEP.search(name)) and not _CHECK_WORD.search(name)


def first_failed_step(job: Json) -> str | None:
    """The name of the first failed step of a GitHub Actions job, if any."""
    for step in job.get("steps") or []:
        if isinstance(step, dict) and step.get("conclusion") == "failure":
            return str(step.get("name") or "")[:MAX_STEP_NAME]
    return None


MAX_STEPS_KEPT = 60


def job_steps(job: Json) -> list[Json]:
    """A GitHub Actions job's steps (name and conclusion, in order), kept on its check result
    so the CI check can tell a job named "verify" that runs "Run npm test". Bounded: names to
    MAX_STEP_NAME characters, at most MAX_STEPS_KEPT steps."""
    steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
    return [
        _without_none(
            {
                "name": str(step.get("name") or "")[:MAX_STEP_NAME],
                "conclusion": step.get("conclusion"),
            }
        )
        for step in steps[:MAX_STEPS_KEPT]
    ]


def declared_job_types(name: str, job_names: Mapping[str, Sequence[str]]) -> list[str]:
    """Claim types the repository declared this CI job to cover (Action inputs such as
    ``test-jobs: "ci, gate"``), matched case-insensitively with shell-style wildcards.

    A pattern matches the full name or, for a matrix job, the name without its matrix values:
    ``check`` covers "check (3.12)". Found dogfooding: our own matrix job did not match.
    """
    lowered = name.lower()
    names = {lowered, _MATRIX_SUFFIX.sub("", lowered)}
    return sorted(
        claim_type
        for claim_type, patterns in job_names.items()
        if any(fnmatch.fnmatchcase(n, pattern.lower()) for pattern in patterns for n in names)
    )


def latest_attempts(runs: Sequence[Json]) -> list[tuple[Json, bool]]:
    """The newest attempt of each job (by name), and whether an earlier attempt of the same job
    on the same commit passed. A pass followed by a failure is a flaky job, not evidence that
    the claim was false when it was made."""
    by_name: dict[str, list[Json]] = {}
    for run in runs:
        by_name.setdefault(str(run.get("name")), []).append(run)
    latest = []
    for attempts in by_name.values():
        attempts.sort(key=lambda run: int(run["id"]))
        newest, earlier = attempts[-1], attempts[:-1]
        latest.append((newest, any(run.get("conclusion") == "success" for run in earlier)))
    return latest


def check_run_evidence(
    run: Json,
    ref: str,
    observed_at: datetime,
    job_names: Mapping[str, Sequence[str]] | None = None,
    *,
    passed_before: bool = False,
    failed_step: str | None = None,
    steps: list[Json] | None = None,
) -> Evidence:
    """One check run. Keyed by commit and job name; the run id is the version, so a re-run
    (which gets a new, larger id) replaces the older result during de-duplication.

    GitHub sets a conclusion only when a run completes, yet it has been seen answering
    ``status: in_progress`` together with a conclusion and ``completed_at`` (a lagging field).
    A run with a conclusion is treated as completed, so a claim does not wait on it for hours.
    """
    status = "completed" if run.get("conclusion") else run.get("status")
    return Evidence(
        record_type="check_result",
        external_ref=f"{ref}/{run['name']}",
        observed_at=observed_at,
        version=int(run["id"]),
        occurred_at=parse_time(run.get("completed_at")),
        attributes=_without_none(
            {
                "ref": ref,
                "name": run["name"],
                "status": status,
                "conclusion": run.get("conclusion"),
                "source": "check_run",
                # The app that posted it (github-actions, a third-party CI, a bot). Recorded so
                # expired Actions runs can be told apart from surviving third-party checks.
                "app": (run.get("app") or {}).get("slug"),
                # Recorded in the evidence, so a replay judges the job the same way.
                "declared_for": declared_job_types(run["name"], job_names or {}) or None,
                # An earlier attempt of this job on this commit passed (a flaky job).
                "passed_before": True if passed_before else None,
                # The job's name without matrix values: "test (ubuntu-latest, 3.8)" -> "test".
                "matrix_base": _MATRIX_SUFFIX.sub("", run["name"]).lower() or None,
                # A failed GitHub Actions job: the step it failed at, and whether that step
                # only prepares the job (then its checks never ran).
                "failed_step": failed_step,
                "setup_failed": True if failed_step and is_setup_step(failed_step) else None,
                # Read only when no job matches a claim on this commit by name (source.py,
                # _job_steps): the steps, so the check can match "Run npm test" in "verify".
                "steps": steps or None,
            }
        ),
    )


def workflow_run_evidence(run: Json, ref: str, observed_at: datetime) -> Evidence:
    """One GitHub Actions workflow run on a commit. Used only to know whether CI is still
    coming: a run that is queued, waiting on ``needs:`` jobs or held for approval (Copilot and
    fork PRs) may have no check runs yet. Never evidence that a claim is true or false."""
    # Keyed by run id, not workflow name: two runs of one workflow on a commit (different
    # events, or a newer run beside an older one still going) must both be seen. A re-run keeps
    # its id and counts up run_attempt, which is the version.
    return Evidence(
        record_type="ci_workflow_run",
        external_ref=f"{ref}/workflow-run:{run['id']}",
        observed_at=observed_at,
        version=int(run.get("run_attempt") or 1),
        occurred_at=parse_time(run.get("created_at")),
        attributes=_without_none(
            {
                "ref": ref,
                "name": run["name"],
                "status": run.get("status"),
                "conclusion": run.get("conclusion"),
                "event": run.get("event"),
                # When the run (or its latest attempt) started, close to when the commit was
                # pushed, approved or re-run (a commit's own date can be much older): CI
                # waiting is counted from here.
                "created_at": parse_time(run.get("run_started_at") or run.get("created_at")),
            }
        ),
    )


# Commit statuses use a different vocabulary than check runs; map them onto it. "error" means the
# CI system could not run, not that a test failed, so it is never a failure (focused review, B2).
_STATUS_CONCLUSION = {"success": "success", "failure": "failure", "error": "startup_failure"}


def status_evidence(
    status: Json,
    ref: str,
    observed_at: datetime,
    job_names: Mapping[str, Sequence[str]] | None = None,
) -> Evidence:
    """One commit status (older CI systems). Prefixed so it never collides with a check run."""
    state = status.get("state")
    return Evidence(
        record_type="check_result",
        external_ref=f"{ref}/status:{status['context']}",
        observed_at=observed_at,
        version=int(status.get("id") or 0),
        occurred_at=parse_time(status.get("updated_at")),
        attributes=_without_none(
            {
                "ref": ref,
                "name": status["context"],
                "status": "in_progress" if state == "pending" else "completed",
                "conclusion": _STATUS_CONCLUSION.get(state or ""),
                "source": "status",
                "declared_for": declared_job_types(status["context"], job_names or {}) or None,
            }
        ),
    )


# ---- files, issues, reverts, deployments -----------------------------------------------------


def changed_file_evidence(file: Json, observed_at: datetime) -> Evidence:
    """Paths, line counts and integrity counts. The patch (code) is read once to count skipped
    or removed tests and weakened test commands (packs/coding/diff_facts.py), then dropped."""
    path = file["filename"]
    status = file.get("status", "modified")
    return Evidence(
        record_type="changed_file",
        external_ref=path,
        observed_at=observed_at,
        attributes={
            "path": path,
            "status": status,
            "additions": int(file.get("additions", 0)),
            "deletions": int(file.get("deletions", 0)),
            **diff_facts.facts(path, status, file.get("patch")),
        },
    )


def files_summary_evidence(
    file_records: Sequence[Evidence],
    number: int,
    observed_at: datetime,
    expected_files: int | None = None,
) -> Evidence:
    """One record with the PR's integrity totals (CEL cannot sum per-file counts).

    ``expected_files`` is the PR's own file count: GitHub's file list stops at 3,000 without an
    error, so a shorter list means files were never inspected.
    """
    totals = diff_facts.summarize([dict(record.attributes) for record in file_records])
    if expected_files is not None and expected_files > len(file_records):
        totals["uninspected"] += expected_files - len(file_records)
    totals["facts_version"] = diff_facts.FACTS_VERSION
    return Evidence(
        record_type="changed_files_summary",
        external_ref=str(number),
        observed_at=observed_at,
        attributes=totals,
    )


def issue_evidence(
    issue: Json, events: Iterable[Json], repo: str, observed_at: datetime
) -> Evidence | None:
    """An issue's state. Returns None for pull requests (the issues API also lists PRs)."""
    if "pull_request" in issue:
        return None
    reopened = [
        time
        for event in events
        if event.get("event") == "reopened" and (time := parse_time(event.get("created_at")))
    ]
    return Evidence(
        record_type="issue_state",
        external_ref=f"{repo.lower()}#{issue['number']}",
        observed_at=observed_at,
        attributes=_without_none(
            {
                "repo": repo.lower(),
                "number": issue["number"],
                "state": issue.get("state"),
                "closed_at": parse_time(issue.get("closed_at")),
                "last_reopened_at": max(reopened) if reopened else None,
            }
        ),
    )


_REVERTS_COMMIT = re.compile(r"this reverts commit ([0-9a-f]{7,40})", re.IGNORECASE)
_ANY_PR_REVERT = re.compile(r"\breverts\s+[\w.-]+/[\w.-]+#\d+\b|\breverts\s+#\d+\b", re.IGNORECASE)


def revert_evidence(
    commits: Iterable[Json],
    merge_sha: str,
    repo: str,
    number: int,
    observed_at: datetime,
    title: str = "",
    other_names: Sequence[str] = (),
) -> list[Evidence]:
    """Commits on the base branch that revert the merged PR.

    ``other_names`` are other names of the repository (its current name after a rename or
    transfer): the Revert button writes whichever name the repository had at the time.

    Three forms are recognised:
    - ``git revert``: "This reverts commit <sha>" naming the merge commit;
    - GitHub's "Revert" button: a commit mentioning "Reverts owner/repo#<number>";
    - the Revert button followed by a squash merge, whose message may keep only the title:
      ``Revert "<PR title>"`` or ``Revert "<PR title> (#<number>)"`` (also the
      conventional-commit form ``revert: "<PR title>"``). The whole quoted title
      must match, so a short title ("Fix") cannot match an unrelated revert, and the title is
      used only when the message names no reverted PR or commit at all: an explicit
      "Reverts o/r#150" or "This reverts commit <sha>" says what was reverted, and two PRs
      may share a generic title ("Update README.md").
    """
    names = "|".join(re.escape(name) for name in (repo, *other_names))
    pr_reference = re.compile(rf"\breverts\s+(?:{names})#{number}\b", re.IGNORECASE)
    title_revert = (
        re.compile(rf'^revert:?\s+"{re.escape(title.strip())}(\s+\(#{number}\))?"', re.IGNORECASE)
        if title.strip()
        else None
    )
    found = []
    reverting: list[Json] = []
    for commit in commits:
        message = commit["commit"].get("message") or ""
        named = [sha for sha in _REVERTS_COMMIT.findall(message) if merge_sha.startswith(sha)]
        explicit = _REVERTS_COMMIT.search(message) or _ANY_PR_REVERT.search(message)
        by_title = not explicit and title_revert is not None and title_revert.match(message.strip())
        if named or pr_reference.search(message) or by_title:
            reverting.append(commit)
    for commit in reverting:
        found.append(
            Evidence(
                record_type="revert",
                external_ref=commit["sha"],
                observed_at=observed_at,
                occurred_at=_commit_time(commit),
                attributes=_without_none(
                    {
                        "reverted_sha": merge_sha,
                        "at": _commit_time(commit),
                        # A later revert of this revert put the change back.
                        "undone": _is_undone(commit, commits),
                    }
                ),
            )
        )
    return found


_SQUASH_SUFFIX = re.compile(r"(?: \(#[0-9]{1,9}\))+$")


def _subject(message: str) -> str:
    # Whitespace squeezed first: the suffix pattern then needs no leading \s+, which was
    # retried at every position of a long run (security review 2, N5).
    subject = " ".join((message.strip().splitlines() or [""])[0].split())
    return _SQUASH_SUFFIX.sub("", subject).lower()


def _is_undone(revert: Json, commits: Sequence[Json]) -> bool:
    """True when another scanned commit reverts this revert: it names the revert's sha, or its
    subject is exactly ``Revert "<the revert's subject>"`` (the Revert button's wording)."""
    sha = revert["sha"]
    undo_subject = f'revert "{_subject(revert["commit"].get("message") or "")}"'
    for commit in commits:
        if commit["sha"] == sha:
            continue
        message = commit["commit"].get("message") or ""
        names_it = any(sha.startswith(s) for s in _REVERTS_COMMIT.findall(message))
        if names_it or _subject(message) == undo_subject:
            return True
    return False


# Files that change in almost every PR. A revert scan filtered on one of them would list many
# unrelated commits, so another changed file is preferred.
_BUSY_FILES = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|cargo\.lock|poetry\.lock|uv\.lock|"
    r"go\.sum|gemfile\.lock|composer\.lock|changelog(\.[a-z]+)?)$",
    re.IGNORECASE,
)


def revert_probe_path(files: Iterable[Json]) -> str | None:
    """One file the PR changed, to narrow the revert scan.

    A full revert touches every file the PR changed, so listing only the commits that touched
    one of them finds it with a short, exact list instead of every commit on a busy branch.
    """
    paths = sorted(file["filename"] for file in files if file.get("filename"))
    quiet = [path for path in paths if not _BUSY_FILES.search(path)]
    return (quiet or paths or [None])[0]


def deployment_evidence(
    deployment: Json, statuses: Sequence[Json], observed_at: datetime, *, complete: bool = False
) -> Evidence | None:
    """A deployment and its latest status (GitHub lists statuses newest first).

    ``complete`` says the source saw every deployment of the commit; only then can a failure
    contradict a "deployed" claim (a success may hide among unlisted deployments)."""
    if not statuses:
        return None
    latest = statuses[0]
    return Evidence(
        record_type="deployment_status",
        external_ref=str(deployment["id"]),
        observed_at=observed_at,
        version=int(latest.get("id") or 0),
        attributes=_without_none(
            {
                "ref": deployment.get("sha"),
                "environment": (deployment.get("environment") or "").lower(),
                "state": latest.get("state"),
                "at": parse_time(latest.get("created_at")),
                "complete": complete,
            }
        ),
    )
