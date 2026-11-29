"""Pydantic Settings — credentials from .env file + environment variables."""

from __future__ import annotations

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # CTFd
    ctfd_url: str = "http://localhost:8000"
    ctfd_user: str = "admin"
    ctfd_pass: str = "admin"
    ctfd_token: str = ""
    local_mode: bool = False

    # API Keys
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    gemini_api_key: str = ""

    # Provider-specific (optional, for Bedrock/Azure/Zen fallback)
    aws_region: str = "us-east-1"
    aws_bearer_token: str = ""
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    opencode_zen_api_key: str = ""

    # Infra (defaults sized for a single laptop / WSL host)
    sandbox_image: str = "ctf-sandbox"
    max_concurrent_challenges: int = 4
    container_memory_limit: str = "4g"
    sandbox_dns: list[str] = []  # DNS servers for sandbox containers (e.g. the VPN's)

    # Antigravity CLI (agy/* solver): one headless turn runs agy inside the
    # sandbox. Timeout per turn; mount host CA certs only if the image lacks them.
    agy_turn_timeout_s: int = 600
    agy_mount_ca_certs: bool = False

    # Budget (USD). Solvers are stopped once a limit is reached.
    # Default 0 = disabled: the default lineup is the Claude subscription (claude-sdk/*),
    # which has no per-token bill, so a dollar cap would false-halt on the CLI's
    # API-equivalent cost estimate. Set a positive cap only when using paid API models.
    budget_total_usd: float = 0.0
    budget_per_challenge_usd: float = 0.0

    # When a subscription model runs out of quota, fall back to a paid API model
    # (QUOTA_FALLBACK map). Off by default so quota exhaustion never silently bills.
    allow_api_fallback: bool = False

    # WriteUp: when a challenge is solved and its flag confirmed, write a Markdown
    # writeup (from the solver trace) to writeups_dir.
    generate_writeups: bool = True
    writeups_dir: str = "writeups"

    # Escalation (cascade): run model_specs as ordered tiers, cheapest first, handing
    # each tier's findings to the next. A tier that finds the flag stops the cascade.
    # Off = classic parallel race (all models at once). Keeps Opus quota for hard ones.
    escalate_mode: bool = True
    max_bumps_per_tier: int = 2  # retries per tier before escalating to the next model

    # Flag submission
    # "manual":     every candidate waits for ctf-approve before reaching CTFd
    # "auto":       solvers submit directly to CTFd
    # "first_auto": each model's 1st submission is automatic; its 2nd+ waits for
    #               approval (lets a human check it should escalate to the next model)
    submit_mode: str = "first_auto"
    approval_timeout_s: int = 1800
    max_wrong_per_challenge: int = 5  # across all models in a swarm

    # Network / scope
    allow_webhook_site: bool = False  # webhook.site is a third-party service
    # How often CTFd is re-polled for new/team-solved challenges (also the max
    # window before a swarm is auto-killed once a teammate solves its challenge).
    ctfd_poll_interval_s: float = 60.0
    skip_challenges: list[str] = []  # challenge names never auto-spawned

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}
