# dev-agents

Reusable, repository-aware LangGraph workflows for software-engineering automation.

This project owns workflow orchestration and reusable context loading. Target repositories own
their architecture knowledge, coding rules, and product terminology; dev-agents reads that
information from their current local checkout.

## Setup

Install [uv](https://docs.astral.sh/uv/) and create a local project configuration:

```bash
cp config/projects.example.yaml config/projects.yaml
# Edit config/projects.yaml for your machine.
uv sync --group dev
```

Inspect a configured repository without modifying it:

```bash
uv run dev-agents inspect codex-cryptica
uv run dev-agents inspect codex-cryptica --base main --head HEAD
```

The command writes a JSON inspection summary to stdout. Its Git commands are read-only.

## Run the PR fixer as a daemon

See [docs/pr-fixer-daemon.md](docs/pr-fixer-daemon.md) for the systemd and Cloudflare Tunnel
setup. Secrets and tunnel credentials remain outside the repository.

## Persona sweeps

Scheduled single-purpose improvement PRs (performance, accessibility, dependency injection),
with personas defined in the target repository. See [docs/sweeps.md](docs/sweeps.md).

## CI failure issues

The daemon can watch a workflow and file an issue when it keeps failing:

```yaml
ci_watch:
  - workflow: coverage-deploy.yml
    branch: staging
issue_fixers:
  - label: ci-fix
    kind: fix
    base_branch: staging
    branch_prefix: dev-agents/ci-fix-
    max_open_issues: 1
```

Tests or coverage thresholds that fail in `consecutive_failures` runs in a row (default 2) get a
`ci-fix` issue, which the queue above picks up. Repeated failures that name neither get a
`ci-infra` issue for a person. The next passing run closes the issue. Every check logs one
`ci-watch` line, including why it did nothing (for example `reason=below-threshold`).

## Review effort for big PRs

Findings per changed line drop sharply on big PRs, so their Codex auditor can run harder than
the default `review_reasoning_effort`:

```yaml
pr_fixer:
  review_reasoning_effort: high
  review_large_pr_lines: 400            # additions plus deletions
  review_large_pr_reasoning_effort: xhigh
```

Fallback reviewers keep their own effort whatever the PR's size.

## GitHub Actions runner

This PC also hosts a self-hosted runner for Codex-Cryptica's scheduled coverage workflow. See
[docs/github-runner.md](docs/github-runner.md).

## Visualize workflow runs

Generate a local HTML view of the LangGraph flows and recent job timelines:

```bash
uv run dev-agents visualize codex-cryptica --config config/projects.yaml \
  --output /tmp/dev-agents-flow.html
```

See [docs/observability.md](docs/observability.md) for details.

## Development

```bash
uv run ruff check .
uv run mypy src
uv run pytest
```
