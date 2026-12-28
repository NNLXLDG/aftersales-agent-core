from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from app.agent import RulesAgent
from app.auth import Principal
from app.errors import AppError
from app.schemas import MemoryUpdate
from tests.conftest import DEMO, OTHER


def _memory(client, headers, key="shipping_address"):
    return next(
        item
        for item in client.get("/api/v1/memories", headers=headers).json()
        if item["key"] == key
    )


def test_memory_crud_is_user_scoped_and_versioned(client):
    demo_memories = client.get("/api/v1/memories", headers=DEMO).json()
    other_memories = client.get("/api/v1/memories", headers=OTHER).json()
    assert len(demo_memories) == 1
    assert demo_memories[0]["key"] == "shipping_address"
    assert "西湖" in demo_memories[0]["value"]
    assert demo_memories[0]["source"] == "seed"
    assert demo_memories[0]["version"] == 1
    assert "余杭" in other_memories[0]["value"]

    created = client.post(
        "/api/v1/memories",
        headers=DEMO,
        json={"key": "preferred_return_address", "value": "杭州市滨江区新地址"},
    )
    assert created.status_code == 201
    body = created.json()
    assert body["version"] == 1
    assert body["source"] == "user"
    assert body["confirmed_at"] is not None

    duplicate = client.post(
        "/api/v1/memories",
        headers=DEMO,
        json={"key": "preferred_return_address", "value": "另一份"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "memory_exists"

    # The other user cannot read, update or delete this key (it does not exist
    # in their partition, even though the name is the same).
    assert client.get(
        "/api/v1/memories/preferred_return_address", headers=OTHER
    ).status_code == 404
    assert client.patch(
        "/api/v1/memories/preferred_return_address",
        headers=OTHER,
        json={"value": "越权修改", "expected_version": 1},
    ).status_code == 404
    assert client.delete(
        "/api/v1/memories/preferred_return_address?expected_version=1",
        headers=OTHER,
    ).status_code == 404

    stale = client.patch(
        "/api/v1/memories/preferred_return_address",
        headers=DEMO,
        json={"value": "新版本", "expected_version": 99},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "memory_version_conflict"

    updated = client.patch(
        "/api/v1/memories/preferred_return_address",
        headers=DEMO,
        json={"value": "杭州市滨江区新地址（已确认）", "expected_version": 1},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    assert "已确认" in updated.json()["value"]

    # /me and the next prompt read from the same user-scoped table.
    me = client.get("/api/v1/me", headers=DEMO).json()
    assert me["memory"]["preferred_return_address"].endswith("（已确认）")
    assert "余杭" not in str(me["memory"])

    # DELETE also uses a compare-and-swap version.
    assert client.delete(
        "/api/v1/memories/preferred_return_address?expected_version=1",
        headers=DEMO,
    ).status_code == 409
    assert client.delete(
        "/api/v1/memories/preferred_return_address?expected_version=2",
        headers=DEMO,
    ).status_code == 204
    assert client.get(
        "/api/v1/memories/preferred_return_address", headers=DEMO
    ).status_code == 404


def test_memory_write_rejects_context_override_and_foreign_source(client):
    # An extra context key in the body is a schema violation, not a tenant id.
    injected = client.post(
        "/api/v1/memories",
        headers=DEMO,
        json={"key": "preferred_contact", "value": "x", "user_id": "other"},
    )
    assert injected.status_code == 422

    other_app = client.post(
        "/api/v1/applications",
        headers=OTHER,
        json={"order_id": "A200", "message": "耳机左耳没声音，想换货"},
    ).json()
    foreign_source = client.post(
        "/api/v1/memories",
        headers=DEMO,
        json={
            "key": "preferred_contact",
            "value": "x",
            "source_application_id": other_app["id"],
        },
    )
    assert foreign_source.status_code == 404


def test_memory_is_prompted_only_for_the_current_user_and_refreshes(client):
    class CapturingAgent(RulesAgent):
        def __init__(self) -> None:
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            async for event in super().stream(request):
                yield event

    capture = CapturingAgent()
    service = client.app.state.service
    service.agent = capture

    assert client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A100", "message": "耳机左耳没声音，想换货"},
    ).status_code == 201
    assert "西湖" in capture.requests[0].memory["shipping_address"]
    assert "余杭" not in str(capture.requests[0].memory)

    # Change the value; the next turn must receive the new value.
    before = _memory(client, DEMO)
    assert client.patch(
        "/api/v1/memories/shipping_address",
        headers=DEMO,
        json={"value": "杭州市上城区更新后的收货地址", "expected_version": before["version"]},
    ).status_code == 200

    assert client.post(
        "/api/v1/applications",
        headers=DEMO,
        json={"order_id": "A101", "message": "耳机左耳没声音，想换货"},
    ).status_code == 201
    assert capture.requests[-1].memory["shipping_address"] == "杭州市上城区更新后的收货地址"


def test_concurrent_memory_updates_only_one_wins(client):
    service = client.app.state.memory_service
    principal = Principal(user_id="demo", role="customer")
    before = _memory(client, DEMO)

    def attempt(value: str):
        try:
            result = service.update(
                principal,
                "shipping_address",
                MemoryUpdate(value=value, expected_version=before["version"]),
            )
            return ("ok", result.version)
        except AppError as exc:
            return ("conflict", exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, ["地址 A", "地址 B"]))

    assert sorted(kind for kind, _ in outcomes) == ["conflict", "ok"]
    assert ("conflict", "memory_version_conflict") in outcomes
    after = _memory(client, DEMO)
    assert after["version"] == before["version"] + 1
    assert after["value"] in {"地址 A", "地址 B"}
