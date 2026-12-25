import re
import httpx
from typing import Dict, Any, Optional

_GITHUB_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_MAX_GITHUB_BYTES = 256 * 1024  # 256 KB cap


class GitHubAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def validate_github_segment(value: str, label: str = "segment") -> str:
    clean = (value or "").strip()
    if not _GITHUB_SEG_RE.fullmatch(clean) or clean in (".", ".."):
        raise ValueError(f"Invalid GitHub {label} name.")
    return clean


async def _bounded_get_text(client: httpx.AsyncClient, url: str, headers: Dict[str, str], max_bytes: int = _MAX_GITHUB_BYTES) -> tuple[int, str]:
    async with client.stream("GET", url, headers=headers) as res:
        chunks: list[bytes] = []
        total = 0
        async for chunk in res.aiter_bytes():
            remaining = max_bytes - total
            if remaining <= 0:
                break
            chunks.append(chunk[:remaining])
            total += min(len(chunk), remaining)
        return res.status_code, b"".join(chunks).decode("utf-8", errors="replace")


class GitHubClient:
    def __init__(self, token: Optional[str] = None):
        self.token = token
        self.base_url = "https://api.github.com"

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "Zauq-Discord-Bot"
        }
        if self.token:
            headers["Authorization"] = f"token {self.token}"
        return headers

    async def get_pr_diff(self, owner: str, repo: str, pr_number: int) -> Dict[str, Any]:
        safe_owner = validate_github_segment(owner, "owner")
        safe_repo = validate_github_segment(repo, "repo")
        if pr_number < 1:
            raise ValueError("PR number must be a positive integer.")

        url = f"{self.base_url}/repos/{safe_owner}/{safe_repo}/pulls/{pr_number}"
        diff_headers = self._headers()
        diff_headers["Accept"] = "application/vnd.github.v3.diff"

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False, trust_env=False) as client:
            status_code, diff_text = await _bounded_get_text(client, url, diff_headers)
            if status_code != 200:
                raise GitHubAPIError(status_code, f"GitHub API Error ({status_code})")

            details_res = await client.get(url, headers=self._headers())
            pr_data = details_res.json() if details_res.status_code == 200 else {}
            if not isinstance(pr_data, dict):
                pr_data = {}

            return {
                "title": pr_data.get("title") or f"PR #{pr_number}",
                "author": (pr_data.get("user") or {}).get("login", "unknown"),
                "state": pr_data.get("state") or "open",
                "diff": diff_text[:4000],
            }

    async def get_issue(self, owner: str, repo: str, issue_number: int) -> Dict[str, Any]:
        safe_owner = validate_github_segment(owner, "owner")
        safe_repo = validate_github_segment(repo, "repo")
        if issue_number < 1:
            raise ValueError("Issue number must be a positive integer.")

        url = f"{self.base_url}/repos/{safe_owner}/{safe_repo}/issues/{issue_number}"

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False, trust_env=False) as client:
            res = await client.get(url, headers=self._headers())
            if res.status_code != 200:
                raise GitHubAPIError(res.status_code, f"GitHub API Error ({res.status_code})")

            data = res.json()
            if not isinstance(data, dict):
                data = {}
            return {
                "title": data.get("title") or f"Issue #{issue_number}",
                "author": (data.get("user") or {}).get("login", "unknown"),
                "state": data.get("state") or "open",
                "body": (data.get("body") or "No description provided.")[:3000],
            }

    async def get_repo_readme(self, owner: str, repo: str) -> str:
        safe_owner = validate_github_segment(owner, "owner")
        safe_repo = validate_github_segment(repo, "repo")
        url = f"{self.base_url}/repos/{safe_owner}/{safe_repo}/readme"
        headers = self._headers()
        headers["Accept"] = "application/vnd.github.v3.raw"

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False, trust_env=False) as client:
            status_code, readme_text = await _bounded_get_text(client, url, headers)
            if status_code != 200:
                raise GitHubAPIError(status_code, f"Failed to fetch README ({status_code})")
            return readme_text[:8000]


github_client = GitHubClient()
