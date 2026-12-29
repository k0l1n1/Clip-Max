from unittest.mock import Mock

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


def test_clip_editor_accepts_only_owned_video_files(tmp_path):
    root = tmp_path / "user_1"
    (root / "creator").mkdir(parents=True)
    clip = root / "creator" / "example.mp4"
    clip.touch()
    assert server._resolve_clip(root, 1, "/clips/user_1/creator/example.mp4") == clip
    note = root / "notes.txt"
    note.touch()
    for item in (note, root):
        with pytest.raises(server.HTTPException) as error:
            server._resolve_clip(root, 1, item.name if item != root else "")
        assert error.value.status_code == 404


@pytest.mark.parametrize("values", [{"layout": "unknown"}, {"min_messages": 0}, {"whisper_model": "unknown"}])
def test_invalid_stream_options(client, values):
    response = client.post("/api/start", json={"target": "example", **values})
    assert response.status_code == 422


def test_empty_upload(client, monkeypatch):
    monkeypatch.setattr(server, "get_user_manager", lambda user_id: None)
    response = client.post("/api/upload-video", files={"file": ("video.mp4", b"", "video/mp4")})
    assert response.status_code == 400


def test_headlines_use_transcript_and_respect_saved_title(tmp_path):
    captions = tmp_path / "clip.srt"
    captions.write_text("1\n00:00:00,000 --> 00:00:01,000\nHere's the winner!\n")
    assert server.generate_eye_catching_title("studio", "money", captions) == "HERE'S THE WINNER!"
    captions.with_suffix(".title").write_text("My edit")
    assert server.generate_eye_catching_title("studio", "money", captions) == "MY EDIT"


def test_connection_probe_uses_saved_endpoint_and_model(client, monkeypatch):
    url = "http://127.0.0.1:1234/v1"
    response = client.post("/api/settings/ai/universal", json={
        "api_link": url, "model": "demo-local", "validate_connection": False,
    })
    assert response.status_code == 200
    probe = Mock(return_value=(True, "ok"))
    monkeypatch.setattr(server, "test_openai_compat", probe)
    assert client.post("/api/settings/ai/test", json={}).status_code == 200
    probe.assert_called_once_with(url, "lm-studio", "demo-local")
