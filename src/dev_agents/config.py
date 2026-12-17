"""Loading and validation for local target-repository configuration."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class FallbackProviderConfig(BaseModel):
    """One fallback provider entry in an ordered fallback chain."""

    model_config = ConfigDict(frozen=True)

    provider: Literal["codex", "muse", "claude", "agy"]
    model: str | None = None
    reasoning_effort: str | None = None
    review_reasoning_effort: str | None = None


def _combine_fallbacks(
    legacy_provider: Literal["codex", "muse", "claude", "agy"] | None,
    legacy_model: str | None,
    legacy_effort: str | None,
    fallbacks: list[FallbackProviderConfig],
    legacy_review_effort: str | None = None,
) -> list[FallbackProviderConfig]:
    """Return the ordered fallback chain, prepending the legacy single-fallback fields when set."""
    chain: list[FallbackProviderConfig] = []
    seen: set[str] = set()
    if legacy_provider is not None:
        chain.append(
            FallbackProviderConfig(
                provider=legacy_provider,
                model=legacy_model,
                reasoning_effort=legacy_effort,
                review_reasoning_effort=legacy_review_effort,
            )
        )
        seen.add(legacy_provider)
    for entry in fallbacks:
        if entry.provider not in seen:
            chain.append(entry)
            seen.add(entry.provider)
    return chain


class IssueFixerConfig(BaseModel):
    """Opt-in configuration for one label-driven issue queue.

    A project can run several of these concurrently (see
    ``ProjectConfig.issue_fixers``) -- e.g. a "bug" queue and a separate
    "gui-fix" queue for GUI enhancements -- each with its own label, branch
    prefix, and framing.
    """

    model_config = ConfigDict(frozen=True)

    label: str = "bug"
    # The kind frames the work and determines its PR title prefix; all kinds
    # use the same isolated branch, validation, and review pipeline.
    kind: Literal["fix", "enhancement", "copy", "agent", "answer", "help"] = "fix"
    provider: Literal["codex", "muse"] = "codex"
    model: str | None = None
    # None inherits the PR fixer's reasoning effort; set explicitly to pin
    # the writing effort for this queue (for example the answer queue).
    reasoning_effort: str | None = None
    # Codex queues only. When set, the implementation run first assesses the issue's scope; a
    # comprehensive issue gets a read-only planning pass at this effort, then the implementation
    # runs again at ``reasoning_effort`` with the plan. None skips the assessment.
    planning_effort: str | None = None
    # Codex queues only: resume the same session this many times when a run stops before pushing
    # without reporting a blocker (``SUMMARY: BLOCKED: ...``).
    continuations: int = Field(default=0, ge=0, le=10)
    # Codex queues only: a model that takes over in the same worktree, with the plan and the
    # partial work, when the queue's model still has not pushed after its continuations.
    handoff_model: str | None = None
    handoff_reasoning_effort: str | None = None
    # Answer queues only: run the copy reviewer on the draft before the PR
    # is opened and revise until it clears the score gate or the revision
    # cap is reached (the cap keeps a stuck draft from looping forever).
    pre_pr_review: bool = True
    pre_pr_score_threshold: float = Field(default=8.5, ge=0, le=10)
    pre_pr_max_revisions: int = Field(default=3, ge=0, le=10)
    # None inherits the PR fixer's fallback chain.
    fallback_provider: Literal["codex", "muse", "claude", "agy"] | None = None
    fallback_model: str | None = None
    fallback_reasoning_effort: str | None = None
    fallbacks: list[FallbackProviderConfig] = []
    base_branch: str = "main"
    branch_prefix: str = "dev-agents/issue-"
    timeout_minutes: int = 30
    max_open_issues: int = 5

    def resolved_fallbacks(self) -> list[FallbackProviderConfig]:
        return _combine_fallbacks(
            self.fallback_provider, self.fallback_model, self.fallback_reasoning_effort, self.fallbacks
        )


class CopyReviewConfig(BaseModel):
    """Review Answer changes and verify merged copy-fix corrections."""

    model_config = ConfigDict(frozen=True)

    base_branch: str = "staging"
    model: str = "gpt-6.1-sol"
    reasoning_effort: str = "low"
    fallback_provider: Literal["claude", "agy"] | None = None
    fallback_model: str | None = None
    fallback_reasoning_effort: str | None = None
    fallbacks: list[FallbackProviderConfig] = []
    timeout_minutes: int = 10
    page_globs: list[str] = ["*.md", "*.mdx", "*.mdoc"]
    instructions_path: Path | None = None

    def resolved_fallbacks(self) -> list[FallbackProviderConfig]:
        return _combine_fallbacks(
            self.fallback_provider, self.fallback_model, self.fallback_reasoning_effort, self.fallbacks
        )


class SweepConfig(BaseModel):
    """Scheduled persona sweeps: small, focused improvement PRs.

    Each persona's instructions, title, journal and diff limits live in the target repository
    under ``personas_dir`` as ``<persona>.md``; this block only says how to run them.
    """

    model_config = ConfigDict(frozen=True)

    personas_dir: str = ".agents/sweeps"
    base_branch: str = "staging"
    providers: list[str] = ["codex"]
    model: str | None = None
    reasoning_effort: str = "high"
    # Retries from a clean checkout when the configured providers leave no usable result.
    fallback_provider: Literal["claude", "agy"] | None = None
    fallback_model: str | None = None
    fallback_reasoning_effort: str | None = None
    fallbacks: list[FallbackProviderConfig] = []
    timeout_minutes: int = 30
    # How many of the persona's recent PRs the agent sees, so it does not redo earlier work.
    recent_pull_requests: int = Field(default=40, ge=0, le=200)
    log_dir: Path | None = None

    def resolved_fallbacks(self) -> list[FallbackProviderConfig]:
        return _combine_fallbacks(
            self.fallback_provider, self.fallback_model, self.fallback_reasoning_effort, self.fallbacks
        )


class CiWatchConfig(BaseModel):
    """File an issue when a CI workflow keeps failing (see ``dev_agents.workflows.ci_watch``).

    Failing tests or a missed coverage threshold get ``label``, which an issue fixer queue can
    pick up. Failures without either get ``infra_label``, which is left for a person.
    """

    model_config = ConfigDict(frozen=True)

    # Workflow file name, e.g. "coverage-deploy.yml".
    workflow: str
    branch: str = "main"
    label: str = "ci-fix"
    infra_label: str = "ci-infra"
    consecutive_failures: int = Field(default=2, ge=1, le=10)
    poll_seconds: int = Field(default=900, ge=60)


class ProjectConfig(BaseModel):
    """A target repository available to workflows."""

    model_config = ConfigDict(frozen=True)

    repo: Path
    github: str | None = None
    visualization_path: Path | None = None
    report_vercel_project: str | None = None
    report_vercel_scope: str | None = None
    report_vercel_alias: str | None = None
    report_vercel_token_env: str = "VERCEL_TOKEN"
    report_vercel_timeout_seconds: int = 120
    report_vercel_min_interval_seconds: int = 3600
    report_vercel_max_deployments_24h: int = 24
    pr_fixer: PrFixerConfig | None = None
    # Kept for backward compatibility with existing single-queue configs;
    # combined with issue_fixers (below) at daemon startup into one list.
    issue_fixer: IssueFixerConfig | None = None
    # Additional label-driven queues beyond the single `issue_fixer` above,
    # e.g. a "bug" queue plus a "gui-fix" enhancement queue running together.
    issue_fixers: list[IssueFixerConfig] = []
    copy_review: CopyReviewConfig | None = None
    ci_watch: list[CiWatchConfig] = []
    sweep: SweepConfig | None = None
    release_comms: ReleaseCommsConfig | None = None
    discord_notifications: DiscordNotificationsConfig | None = None


class DiscordNotificationsConfig(BaseModel):
    """Optional GitHub-to-Discord notifications for one configured project."""

    model_config = ConfigDict(frozen=True)

    webhook_env: str = "DISCORD_WEBHOOK_URL"
    port: int = 8791
    webhook_path: str = "/discord"


class ContentQueueConfig(BaseModel):
    """Opt-in configuration for cadence-driven social posts from a target
    repo's own marketing backlog file (see ``dev_agents.workflows.content_queue``),
    as distinct from release-comms's deploy-triggered drafting."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    log_path: str = ".social/bluesky-posts.md"
    rules_issue: int | None = None
    # How often the daemon checks whether today's post is still due -- not the
    # posting cadence itself, which stays at most once/day via claim_run.
    poll_seconds: int = 600
    # Whether the scheduler may also turn a bare backlog item into a new
    # Drafted entry (never auto-published) when nothing is ready to publish.
    auto_draft: bool = False


class InstagramImageBackfillConfig(BaseModel):
    """Paced publishing of images from the public asset gallery."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    # Enforce spacing across both backfill and live deploy posts.
    interval_hours: int = Field(default=6, ge=4, le=6)
    poll_seconds: int = 300


class BlueskyRemindersConfig(BaseModel):
    """Paced Bluesky posts that resurface existing article and answer pages."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    # Minimum spacing since the last Bluesky post of any kind, release posts included.
    interval_hours: int = Field(default=24, ge=12, le=168)
    poll_seconds: int = 300
    # Appended as Bluesky hashtags, e.g. ["TTRPG", "worldbuilding"].
    hashtags: list[str] = Field(default_factory=list)
    # Post the same text and image to Instagram too (when instagram is a destination). Pages
    # already posted to either channel are skipped; pacing still follows Bluesky.
    mirror_to_instagram: bool = False


class InstagramHashtagsConfig(BaseModel):
    """Project hashtags for Instagram captions, which must carry 3–5 of them."""

    model_config = ConfigDict(frozen=True)

    # Used when the copy has too few of its own; list at least three.
    defaults: list[str] = Field(default_factory=list)
    # Tag -> keywords; the tag is added when a keyword appears as a whole word in the
    # post's copy, title, page path or image description.
    contextual: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("defaults")
    @classmethod
    def _clean_defaults(cls, tags: list[str]) -> list[str]:
        return [_clean_hashtag(tag) for tag in tags]

    @field_validator("contextual")
    @classmethod
    def _clean_contextual(cls, mapping: dict[str, list[str]]) -> dict[str, list[str]]:
        return {_clean_hashtag(tag): keywords for tag, keywords in mapping.items()}


def _clean_hashtag(value: str) -> str:
    tag = value.strip().removeprefix("#")
    if not re.fullmatch(r"\w*[^\W\d_]\w*", tag):
        raise ValueError(f"invalid hashtag: {value!r}")
    return tag


class ReleaseCommsConfig(BaseModel):
    """Opt-in configuration for the release communications workflow."""

    model_config = ConfigDict(frozen=True)

    tracking_issue: int = 2906
    providers: list[str] = ["muse", "claude", "agy", "codex"]
    # Codex model and effort for the evaluator and writers; None keeps Codex's defaults.
    # Other providers use their own default models.
    codex_model: str | None = None
    codex_reasoning_effort: str | None = None
    timeout_minutes: int = 10
    state_path: Path | None = None
    log_dir: Path | None = None
    auto_publish: bool = False
    webhook_path: str = "/release-comms"
    webhook_secret_env: str = "RELEASE_COMMS_SECRET"
    local_generation: bool = False
    forms: list[str] = ["short", "long"]
    destinations: list[str] = [
        "bluesky",
        "discord",
        "github_discussions",
        "instagram",
        "x",
        "reddit",
    ]
    # Per-provider options stay data-driven so new publishers do not require
    # another provider-specific config model.
    destination_options: dict[str, dict[str, str]] = Field(default_factory=dict)
    subreddit: str = "codexcryptica"
    # Optional Devvit companion app checkout. When set, approved Reddit candidates
    # are bundled into the app and uploaded/installed after staging.
    devvit_app_dir: Path | None = None
    devvit_subreddit: str | None = None
    image_generation: bool = False
    image_providers: list[str] = ["agy", "codex", "muse"]
    publication_delay_min_seconds: float = 900.0
    publication_delay_max_seconds: float = 1800.0
    scheduler_poll_seconds: int = 30
    # How far back earlier releases' announcements count as "already posted": they are shown
    # to the evaluator and writers, and publishing skips repeats of the same page.
    recent_posts_days: int = 14
    content_queue: ContentQueueConfig | None = None
    instagram_image_backfill: InstagramImageBackfillConfig | None = None
    bluesky_reminders: BlueskyRemindersConfig | None = None
    instagram_hashtags: InstagramHashtagsConfig = Field(default_factory=InstagramHashtagsConfig)


class PrFixerConfig(BaseModel):
    """Opt-in configuration for the webhook-driven PR fixer."""

    base_branch: str = "staging"
    port: int = 8788
    webhook_path: str = "/github"
    webhook_secret_env: str = "GITHUB_WEBHOOK_SECRET"
    state_path: Path | None = None
    log_dir: Path | None = None
    worktree_dir: Path | None = None
    providers: list[str] = ["codex"]
    model: str | None = None
    reasoning_effort: str = "high"
    # Reruns a review or fix that Codex failed without touching the worktree (a usage limit,
    # a crash), and takes the work while Codex is over its usage limit.
    fallback_provider: Literal["claude", "agy"] | None = None
    fallback_model: str | None = None
    fallback_reasoning_effort: str | None = None
    fallbacks: list[FallbackProviderConfig] = []
    # The read-only auditor gates auto-merge, so it can run harder than the repair
    # that follows it. None inherits ``reasoning_effort``.
    review_reasoning_effort: str | None = None
    # None inherits ``fallback_reasoning_effort``.
    review_fallback_reasoning_effort: str | None = None
    # A big PR gets far fewer findings per changed line, so its Codex auditor can run harder:
    # PRs changing at least ``review_large_pr_lines`` lines (additions plus deletions) use
    # ``review_large_pr_reasoning_effort``. Leave either unset to use one effort for all sizes.
    review_large_pr_lines: int | None = Field(default=None, ge=1)
    review_large_pr_reasoning_effort: str | None = None
    timeout_minutes: int = 20
    reconcile_interval_seconds: int = 300
    review_without_copilot: bool = True
    # Repository-relative path of the project-specific review skill. Omit to use the first
    # existing codex-review skill path (REVIEW_SKILL_CANDIDATES).
    review_skill: str | None = None
    auto_merge: bool = False
    auto_merge_issue_fixes_only: bool = False
    auto_merge_on_fallback_review: bool = False
    log_retention_days: int = 30
    worktree_retention_days: int = 2
    # Shared cap on simultaneous worktrees (PR review/fix + issue fix combined) for
    # this project: each one runs a full validation build alongside its agent, and
    # several running at once can oversubscribe a small machine's CPU well past its
    # core count.
    max_concurrent_worktree_runs: int = 2
    auto_merge_quiet_seconds: int = 60
    heartbeat_seconds: int = 30
    pause_on_external_agent_commits: bool = True
    # Bot logins whose pushes pause automation on a PR until the resume label is applied.
    external_agent_logins: list[str] = []
    external_agent_resume_label: str = "dev-agents-resume"
    # When Vercel blocks a deployment because the commit's Git author has no access to the
    # project (a Hobby project only deploys its owner's commits), push an empty commit as the
    # daemon's GitHub user so the same tree deploys. "base" covers the base branch, "all"
    # also PR branches. Needs the repository webhook to send "status" events.
    vercel_blocked_author_redeploy: Literal["off", "base", "all"] = "off"
    # Reviews still run and post findings on a PR with this label, but nothing is fixed or
    # pushed: someone is working on the branch by hand. ``paused`` stops reviews too.
    fix_pause_label: str = "pause:fix"
    # Like ``paused``, but read from the PR or any issue it closes: no review, fix or
    # auto-merge while one is present. The factory flags the issue, not its PR.
    hold_labels: list[str] = ["factory:needs-human"]
    # A failing check whose failed-job log contains one of these (case-insensitive) failed for
    # reasons outside the code, such as a deploy provider's account or a lost runner. It is not
    # handed to the fixer, which could only report that there is nothing to change.
    infrastructure_failure_patterns: list[str] = [
        "You do not have access to this feature",  # Cloudflare account feature gate
        "Authentication error [code: 10000]",  # Cloudflare API token
        "The runner has received a shutdown signal",
        "lost communication with the server",
    ]
    # External repairs require an explicit, expiring claim on the reviewed run.
    review_claim_window_seconds: int = Field(default=60, ge=0)
    # Retained for configuration compatibility; attribution no longer hands off repairs.
    review_handoff_logins: list[str] = []
    review_handoff_branch_prefixes: list[str] = []
    degodify_webhook_path: str = "/degodify"
    degodify_webhook_secret_env: str = "DEGODIFY_WEBHOOK_SECRET"
    # A full decomposition (dependency install, several extractions, tests, lint and a fallow
    # audit) needs far longer than the single extraction degodify used to make.
    degodify_timeout_minutes: int = 60
    degodify_model: str = "gpt-6.1-sol"
    # None inherits ``reasoning_effort``.
    degodify_reasoning_effort: str | None = None
    # Retries a decomposition from a clean checkout when Codex leaves no clean committed change.
    degodify_fallback_provider: Literal["claude", "agy"] | None = None
    degodify_fallback_model: str | None = None
    degodify_fallback_reasoning_effort: str | None = None
    degodify_fallbacks: list[FallbackProviderConfig] = []
    # After this many consecutive failed attempts at the same run_id (e.g. a
    # provider quota outage), auto-apply the "paused" label instead of letting
    # reconcile retry-and-comment on it forever.
    max_consecutive_failures: int = 3

    def resolved_fallbacks(self) -> list[FallbackProviderConfig]:
        return _combine_fallbacks(
            self.fallback_provider,
            self.fallback_model,
            self.fallback_reasoning_effort,
            self.fallbacks,
            legacy_review_effort=self.review_fallback_reasoning_effort,
        )

    def resolved_degodify_fallbacks(self) -> list[FallbackProviderConfig]:
        return _combine_fallbacks(
            self.degodify_fallback_provider,
            self.degodify_fallback_model,
            self.degodify_fallback_reasoning_effort,
            self.degodify_fallbacks,
        )


class ProjectsConfig(BaseModel):
    """All locally configured target repositories, keyed by project name."""

    model_config = ConfigDict(frozen=True)

    projects: dict[str, ProjectConfig] = Field(min_length=1)


class ConfigError(ValueError):
    """Configuration could not be loaded or did not contain a requested project."""


def load_projects_config(path: Path) -> ProjectsConfig:
    """Load a YAML configuration file without accessing configured repositories."""
    if not path.is_file():
        raise ConfigError(f"Configuration file does not exist: {path}")

    try:
        with path.open(encoding="utf-8") as file:
            data = yaml.safe_load(file)
        return ProjectsConfig.model_validate(data)
    except (OSError, yaml.YAMLError, ValueError) as error:
        raise ConfigError(f"Invalid configuration at {path}: {error}") from error


def select_project(config: ProjectsConfig, name: str) -> ProjectConfig:
    """Return a configured project by name with a helpful error when absent."""
    try:
        return config.projects[name]
    except KeyError as error:
        available = ", ".join(sorted(config.projects))
        raise ConfigError(f"Unknown project {name!r}. Available projects: {available}") from error
