"""Recording lifecycle tests using isolated folders and fake stream processes."""
from unittest.mock import Mock

import pytest

import server
from clip_watcher import resolve_stream_target


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "studio.db")
    monkeypatch.setattr(server, "REC_DIR", tmp_path / "rec")
    monkeypatch.setattr(server, "CLIPS_DIR", tmp_path / "clips")
    server.init_db()
    monkeypatch.setattr(server.WatcherManager, "_chat_velocity_loop", lambda self: None)
    for name in ["TwitchIRCListener", "YouTubeChatListener", "StreamRecorder", "ClipProcessor"]:
        monkeypatch.setattr(server, name, Mock())
    return server.WatcherManager(server._get_default_user()["id"])


def test_recording_respects_controls_and_does_not_match_substrings(studio):
    assert studio.set_active_creator("Jynxzi")[0]
    server.TwitchIRCListener.assert_not_called()
    ok, _, profile = studio.start("https://twitch.tv/jyn?ref=main", min_messages=48)
    assert ok and profile["name"] == "jyn"
    session = studio.sessions["jyn"]
    assert session.detector.min_messages == 48
    assert studio.get_session("twitch.tv/jyn") is session
    assert studio.control("stop", "jyn")[0]
    session.clip_processor.stop.assert_called_once()
    server.TwitchIRCListener.return_value.stop.assert_called_once()
    assert not studio.control("stop", "unknown")[0]
    assert "unknown" not in studio.sessions


def test_platform_specific_chat_and_cleanup(studio, monkeypatch):
    monkeypatch.setattr(server, "youtube_live_id", lambda target: "abcdefghijk")
    ok, _, profile = studio.start("youtube.com/@Example/live")
    assert ok and profile["name"] == "Example"
    server.YouTubeChatListener.assert_called_once_with(video_id="abcdefghijk")
    session = studio.sessions["example"]
    session.recorder.is_alive.return_value = False
    session.tick(10)
    assert not session.is_running and not session.is_monitoring_chat
    assert studio.start("kick.com/another")[0]
    server.TwitchIRCListener.assert_not_called()


@pytest.mark.parametrize("target", ["", "   ", "https://example.com/foo", "not a handle", "twitch.tv/", "youtube.com/watch"])
def test_invalid_stream_targets(target):
    with pytest.raises(ValueError):
        resolve_stream_target(target)


def test_creator_alias_owns_its_recording(studio):
    assert studio.add_creator("My channel", "foo", "twitch")[0]
    assert not studio.add_creator("my channel", "bar", "twitch")[0]
    assert studio.start("twitch.tv/foo")[0]
    assert server.StreamRecorder.call_args.kwargs["target_info"]["display_name"] == "My channel"
