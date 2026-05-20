# Using the GitHub Restricted MCP Server from VS Code

This server runs on OpenShift. You don't install anything heavy locally — you
just point VS Code at the server URL and supply your own GitHub fine-grained
PAT (Personal Access Token).

## 1. Create a GitHub fine-grained PAT

1. Open <https://github.com/settings/personal-access-tokens/new>.
2. **Resource owner**: pick the org that owns the repositories you'll work in.
3. **Repository access**: "Only select repositories", then choose only the
   repos on the server's allowlist.
4. **Permissions** — grant the minimum:
   - `Contents`: Read and write
   - `Pull requests`: Read and write
   - `Issues`: Read and write *(needed for comments — PR comments use the issues
     comments endpoint on GitHub's side)*
   - `Metadata`: Read-only *(auto-required)*
5. **Expiration**: 90 days or shorter. Set a calendar reminder to rotate.
6. Copy the token. You won't see it again.

> The MCP server itself blocks all destructive operations (no delete-repo,
> no delete-branch, no force-push, no create-repo). The PAT is only a second
> layer; even so, do not grant write access to repos outside the allowlist.

## 2. Configure VS Code

VS Code 1.99+ supports MCP servers natively. Create
`.vscode/mcp.json` in your workspace (or use the user-level equivalent):

```json
{
  "servers": {
    "github-restricted": {
      "type": "http",
      "url": "https://github-mcp.apps.YOUR-CLUSTER.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${input:github_pat}"
      }
    }
  },
  "inputs": [
    {
      "id": "github_pat",
      "type": "promptString",
      "description": "Your GitHub fine-grained PAT for the MCP server",
      "password": true
    }
  ]
}
```

Replace the URL with the one your platform team gives you. The first time you
invoke a tool, VS Code will prompt for the token; it stores it in your OS
secret store.

## 3. What the tools do

| Tool | What it does |
|---|---|
| `github_get_repo_info` | Look up default branch and basic repo metadata |
| `github_list_branches` | Find existing branches |
| `github_create_branch` | Branch off an existing branch |
| `github_push_files` | Create or update files on a (non-protected) branch |
| `github_create_pull_request` | Open a PR using the structured template |
| `github_get_pull_request` | Read a PR's status |
| `github_list_pull_requests` | List PRs by state |
| `github_add_comment` | Comment on a PR or issue |

Operations explicitly **not** available, by design:

- Delete a repository
- Delete a branch
- Create a new repository
- Force-push or rewrite history
- Write to protected branches (`main`, `master`, `production`, `prod`, etc.)
- Write to forbidden paths (`.github/workflows/...`)

If you ask the agent to do one of these, the request will be refused regardless
of how it's phrased — there's no tool to call.

## 4. Troubleshooting

- **401 / auth_error** on every call → your PAT is missing, expired, or the
  scopes don't include the repo you targeted. Recreate the PAT.
- **policy_denied** with "not on this server's allowlist" → the repo isn't
  configured on the server. Ask the platform team to add it to the ConfigMap.
- **policy_denied** with "protected" → you're trying to push directly to a
  protected branch. Create a feature branch instead.
- **github_error** with status 422 on PR creation → usually means the head
  branch has no commits ahead of the base, or a PR already exists.
