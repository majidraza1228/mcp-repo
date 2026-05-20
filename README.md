# github-restricted-mcp

A deliberately narrow GitHub MCP (Model Context Protocol) server. Designed to
run remotely on OpenShift and be consumed by VS Code's native MCP client.

The server exposes only safe, additive operations:

- Create a branch
- Push files to a branch
- Create a pull request (with a structured, templated body)
- Add a comment to a PR or issue
- Read operations needed to compose the above

**Operations not exposed, on purpose:**

- Delete repository
- Delete branch
- Create repository
- Force push
- Write to protected branches (`main`, `master`, `production`, `prod`, etc.)
- Write to `.github/workflows/...`

The safety guarantee is structural: tools that aren't implemented can't be
invoked, no matter how the LLM is prompted.

## Authentication model

Per-user PAT pass-through. Each developer puts their own GitHub fine-grained
PAT into VS Code's `mcp.json`; it travels as the `Authorization: Bearer`
header; the server uses it as the GitHub credential for that single request.
Tokens are never stored or logged. Every PR and comment is attributed to the
real user on GitHub.

See [`docs/vscode-setup.md`](docs/vscode-setup.md) for the end-user setup.

## Local development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Minimal config to run locally
export ALLOWED_REPOS="your-org/your-test-repo"
export LOG_LEVEL=DEBUG

# Run
python -m github_mcp.server

# In another terminal, hit the health endpoint
curl http://localhost:8080/healthz
curl http://localhost:8080/readyz
```

Point a local VS Code at `http://localhost:8080/mcp` to test before deploying.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The `tests/test_policy.py` suite is the most important — it covers the
safety rails (allowlist, protected branches, forbidden paths).

## Deploying to OCP

Manifests live in `deploy/ocp/`. The order:

```bash
# 1. Edit the ConfigMap with your real allowlist.
oc apply -f deploy/ocp/configmap.yaml

# 2. Build and push the image (e.g. via BuildConfig or external CI).
#    Then update the image: field in deployment.yaml.
oc apply -f deploy/ocp/deployment.yaml
oc apply -f deploy/ocp/service.yaml
oc apply -f deploy/ocp/route.yaml

# 3. Get the public URL
oc get route github-mcp -o jsonpath='{.spec.host}'
```

The server runs as non-root on port 8080 with a read-only root filesystem and
all Linux capabilities dropped — compatible with OCP's default
`restricted-v2` SCC.

### Liveness vs readiness

- `/healthz` — process is up.
- `/readyz` — returns 503 until `ALLOWED_REPOS` is non-empty. This means a
  misconfigured deployment will never receive traffic.

## Known gaps

- **NetworkPolicy** is not included; the target cluster does not currently
  enforce them. When the cluster does support them, add one that restricts
  egress to `api.github.com` only.
- **Audit log forwarding**: events go to stdout in structured JSON. Wiring
  them into a log aggregator (Loki, Splunk, EFK) is a downstream concern.
- **No rate limiting in the server itself** beyond the per-Route HAProxy
  limits. If abuse becomes a concern, add a per-token bucket.

## Project layout

```
src/github_mcp/
  server.py         FastMCP setup, tool registration, HTTP app, health endpoints
  auth.py           Extract per-user PAT from Authorization header
  config.py         Env/ConfigMap-driven configuration
  policy.py         Allowlist + protected branches + forbidden paths
  github_client.py  Async httpx wrapper for the GitHub REST API
  templates.py      PR body rendering
  models.py         Pydantic input models for every tool
  audit.py          Structured JSON logging to stdout
tests/              Unit tests for policy, templates, auth
deploy/ocp/         Deployment, Service, Route, ConfigMap
docs/               End-user setup guide
```
