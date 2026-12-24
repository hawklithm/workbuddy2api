"""Check the actual /v1/models response against the Codex client contract."""

import pytest
from fastapi.testclient import TestClient

import codebuddy_proxy.__main__ as proxy


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    """Use the packaged catalog without network requests or a user session."""
    client = proxy.CodeBuddyClient(session_file=tmp_path / "session.json")
    monkeypatch.setattr(proxy, "proxy_state", proxy.ProxyState(client, tmp_path, None))
    with TestClient(proxy.app) as app:
        response = app.get("/v1/models")
        assert response.status_code == 200
        return response.json()


def test_response_format(catalog):
    """Verify the wire envelope, including the absence of OpenAI list fields."""
    assert catalog["models"] and isinstance(catalog["models"], list)
    assert not {"object", "data"}.intersection(catalog)


def test_codex_compatibility(catalog):
    """Validate required fields on every entry after JSON serialization."""
    for model in catalog["models"]:
        assert type(model["created"]) is int
        assert model["object"] == "model"
        for key in ("id", "slug", "display_name", "owned_by"):
            assert isinstance(model[key], str) and model[key]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
