import logging
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from backend.config import settings
from backend.integrations.github_client import GitHubAPIError, github_client, validate_github_segment
from backend.memory.rag import add_server_lore
from backend.middleware.admin_auth import require_admin_token

logger = logging.getLogger("zauq.github")

router = APIRouter(prefix="/api/github", tags=["GitHub Integration"])


class IngestRepoRequest(BaseModel):
    guild_id: str = Field(..., min_length=1, max_length=30)
    owner: str = Field(..., min_length=1, max_length=100)
    repo: str = Field(..., min_length=1, max_length=100)


def _map_github_error(exc: Exception, action: str) -> HTTPException:
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, GitHubAPIError):
        if exc.status_code == 404:
            return HTTPException(status_code=404, detail=f"GitHub resource not found while {action}.")
        if exc.status_code in (403, 429):
            return HTTPException(status_code=502, detail="GitHub API rate limit or access denied.")
        return HTTPException(status_code=502, detail=f"GitHub upstream error ({exc.status_code}).")
    return HTTPException(status_code=500, detail=f"Failed while {action}.")


@router.get("/pr")
async def get_pr_info(
    owner: str = Query(..., max_length=100),
    repo: str = Query(..., max_length=100),
    pr_number: int = Query(..., ge=1),
):
    try:
        return await github_client.get_pr_diff(owner, repo, pr_number)
    except Exception as e:
        logger.error("Failed to fetch PR #%s for %s/%s: %s", pr_number, owner, repo, type(e).__name__)
        raise _map_github_error(e, "fetching GitHub PR info")


@router.get("/issue")
async def get_issue_info(
    owner: str = Query(..., max_length=100),
    repo: str = Query(..., max_length=100),
    issue_number: int = Query(..., ge=1),
):
    try:
        return await github_client.get_issue(owner, repo, issue_number)
    except Exception as e:
        logger.error("Failed to fetch issue #%s for %s/%s: %s", issue_number, owner, repo, type(e).__name__)
        raise _map_github_error(e, "fetching GitHub issue info")


@router.post("/ingest")
async def ingest_repo_readme(req: IngestRepoRequest, request: Request):
    try:
        safe_owner = validate_github_segment(req.owner, "owner")
        safe_repo = validate_github_segment(req.repo, "repo")
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    if req.guild_id == "global":
        await require_admin_token(request)

    repo_full_name = f"{safe_owner}/{safe_repo}"
    allowed_repos = [r.strip().lower() for r in settings.GITHUB_ALLOWED_REPOS.split(",") if r.strip()]
    if "*" not in allowed_repos and repo_full_name.lower() not in allowed_repos:
        raise HTTPException(
            status_code=403,
            detail=f"Repository {repo_full_name} is not whitelisted for ingestion. Admin must add it to GITHUB_ALLOWED_REPOS.",
        )

    try:
        readme_text = await github_client.get_repo_readme(safe_owner, safe_repo)
        res = await add_server_lore(
            req.guild_id,
            source_type="repo",
            content=f"Repo {repo_full_name} README:\n{readme_text}",
        )
        return {"status": "success", "repo": repo_full_name, "data": res}
    except Exception as e:
        logger.error("Failed to ingest repo %s: %s", repo_full_name, type(e).__name__)
        raise _map_github_error(e, "ingesting repository README")
