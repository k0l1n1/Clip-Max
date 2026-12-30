"""Recording lifecycle tests using isolated folders and fake stream processes."""
from threading import Event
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
    connected = Event()
    server.YouTubeChatListener.return_value.start.side_effect = connected.set
    probe = Mock(returncode=0, stdout='{"metadata":{"id":"abcdefghijk"}}')
    monkeypatch.setattr(server.subprocess, "run", Mock(return_value=probe))
    ok, _, profile = studio.start("youtube.com/@Example/live")
    assert ok and profile["name"] == "Example"
    assert connected.wait(timeout=3)
    server.YouTubeChatListener.assert_called_once_with(video_id="abcdefghijk", on_log=studio.add_log)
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


def test_trash_restore_keeps_video_and_sidecars_together(studio):
    folder = studio.clips_dir / "example"
    folder.mkdir()
    original = folder / "video.mp4"
    for suffix in (".mp4", ".title", ".srt"):
        original.with_suffix(suffix).write_text("original")
    assert not studio.delete_clip("example")[0]
    assert studio.delete_clip("example/video.mp4")[0]
    original.write_text("replacement")
    assert studio.restore_from_trash(studio.list_trash()[0]["trash_id"])[0]
    restored = next(folder.glob("restored_*.mp4"))
    assert original.read_text() == "replacement"
    for suffix in (".mp4", ".title", ".srt"):
        assert restored.with_suffix(suffix).read_text() == "original"


def test_trim_and_export_with_quoted_titles(tmp_path):
    import subprocess

    from clip_watcher import burn_clip_overlays, trim_clip_file

    source = tmp_path / "Sam's clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=blue:s=360x640:r=5", "-t", "2", str(source)], check=True)
    captions = source.with_suffix(".srt")
    captions.write_text("1\n00:00:00,600 --> 00:00:01,200\nHello!\n")
    trimmed = tmp_path / "trimmed.mp4"
    shifted = trimmed.with_suffix(".srt")
    assert trim_clip_file(source, trimmed, 0.5, 1.5, captions, shifted)[0]
    assert "00:00:00,100 --> 00:00:00,700" in shifted.read_text()
    output = tmp_path / "export.mp4"
    ok, msg = burn_clip_overlays(trimmed, output, shifted, "Sam's best: 100% [live]")
    assert ok, msg
    assert output.stat().st_size > 0
    invalid = tmp_path / "empty.mp4"
    assert not trim_clip_file(source, invalid, 4, 5)[0]
    assert not invalid.exists()


def test_removing_last_creator_survives_restart(studio):
    for name in list(studio.creators):
        assert studio.remove_creator(name)[0]
    assert server.WatcherManager(studio.user_id).creators == {}


def test_status_reads_settings_once(studio, monkeypatch):
    read = Mock(wraps=server.load_settings)
    monkeypatch.setattr(server, "load_settings", read)
    studio.get_status()
    read.assert_called_once_with(studio.user_id)


def test_manual_cuts_and_pending_spikes_drain_on_stop(tmp_path, monkeypatch):
    from clip_watcher import ClipProcessor

    processor = ClipProcessor(tmp_path / "source.mp4", "tester", tmp_path, enable_whisper=False)
    tasks = []
    monkeypatch.setattr(processor, "_cut_and_transcribe", tasks.append)
    processor.schedule_clip(25, trigger_wall_time=10**10)
    processor.schedule_recent(47)
    processor.stop()
    processor.worker_thread.join(timeout=3)
    assert not processor.worker_thread.is_alive()
    assert [(t["start_time"], t["duration"]) for t in tasks] == [(5, 30), (17, 30)]


def test_interrupted_capture_retries_then_honors_stop(studio):
    assert studio.start("foo")[0]
    session = studio.sessions["foo"]
    session._finalize_session_async = Mock()
    rec = session.recorder
    rec.first_bytes_time = 1.0
    rec.is_alive.return_value = False
    session.tick(100)
    assert session.retry_at == 105
    session.tick(104)
    assert server.StreamRecorder.call_count == 1
    session.tick(105)
    assert server.StreamRecorder.call_count == 2
    rec.first_bytes_time = None
    session.tick(110)
    assert session.retry_at == 125
    assert studio.control("stop", "foo")[0]
    session.tick(126)
    assert not session.is_running
    assert server.StreamRecorder.call_count == 2


def test_parallel_recordings_report_independent_timers(studio):
    recorders = [Mock(), Mock()]
    server.StreamRecorder.side_effect = recorders
    for name, recorder, elapsed in zip(("alpha", "beta"), recorders, (42, 17)):
        recorder.get_elapsed_stream_time.return_value = elapsed
        assert studio.start(name)[0]
    creators = studio.get_status()["creators"]
    assert {c["name"]: c["elapsed_seconds"] for c in creators if c["is_recording"]} == {"alpha": 42, "beta": 17}
    assert studio.control("stop", "alpha")[0]
    assert studio.sessions["beta"].is_running
    recorders[1].stop.assert_not_called()


def test_recorder_clock_excludes_connection_time(tmp_path, monkeypatch):
    from clip_watcher import StreamRecorder

    recorder = StreamRecorder(resolve_stream_target("example"), rec_dir=tmp_path)
    recorder.start_time = 100
    monkeypatch.setattr(server.time, "time", lambda: 110)
    assert recorder.get_elapsed_stream_time() == 0
    recorder.rec_path.write_bytes(b"first packet")
    assert recorder.get_elapsed_stream_time() == 0
    monkeypatch.setattr(server.time, "time", lambda: 113)
    assert recorder.get_elapsed_stream_time() == 3
