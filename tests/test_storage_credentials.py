"""Credential migrations must preserve usability without duplicating secrets."""

import keyring.errors
import pytest
from fastapi.testclient import TestClient

from tokenspeed.app import create_app


@pytest.fixture
def keychain(monkeypatch):
    passwords = {}
    monkeypatch.setattr("keyring.get_password", lambda service, item: passwords.get(item))
    monkeypatch.setattr(
        "keyring.set_password", lambda service, item, value: passwords.__setitem__(item, value)
    )
    monkeypatch.setattr("keyring.delete_password", lambda service, item: passwords.pop(item, None))
    return passwords


def test_storage_switch_migrates_existing_key_and_session_expiry(tmp_path, keychain):
    body = {
        "name": "local",
        "base_url": "https://example.com/v1",
        "model": "test-model",
        "api_key": "  private-key  ",
        "secret_storage": "session",
    }
    with TestClient(create_app(tmp_path)) as client:
        item = client.post("/api/connections", json=body).json()
        item_id = item["id"]
        assert client.app.state.store.credential(item) == "private-key"
        update = {**body, "api_key": "", "secret_storage": "keychain"}
        result = client.put(f"/api/connections/{item_id}", json=update)
        assert result.status_code == 200
        assert result.json()["has_api_key"]
        assert keychain == {item_id: "private-key"}
        assert not client.app.state.store.session_keys
    # Persistent storage survives restarting the backend.
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/connections").json()[0]["has_api_key"]
        update["secret_storage"] = "session"
        result = client.put(f"/api/connections/{item_id}", json=update)
        assert result.status_code == 200
        assert result.json()["has_api_key"]
        assert not keychain
        assert client.app.state.store.session_keys == {item_id: "private-key"}
        assert b"private-key" not in client.app.state.store.path.read_bytes()
    # Selecting session storage deliberately makes the key transient again.
    with TestClient(create_app(tmp_path)) as client:
        assert not client.get("/api/connections").json()[0]["has_api_key"]


def test_keychain_failure_keeps_previous_storage_and_credential(tmp_path, keychain, monkeypatch):
    body = {
        "name": "local",
        "base_url": "https://example.com/v1",
        "model": "x",
        "api_key": "key-canary",
    }
    with TestClient(create_app(tmp_path)) as client:
        item = client.post("/api/connections", json=body).json()

        def fail_set(*args):
            raise keyring.errors.KeyringError("test backend unavailable")

        monkeypatch.setattr("keyring.set_password", fail_set)
        result = client.put(
            f"/api/connections/{item['id']}",
            json={**body, "api_key": "", "secret_storage": "keychain"},
        )
        assert result.status_code == 422
        unchanged = client.get("/api/connections").json()[0]
        assert unchanged["secret_storage"] == "session" and unchanged["has_api_key"]
        assert client.app.state.store.credential(unchanged) == "key-canary"
        assert keychain == {}


def test_environment_key_is_never_implicitly_copied_to_keychain(tmp_path, keychain, monkeypatch):
    monkeypatch.setenv("TOKENSPEED_TEST_KEY", "env-secret-canary")
    body = {
        "name": "local",
        "base_url": "https://example.com/v1",
        "model": "x",
        "api_key_env": "TOKENSPEED_TEST_KEY",
    }
    with TestClient(create_app(tmp_path)) as client:
        item = client.post("/api/connections", json=body).json()
        result = client.put(
            f"/api/connections/{item['id']}", json={**body, "secret_storage": "keychain"}
        )
        assert result.status_code == 200 and result.json()["has_api_key"]
        assert not keychain
        assert b"env-secret-canary" not in client.app.state.store.path.read_bytes()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:invalid/v1",
        "https://example.com:70000/v1",
        "https://exa mple.com/v1",
        "https://example.com/\nv1",
    ],
)
def test_invalid_url_is_rejected_before_network_access(tmp_path, url):
    with TestClient(create_app(tmp_path)) as client:
        assert (
            client.post(
                "/api/connections", json={"name": "x", "base_url": url, "model": "x"}
            ).status_code
            == 422
        )
