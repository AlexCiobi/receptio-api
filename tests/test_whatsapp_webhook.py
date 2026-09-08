"""Inbound webhook authentication.

demo-dentplus never checked X-Hub-Signature-256, so its endpoint accepted a POST
from anyone on the internet. These tests exist so that cannot regress.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json

import pytest
from fastapi.testclient import TestClient

SECRET = "testsecret"
VERIFY_TOKEN = "verify-token"


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    monkeypatch.setenv("WHATSAPP_APP_SECRET", SECRET)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)

    import app.config as config

    config.settings = config.Settings()

    import app.channels.whatsapp.router as router_module
    import app.main as main_module

    importlib.reload(router_module)
    importlib.reload(main_module)

    return TestClient(main_module.app)


def _signed(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"


def test_handshake_echoes_challenge_for_correct_token(client: TestClient) -> None:
    response = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": VERIFY_TOKEN,
            "hub.challenge": "CH123",
        },
    )

    assert response.status_code == 200
    assert response.text == "CH123"


def test_handshake_rejects_wrong_token(client: TestClient) -> None:
    response = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "CH123",
        },
    )

    assert response.status_code == 403


def test_accepts_correctly_signed_payload(client: TestClient) -> None:
    body = json.dumps({"entry": []}).encode()

    response = client.post(
        "/webhooks/whatsapp",
        content=body,
        headers={
            "X-Hub-Signature-256": _signed(body),
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Hub-Signature-256": "sha256=deadbeef"},
        {"X-Hub-Signature-256": "notevenprefixed"},
        {},  # no signature header at all
    ],
    ids=["forged", "malformed", "absent"],
)
def test_rejects_unsigned_or_forged_payload(client: TestClient, headers: dict) -> None:
    body = json.dumps({"entry": []}).encode()

    response = client.post(
        "/webhooks/whatsapp",
        content=body,
        headers={**headers, "Content-Type": "application/json"},
    )

    assert response.status_code == 403


def test_signature_check_fails_closed_without_a_configured_secret(
    client: TestClient, monkeypatch
) -> None:
    """An unset APP_SECRET must reject traffic, never wave it through."""
    import app.channels.whatsapp.router as router_module

    monkeypatch.setattr(router_module.settings, "whatsapp_app_secret", "")
    body = json.dumps({"entry": []}).encode()

    response = client.post(
        "/webhooks/whatsapp",
        content=body,
        headers={
            "X-Hub-Signature-256": _signed(body),
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 403
