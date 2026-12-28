"""Run the full business flow against a temporary local demo database."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def show(label: str, payload: dict) -> None:
    print(f"\n== {label} ==")
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:1600])


def main() -> None:
    settings = Settings(
        database_url="sqlite://",
        redis_url="memory://",
        agent_backend="rules",
        codex_user_root="data/demo-users",
    )
    with TestClient(create_app(settings)) as client:
        demo = {"Authorization": "Bearer demo-token"}
        reviewer = {"Authorization": "Bearer reviewer-token"}

        created = client.post(
            "/api/v1/applications",
            headers=demo,
            json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
        ).json()
        show("1. create application", created)
        app_id = created["id"]

        supplemented = client.post(
            f"/api/v1/applications/{app_id}/messages",
            headers=demo,
            json={"message": "视频凭证编号：VID-001"},
        ).json()
        show("2. supplement evidence -> draft v1", supplemented)

        confirmed = client.post(
            f"/api/v1/applications/{app_id}/confirm",
            headers=demo,
            json={"revision": 1},
        ).json()
        show("3. customer confirms", confirmed)

        approved = client.post(
            f"/api/v1/applications/{app_id}/review",
            headers=reviewer,
            json={"decision": "approve", "revision": 1},
        ).json()
        show("4. reviewer approves -> ticket", approved)

        print("\n== audit actions ==")
        for row in client.get(f"/api/v1/applications/{app_id}/audit", headers=demo).json():
            print(row["action"], row["status"])


if __name__ == "__main__":
    main()
