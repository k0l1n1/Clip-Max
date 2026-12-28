import pytest
from fastapi.testclient import TestClient

import server


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "test.db")
    server.init_db()
    return TestClient(server.app)


def test_first_launch(client):
    assert client.get("/api/settings/ai").status_code == 200
    assert server._get_default_user() == server._get_default_user()


def test_anonymous_workspace_is_not_first_account(client):
    response = client.post("/api/auth/register", json={"username": "first", "password": "sample123"})
    assert response.status_code == 200
    owner = response.json()["user"]["id"]
    client.cookies.clear()
    assert client.get(f"/clips/user_{owner}/example.mp4").status_code == 403
