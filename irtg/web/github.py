"""GitHub REST client and repository syncing for the web app.

Authentication, in order of preference (first that is configured wins):

1. a token saved in Settings (personal access token, or one obtained through the
   OAuth device flow),
2. ``IRTG_GITHUB_TOKEN`` from the environment,
3. none -- public repositories only, 60 API requests/hour.

The GitHub CLI login can be *imported* from Settings with one click
(`gh auth token`), which is the easiest way to get private-repo access locally.

Cloning uses the same token through ``http.extraHeader`` passed in environment
variables, so the token is never written to ``.git/config`` and never appears in
a process list.
"""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from irtg.log import get_logger
from irtg.vcs import GitError, git, is_repo

log = get_logger(__name__)

API = "https://api.github.com"
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})"
_REPO_RE = re.compile(
    rf"^(?:(?:https?://)?(?:www\.)?github\.com/)?(?P<owner>{_NAME})/(?P<repo>{_NAME}?)(?:\.git)?"
    r"(?:(?:/pull/|/pulls/|#)(?P<pr>\d+))?(?:[/?#].*)?$"
)


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int = 0, hint: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.hint = hint


@dataclass(slots=True, frozen=True)
class RepoRef:
    owner: str
    name: str
    pr: int | None = None

    @property
    def full(self) -> str:
        return f"{self.owner}/{self.name}"


def parse_target(text: str) -> RepoRef:
    """Accept `owner/repo`, `owner/repo#12`, and github.com repo or PR URLs."""
    text = (text or "").strip().rstrip("/")
    m = _REPO_RE.match(text)
    if not m or not m.group("repo"):
        raise GitHubError(
            "That does not look like a GitHub repository or pull request.",
            hint="Try owner/repo, owner/repo#123, or https://github.com/owner/repo/pull/123",
        )
    pr = m.group("pr")
    return RepoRef(m.group("owner"), m.group("repo").removesuffix(".git"), int(pr) if pr else None)


def gh_cli_token() -> str | None:
    """Token from a local `gh auth login`, if the GitHub CLI is installed."""
    exe = shutil.which("gh")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "auth", "token"], capture_output=True, timeout=15, check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = proc.stdout.decode().strip()
    return token if proc.returncode == 0 and token else None


class GitHub:
    def __init__(self, token: str | None = None, *, timeout: float = 20.0) -> None:
        self.token = token or None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "receipts-web",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        self._client = httpx.Client(base_url=API, headers=headers, timeout=timeout)
        self.rate: dict[str, int] = {}

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------ core
    def _get(self, path: str, **params: Any) -> Any:
        try:
            resp = self._client.get(path, params={k: v for k, v in params.items() if v is not None})
        except httpx.HTTPError as exc:
            raise GitHubError(f"Could not reach GitHub: {exc}", hint="Check your network.") from exc
        self._track(resp)
        if resp.status_code >= 400:
            raise self._error(resp)
        return resp.json()

    def _track(self, resp: httpx.Response) -> None:
        for key in ("limit", "remaining", "reset"):
            value = resp.headers.get(f"x-ratelimit-{key}")
            if value and value.isdigit():
                self.rate[key] = int(value)

    def _error(self, resp: httpx.Response) -> GitHubError:
        try:
            message = resp.json().get("message", resp.text)
        except ValueError:
            message = resp.text
        status = resp.status_code
        if status in (403, 429) and self.rate.get("remaining") == 0:
            wait = max(0, self.rate.get("reset", 0) - int(time.time()))
            return GitHubError(
                f"GitHub API rate limit reached; resets in {wait // 60 + 1} min.",
                status,
                hint="" if self.token else "Connect GitHub in Settings for 5,000 requests/hour.",
            )
        if status == 404:
            return GitHubError(
                "Not found on GitHub.",
                status,
                hint="If it is a private repository, connect a GitHub token with access to it."
                if not self.token
                else "Check the name, and that your token can access this repository.",
            )
        if status == 401:
            return GitHubError("GitHub rejected the token (401).", status,
                               hint="Reconnect GitHub in Settings.")
        return GitHubError(f"GitHub error {status}: {message}", status)

    # ------------------------------------------------------------ endpoints
    def viewer(self) -> dict[str, Any]:
        user = self._get("/user")
        return {"login": user["login"], "name": user.get("name"), "avatar": user.get("avatar_url")}

    def repo(self, ref: RepoRef) -> dict[str, Any]:
        r = self._get(f"/repos/{ref.full}")
        return {
            "full_name": r["full_name"],
            "description": r.get("description") or "",
            "private": r["private"],
            "default_branch": r["default_branch"],
            "language": r.get("language") or "",
            "stars": r.get("stargazers_count", 0),
            "forks": r.get("forks_count", 0),
            "open_issues": r.get("open_issues_count", 0),
            "html_url": r["html_url"],
            "clone_url": r["clone_url"],
            "pushed_at": r.get("pushed_at"),
        }

    def pulls(
        self, ref: RepoRef, *, state: str = "open", page: int = 1, per_page: int = 25
    ) -> list[dict[str, Any]]:
        rows = self._get(
            f"/repos/{ref.full}/pulls", state=state, page=page, per_page=per_page,
            sort="updated", direction="desc",
        )
        return [_pr_summary(p) for p in rows]

    def pull(self, ref: RepoRef, number: int) -> dict[str, Any]:
        p = self._get(f"/repos/{ref.full}/pulls/{number}")
        out = _pr_summary(p)
        out.update(
            {
                "body": p.get("body") or "",
                "base_sha": p["base"]["sha"],
                "base_ref": p["base"]["ref"],
                "head_sha": p["head"]["sha"],
                "additions": p.get("additions", 0),
                "deletions": p.get("deletions", 0),
                "changed_files": p.get("changed_files", 0),
                "commits": p.get("commits", 0),
                "mergeable_state": p.get("mergeable_state"),
            }
        )
        return out

    def my_repos(self, *, page: int = 1, per_page: int = 50, q: str = "") -> list[dict[str, Any]]:
        if not self.token:
            raise GitHubError("Connect GitHub to list your repositories.", 401)
        rows = self._get(
            "/user/repos", page=page, per_page=per_page, sort="pushed",
            affiliation="owner,collaborator,organization_member",
        )
        out = [
            {
                "full_name": r["full_name"],
                "private": r["private"],
                "language": r.get("language") or "",
                "description": r.get("description") or "",
                "pushed_at": r.get("pushed_at"),
                "stars": r.get("stargazers_count", 0),
            }
            for r in rows
        ]
        if q:
            ql = q.lower()
            out = [r for r in out if ql in r["full_name"].lower() or ql in r["description"].lower()]
        return out

    def file_text(self, ref: RepoRef, path: str, sha: str) -> str | None:
        try:
            data = self._get(f"/repos/{ref.full}/contents/{path}", ref=sha)
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if isinstance(data, dict) and data.get("encoding") == "base64":
            return base64.b64decode(data["content"]).decode("utf-8", "replace")
        return None

    def upsert_comment(self, ref: RepoRef, number: int, body: str, marker: str) -> str:
        """Update our previous comment (found by `marker`) or create one. Returns its URL."""
        if not self.token:
            raise GitHubError("Connect GitHub with a token that can comment on PRs.", 401)
        existing = None
        for page in range(1, 6):
            rows = self._get(f"/repos/{ref.full}/issues/{number}/comments", page=page,
                             per_page=100)
            existing = next((c for c in rows if (c.get("body") or "").startswith(marker)), None)
            if existing or len(rows) < 100:
                break
        if existing:
            resp = self._client.patch(f"/repos/{ref.full}/issues/comments/{existing['id']}",
                                      json={"body": body})
        else:
            resp = self._client.post(f"/repos/{ref.full}/issues/{number}/comments",
                                     json={"body": body})
        self._track(resp)
        if resp.status_code >= 400:
            raise self._error(resp)
        return resp.json()["html_url"]


def _pr_summary(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": p["number"],
        "title": p["title"],
        "state": "merged" if p.get("merged_at") else p["state"],
        "draft": p.get("draft", False),
        "author": (p.get("user") or {}).get("login", ""),
        "author_association": p.get("author_association", ""),
        "head_label": p["head"].get("label", ""),
        "base_label": p["base"].get("ref", ""),
        "updated_at": p.get("updated_at"),
        "created_at": p.get("created_at"),
        "html_url": p["html_url"],
        "head_sha": p["head"]["sha"],
    }


# ---------------------------------------------------------------------------
# repository sync
# ---------------------------------------------------------------------------


def _auth_env(token: str | None) -> dict[str, str]:
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }


def sync_pr(
    cache_dir: Path, ref: RepoRef, number: int, base_sha: str, head_sha: str,
    token: str | None = None,
) -> Path:
    """Make sure a local clone has both the PR head and its base commit.

    A blobless clone (`--filter=blob:none`) keeps big repositories cheap: history
    is fetched, file contents only when a worktree needs them. The PR head is
    fetched through GitHub's `pull/N/head` ref, which works for PRs from forks.
    """
    path = cache_dir / f"{ref.owner}__{ref.name}"
    env = _auth_env(token)
    url = f"https://github.com/{ref.full}.git"
    if not is_repo(path):
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        git(["clone", "--no-checkout", "--quiet", "--filter=blob:none", url, str(path)],
            timeout=3600, env_extra=env)
        git(["config", "core.autocrlf", "false"], path)
        git(["config", "gc.auto", "0"], path)
    refspecs = [f"+refs/pull/{number}/head:refs/receipts/pr/{number}"]
    try:
        git(["fetch", "--quiet", "--filter=blob:none", "origin", *refspecs], path,
            timeout=1800, env_extra=env)
    except GitError as exc:
        raise GitHubError(f"Could not fetch PR #{number}: {exc.stderr.strip()[:300]}") from exc
    for sha in (base_sha, head_sha):
        if git(["cat-file", "-e", f"{sha}^{{commit}}"], path, check=False).returncode != 0:
            git(["fetch", "--quiet", "--filter=blob:none", "origin", sha], path,
                check=False, timeout=1800, env_extra=env)
    missing = [
        s for s in (base_sha, head_sha)
        if git(["cat-file", "-e", f"{s}^{{commit}}"], path, check=False).returncode != 0
    ]
    if missing:
        raise GitHubError(f"Commit(s) not reachable after fetch: {', '.join(m[:10] for m in missing)}")
    return path
