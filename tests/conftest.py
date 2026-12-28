from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, Settings
from app.main import create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        redis_url="memory://",
        agent_backend="rules",
        codex_user_root=tmp_path / "users",
        skills_dir=PROJECT_ROOT / "skills",
        policies_path=PROJECT_ROOT / "knowledge" / "policies.json",
        seed_path=PROJECT_ROOT / "knowledge" / "seed.json",
        eval_cases_path=PROJECT_ROOT / "evals" / "cases.jsonl",
        tokens=(
            "demo-token=demo:customer,"
            "other-token=other:customer,"
            "reviewer-token=reviewer:reviewer"
        ),
        turn_lock_ttl_seconds=30,
        rate_limit_per_minute=60,
    )


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


DEMO = {"Authorization": "Bearer demo-token"}
OTHER = {"Authorization": "Bearer other-token"}
REVIEWER = {"Authorization": "Bearer reviewer-token"}
