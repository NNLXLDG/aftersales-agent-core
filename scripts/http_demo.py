"""Drive the running after-sales gateway over HTTP (start uvicorn first).

Usage:
    uv run python scripts/http_demo.py
    uv run python scripts/http_demo.py http://127.0.0.1:8000
"""
from __future__ import annotations

import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
DEMO = {"Authorization": "Bearer demo-token"}
REVIEWER = {"Authorization": "Bearer reviewer-token"}


def ok(response: httpx.Response) -> dict:
    if response.status_code >= 400:
        print(f"请求失败：HTTP {response.status_code} {response.text}")
        raise SystemExit(1)
    return response.json()


def main() -> None:
    print(f"连接 {BASE} ...")
    with httpx.Client(base_url=BASE, timeout=300) as client:
        print("健康检查：", ok(client.get("/healthz")))

        created = ok(
            client.post(
                "/api/v1/applications",
                headers=DEMO,
                json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
            )
        )
        app_id = created["id"]
        print(f"\n1. 创建申请 {app_id}：状态={created['status']}，缺 {created['missing_fields']}")
        print("   Agent：", created["reply"])

        supplemented = ok(
            client.post(
                f"/api/v1/applications/{app_id}/messages",
                headers=DEMO,
                json={"message": "视频凭证编号：VID-001"},
            )
        )
        print(f"\n2. 补件后：状态={supplemented['status']}，revision={supplemented['revision']}")
        print("   草稿字段：", supplemented["fields"])

        confirmed = ok(
            client.post(
                f"/api/v1/applications/{app_id}/confirm",
                headers=DEMO,
                json={"revision": supplemented["revision"]},
            )
        )
        print(f"\n3. 用户确认：状态={confirmed['status']}")

        approved = ok(
            client.post(
                f"/api/v1/applications/{app_id}/review",
                headers=REVIEWER,
                json={"decision": "approve", "revision": confirmed["revision"]},
            )
        )
        print(f"\n4. 客服通过：状态={approved['status']}")
        print("   工单：", json.dumps(approved["ticket"], ensure_ascii=False))

        print("\n完整流程已跑通。接下来可以在浏览器打开：")
        print(f"{BASE}/docs")
        print("用 demo-token 看用户流程，用 reviewer-token 调审核接口。")


if __name__ == "__main__":
    main()
