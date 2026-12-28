"""Update README with repo status emojis.

Fetches the latest GitHub Actions run for each repo listed in the README's
"Related Projects" section and prepends a green check, red cross, or question
mark depending on whether the most recent workflow run on the default branch
completed successfully, failed, or hasn't completed.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path

import requests

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class StatusLink:
    """A labelled URL explaining a failing repository status."""

    label: str
    url: str


@dataclass(frozen=True)
class RepoMetadata:
    """Repository metadata used by the README status renderer."""

    default_branch: str | None = None
    stars: int | None = None
    merged_prs: int | None = None


@dataclass(frozen=True)
class RepoStatus:
    """Rendered status plus optional direct links and repository metadata."""

    emoji: str
    failure_links: tuple[StatusLink, ...] = field(default_factory=tuple)
    stars: int | None = None
    merged_prs: int | None = None


@dataclass(frozen=True)
class RepoStatusReport:
    """Backward-compatible status report with URL-only failure links."""

    emoji: str
    failure_links: tuple[str, ...] = field(default_factory=tuple)


GITHUB_RE = re.compile(r"https://github.com/([\w-]+)/([\w.-]+)(?:/tree/([\w./-]+))?")
GITHUB_URL_RE = re.compile(r"https://github\.com/([\w-]+)/([\w.-]+)(/[^\s)>]*)?")
GITHUB_MARKDOWN_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((https://github\.com/[\w-]+/[\w.-]+(?:/[^\s)]*)?)\)"
)
SKIP_COMMIT_RE = re.compile(
    r"(?i)(?:\[(?:ci|actions)[-_/\s]*skip\]|\[skip[-_/\s]*(?:ci|actions)\]|skip[-_/\s]*(?:ci|actions))"
)
# Some workflows commit via `git config user.name github-actions` /
# `user.email github-actions@github.com` instead of the documented
# `github-actions[bot]` identity. GitHub can't resolve that email to a real
# account, so its API reports the commit author as a synthetic
# "invalid-email-address" user with no "[bot]" suffix anywhere to key off of.
# Recognize the raw git identity directly so these still count as
# skip-worthy automated commits.
BOT_COMMIT_EMAILS = {"github-actions@github.com"}
RELEASE_WORKFLOW_RE = re.compile(
    r"(?i)(release|publish|package|desktop|deploy|artifact|build)"
)
RELEASE_TITLE_RE = re.compile(r"(?i)(release|publish|package|desktop|deploy|artifact)")
VERSION_REF_RE = re.compile(
    r"(?ix)^(?:[a-z][a-z0-9]*[-_])?v?\d+\.\d+\.\d+" r"(?:[-+][0-9a-z.-]+)?$"
)
VERSION_LABEL_RE = re.compile(
    r"(?ix)(?:^|[\s_-])(?:[a-z][a-z0-9]*[-_])?v?\d+\.\d+\.\d+"
    r"(?:[-+][0-9a-z.-]+)?(?:$|[\s_-])"
)
RELEASE_EVENTS = {"push", "release", "workflow_dispatch", "repository_dispatch"}

# This dashboard updater's own workflow (whichever repo it runs in). Its runs must
# never count as CI signal for the repo it maintains: a transient failure here
# (e.g. a GitHub API race) would otherwise mark itself as the "important" failing
# run and keep re-pointing the badge at itself indefinitely, even once the repo's
# real CI (tests/lint) is green again.
SELF_STATUS_WORKFLOW_PATH = ".github/workflows/update-repo-status.yml"
SELF_STATUS_WORKFLOW_NAME = "update repo statuses"

# Fetch the largest GitHub API page so hourly status-only commits do not crowd a
# real, CI-bearing commit out of the bounded lookback window.
COMMIT_LOOKBACK_PAGE_SIZE = 100

# How many pages of commits the commit lookback walk may fetch while
# skipping past skip-worthy (e.g. bot-authored) commits before giving up.
COMMIT_LOOKBACK_MAX_PAGES = 10


def _is_bot_account(account: object) -> bool:
    """Return whether a GitHub user payload identifies an automated account."""

    if not isinstance(account, dict):
        return False
    account_type = account.get("type")
    if isinstance(account_type, str) and account_type.casefold() == "bot":
        return True
    login = account.get("login")
    return isinstance(login, str) and login.casefold().endswith("[bot]")


def _is_successful_bot_workflow_run(run: dict) -> bool:
    """Return whether a successful workflow run was initiated by a bot account."""

    conclusion = run.get("conclusion")
    return (
        isinstance(conclusion, str)
        and conclusion.strip().casefold() == "success"
        and _is_bot_account(run.get("actor"))
    )


def _is_self_status_workflow_run(run: dict) -> bool:
    """Return whether ``run`` belongs to this dashboard-updater workflow itself.

    Trusts ``path`` exclusively when present, since a tracked repo could have
    an unrelated workflow that merely shares this workflow's display name at a
    different path. The name-based check only applies as a fallback when the
    payload has no path at all.
    """

    path = run.get("path")
    if isinstance(path, str):
        return path == SELF_STATUS_WORKFLOW_PATH
    name = run.get("name")
    if isinstance(name, str) and name.strip().casefold() == SELF_STATUS_WORKFLOW_NAME:
        return True
    return False


def status_to_emoji(conclusion: str | None) -> str:
    """Return an emoji representing the run conclusion.

    Accepts any object; non-string inputs fall back to ``"❓"``. Comparison is
    case-insensitive, normalizes internal whitespace and hyphens to underscores,
    and ignores surrounding whitespace so callers may pass values like
    ``"SUCCESS"``, ``" failure \n"``, or ``"TIMED\tOUT"`` and receive the same
    result.

    - ``"success"``, ``"neutral"``, ``"skipped"`` → ✅
    - ``"failure"``, ``"cancelled"``, ``"canceled"``, ``"timed_out"``,
      ``"startup_failure"``, ``"action_required"`` → ❌
    - anything else (including ``None`` or non-strings) → ❓
    """
    if not isinstance(conclusion, str) or not conclusion:
        normalized = ""
    else:
        normalized = re.sub(r"[\s-]+", "_", conclusion.strip().lower())
    if normalized in {"success", "neutral", "skipped"}:
        return "✅"
    if normalized in {
        "failure",
        "cancelled",
        "canceled",
        "timed_out",
        "startup_failure",
        "action_required",
    }:
        return "❌"
    return "❓"


def _is_version_ref(value: str | None) -> bool:
    """Return whether ``value`` is a concrete release/version ref label."""

    if not isinstance(value, str):
        return False
    normalized = value.strip()
    if not normalized:
        return False
    if normalized.startswith("refs/tags/"):
        normalized = normalized.removeprefix("refs/tags/")
    elif normalized.startswith("refs/heads/"):
        normalized = normalized.removeprefix("refs/heads/")
    if "/" in normalized:
        return False
    return VERSION_REF_RE.fullmatch(normalized) is not None


def _is_release_version_ref(value: str | None) -> bool:
    """Return whether ``value`` is a concrete tag/release version ref."""

    return _is_version_ref(value)


def _has_version_label(value: str | None) -> bool:
    """Return whether prose like a release title contains a version token."""

    if not isinstance(value, str) or not value.strip():
        return False
    return VERSION_LABEL_RE.search(value.strip()) is not None


def _is_release_like_workflow(run: dict) -> bool:
    """Return whether a run is for release/build artifact work."""

    identity_values = (run.get("name"), run.get("workflow_name"), run.get("path"))
    if any(
        isinstance(value, str) and RELEASE_WORKFLOW_RE.search(value)
        for value in identity_values
    ):
        return True

    # ``display_title`` usually comes from a commit or PR title.  Keep strong
    # release words here, but avoid treating ordinary commits like
    # ``fix build docs`` as release workflows.
    title = run.get("display_title")
    return isinstance(title, str) and RELEASE_TITLE_RE.search(title) is not None


def _run_ref_values(run: dict) -> tuple[str, ...]:
    """Return ref strings that may carry release labels."""

    values = (
        run.get("head_branch"),
        run.get("head_ref"),
        run.get("ref"),
        run.get("head_ref_name"),
    )
    return tuple(value for value in values if isinstance(value, str) and value)


def _run_title_values(run: dict) -> tuple[str, ...]:
    """Return title strings that may carry dispatch/release labels."""

    values = (run.get("display_title"), run.get("name"), run.get("workflow_name"))
    return tuple(value for value in values if isinstance(value, str) and value)


def _run_has_release_version_label(run: dict) -> bool:
    """Return whether a run has a version label on a release ref or title."""

    if any(_is_release_version_ref(value) for value in _run_ref_values(run)):
        return True
    event = run.get("event")
    if event in {"release", "workflow_dispatch", "repository_dispatch"}:
        return any(_has_version_label(value) for value in _run_title_values(run))
    return False


def _run_head_sha(run: dict) -> str | None:
    """Return a run SHA from either REST or GraphQL-style payload keys."""

    for key in ("head_sha", "headSha"):
        value = run.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _is_pr_target_run(run: dict) -> bool:
    """Return whether PR activity runs in the base branch's context.

    GitHub reports the base branch and revision for pull_request_target,
    even when no associated pull request is returned. Those runs qualify
    PR automation, not the selected branch's own CI.
    """

    return run.get("event") == "pull_request_target"


def _run_dashboard_scope(run: dict, selected_branch: str | None) -> str:
    """Classify whether a workflow run belongs to the dashboard scope."""

    if _is_pr_target_run(run):
        return "ignored"

    run_branch = run.get("head_branch")
    if (
        isinstance(run_branch, str)
        and selected_branch
        and run_branch == selected_branch
    ):
        return "selected-branch"

    event = run.get("event")
    if isinstance(event, str) and event not in RELEASE_EVENTS:
        return "ignored"

    if _is_release_like_workflow(run) and _run_has_release_version_label(run):
        return "release-version"

    return "ignored"


def _run_applies_to_dashboard(run: dict, selected_branch: str | None) -> bool:
    """Return whether a completed run is safe to consider for README status."""

    if run.get("status") not in (None, "completed"):
        return False
    return _run_dashboard_scope(run, selected_branch) != "ignored"


def _normalize_run_name(value: object) -> str:
    """Normalize a workflow/run name for weak identity fallback."""

    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip().casefold())


def _workflow_identity(run: dict) -> tuple[str, object] | None:
    """Return the strongest durable workflow identity available for ``run``."""

    workflow_id = run.get("workflow_id")
    if workflow_id is not None:
        return ("workflow_id", str(workflow_id))

    path = run.get("path")
    if isinstance(path, str) and path.strip():
        return ("path", path.strip().casefold())

    workflow_name = _normalize_run_name(run.get("workflow_name"))
    if workflow_name:
        return ("workflow_name", workflow_name)

    name = _normalize_run_name(run.get("name") or run.get("display_title"))
    if name:
        return ("name", name)

    run_id = run.get("id")
    if run_id is not None:
        return ("run_id", str(run_id))
    return None


def _workflow_name_bridge_identity(run: dict) -> tuple[str, object] | None:
    """Return the weak name bridge for strong same-name workflow payloads."""

    workflow_name = _normalize_run_name(run.get("workflow_name"))
    fallback_name = _normalize_run_name(run.get("name") or run.get("display_title"))
    if workflow_name and workflow_name == fallback_name:
        return ("name", fallback_name)
    return None


def _parse_github_timestamp(value: object) -> tuple[int, str]:
    """Return a sortable timestamp key without raising for malformed values."""

    if not isinstance(value, str) or not value:
        return (0, "")
    normalized = value.strip()
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return (0, normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (1, parsed.astimezone(UTC).isoformat())


def _coerce_int(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _run_recency_key(run: dict) -> tuple[int, int, int, tuple[int, str], int]:
    """Return a deterministic key for comparing completed workflow runs."""

    timestamp = max(
        _parse_github_timestamp(run.get("created_at")),
        _parse_github_timestamp(run.get("updated_at")),
    )
    run_number = run.get("run_number")
    return (
        int(run_number is not None),
        _coerce_int(run_number),
        _coerce_int(run.get("run_attempt")),
        timestamp,
        _coerce_int(run.get("id")),
    )


def _latest_completed_runs_by_workflow(runs: Iterable[dict]) -> list[dict]:
    """Return the latest completed run for each workflow identity."""

    latest_attempts: dict[tuple[object, object, object], dict] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        identity = _workflow_identity(run)
        if identity is None:
            continue
        run_number = run.get("run_number")
        run_id = run.get("id")
        if run_id is not None:
            attempt_key = (identity, None, run_id)
        elif run_number is not None:
            attempt_key = (identity, run_number, None)
        else:
            attempt_key = (identity, None, None)
        current_attempt = latest_attempts.get(attempt_key)
        if current_attempt is None or _run_recency_key(run) > _run_recency_key(
            current_attempt
        ):
            latest_attempts[attempt_key] = run

    latest_by_workflow: dict[tuple[str, object], dict] = {}
    for run in latest_attempts.values():
        identity = _workflow_identity(run)
        if identity is None:
            continue

        current = latest_by_workflow.get(identity)
        run_is_newer = current is None or _run_recency_key(run) > _run_recency_key(
            current
        )
        if run_is_newer:
            latest_by_workflow[identity] = run

        bridge_identity = _workflow_name_bridge_identity(run)
        if bridge_identity is None or identity[0] != "workflow_name":
            continue

        # Bridge only from a same-name ``workflow_name`` run to an older weak
        # title-only identity. Runs with stronger IDs or paths must not bridge,
        # because they can be unrelated workflows that happen to share a title.
        # Never let a weak title-only run overwrite a separate strong
        # ``workflow_name`` workflow that happens to share text.
        bridge_current = latest_by_workflow.get(bridge_identity)
        bridge_current_identity = _workflow_identity(bridge_current or {})
        bridge_current_is_weak = bridge_current_identity == bridge_identity
        if bridge_current is None or (
            bridge_current_is_weak
            and _run_recency_key(run) > _run_recency_key(bridge_current)
        ):
            latest_by_workflow[bridge_identity] = run

    return sorted(
        {id(run): run for run in latest_by_workflow.values()}.values(),
        key=lambda run: (
            _normalize_run_name(run.get("name") or run.get("display_title")),
            str(_workflow_identity(run) or ""),
            _coerce_int(run.get("run_number")),
            _coerce_int(run.get("id")),
        ),
    )


def _github_headers(token: str | None = None) -> dict[str, str]:
    """Return GitHub REST headers with optional bearer-token auth."""

    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_merged_pr_count(repo: str, token: str | None = None) -> int | None:
    """Fetch the total merged pull request count for ``repo`` without raising."""

    try:
        resp = requests.get(
            "https://api.github.com/search/issues?"
            f"q=repo:{repo}+is:pr+is:merged&per_page=1",
            headers=_github_headers(token),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        LOGGER.warning("Unable to fetch merged PR count for %s: %s", repo, exc)
        return None

    if not isinstance(data, dict):
        LOGGER.warning("Unexpected merged PR payload for %s: %r", repo, type(data))
        return None

    if "incomplete_results" in data and data["incomplete_results"] is not False:
        LOGGER.warning("Incomplete merged PR search results for %s", repo)
        return None

    total_count = data.get("total_count")
    if type(total_count) is not int or total_count < 0:
        LOGGER.warning("Unexpected merged PR total_count for %s: %r", repo, total_count)
        return None
    return total_count


def fetch_repo_metadata(repo: str, token: str | None = None) -> RepoMetadata:
    """Fetch default branch, star count, and merged PR count without raising."""

    headers = _github_headers(token)
    merged_prs = fetch_merged_pr_count(repo, token)

    try:
        repo_resp = requests.get(
            f"https://api.github.com/repos/{repo}", headers=headers, timeout=10
        )
        repo_resp.raise_for_status()
        repo_data = repo_resp.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        LOGGER.warning("Unable to fetch repository metadata for %s: %s", repo, exc)
        return RepoMetadata(merged_prs=merged_prs)

    if not isinstance(repo_data, dict):
        LOGGER.warning(
            "Unexpected repository payload for %s: %r", repo, type(repo_data)
        )
        return RepoMetadata(merged_prs=merged_prs)

    default_branch = repo_data.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        default_branch = None

    stars_value = repo_data.get("stargazers_count")
    stars = stars_value if type(stars_value) is int else None
    return RepoMetadata(
        default_branch=default_branch, stars=stars, merged_prs=merged_prs
    )


def fetch_repo_status_details(
    repo: str,
    token: str | None = None,
    branch: str | None = None,
    attempts: int = 2,
) -> RepoStatus:
    """Fetch the latest workflow run conclusion and failure links for ``repo``.

    The GitHub API occasionally returns inconsistent data if a workflow is
    updating while we query it. To catch this non-determinism we fetch the
    status multiple times and ensure all *resolved* results match. If two or
    more attempts each successfully resolve a conclusion but disagree, we
    raise ``RuntimeError`` so the calling workflow fails loudly. An attempt
    that fails outright (e.g. a transient network/SSL error) resolves to
    ``None`` rather than a real conclusion, and is not itself treated as
    disagreement -- otherwise a single flaky request out of ``attempts``
    tries, on any one of the many repos this is called for in a batch,
    would take down the entire batch instead of just that repo's status.
    """

    headers = _github_headers(token)

    metadata = fetch_repo_metadata(repo, token)
    if branch is None:
        branch = metadata.default_branch
        if branch is None:
            return RepoStatus(
                status_to_emoji(None),
                stars=metadata.stars,
                merged_prs=metadata.merged_prs,
            )

    all_runs_url = f"https://api.github.com/repos/{repo}/actions/runs?per_page=100&status=completed"
    url = all_runs_url
    if branch:
        url += f"&branch={branch}"

    keywords = re.compile(r"(test|lint|build|ci)", re.I)
    failures = {
        "failure",
        "cancelled",
        "canceled",
        "timed_out",
        "startup_failure",
        "action_required",
    }
    passing = {"success", "neutral", "skipped"}

    def _normalize_conclusion(value: str | None) -> str:
        if not isinstance(value, str):
            return ""
        return re.sub(r"[\s-]+", "_", value.strip().lower())

    def _should_skip_commit(commit: dict) -> bool:
        message = commit.get("commit", {}).get("message", "")
        if SKIP_COMMIT_RE.search(message):
            return True
        for key in ("author", "committer"):
            account = commit.get(key)
            raw_identity = commit.get("commit", {}).get(key) or {}
            name = raw_identity.get("name")
            email = raw_identity.get("email")
            if _is_bot_account(account):
                return True
            if isinstance(name, str) and name.endswith("[bot]"):
                return True
            if isinstance(email, str) and email.strip().lower() in BOT_COMMIT_EMAILS:
                return True
        return False

    def _failure_url(run: dict) -> str | None:
        html_url = run.get("html_url")
        if isinstance(html_url, str) and html_url:
            return html_url
        run_id = run.get("id")
        if run_id is not None:
            return f"https://github.com/{repo}/actions/runs/{run_id}"
        return None

    def _run_label(run: dict) -> str:
        name = run.get("name") or run.get("display_title") or "workflow run"
        return str(name).strip() or "workflow run"

    def _disambiguated_failure_links(runs: Iterable[dict]) -> tuple[StatusLink, ...]:
        failed_runs = [
            (run, _run_label(run), url)
            for run in runs
            if _normalize_conclusion(run.get("conclusion")) in failures
            for url in [_failure_url(run)]
            if url
        ]
        labels_by_base: dict[str, list[tuple[dict, str]]] = {}
        for run, base_label, url in failed_runs:
            labels_by_base.setdefault(base_label, []).append((run, url))

        def _unique_labels(
            base_label: str, grouped_runs: list[tuple[dict, str]]
        ) -> list[str]:
            def run_number_label(run: dict, url: str) -> str | None:
                run_number = run.get("run_number")
                if run_number is None:
                    return None
                return f"{base_label} #{run_number}"

            def workflow_label(run: dict, url: str) -> str | None:
                run_number = run.get("run_number")
                workflow_id = run.get("workflow_id")
                if run_number is None or workflow_id is None:
                    return None
                return f"{base_label} #{run_number} workflow {workflow_id}"

            def workflow_only_label(run: dict, url: str) -> str | None:
                workflow_id = run.get("workflow_id")
                if workflow_id is None:
                    return None
                return f"{base_label} workflow {workflow_id}"

            def run_id_label(run: dict, url: str) -> str | None:
                run_number = run.get("run_number")
                run_id = run.get("id")
                if run_number is None or run_id is None:
                    return None
                return f"{base_label} #{run_number} run {run_id}"

            def run_id_only_label(run: dict, url: str) -> str | None:
                run_id = run.get("id")
                if run_id is None:
                    return None
                return f"{base_label} run {run_id}"

            for labeler in (
                run_number_label,
                workflow_label,
                workflow_only_label,
                run_id_label,
                run_id_only_label,
            ):
                labels = [labeler(run, url) for run, url in grouped_runs]
                if all(label is not None for label in labels) and len(
                    set(labels)
                ) == len(labels):
                    return [str(label) for label in labels]
            return [f"{base_label} {url}" for _, url in grouped_runs]

        links: list[StatusLink] = []
        for base_label, grouped_runs in labels_by_base.items():
            if len(grouped_runs) == 1:
                run, url = grouped_runs[0]
                links.append(StatusLink(base_label, url))
                continue
            labels = _unique_labels(base_label, grouped_runs)
            for (_, url), label in zip(grouped_runs, labels, strict=True):
                links.append(StatusLink(label, url))
        return tuple(
            sorted(
                links,
                key=lambda link: (link.label.casefold(), link.url),
            )
        )

    def _evaluate_runs(
        runs: Iterable[dict],
    ) -> tuple[str | None, tuple[StatusLink, ...]]:
        """Return conclusion and failure links for each workflow's latest run."""

        latest = _latest_completed_runs_by_workflow(runs)
        failed_links = _disambiguated_failure_links(latest)
        conclusions = {_normalize_conclusion(r.get("conclusion")) for r in latest}
        if any(c in failures for c in conclusions):
            return "failure", failed_links
        if any(c in passing for c in conclusions):
            return "success", ()
        if conclusions:
            # Completed runs with non-success conclusions still indicate no green CI.
            return "failure", failed_links
        return None, ()

    def _fetch() -> tuple[str | None, tuple[StatusLink, ...]]:
        try:
            commits_resp = requests.get(
                f"https://api.github.com/repos/{repo}/commits"
                f"?sha={branch}&per_page={COMMIT_LOOKBACK_PAGE_SIZE}",
                headers=headers,
                timeout=10,
            )
            commits_resp.raise_for_status()
            commits_data = commits_resp.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            LOGGER.warning("Unable to fetch commits for %s@%s: %s", repo, branch, exc)
            return None, ()
        if not isinstance(commits_data, list):
            LOGGER.warning(
                "Unexpected commits payload for %s@%s: %r",
                repo,
                branch,
                type(commits_data),
            )
            return None, ()
        first_page_commits = commits_data

        try:
            resp = requests.get(url, headers=headers, timeout=10)
            resp.raise_for_status()
            runs_data = resp.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            LOGGER.warning(
                "Unable to fetch workflow runs for %s@%s: %s", repo, branch, exc
            )
            return None, ()
        if not isinstance(runs_data, dict):
            LOGGER.warning(
                "Unexpected workflow payload for %s@%s: %r",
                repo,
                branch,
                type(runs_data),
            )
            return None, ()

        runs = runs_data.get("workflow_runs", [])
        if not isinstance(runs, list):
            LOGGER.warning(
                "Unexpected workflow run list for %s@%s: %r",
                repo,
                branch,
                type(runs),
            )
            return None, ()

        runs_by_sha: dict[str, list[dict]] = {}

        def _index_runs(runs_page: Iterable[dict]) -> None:
            for run in runs_page:
                if _is_self_status_workflow_run(run) or _is_successful_bot_workflow_run(
                    run
                ):
                    continue
                if _is_pr_target_run(run):
                    continue
                run_branch = run.get("head_branch")
                if isinstance(run_branch, str) and branch and run_branch != branch:
                    continue
                sha = run.get("head_sha")
                if not isinstance(sha, str):
                    continue
                runs_by_sha.setdefault(sha, []).append(run)

        _index_runs(runs)
        # A short page means GitHub has already returned the entire completed-
        # runs listing. Remember that fact so unresolved commits do not trigger
        # requests for pages that cannot exist.
        runs_exhausted = len(runs) < 100

        # A repo whose default GITHUB_TOKEN pushes commits on a schedule (like
        # this dashboard updater's own commits) can pile up many consecutive
        # skip-worthy commits between real ones, since such pushes never
        # trigger other workflows. `_should_skip_commit` already knows to
        # walk past those, but a single page of commits may not be deep
        # enough to reach the last real commit. Paginate further back, capped
        # so a repo that is skip-worthy commits all the way down can't spin
        # forever. Only paginate while we still have nothing to go on: once a
        # page yields a match (or a real, un-skippable commit), stop exactly
        # like the original single-page walk did, so repos that already
        # resolve within page 1 see no behavior or request-count change.
        # Commit and runs cursors advance independently. A later commit page
        # may require a matching runs page, while a boundary commit on the
        # current commit page may widen the runs window on its own.
        def _fetch_runs_page(page_number: int) -> list[dict] | None:
            runs_page_url = f"{url}&page={page_number}"
            try:
                runs_resp = requests.get(runs_page_url, headers=headers, timeout=10)
                runs_resp.raise_for_status()
                runs_page_data = runs_resp.json()
            except (requests.exceptions.RequestException, ValueError) as exc:
                LOGGER.warning(
                    "Unable to fetch workflow runs for %s@%s: %s",
                    repo,
                    branch,
                    exc,
                )
                return None
            if not isinstance(runs_page_data, dict):
                LOGGER.warning(
                    "Unexpected workflow payload for %s@%s: %r",
                    repo,
                    branch,
                    type(runs_page_data),
                )
                return None
            runs_page = runs_page_data.get("workflow_runs", [])
            if not isinstance(runs_page, list):
                LOGGER.warning(
                    "Unexpected workflow run list for %s@%s: %r",
                    repo,
                    branch,
                    type(runs_page),
                )
                return None
            return runs_page

        selected_runs: list[dict] = []
        hit_boundary = False
        page_commits = first_page_commits
        # Page 1 of runs was already fetched and indexed above.
        runs_page_number = 1
        for page in range(1, COMMIT_LOOKBACK_MAX_PAGES + 1):
            if page > 1:
                commits_url = (
                    f"https://api.github.com/repos/{repo}/commits"
                    f"?sha={branch}&per_page={COMMIT_LOOKBACK_PAGE_SIZE}&page={page}"
                )
                try:
                    commits_resp = requests.get(
                        commits_url, headers=headers, timeout=10
                    )
                    commits_resp.raise_for_status()
                    commits_data = commits_resp.json()
                except (requests.exceptions.RequestException, ValueError) as exc:
                    LOGGER.warning(
                        "Unable to fetch commits for %s@%s: %s", repo, branch, exc
                    )
                    break
                if not isinstance(commits_data, list):
                    LOGGER.warning(
                        "Unexpected commits payload for %s@%s: %r",
                        repo,
                        branch,
                        type(commits_data),
                    )
                    break

                # Only fetch the runs page paired with this commits page if a
                # boundary commit on an earlier commits page hasn't already
                # pulled the runs window this far ahead (see below).
                if runs_page_number < page and not runs_exhausted:
                    runs_page_number = page
                    runs_page = _fetch_runs_page(page)
                    if runs_page is None:
                        break
                    _index_runs(runs_page)
                    runs_exhausted = len(runs_page) < 100
                page_commits = commits_data

            if not page_commits:
                break

            commit_index = 0
            while commit_index < len(page_commits):
                commit = page_commits[commit_index]
                sha = commit.get("sha")
                if not isinstance(sha, str):
                    commit_index += 1
                    continue
                commit_runs = runs_by_sha.get(sha, [])
                if commit_runs:
                    selected_runs.extend(commit_runs)
                    commit_index += 1
                    continue
                if _should_skip_commit(commit):
                    commit_index += 1
                    continue

                # A real, unresolved commit. Before treating this as the
                # lookback boundary, try widening the *runs* window: a repo
                # whose completed-runs listing is dominated by frequent,
                # non-CI-signal workflow runs (this dashboard's own hourly
                # commits, a chatty PR-comment bot, etc.) can bury a recent
                # commit's real CI runs several runs-pages deep even though
                # the commit itself is on the very first commits page. Only
                # do this while nothing is selected yet -- once we've found
                # the newest relevant run(s), a boundary commit genuinely
                # means "stop walking further back".
                if (
                    not selected_runs
                    and not runs_exhausted
                    and runs_page_number < COMMIT_LOOKBACK_MAX_PAGES
                ):
                    runs_page_number += 1
                    more_runs = _fetch_runs_page(runs_page_number)
                    if more_runs is None:
                        hit_boundary = True
                        break
                    _index_runs(more_runs)
                    if len(more_runs) < 100:
                        runs_exhausted = True
                        # No more runs exist upstream; give this commit one
                        # final check against the now-exhausted index rather
                        # than requesting empty pages up to the cap.
                        commit_runs = runs_by_sha.get(sha, [])
                        if commit_runs:
                            selected_runs.extend(commit_runs)
                            commit_index += 1
                            continue
                        hit_boundary = True
                        break
                    continue  # retry the same commit against the wider index

                hit_boundary = True
                break

            if (
                hit_boundary
                or selected_runs
                or len(page_commits) < COMMIT_LOOKBACK_PAGE_SIZE
            ):
                break

        if not selected_runs:
            return None, ()

        def _is_keyword_run(run: dict) -> bool:
            return keywords.search(run.get("name", "")) is not None

        def _has_strong_identity(run: dict) -> bool:
            return (_workflow_identity(run) or ("", ""))[0] != "name"

        important_identities = {
            identity
            for run in selected_runs
            for identity in [_workflow_identity(run)]
            if identity is not None
            and (
                _is_keyword_run(run)
                or (_is_release_like_workflow(run) and _has_strong_identity(run))
                or (
                    _normalize_conclusion(run.get("conclusion")) in failures
                    and _has_strong_identity(run)
                )
            )
        }
        if important_identities:
            selected_runs = [
                run
                for run in selected_runs
                if _workflow_identity(run) in important_identities
            ]

        selected_report = _evaluate_runs(selected_runs)
        needs_release_runs = any(
            _is_release_like_workflow(run) for run in selected_runs
        )
        if not needs_release_runs:
            return selected_report

        selected_by_identity = {
            identity: run
            for run in _latest_completed_runs_by_workflow(selected_runs)
            for identity in [_workflow_identity(run)]
            if identity is not None
        }

        all_runs: list[dict] = []
        for page in count(1):
            page_url = all_runs_url if page == 1 else f"{all_runs_url}&page={page}"
            try:
                all_resp = requests.get(page_url, headers=headers, timeout=10)
                all_resp.raise_for_status()
                all_runs_data = all_resp.json()
            except (requests.exceptions.RequestException, ValueError) as exc:
                LOGGER.warning(
                    "Unable to fetch cross-branch workflow runs for %s@%s: %s",
                    repo,
                    branch,
                    exc,
                )
                return selected_report
            if not isinstance(all_runs_data, dict):
                LOGGER.warning(
                    "Unexpected cross-branch workflow payload for %s@%s: %r",
                    repo,
                    branch,
                    type(all_runs_data),
                )
                return selected_report

            page_runs = all_runs_data.get("workflow_runs", [])
            if not isinstance(page_runs, list):
                LOGGER.warning(
                    "Unexpected cross-branch workflow run list for %s@%s: %r",
                    repo,
                    branch,
                    type(page_runs),
                )
                return selected_report
            all_runs.extend(run for run in page_runs if isinstance(run, dict))
            if len(page_runs) < 100:
                break

        def _is_applicable_release_run(run: dict) -> bool:
            if not _run_applies_to_dashboard(run, branch):
                return False
            if _run_dashboard_scope(run, branch) != "release-version":
                return False
            identity = _workflow_identity(run)
            if identity is None:
                return False
            selected = selected_by_identity.get(identity)
            if selected is None:
                return False
            if _run_recency_key(run) <= _run_recency_key(selected):
                return False
            candidate_sha = _run_head_sha(run)
            selected_sha = _run_head_sha(selected)
            if candidate_sha is None or selected_sha is None:
                return False
            if candidate_sha != selected_sha:
                return False
            candidate_conclusion = _normalize_conclusion(run.get("conclusion"))
            selected_conclusion = _normalize_conclusion(selected.get("conclusion"))
            if (
                candidate_conclusion not in passing
                and candidate_conclusion not in failures
            ):
                return False
            if selected_conclusion in failures and candidate_conclusion not in passing:
                return candidate_conclusion in failures
            return True

        release_runs = [run for run in all_runs if _is_applicable_release_run(run)]
        if not release_runs:
            return selected_report
        return _evaluate_runs([*selected_runs, *release_runs])

    reports = [_fetch() for _ in range(attempts)]
    conclusions = [report[0] for report in reports]
    resolved_conclusions = {c for c in conclusions if c is not None}
    if len(resolved_conclusions) > 1:
        raise RuntimeError(
            f"Non-deterministic workflow conclusion for {repo}: {conclusions}"
        )
    final_conclusion = next(iter(resolved_conclusions), None)
    failure_links: list[StatusLink] = []
    for _, links in reports:
        for link in links:
            if link not in failure_links:
                failure_links.append(link)
    return RepoStatus(
        status_to_emoji(final_conclusion),
        tuple(failure_links),
        metadata.stars,
        metadata.merged_prs,
    )


def fetch_repo_status(
    repo: str,
    token: str | None = None,
    branch: str | None = None,
    attempts: int = 2,
) -> str:
    """Fetch the latest workflow run conclusion for ``repo`` and return an emoji."""

    return fetch_repo_status_details(repo, token, branch, attempts).emoji


def fetch_repo_status_report(
    repo: str,
    token: str | None = None,
    branch: str | None = None,
    attempts: int = 2,
) -> RepoStatusReport:
    """Fetch the old URL-only status report shape for compatibility."""

    details = fetch_repo_status_details(repo, token, branch, attempts)
    return RepoStatusReport(
        details.emoji, tuple(link.url for link in details.failure_links)
    )


def _escape_markdown_label(label: str) -> str:
    return label.replace("\\", "\\\\").replace("]", r"\]")


def _format_failure_links(links: tuple[StatusLink, ...]) -> str:
    """Format direct failure URLs for README bullets."""

    if not links:
        return ""
    rendered = ", ".join(
        f"[{_escape_markdown_label(link.label)}]({link.url})" for link in links
    )
    return f" ({rendered}) {GENERATED_FAILURE_LINKS_MARKER}"


def format_star_count(stars: int | None) -> str:
    """Format a compact GitHub star count marker."""

    return f"⭐ {stars}" if stars is not None else "⭐ ?"


def format_merged_pr_count(count: int | None) -> str:
    """Format a compact merged pull request count marker."""

    return f"🔀 {count}" if count is not None else "🔀 ?"


GENERATED_ACTION_RUN_LINK_RE = (
    r"\[(?:\\.|[^\]\\])+\]"
    r"\(https://github\.com/[\w.-]+/[\w.-]+/actions/runs/[^)]*\)"
)
GENERATED_FAILURE_LINKS_MARKER = "<!-- repo-status:failure-links -->"
GENERATED_FAILURE_LINKS_RE = re.compile(
    rf"^\((?:{GENERATED_ACTION_RUN_LINK_RE}(?:,\s*)?)+\)"
    rf"\s*{re.escape(GENERATED_FAILURE_LINKS_MARKER)}\s*"
)
GENERATED_LEADING_FAILURE_LINKS_RE = re.compile(
    rf"^(?:{GENERATED_ACTION_RUN_LINK_RE}(?:,\s*)?)+"
    rf"\s*{re.escape(GENERATED_FAILURE_LINKS_MARKER)}\s*"
)
LEGACY_STACKED_FAILURE_LINKS_RE = re.compile(
    rf"^\((?:{GENERATED_ACTION_RUN_LINK_RE}(?:,\s*)?)+\)\s*(?=[✅❌❓⭐])"
)
LEGACY_GENERATED_ACTION_RUN_LINK_RE = (
    r"\[(?:\\.|[^\]\\])+\]"
    r"\(https://github\.com/[\w.-]+/[\w.-]+/actions/runs/[^)]*\)"
)
LEGACY_UNMARKED_FAILURE_LINKS_BEFORE_REPO_RE = re.compile(
    rf"^\((?:{LEGACY_GENERATED_ACTION_RUN_LINK_RE}(?:,\s*)?)+\)\s*"
    r"(?=(?:⭐\s*(?:\?|[\d,]+)\s*)?(?:🔀\s*(?:\?|[\d,]+)\s*)?(?:\*\*?\[[^\]]+\]\(|\[[^\]]+\]\())",
    re.IGNORECASE,
)
LEGACY_KEYWORDED_FAILURE_LINKS_BEFORE_REPO_RE = re.compile(
    rf"^\((?:{LEGACY_GENERATED_ACTION_RUN_LINK_RE}(?:,\s*)?)+\)\s*"
    r"(?=(?:⭐\s*(?:\?|[\d,]+)\s*)?(?:🔀\s*(?:\?|[\d,]+)\s*)?https://github\.com/[\w.-]+/[\w.-]+(?:/tree/[\w./-]+)?)",
    re.IGNORECASE,
)
STAR_PREFIX_RE = re.compile(r"^⭐\s*(?:\?|[\d,]+)\s*")
MERGED_PR_PREFIX_RE = re.compile(r"^🔀\s*(?:\?|[\d,]+)\s*")
LEGACY_FAILING_RUNS_RE = re.compile(r"\s+\(failing runs: [^)]*\)$")


@dataclass(frozen=True)
class RelatedProjectItem:
    """A parsed Related Projects Markdown list item."""

    lines: tuple[str, ...]
    cleaned_first_line: str
    repo: str
    branch: str | None
    name: str
    start_index: int = 0
    existing_merged_prs: int | None = None
    status: RepoStatus | None = None
    indent: str = ""
    parent_start_index: int | None = None
    group_end_index: int = 0


def _parse_count_marker_value(value: str) -> int | None:
    """Parse a generated compact count marker value, preserving unknowns."""

    if value == "?":
        return None
    try:
        return int(value.replace(",", ""))
    except ValueError:  # pragma: no cover - guarded by marker regexes
        return None


def existing_merged_pr_count(line: str) -> int | None:
    """Return the generated merged-PR prefix count already present on a bullet."""

    line = line.lstrip()
    content = line[2:].lstrip() if line.startswith("- ") else line
    while True:
        original = content
        content = re.sub(r"^[✅❌❓]\s*", "", content, count=1).lstrip()
        content = GENERATED_FAILURE_LINKS_RE.sub("", content, count=1).lstrip()
        content = GENERATED_LEADING_FAILURE_LINKS_RE.sub("", content, count=1).lstrip()
        content = LEGACY_STACKED_FAILURE_LINKS_RE.sub("", content, count=1).lstrip()
        content = _strip_legacy_failure_links_before_markdown_repo(content)
        content = _strip_keyworded_legacy_failure_links_before_raw_repo(content)
        content = STAR_PREFIX_RE.sub("", content, count=1).lstrip()
        marker = MERGED_PR_PREFIX_RE.match(content)
        if marker:
            value_match = re.search(r"(?:\?|[\d,]+)", marker.group(0))
            if value_match:
                return _parse_count_marker_value(value_match.group(0))
            return None
        if content == original:
            return None


def strip_project_prefix(line: str) -> str:
    """Remove generated status, failure-link, and star prefixes from a bullet."""

    line = line.lstrip()
    content = line[2:].lstrip() if line.startswith("- ") else line
    while True:
        original = content
        content = re.sub(r"^[✅❌❓]\s*", "", content, count=1).lstrip()
        content = GENERATED_FAILURE_LINKS_RE.sub("", content, count=1).lstrip()
        content = GENERATED_LEADING_FAILURE_LINKS_RE.sub("", content, count=1).lstrip()
        content = LEGACY_STACKED_FAILURE_LINKS_RE.sub("", content, count=1).lstrip()
        content = _strip_legacy_failure_links_before_markdown_repo(content)
        content = _strip_keyworded_legacy_failure_links_before_raw_repo(content)
        content = STAR_PREFIX_RE.sub("", content, count=1).lstrip()
        content = MERGED_PR_PREFIX_RE.sub("", content, count=1).lstrip()
        if content == original:
            return LEGACY_FAILING_RUNS_RE.sub("", content)


def _strip_legacy_failure_links_before_markdown_repo(content: str) -> str:
    """Strip generated action-run links before Markdown repo links."""

    match = LEGACY_UNMARKED_FAILURE_LINKS_BEFORE_REPO_RE.match(content)
    if not match:
        return content
    labels = re.findall(r"\[((?:\\.|[^\]\\])+)\]", match.group(0))
    if any(label.replace("\\]", "]").casefold() == "debug run" for label in labels):
        return content
    return content[match.end() :].lstrip()


def _strip_keyworded_legacy_failure_links_before_raw_repo(content: str) -> str:
    """Strip older generated failure links before raw repo URLs."""

    match = LEGACY_KEYWORDED_FAILURE_LINKS_BEFORE_REPO_RE.match(content)
    if not match:
        return content
    labels = re.findall(r"\[((?:\\.|[^\]\\])+)\]", match.group(0))
    generated_label_re = re.compile(
        r"(?:ci|test|lint|build|deploy|release|security|scan|docker|update|"
        r"publish|workflow|action|check)",
        re.IGNORECASE,
    )
    if not any(generated_label_re.search(label) for label in labels):
        return content
    return content[match.end() :].lstrip()


def _parse_project_github_url(url: str) -> tuple[str, str | None] | None:
    """Return repo and optional branch for project repository URLs only."""

    match = GITHUB_URL_RE.fullmatch(url.rstrip(".,;"))
    if not match:
        return None
    owner, repo_name, suffix = match.groups()
    if suffix in (None, "", "/"):
        return f"{owner}/{repo_name}", None
    tree_prefix = "/tree/"
    if suffix.startswith(tree_prefix) and len(suffix) > len(tree_prefix):
        return f"{owner}/{repo_name}", suffix[len(tree_prefix) :]
    return None


def select_project_repo_url(markdown: str) -> tuple[str, str | None] | None:
    """Select the GitHub project repo URL from a Related Projects item."""

    markdown_links = list(GITHUB_MARKDOWN_LINK_RE.finditer(markdown))
    for link in markdown_links:
        if link.group(1).strip().casefold() != "repo":
            continue
        parsed = _parse_project_github_url(link.group(2))
        if parsed:
            return parsed

    for link in markdown_links:
        parsed = _parse_project_github_url(link.group(2))
        if parsed:
            return parsed

    for match in GITHUB_URL_RE.finditer(markdown):
        parsed = _parse_project_github_url(match.group(0))
        if parsed:
            return parsed
    return None


# Backward-compatible private name used by older tests/imports.
_strip_status_prefix = strip_project_prefix


def _project_name(markdown: str, repo: str) -> str:
    bold_link = re.search(r"\*\*\[([^\]]+)\]\(", markdown)
    if bold_link:
        return bold_link.group(1)
    link = re.search(r"\[([^\]]+)\]\(", markdown)
    if link:
        return link.group(1)
    return repo


def _trim_project_block(lines: list[str], start: int, end: int) -> int:
    """Leave trailing blank separators outside a sortable block."""

    while end > start and lines[end - 1] == "":
        end -= 1
    return end


def _parse_project_item(
    lines: list[str],
    start: int,
    end: int,
    *,
    indent: str = "",
    parent_start: int | None = None,
    group_end: int,
    parent_continuations: tuple[str, ...] = (),
) -> RelatedProjectItem | None:
    block = lines[start:end]
    cleaned = strip_project_prefix(block[0])
    selected_repo = select_project_repo_url(
        "\n".join([cleaned, *block[1:], *parent_continuations])
    )
    if not selected_repo:
        return None
    repo, branch = selected_repo
    return RelatedProjectItem(
        tuple(block),
        cleaned,
        repo,
        branch,
        _project_name(cleaned, repo),
        start_index=start,
        existing_merged_prs=existing_merged_pr_count(block[0]),
        indent=indent,
        parent_start_index=parent_start,
        group_end_index=group_end,
    )


def _child_project_end(lines: list[str], start: int, boundary: int) -> int:
    """Stop a child at parent-level prose; keep its four-space continuation."""

    for index in range(start + 1, boundary):
        line = lines[index]
        if line.strip() and not line.startswith("    "):
            return _trim_project_block(lines, start, index)
    return _trim_project_block(lines, start, boundary)


def parse_related_project_items(lines: list[str]) -> list[RelatedProjectItem]:
    """Parse root projects and legacy two-space child bullets for flattening.

    A child is a separate tracked repo, not part of its parent's searchable
    Markdown. Hand-authored continuation text (including group labels) stays
    attached to its own item. Untracked groups remain untouched.
    """

    items: list[RelatedProjectItem] = []
    roots = [i for i, line in enumerate(lines) if line.startswith("- ")]
    for start, boundary in zip(roots, [*roots[1:], len(lines)], strict=False):
        group_end = _trim_project_block(lines, start, boundary)
        children = [
            i for i in range(start + 1, group_end) if lines[i].startswith("  - ")
        ]
        parent_end = children[0] if children else group_end
        child_blocks = [
            (child, _child_project_end(lines, child, boundary), boundary)
            for child, boundary in zip(
                children, [*children[1:], group_end], strict=False
            )
        ]
        # A dedented paragraph after a child still belongs to the parent.
        # Consult it for repo selection but leave it in its original slot.
        parent_continuations = tuple(
            line for _, end, boundary in child_blocks for line in lines[end:boundary]
        )
        parent = _parse_project_item(
            lines,
            start,
            parent_end,
            group_end=group_end,
            parent_continuations=parent_continuations,
        )
        if parent is None:
            continue
        items.append(parent)
        for child, end, _ in child_blocks:
            item = _parse_project_item(
                lines,
                child,
                end,
                indent="  ",
                parent_start=start,
                group_end=end,
            )
            if item is not None:
                items.append(item)
    return items


def render_project_item(item: RelatedProjectItem, details: RepoStatus) -> list[str]:
    """Render a project item with a fresh status/star prefix."""

    link_suffix = _format_failure_links(details.failure_links)
    first = (
        f"{item.indent}- {details.emoji}{link_suffix} "
        f"{format_star_count(details.stars)} "
        f"{format_merged_pr_count(details.merged_prs)} {item.cleaned_first_line}"
    )
    return [first, *item.lines[1:]]


def _sort_key(item: RelatedProjectItem) -> tuple[int, str]:
    stars = item.status.stars if item.status else None
    sort_stars = stars if stars is not None else -1
    return (-sort_stars, item.name.casefold())


def _render_status_item(item: RelatedProjectItem) -> list[str]:
    if item.status is None:  # pragma: no cover - all parsed repos are fetched
        return list(item.lines)
    return render_project_item(item, item.status)


def _flatten_related_projects(lines: list[str]) -> list[str]:
    """Promote legacy tracked child projects without moving hand-authored notes.

    The old dashboard placed sibling repositories under a parent. Keep only its
    actual project entries, remove its generated subleaderboard heading, and
    preserve child-owned continuations at the new top-level list indentation.
    Non-project notes remain part of their original parent.
    """

    parsed = parse_related_project_items(lines)
    by_start = {item.start_index: item for item in parsed}
    output: list[str] = []
    index = 0
    while index < len(lines):
        parent = by_start.get(index)
        if parent is None or parent.parent_start_index is not None:
            output.append(lines[index])
            index += 1
            continue
        children = {
            item.start_index: item
            for item in parsed
            if item.parent_start_index == parent.start_index
        }
        if not children:
            output.extend(lines[index : parent.group_end_index])
            index = parent.group_end_index
            continue
        parent_lines: list[str] = []
        promoted: list[list[str]] = []
        while index < parent.group_end_index:
            child = children.get(index)
            if child is not None:
                promoted.append(
                    [
                        line[2:] if line.startswith("  ") else line
                        for line in child.lines
                    ]
                )
                index = child.group_end_index
                continue
            line = lines[index]
            if re.fullmatch(r"  \*\*[\w.-]+ projects \(subleaderboard\)\*\*", line):
                # Remove only the obsolete heading and its surrounding blanks.
                while parent_lines and not parent_lines[-1].strip():
                    parent_lines.pop()
                index += 1
                while index < parent.group_end_index and not lines[index].strip():
                    index += 1
                continue
            parent_lines.append(line)
            index += 1
        while parent_lines and not parent_lines[-1].strip():
            parent_lines.pop()
        output.extend(parent_lines)
        for block in promoted:
            output.extend(block)
    return output


def _has_nested_project_bullet(lines: list[str]) -> bool:
    """Detect repository bullets left at any indentation after migration.

    A nested hand-authored note may legitimately contain ordinary prose.
    Search only each bullet's own Markdown and more-indented continuations,
    never a following parent's repo link or another bullet's content.
    """

    for index, line in enumerate(lines):
        expanded = line.expandtabs(4)
        match = re.match(r"^( +)- ", expanded)
        if not match:
            continue
        indent = len(match.group(1))
        block = [strip_project_prefix(expanded)]
        for continuation in lines[index + 1 :]:
            expanded_cont = continuation.expandtabs(4)
            if expanded_cont.strip():
                cont_indent = len(expanded_cont) - len(expanded_cont.lstrip(" "))
                if cont_indent <= indent or expanded_cont.lstrip().startswith("- "):
                    break
            block.append(continuation)
        if select_project_repo_url("\n".join(block)) is not None:
            return True
    return False


def _update_related_section(lines: list[str], token: str | None) -> list[str]:
    lines = _flatten_related_projects(lines)
    items_by_start: dict[int, RelatedProjectItem] = {}
    parsed = parse_related_project_items(lines)
    if _has_nested_project_bullet(lines):
        raise ValueError("Related Projects contains an unsupported nested repository")
    repos = [item.repo.casefold() for item in parsed]
    if len(repos) != len(set(repos)):
        raise ValueError("Duplicate Related Projects repository")
    for item in parsed:
        status = fetch_repo_status_details(item.repo, token, item.branch)
        if type(status.merged_prs) is not int or status.merged_prs < 0:
            status = replace(status, merged_prs=item.existing_merged_prs)
        # A root block can contain hand-authored, non-project nested notes.
        # They are not searchable as the repo but travel with it when ranked.
        items_by_start[item.start_index] = replace(
            item,
            status=status,
            lines=tuple(lines[item.start_index : item.group_end_index]),
        )

    ranked = iter(sorted(items_by_start.values(), key=_sort_key))
    output: list[str] = []
    index = 0
    while index < len(lines):
        item = items_by_start.get(index)
        if item is None:
            output.append(lines[index])
            index += 1
            continue
        output.extend(_render_status_item(next(ranked)))
        index = item.group_end_index
    return output


def update_readme(
    readme_path: Path,
    token: str | None = None,
    now: datetime | None = None,
) -> None:
    """Write a new timestamp only when rendered project information changes."""

    lines = readme_path.read_text(encoding="utf-8").splitlines()
    if now is None:
        now = datetime.now(UTC)
    timestamp = now.strftime("%Y-%m-%d %H:%M UTC")
    ts_line = f"_Last updated: {timestamp}; checks hourly_"

    output: list[str] = []
    changed = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.strip() != "## Related Projects":
            output.append(line)
            index += 1
            continue

        output.append(line)
        index += 1
        start = index
        while index < len(lines) and not lines[index].startswith("## "):
            index += 1
        original = lines[start:index]
        section = [line for line in original if not line.startswith("_Last updated:")]
        updated = _update_related_section(section, token)
        if updated == section:
            output.extend(original)
        else:
            changed = True
            output.extend([ts_line, *updated])

    if not changed:
        return

    # Ensure output file encoded as UTF-8 so emoji render correctly on Windows
    readme_path.write_text("\n".join(output) + "\n", encoding="utf-8")


if __name__ == "__main__":  # pragma: no cover
    token = os.environ.get("GITHUB_TOKEN")
    update_readme(Path(__file__).resolve().parent.parent / "README.md", token)
