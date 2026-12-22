"""Authenticated transfer endpoint and streaming regressions."""

from __future__ import annotations

import contextlib

from fastapi.testclient import TestClient

from tests.conftest import create_session, csrf_headers, extra_client


def pair(client: TestClient, app):
    receiver = extra_client(app)
    sender_session = create_session(client)
    receiver_session = create_session(receiver)
    headers = csrf_headers(sender_session)
    response = client.post(
        "/api/transfers",
        headers=headers,
        json={
            "receiver_id": receiver_session["device"]["id"],
            "filename": "payload.bin",
            "size_bytes": 4,
        },
    )
    assert response.status_code == 201, response.text
    transfer = response.json()["transfer"]
    return receiver, sender_session, receiver_session, transfer


def test_transfer_list_is_session_scoped_bounded_and_redacted(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    incoming = receiver.get("/api/transfers").json()["transfers"]
    outgoing = client.get("/api/transfers").json()["transfers"]
    assert incoming == [
        {
            "id": transfer["id"],
            "filename": "payload.bin",
            "size_bytes": 4,
            "status": "pending",
            "direction": "incoming",
            "peer": {
                "id": sender_session["device"]["id"],
                "name": sender_session["device"]["name"],
            },
        }
    ]
    assert outgoing[0]["direction"] == "outgoing"
    assert outgoing[0]["peer"]["id"] == receiver_session["device"]["id"]
    assert all(key not in str(incoming) for key in ("csrf", "session", "path"))
    anonymous = extra_client(app)
    assert anonymous.get("/api/transfers").status_code == 409

    async def add_old_transfers():
        for index in range(105):
            await runtime.transfers.offer(
                sender_session["device"]["id"], f"receiver-{index}", "x", 0
            )

    client.portal.call(add_old_transfers)
    assert len(client.get("/api/transfers").json()["transfers"]) == 100


def test_offer_approval_upload_and_receiver_download(client, app):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    assert client.get(f"/api/transfers/{transfer_id}").status_code == 409
    assert receiver.get(f"/api/transfers/{transfer_id}").json()["transfer"]["status"] == "pending"
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session)
        ).status_code
        == 200
    )
    assert (
        receiver.put(
            f"/api/transfers/{transfer_id}/upload",
            headers=csrf_headers(receiver_session),
            content=b"data",
        ).status_code
        == 409
    )
    response = client.put(
        f"/api/transfers/{transfer_id}/upload",
        headers=csrf_headers(sender_session),
        content=b"data",
    )
    assert response.status_code == 200, response.text
    assert response.json()["transfer"]["status"] == "completed"
    downloaded = receiver.get(f"/api/transfers/{transfer_id}/download")
    assert downloaded.status_code == 200
    assert downloaded.content == b"data"
    assert downloaded.headers["content-type"] == "application/octet-stream"
    assert "payload.bin" in downloaded.headers["content-disposition"]


def test_session_csrf_and_ownership_are_required(client, app):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    anonymous = extra_client(app)
    assert anonymous.get(f"/api/transfers/{transfer_id}").status_code == 409
    assert client.post(f"/api/transfers/{transfer_id}/approve").status_code == 403
    assert (
        client.post(
            f"/api/transfers/{transfer_id}/approve",
            headers=csrf_headers(sender_session),
        ).status_code
        == 409
    )
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/approve",
            headers={"X-CSRF-Token": "wrong"},
        ).status_code
        == 403
    )
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/approve",
            headers=csrf_headers(receiver_session),
        ).status_code
        == 200
    )
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/cancel",
            headers=csrf_headers(receiver_session),
        ).status_code
        == 409
    )


def test_upload_requires_approval_and_reject_cancel_clean_temp(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    rejected = client.put(
        f"/api/transfers/{transfer_id}/upload",
        headers=csrf_headers(sender_session),
        content=b"data",
    )
    assert rejected.status_code == 409
    assert not runtime.transfers.storage.temporary(transfer_id).exists()
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/reject", headers=csrf_headers(receiver_session)
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/transfers/{transfer_id}/cancel", headers=csrf_headers(sender_session)
        ).status_code
        == 409
    )

    receiver2 = extra_client(app)
    receiver2_session = create_session(receiver2)
    response = client.post(
        "/api/transfers",
        headers=csrf_headers(sender_session),
        json={
            "receiver_id": receiver2_session["device"]["id"],
            "filename": "cancel.bin",
            "size_bytes": 4,
        },
    )
    cancel_id = response.json()["transfer"]["id"]
    assert (
        client.post(
            f"/api/transfers/{cancel_id}/cancel", headers=csrf_headers(sender_session)
        ).status_code
        == 200
    )
    assert (
        receiver2.post(
            f"/api/transfers/{cancel_id}/approve", headers=csrf_headers(receiver2_session)
        ).status_code
        == 409
    )


def test_stream_size_limits_cleanup_and_no_overwrite(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    receiver.post(f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session))
    # Oversized body without a Content-Length header is rejected while streaming.
    response = client.put(
        f"/api/transfers/{transfer_id}/upload",
        headers=csrf_headers(sender_session),
        content=iter((b"1234", b"5")),
    )
    assert response.status_code == 413
    assert not runtime.transfers.storage.temporary(transfer_id).exists()
    assert not runtime.transfers.storage.resolve("payload.bin").exists()

    # A short upload is also discarded and remains incomplete.
    response = client.put(
        f"/api/transfers/{transfer_id}/upload",
        headers=csrf_headers(sender_session),
        content=b"no",
    )
    assert response.status_code == 409
    assert not runtime.transfers.storage.temporary(transfer_id).exists()
    assert not runtime.transfers.storage.resolve("payload.bin").exists()


def test_upload_does_not_overwrite_existing_destination(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    destination = runtime.transfers.storage.root / "payload.bin"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"keep")
    receiver.post(f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session))
    response = client.put(
        f"/api/transfers/{transfer_id}/upload",
        headers=csrf_headers(sender_session),
        content=b"data",
    )
    assert response.status_code == 409
    assert destination.read_bytes() == b"keep"
    assert not runtime.transfers.storage.temporary(transfer_id).exists()
    assert client.get(f"/api/transfers/{transfer_id}/download").status_code == 409


def test_interrupted_stream_discards_temporary_file(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    receiver.post(f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session))

    def interrupted_body():
        yield b"ab"
        raise RuntimeError("simulated client disconnect")

    with contextlib.suppress(RuntimeError):
        client.put(
            f"/api/transfers/{transfer_id}/upload",
            headers=csrf_headers(sender_session),
            content=interrupted_body(),
        )
    assert not runtime.transfers.storage.temporary(transfer_id).exists()
    assert not runtime.transfers.storage.resolve("payload.bin").exists()
    assert runtime.transfers.transfers[transfer_id].status.value == "approved"


def test_malformed_ids_and_duplicate_operations_are_rejected(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    for malformed in ("../outside", "bad/id", "short"):
        assert client.get(f"/api/transfers/{malformed}").status_code in {400, 404}
        assert client.post(
            f"/api/transfers/{malformed}/cancel", headers=csrf_headers(sender_session)
        ).status_code in {400, 404}
    transfer_id = transfer["id"]
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session)
        ).status_code
        == 200
    )
    assert (
        receiver.post(
            f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session)
        ).status_code
        == 409
    )


def test_simultaneous_upload_attempts_are_rejected_without_clobbering(client, app, runtime):
    receiver, sender_session, receiver_session, transfer = pair(client, app)
    transfer_id = transfer["id"]
    receiver.post(f"/api/transfers/{transfer_id}/approve", headers=csrf_headers(receiver_session))
    client.portal.call(runtime.transfers.begin_upload, transfer_id, sender_session["device"]["id"])
    response = client.put(
        f"/api/transfers/{transfer_id}/upload",
        headers=csrf_headers(sender_session),
        content=b"data",
    )
    assert response.status_code == 409
    assert not runtime.transfers.storage.temporary(transfer_id).exists()
    assert runtime.transfers.transfers[transfer_id].status.value == "approved"
    client.portal.call(runtime.transfers.upload_failed, transfer_id)
