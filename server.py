"""FastMCP server: tool registration, auth wiring, ASGI app, health endpoints.

The server exposes a deliberately narrow set of GitHub operations. By design:
  - No tool deletes anything (repo, branch, file).
  - No tool creates or transfers repositories.
  - Writes to protected branches are blocked by policy.
  - Writes to forbidden paths (e.g. .github/workflows/) are blocked by policy.

Auth (pattern B): the caller's GitHub fine-grained PAT travels in the
Authorization header on every MCP request, is extracted per-call, and is used
as the GitHub credential for that one operation. It is never stored or logged.
"""
from __future__ import annotations

import base64
import json
import sys
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Optional

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from . import audit, policy, templates
from .auth import AuthContext, AuthError, extract_auth
from .config import Config, load_config
from .github_client import GitHubClient, GitHubError
from .models import (
    AddCommentInput,
    CreateBranchInput,
    CreatePullRequestInput,
    GetPullRequestInput,
    ListBranchesInput,
    ListPullRequestsInput,
    PushFilesInput,
    RepoInput,
    split_repo,
)
from .policy import PolicyError

# Module-level singletons set up in main() so they're accessible from tools.
_CONFIG: Optional[Config] = None

# Per-request auth context. Set by middleware before the tool executes, read
# inside tool functions. This is the standard pattern for passing request-scoped
# state into FastMCP tools, since tool signatures only receive their typed input.
_auth_ctx: ContextVar[Optional[AuthContext]] = ContextVar("auth_ctx", default=None)


def _config() -> Config:
    assert _CONFIG is not None, "Config not initialized; call main() first."
    return _CONFIG


def _current_auth() -> AuthContext:
    ctx = _auth_ctx.get()
    if ctx is None:
        # This shouldn't happen — the middleware refuses requests without auth —
        # but we defend in depth in case a tool is invoked outside HTTP.
        raise AuthError("No auth context on this request.")
    return ctx


# ---------------------------------------------------------------------------
# Tool execution wrapper: shared try/except + audit logging
# ---------------------------------------------------------------------------

async def _run_tool(
    tool_name: str,
    repo: Optional[str],
    body: Callable[[GitHubClient, AuthContext], Awaitable[Any]],
) -> str:
    """Boilerplate every tool needs: pull auth, build client, log, map errors.

    Returns a JSON string (MCP tools return strings; structured payload travels
    inside that string).
    """
    try:
        auth_ctx = _current_auth()
    except AuthError as exc:
        audit.audit("tool_call", tool=tool_name, repo=repo, outcome="auth_error", reason=str(exc))
        return json.dumps({"error": "auth_error", "message": str(exc)})

    actor: Optional[str] = None
    try:
        async with GitHubClient(auth_ctx.github_token, _config()) as client:
            # Resolve the actor once. If the token is bad, this fails fast with 401.
            try:
                actor = await client.get_viewer_login()
            except GitHubError as exc:
                audit.audit(
                    "tool_call",
                    tool=tool_name,
                    repo=repo,
                    outcome="auth_error",
                    status=exc.status,
                    reason=exc.message,
                )
                return json.dumps(
                    {"error": "auth_error", "status": exc.status, "message": exc.message}
                )

            result = await body(client, auth_ctx)

            audit.audit(
                "tool_call", tool=tool_name, repo=repo, actor=actor, outcome="success"
            )
            return json.dumps(result, default=str)
    except PolicyError as exc:
        audit.audit(
            "tool_call",
            tool=tool_name,
            repo=repo,
            actor=actor,
            outcome="policy_denied",
            reason=str(exc),
        )
        return json.dumps({"error": "policy_denied", "message": str(exc)})
    except GitHubError as exc:
        audit.audit(
            "tool_call",
            tool=tool_name,
            repo=repo,
            actor=actor,
            outcome="github_error",
            status=exc.status,
            reason=exc.message,
        )
        return json.dumps(
            {"error": "github_error", "status": exc.status, "message": exc.message}
        )
    except Exception as exc:  # noqa: BLE001 -- last-resort safety net
        audit.audit(
            "tool_call",
            tool=tool_name,
            repo=repo,
            actor=actor,
            outcome="unexpected_error",
            reason=type(exc).__name__,
        )
        return json.dumps({"error": "unexpected_error", "message": type(exc).__name__})


# ---------------------------------------------------------------------------
# FastMCP server + tools
# ---------------------------------------------------------------------------

mcp = FastMCP("github_mcp")


@mcp.tool(
    name="github_get_repo_info",
    annotations={
        "title": "Get repository info",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def github_get_repo_info(params: RepoInput) -> str:
    """Return basic information about a repository (default branch, description, etc).

    Use this first to discover the default branch before creating a feature branch
    or opening a PR. Repo must be on the server's allowlist.
    """
    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        owner, name = split_repo(params.repo)
        data = await client.get_repo(owner, name)
        return {
            "full_name": data.get("full_name"),
            "default_branch": data.get("default_branch"),
            "description": data.get("description"),
            "private": data.get("private"),
            "html_url": data.get("html_url"),
        }

    return await _run_tool("github_get_repo_info", params.repo, body)


@mcp.tool(
    name="github_list_branches",
    annotations={
        "title": "List branches",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def github_list_branches(params: ListBranchesInput) -> str:
    """List branches in a repository. Paginated."""

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        owner, name = split_repo(params.repo)
        data = await client.list_branches(owner, name, per_page=params.per_page, page=params.page)
        return {
            "page": params.page,
            "per_page": params.per_page,
            "branches": [
                {"name": b.get("name"), "sha": b.get("commit", {}).get("sha"), "protected": b.get("protected")}
                for b in (data or [])
            ],
        }

    return await _run_tool("github_list_branches", params.repo, body)


@mcp.tool(
    name="github_create_branch",
    annotations={
        "title": "Create a branch",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def github_create_branch(params: CreateBranchInput) -> str:
    """Create a new branch from an existing branch.

    The new branch name is validated; protected branches cannot be the *new* branch
    (but can be the source). Fails if the branch already exists.
    """

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        policy.assert_branch_name_safe(params.new_branch)
        policy.assert_branch_writable(params.new_branch, _config())
        owner, name = split_repo(params.repo)
        # Resolve the source branch's SHA, then create the new ref.
        source = await client.get_ref(owner, name, f"heads/{params.from_branch}")
        sha = source["object"]["sha"]
        ref_result = await client.create_ref(
            owner, name, f"refs/heads/{params.new_branch}", sha
        )
        return {
            "created_branch": params.new_branch,
            "from_branch": params.from_branch,
            "sha": sha,
            "ref": ref_result.get("ref"),
        }

    return await _run_tool("github_create_branch", params.repo, body)


@mcp.tool(
    name="github_push_files",
    annotations={
        "title": "Create or update files on a branch",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def github_push_files(params: PushFilesInput) -> str:
    """Create or update one or more files on a branch.

    Each file is committed individually via the contents API; if the file
    already exists on that branch its current sha is fetched first so the write
    is an update rather than a conflict. Writes to protected branches and
    forbidden path prefixes are refused by policy.
    """

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        policy.assert_branch_name_safe(params.branch)
        policy.assert_branch_writable(params.branch, _config())
        policy.assert_paths_allowed([f.path for f in params.files], _config())

        owner, name = split_repo(params.repo)
        results = []
        for change in params.files:
            existing = await client.get_contents(owner, name, change.path, ref=params.branch)
            sha = existing.get("sha") if isinstance(existing, dict) else None
            content_b64 = base64.b64encode(change.content.encode("utf-8")).decode("ascii")
            put_result = await client.put_contents(
                owner,
                name,
                change.path,
                message=params.commit_message,
                content_b64=content_b64,
                branch=params.branch,
                sha=sha,
            )
            commit = put_result.get("commit", {}) if isinstance(put_result, dict) else {}
            results.append(
                {
                    "path": change.path,
                    "action": "updated" if sha else "created",
                    "commit_sha": commit.get("sha"),
                }
            )
        return {"branch": params.branch, "files": results}

    return await _run_tool("github_push_files", params.repo, body)


@mcp.tool(
    name="github_create_pull_request",
    annotations={
        "title": "Open a pull request",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def github_create_pull_request(params: CreatePullRequestInput) -> str:
    """Open a pull request with a structured, templated body.

    The body is assembled server-side from required fields (summary, motivation,
    testing) and optional fields. This guarantees a consistent shape across all
    PRs opened through this server.
    """

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        policy.assert_branch_name_safe(params.head)
        policy.assert_branch_name_safe(params.base)
        owner, name = split_repo(params.repo)

        actor = await client.get_viewer_login()
        body_md = templates.render_pr_body(
            summary=params.summary,
            motivation=params.motivation,
            testing=params.testing,
            breaking_changes=params.breaking_changes,
            related_issues=params.related_issues,
            checklist=params.checklist,
            opened_by=actor,
        )

        pr = await client.create_pull(
            owner,
            name,
            title=params.title,
            head=params.head,
            base=params.base,
            body=body_md,
            draft=params.draft,
        )
        return {
            "number": pr.get("number"),
            "html_url": pr.get("html_url"),
            "state": pr.get("state"),
            "draft": pr.get("draft"),
            "head": params.head,
            "base": params.base,
        }

    return await _run_tool("github_create_pull_request", params.repo, body)


@mcp.tool(
    name="github_get_pull_request",
    annotations={
        "title": "Get pull request",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def github_get_pull_request(params: GetPullRequestInput) -> str:
    """Fetch a pull request's current state, title, branches, mergeability, etc."""

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        owner, name = split_repo(params.repo)
        pr = await client.get_pull(owner, name, params.number)
        return {
            "number": pr.get("number"),
            "title": pr.get("title"),
            "state": pr.get("state"),
            "draft": pr.get("draft"),
            "head": pr.get("head", {}).get("ref"),
            "base": pr.get("base", {}).get("ref"),
            "mergeable": pr.get("mergeable"),
            "mergeable_state": pr.get("mergeable_state"),
            "html_url": pr.get("html_url"),
            "user": pr.get("user", {}).get("login"),
        }

    return await _run_tool("github_get_pull_request", params.repo, body)


@mcp.tool(
    name="github_list_pull_requests",
    annotations={
        "title": "List pull requests",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def github_list_pull_requests(params: ListPullRequestsInput) -> str:
    """List pull requests in a repository, filtered by state."""

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        owner, name = split_repo(params.repo)
        prs = await client.list_pulls(
            owner, name, state=params.state, per_page=params.per_page, page=params.page
        )
        return {
            "state": params.state,
            "page": params.page,
            "per_page": params.per_page,
            "pulls": [
                {
                    "number": p.get("number"),
                    "title": p.get("title"),
                    "state": p.get("state"),
                    "draft": p.get("draft"),
                    "head": p.get("head", {}).get("ref"),
                    "base": p.get("base", {}).get("ref"),
                    "html_url": p.get("html_url"),
                    "user": p.get("user", {}).get("login"),
                }
                for p in (prs or [])
            ],
        }

    return await _run_tool("github_list_pull_requests", params.repo, body)


@mcp.tool(
    name="github_add_comment",
    annotations={
        "title": "Add a comment to a PR or issue",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def github_add_comment(params: AddCommentInput) -> str:
    """Add a markdown comment to a pull request or issue.

    The GitHub comments API treats PRs as issues for this endpoint, so a single
    tool covers both cases.
    """

    async def body(client: GitHubClient, _auth: AuthContext) -> Any:
        policy.assert_repo_allowed(params.repo, _config())
        owner, name = split_repo(params.repo)
        comment = await client.create_issue_comment(owner, name, params.number, params.body)
        return {
            "id": comment.get("id"),
            "html_url": comment.get("html_url"),
            "user": comment.get("user", {}).get("login"),
        }

    return await _run_tool("github_add_comment", params.repo, body)


# ---------------------------------------------------------------------------
# HTTP layer: auth middleware, health endpoints, mount MCP app
# ---------------------------------------------------------------------------

class AuthMiddleware(BaseHTTPMiddleware):
    """Extract bearer token on every request and stash it in a ContextVar.

    Health endpoints are exempt.
    """

    EXEMPT_PATHS = {"/healthz", "/readyz"}

    async def dispatch(self, request: Request, call_next):
        if request.url.path in self.EXEMPT_PATHS:
            return await call_next(request)

        try:
            ctx = extract_auth(request)
        except AuthError as exc:
            return JSONResponse(
                {"error": "auth_error", "message": str(exc)}, status_code=401
            )

        token = _auth_ctx.set(ctx)
        try:
            return await call_next(request)
        finally:
            _auth_ctx.reset(token)


async def healthz(_request: Request) -> Response:
    """Liveness probe. Process is up."""
    return JSONResponse({"status": "ok"})


async def readyz(_request: Request) -> Response:
    """Readiness probe. Config loaded and allowlist non-empty."""
    cfg = _config()
    if not cfg.allowed_repos:
        return JSONResponse(
            {"status": "not_ready", "reason": "ALLOWED_REPOS is empty"},
            status_code=503,
        )
    return JSONResponse({"status": "ready", "allowed_repo_count": len(cfg.allowed_repos)})


def build_app() -> Starlette:
    """Compose the ASGI app: health routes + MCP streamable-HTTP app + auth middleware."""
    mcp_app = mcp.streamable_http_app()
    app = Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/readyz", readyz),
            Mount("/", app=mcp_app),
        ],
    )
    app.add_middleware(AuthMiddleware)
    return app


def main() -> None:
    global _CONFIG
    _CONFIG = load_config()
    audit.configure_logging(_CONFIG.log_level)

    if not _CONFIG.allowed_repos:
        audit.audit(
            "startup_warning",
            outcome="empty_allowlist",
            reason="Server will refuse all repo operations until ALLOWED_REPOS is set.",
        )

    audit.audit(
        "startup",
        host=_CONFIG.host,
        port=_CONFIG.port,
        allowed_repo_count=len(_CONFIG.allowed_repos),
        protected_branches=_CONFIG.protected_branches,
    )

    uvicorn.run(
        build_app(),
        host=_CONFIG.host,
        port=_CONFIG.port,
        log_config=None,  # we configure logging ourselves
    )


if __name__ == "__main__":
    main()
