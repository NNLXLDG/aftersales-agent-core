from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_TOKEN_ENTRY = re.compile(r"^[^:]+:[^:]+:(customer|reviewer)$")
_USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Settings(BaseSettings):
    """Runtime configuration for the Phase 3 profile."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="AFTERSALES_",
        extra="ignore",
    )

    app_name: str = "after-sales-agent"
    database_url: str = "mysql+pymysql://after_sales:after_sales@127.0.0.1:3307/after_sales"
    tokens: str = (
        "demo-buyer-token:demo:customer,"
        "other-buyer-token:other:customer,"
        "reviewer-token:reviewer:reviewer"
    )
    evidence_dir: Path = PROJECT_ROOT / "data" / "evidence"
    evidence_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    evidence_allowed_extensions: str = "mp4,mov,webm"
    seed_demo: bool = True
    business_date: date | None = None

    redis_url: str = "redis://127.0.0.1:6379/0"
    redis_socket_timeout_seconds: float = Field(default=5.0, gt=0)
    application_lock_ttl_ms: int = Field(default=30_000, ge=100)
    idempotency_wait_timeout_seconds: float = Field(default=10.0, gt=0)
    idempotency_poll_interval_seconds: float = Field(default=0.05, gt=0)
    idempotency_stale_after_seconds: float = Field(default=60.0, gt=0)
    rate_limit_rate_per_second: float = Field(default=20 / 60, gt=0)
    rate_limit_burst: int = Field(default=20, ge=1)
    rate_limit_max_soft_wait_ms: int = Field(default=3000, ge=0)
    model_max_concurrency: int = Field(default=4, ge=1)
    model_max_queue: int = Field(default=32, ge=0)
    model_queue_timeout_seconds: float = Field(default=120.0, gt=0)

    skills_dir: Path = PROJECT_ROOT / "skills"
    policies_path: Path = PROJECT_ROOT / "knowledge" / "policies.json"
    seed_path: Path = PROJECT_ROOT / "knowledge" / "seed.json"

    high_risk_keywords: str = "起火,冒烟,漏电,触电,烧伤,烫伤,爆炸,人身安全,投诉,12315,欺诈,诈骗"

    # Model provider selection. DeepSeek is the default example; any
    # Responses-compatible provider supported by Codex can be selected by
    # changing these values.
    model_provider: str = Field(
        default="deepseek",
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
    )
    model_provider_name: str | None = Field(default=None, max_length=80)
    model_name: str = Field(default="deepseek-v4-pro", min_length=1, max_length=128)
    model_base_url: str = Field(
        default="https://api.deepseek.com/",
        min_length=1,
        max_length=2048,
    )
    model_api_key: SecretStr | None = None
    model_api_key_env: str = Field(
        default="MODEL_API_KEY",
        pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$",
    )

    # Legacy DeepSeek-specific names. They remain accepted so existing .env
    # files keep working when the provider is DeepSeek.
    deepseek_api_key: SecretStr | None = None
    deepseek_model: str | None = None
    deepseek_base_url: str | None = None

    codex_bin: str = "codex"
    codex_home: Path = PROJECT_ROOT / "data" / "codex_home"
    codex_timeout_seconds: float = Field(default=180.0, gt=0)
    codex_workspace_root: Path = PROJECT_ROOT / "data" / "agents"

    @model_validator(mode="after")
    def _resolve_model_provider_settings(self) -> Settings:
        if self.model_provider == "deepseek":
            if "model_api_key" not in self.model_fields_set and self.deepseek_api_key is not None:
                self.model_api_key = self.deepseek_api_key
            if "model_name" not in self.model_fields_set and self.deepseek_model is not None:
                self.model_name = self.deepseek_model
            if "model_base_url" not in self.model_fields_set and self.deepseek_base_url is not None:
                self.model_base_url = self.deepseek_base_url
        else:
            missing = []
            if "model_name" not in self.model_fields_set:
                missing.append("AFTERSALES_MODEL_NAME")
            if "model_base_url" not in self.model_fields_set:
                missing.append("AFTERSALES_MODEL_BASE_URL")
            if missing:
                raise ValueError("非默认模型提供方必须显式配置 " + "、".join(missing))
        return self

    @property
    def principal_claims(self) -> dict[str, tuple[str, str]]:
        claims: dict[str, tuple[str, str]] = {}
        for raw in self.tokens.split(","):
            entry = raw.strip()
            if not entry:
                continue
            if not _TOKEN_ENTRY.match(entry):
                raise ValueError("AFTERSALES_TOKENS 每项必须是 token:user_id:customer|reviewer")
            token, user_id, role = entry.split(":", 2)
            if not _USER_ID.match(user_id):
                raise ValueError(f"非法 user_id: {user_id!r}")
            if token in claims:
                raise ValueError("AFTERSALES_TOKENS 中存在重复 token")
            claims[token] = (user_id, role)
        if not claims:
            raise ValueError("AFTERSALES_TOKENS 不能为空")
        return claims

    @property
    def allowed_extensions(self) -> frozenset[str]:
        return frozenset(
            item.strip().lower().lstrip(".")
            for item in self.evidence_allowed_extensions.split(",")
            if item.strip()
        )

    @property
    def risk_keywords(self) -> tuple[str, ...]:
        return tuple(item.strip() for item in self.high_risk_keywords.split(",") if item.strip())
