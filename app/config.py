from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Runtime configuration.

    Environment variables use the ``SALES_`` prefix.  Defaults are suitable for
    a local, single-process demo (SQLite + in-process lock + deterministic
    agent backend).  Production-like runs point ``SALES_DATABASE_URL`` at
    MySQL and ``SALES_REDIS_URL`` at Redis.
    """

    model_config = SettingsConfigDict(env_file=".env", env_prefix="SALES_", extra="ignore")

    app_name: str = "after-sales-agent"
    database_url: str = f"sqlite:///{PROJECT_ROOT / 'data' / 'after-sales.db'}"
    redis_url: str = "memory://"
    agent_backend: Literal["rules", "codex"] = "rules"
    agent_max_retries: int = 1
    agent_fallback_enabled: bool = True

    codex_bin: str = "codex"
    codex_model: str = ""
    codex_timeout_seconds: float = 180.0
    turn_timeout_seconds: float = 240.0
    codex_user_root: Path = PROJECT_ROOT / "data" / "users"

    skills_dir: Path = PROJECT_ROOT / "skills"
    policies_path: Path = PROJECT_ROOT / "knowledge" / "policies.json"
    seed_path: Path = PROJECT_ROOT / "knowledge" / "seed.json"
    eval_cases_path: Path = PROJECT_ROOT / "evals" / "cases.jsonl"

    # token=user_id:role, comma separated.  Replace these demo tokens in real use.
    tokens: str = (
        "demo-token=demo:customer,"
        "other-token=other:customer,"
        "reviewer-token=reviewer:reviewer"
    )

    turn_lock_ttl_seconds: int = 120
    rate_limit_per_minute: int = 60
    max_message_length: int = 4000

    def token_claims(self) -> dict[str, tuple[str, str]]:
        """Parse ``token=user_id:role`` pairs into an auth lookup table."""
        claims: dict[str, tuple[str, str]] = {}
        for raw_entry in self.tokens.split(","):
            entry = raw_entry.strip()
            if not entry:
                continue
            token, separator, subject = entry.partition("=")
            user_id, role_separator, role = subject.rpartition(":")
            if not separator or not role_separator or not token or not user_id or not role:
                raise ValueError(
                    "SALES_TOKENS must look like token=user_id:role, comma separated"
                )
            if role not in {"customer", "reviewer"}:
                raise ValueError(f"unsupported role in SALES_TOKENS: {role!r}")
            if token in claims:
                raise ValueError("duplicate token in SALES_TOKENS")
            claims[token] = (user_id, role)
        if not claims:
            raise ValueError("SALES_TOKENS must not be empty")
        return claims
