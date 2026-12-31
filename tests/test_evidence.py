from __future__ import annotations

from tests.conftest import (
    DEMO,
    OTHER,
    REVIEWER,
    create_application,
    propose,
    upload_evidence,
)


def test_upload_returns_metadata_and_enforces_evidence_access(client):
    application_id = create_application(client, "A100").json()["id"]
    content = b"fake-mp4-bytes"

    uploaded = upload_evidence(
        client,
        application_id,
        filename="故障视频.mp4",
        content=content,
    )
    assert uploaded.status_code == 200
    body = uploaded.json()
    assert body["evidence_id"].startswith("ev_")
    assert body["application_id"] == application_id
    assert body["kind"] == "fault_video"
    assert body["filename"] == "故障视频.mp4"
    assert body["size"] == len(content)
    assert len(body["sha256"]) == 64
    assert body["status"] == "uploaded"
    assert "storage_key" not in body
    evidence_id = body["evidence_id"]

    owner = client.get(f"/api/v1/evidence/{evidence_id}", headers=DEMO)
    assert owner.status_code == 200
    assert owner.json()["evidence_id"] == evidence_id

    other = client.get(f"/api/v1/evidence/{evidence_id}", headers=OTHER)
    assert other.status_code == 404
    assert client.get(f"/api/v1/evidence/{evidence_id}", headers=REVIEWER).status_code == 200

    download = client.get(
        f"/api/v1/evidence/{evidence_id}/download",
        headers=DEMO,
    )
    assert download.status_code == 200
    assert download.content == content
    assert download.headers["content-type"].startswith("video/mp4")
    assert client.get(f"/api/v1/evidence/{evidence_id}/download", headers=OTHER).status_code == 404
    assert (
        client.get(f"/api/v1/evidence/{evidence_id}/download", headers=REVIEWER).status_code == 200
    )


def test_upload_rejects_extension_and_size_violations(client):
    application_id = create_application(client, "A100").json()["id"]

    bad_extension = upload_evidence(
        client,
        application_id,
        filename="fault.exe",
        content=b"x",
    )
    assert bad_extension.status_code == 422
    assert bad_extension.json()["code"] == "invalid_evidence_type"

    too_large = upload_evidence(
        client,
        application_id,
        filename="fault.mp4",
        content=b"x" * 1025,
    )
    assert too_large.status_code == 413
    assert too_large.json()["code"] == "evidence_too_large"

    empty = upload_evidence(
        client,
        application_id,
        filename="fault.mp4",
        content=b"",
    )
    assert empty.status_code == 422
    assert empty.json()["code"] == "empty_evidence"


def test_upload_is_scoped_to_owner_and_open_application(client):
    application_id = create_application(client, "A100").json()["id"]

    other = upload_evidence(client, application_id, headers=OTHER)
    assert other.status_code == 404

    reviewer = upload_evidence(client, application_id, headers=REVIEWER)
    assert reviewer.status_code == 403

    # Escalated applications are terminal and reject new evidence.
    escalated = create_application(client, "A500").json()["id"]
    proposed = propose(client, escalated, 0, "collecting", intent="return")
    assert proposed.status_code == 200
    assert proposed.json()["status"] == "escalated"
    terminal_upload = upload_evidence(client, escalated)
    assert terminal_upload.status_code == 409
    assert terminal_upload.json()["code"] == "invalid_state"


def test_linked_evidence_must_belong_to_the_same_application(client):
    first_id = create_application(client, "A100").json()["id"]
    second_id = create_application(client, "A300").json()["id"]
    second_evidence = upload_evidence(client, second_id)
    assert second_evidence.status_code == 200

    wrong_link = propose(
        client,
        first_id,
        0,
        "collecting",
        intent="exchange",
        field_updates={
            "fault_description": "左耳无声",
            "evidence_id": second_evidence.json()["evidence_id"],
        },
    )
    assert wrong_link.status_code == 422
    assert wrong_link.json()["code"] == "invalid_evidence"

    own_evidence = upload_evidence(client, first_id)
    assert own_evidence.status_code == 200
    linked = propose(
        client,
        first_id,
        0,
        "collecting",
        intent="exchange",
        field_updates={
            "fault_description": "左耳无声",
            "evidence_id": own_evidence.json()["evidence_id"],
        },
    )
    assert linked.status_code == 200
    assert linked.json()["status"] == "awaiting_confirmation"
    assert linked.json()["fields"]["evidence_id"] == own_evidence.json()["evidence_id"]


def test_path_like_filename_is_stored_as_a_basename(client):
    application_id = create_application(client, "A100").json()["id"]
    uploaded = upload_evidence(
        client,
        application_id,
        filename="../../evil.mp4",
    )
    assert uploaded.status_code == 200
    assert uploaded.json()["filename"] == "evil.mp4"
