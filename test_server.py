from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import server


@pytest.fixture
def client(tmp_path, monkeypatch):
    clips_dir = tmp_path / "clips"
    rec_dir = tmp_path / "rec"
    clips_dir.mkdir()
    rec_dir.mkdir()
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(server, "RECORDINGS_BASE_DIR", tmp_path)
    monkeypatch.setattr(server, "CLIPS_DIR", clips_dir)
    monkeypatch.setattr(server, "REC_DIR", rec_dir)
    with server._MANAGERS_LOCK:
        saved_managers = dict(server._USER_MANAGERS)
        server._USER_MANAGERS.clear()
    with server._SHARED_LIVE_LOCK:
        saved_live = dict(server._SHARED_LIVE_STATUS)
        server._SHARED_LIVE_STATUS.clear()
    with server._RATE_LIMIT_LOCK:
        server._RATE_LIMIT_BUCKETS.clear()
    server.init_db()
    try:
        yield TestClient(server.app)
    finally:
        with server._MANAGERS_LOCK:
            for mgr in server._USER_MANAGERS.values():
                mgr.velocity_thread_running = False
                for s in mgr.sessions.values():
                    if s.chat_listener:
                        s.chat_listener.stop()
            server._USER_MANAGERS.clear()
            server._USER_MANAGERS.update(saved_managers)
        with server._SHARED_LIVE_LOCK:
            server._SHARED_LIVE_STATUS.clear()
            server._SHARED_LIVE_STATUS.update(saved_live)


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
    for hidden_dir in ("_trash", "_exports", "_thumbs"):
        sub = root / hidden_dir
        sub.mkdir()
        hidden_mp4 = sub / "hidden.mp4"
        hidden_mp4.touch()
        with pytest.raises(server.HTTPException) as err:
            server._resolve_clip(root, 1, f"{hidden_dir}/hidden.mp4")
        assert err.value.status_code == 404


@pytest.mark.parametrize("values", [{"layout": "unknown"}, {"min_messages": 0}, {"whisper_model": "unknown"}, {"quality": "--config=evil"}])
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


def test_deleted_active_creator_stays_deleted(client):
    assert client.post("/api/creators", json={"name": "temp_creator", "handle": "temp_creator", "platform": "twitch"}).status_code == 200
    assert client.post("/api/creators/select", json={"name": "temp_creator"}).status_code == 200
    assert client.delete("/api/creators/temp_creator").status_code == 200
    status = client.get("/api/status").json()
    names = [c["name"] for c in status["creators"]]
    assert "temp_creator" not in names
    assert status["active_creator"] == ""


def test_invalid_bearer_token_returns_401(client):
    res = client.get("/api/status", headers={"Authorization": "Bearer invalid_token_123"})
    assert res.status_code == 401


def test_gemini_save_and_delete_resets_provider(client):
    assert client.post("/api/settings/gemini", json={"api_key": "AIzaSyMockTest1234", "model": "gemini-1.5-flash"}).status_code == 200
    ai = client.get("/api/settings/ai").json()
    assert ai["provider"] == "gemini"
    assert ai["has_saved_secret"] is True

    assert client.delete("/api/settings/gemini").status_code == 200
    ai_after = client.get("/api/settings/ai").json()
    assert ai_after["provider"] == "builtin"
    assert ai_after["has_saved_secret"] is False


def test_repairs_legacy_twitch_youtube_creator(client):
    user = server._get_default_user()
    with server.get_db() as conn:
        conn.execute(
            "INSERT INTO creators (user_id, name, platform, handle, avatar) VALUES (?, ?, ?, ?, ?)",
            (user["id"], "youtube_1wecsngzcfc", "twitch", "https://twitch.tv/youtube_1wecsngzcfc", ""),
        )
    mgr = server.get_user_manager(user["id"])
    info = mgr.creators["youtube_1wecsngzcfc"]
    assert info["platform"] == "youtube"
    assert info["handle"] == "https://www.youtube.com/watch?v=1wecsngzcfc"


def test_finished_recording_visible_in_sessions_without_clips(client):
    user = server._get_default_user()
    mgr = server.get_user_manager(user["id"])
    rec_file = mgr.rec_dir / "IShowSpeed_20261230_120000.mp4"
    rec_file.write_bytes(b"\x00" * 150_000)
    status = client.get("/api/status").json()
    matched = [s for s in status["sessions"] if s["streamer"] == "IShowSpeed"]
    assert len(matched) == 1
    assert matched[0]["recording_url"] == f"/rec/user_{user['id']}/{rec_file.name}"


def test_low_space_prevents_upload(client, monkeypatch):
    monkeypatch.setattr(server.shutil, "disk_usage", lambda _: Mock(free=1024))
    response = client.post("/api/upload-video", files={"file": ("test.mp4", b"123", "video/mp4")})
    assert response.status_code == 507
    assert not list(server.REC_DIR.rglob("upload_*"))


def test_delete_session_trashes_recordings_and_clears_live_badge(client):
    user = server._get_default_user()
    mgr = server.get_user_manager(user["id"])
    rec_file = mgr.rec_dir / "youtube_1Cp_CMmfPyY_20261230_125133.mp4"
    rec_file.write_bytes(b"\x00" * 150_000)
    thumbs_dir = mgr.clips_dir / "_thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    thumb_file = thumbs_dir / "youtube_1cp_cmmfpyy_session.jpg"
    thumb_file.write_bytes(b"\xff\xd8\xff")
    with server._SHARED_LIVE_LOCK:
        server._SHARED_LIVE_STATUS[("youtube", "youtube_1cp_cmmfpyy")] = True

    res = client.delete("/api/videos/session/youtube_1Cp_CMmfPyY")
    assert res.status_code == 200
    assert not rec_file.exists()
    assert not thumb_file.exists()

    status = client.get("/api/status").json()
    assert all(s["streamer"] != "youtube_1Cp_CMmfPyY" for s in status["sessions"])
    trash_items = client.get("/api/trash").json()["items"]
    assert len(trash_items) == 1
    assert trash_items[0]["kind"] == "recording"

    # Restoring a recording from Trash puts it back in rec_dir rather than clips_dir
    restore = client.post(f"/api/trash/restore/{trash_items[0]['trash_id']}")
    assert restore.status_code == 200
    assert rec_file.exists()


def test_scheduled_start_runs_once_and_can_be_cancelled(client, monkeypatch):
    import time

    manager = server.get_user_manager(server._get_default_user()["id"])
    start = Mock(return_value=(True, "ok", {}))
    monkeypatch.setattr(manager, "start", start)
    at = time.time() + 120
    plan = {"at": at, "target": "twitch.tv/example"}
    assert client.post("/api/schedule", json=plan).status_code == 200
    assert client.post("/api/schedule", json=plan).status_code == 409
    assert client.post("/api/schedule/cancel").status_code == 200
    manager.run_due_recording(at)
    start.assert_not_called()
    assert client.post("/api/schedule", json=plan).status_code == 200
    manager.run_due_recording(at - 1)
    start.assert_not_called()
    manager.run_due_recording(at)
    manager.run_due_recording(at + 1)
    start.assert_called_once()
    assert start.call_args.kwargs["target"] == plan["target"]


def test_recordings_are_grouped_by_exact_owner(client):
    mgr = server.get_user_manager(server._get_default_user()["id"])
    for stem in ("KaiCenat_20261230_120000", "KaiCenat_fan_20261230_120001",
                 "upload_20261230_124500_abc123def0_input"):
        (mgr.rec_dir / (stem + ".mp4")).write_bytes(bytes(110000))
    sessions = client.get("/api/status").json()["sessions"]
    assert {s["streamer"] for s in sessions} == {"KaiCenat", "KaiCenat_fan"}
    for session in sessions:
        assert session["recording_url"].split("/")[-1].startswith(session["streamer"] + "_2026")


def test_resolve_clip_decodes_spaces_and_blocks_encoded_traversal(tmp_path):
    root = tmp_path / "user_1"
    (root / "My channel").mkdir(parents=True)
    clip = root / "My channel" / "clip 1.mp4"
    clip.touch()
    assert server._resolve_clip(root, 1, "/clips/user_1/My%20channel/clip%201.mp4") == clip
    with pytest.raises(server.HTTPException) as err:
        server._resolve_clip(root, 1, "/clips/user_1/..%2F..%2Fsecret.mp4")
    assert err.value.status_code == 404


def test_status_ignores_stale_active_creator_without_adding_it(client):
    mgr = server.get_user_manager(server._get_default_user()["id"])
    mgr.active_creator = "GhostCreator"
    status = client.get("/api/status").json()
    assert "GhostCreator" not in [c["name"] for c in status["creators"]]
