"""Policy enforcement: repo allowlist, protected branches, forbidden paths.

This module is the *only* layer that enforces what the server will and will not
do, beyond the choice of which tools to expose. Every write tool MUST call into
these functions before issuing a GitHub API call.
"""
from __future__ import annotations

from .config import Config


class PolicyError(ValueError):
    """Raised when a request violates server policy.

    The message is surfaced to the MCP client verbatim and should be specific
    enough that the agent can correct the request (or stop).
    """


def assert_repo_allowed(repo: str, config: Config) -> None:
    """Reject any operation on a repo that isn't on the allowlist.

    The check is exact match on "owner/repo". No globbing. If the allowlist is
    empty, every repo is rejected — fail closed.
    """
    if not config.allowed_repos:
        raise PolicyError(
            "No repositories are configured on this server. "
            "An administrator must set ALLOWED_REPOS."
        )
    if repo not in config.allowed_repos:
        raise PolicyError(
            f"Repository '{repo}' is not on this server's allowlist. "
            f"Allowed repos: {', '.join(config.allowed_repos)}"
        )


def assert_branch_writable(branch: str, config: Config) -> None:
    """Reject pushes/file writes whose *head* (target of the write) is protected.

    Note: this is asymmetric with PR creation. You can open a PR *targeting*
    main; you cannot push commits directly *to* main via this server.
    """
    if branch in config.protected_branches:
        raise PolicyError(
            f"Branch '{branch}' is protected and cannot be written to directly. "
            f"Create a feature branch and open a pull request instead."
        )


def assert_branch_name_safe(branch: str) -> None:
    """Reject obviously dangerous branch names."""
    if not branch or not branch.strip():
        raise PolicyError("Branch name must not be empty.")
    if branch.startswith("-"):
        raise PolicyError("Branch name must not start with '-'.")
    if any(ch in branch for ch in (" ", "..", "~", "^", ":", "?", "*", "[", "\\")):
        raise PolicyError(
            f"Branch name '{branch}' contains characters not allowed by git refs."
        )


def assert_paths_allowed(paths: list[str], config: Config) -> None:
    """Reject writes to forbidden path prefixes (e.g. CI workflow files)."""
    for path in paths:
        normalized = path.lstrip("/")
        for prefix in config.forbidden_path_prefixes:
            if normalized.startswith(prefix):
                raise PolicyError(
                    f"Path '{path}' is in a restricted location ('{prefix}'). "
                    f"Writes to this path are not permitted via this server."
                )
