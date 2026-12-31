from __future__ import annotations


def test_demo_page_is_served_with_zero_build_assets(client):
    page = client.get("/demo/")
    assert page.status_code == 200
    assert "售后 Agent 演示" in page.text
    assert "app.js" in page.text
    assert "styles.css" in page.text

    script = client.get("/demo/app.js")
    assert script.status_code == 200
    assert "sendMessage" in script.text
    styles = client.get("/demo/styles.css")
    assert styles.status_code == 200
    assert ".panel" in styles.text

    root = client.get("/")
    assert root.status_code == 200
    assert root.json()["demo"] == "/demo/"


def test_health_reports_model_queue_budget(client):
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    body = health.json()
    assert body["phase"].startswith("Phase 4")
    assert body["model_max_concurrency"] == 4
    assert body["model_max_queue"] == 32
    assert body["model_in_flight"] == 0
    assert body["model_queued"] == 0
