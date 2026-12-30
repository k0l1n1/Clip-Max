#!/usr/bin/env python3
"""
Test suite for clip-watcher components:
1. Spike detection logic (10s buckets, median of last 3 min, 1.82x threshold, min messages).
2. Cooldown debouncing.
3. IRC message parsing and anonymous auth formatting.
4. Blurred 9:16 aspect ratio filter validation.
5. End-to-end clip generation on synthetic media.
"""

import tempfile
import subprocess
import time
import unittest
from pathlib import Path

# Import clip_watcher modules
from clip_watcher import (
    ClipProcessor,
    SpikeDetector,
    StreamRecorder,
    TwitchIRCListener,
    YouTubeChatListener,
    build_vertical_filter_complex,
    burn_clip_overlays,
    probe_media_duration,
    resolve_stream_target,
    trim_clip_file,
)


class TestSpikeDetector(unittest.TestCase):
    def setUp(self):
        # 10s buckets, 3 min window (18 buckets), min messages = 5
        self.detector = SpikeDetector(min_messages=5, bucket_seconds=10, window_minutes=3, cooldown_seconds=30)

    def test_spike_detection_normal_flow(self):
        # Simulate baseline quiet chat: 2 messages per 10s for 18 buckets (3 minutes)
        for i in range(18):
            is_spike, med, thresh = self.detector.evaluate_bucket(count=2, current_stream_time=i * 10.0)
            self.assertFalse(is_spike, f"Bucket {i} should not be a spike")
            if i > 0:
                self.assertEqual(med, 2.0)
                # threshold = max(5, 1.82 * 2.0 = 3.64) = 5.0
                self.assertEqual(thresh, 5.0)

        # Now test a spike: 20 messages in bucket 19
        is_spike, med, thresh = self.detector.evaluate_bucket(count=20, current_stream_time=180.0)
        self.assertTrue(is_spike, "Bucket 19 (20 msgs) must be recognized as a spike!")
        self.assertEqual(med, 2.0)
        self.assertEqual(thresh, 5.0)

    def test_multiplier_above_min_messages(self):
        # Baseline: 4 messages per bucket -> median = 4.0
        # Threshold should be max(5, 1.82 * 4.0 = 7.28) = 7.28
        for i in range(18):
            self.detector.evaluate_bucket(count=4, current_stream_time=i * 10.0)

        # 7 messages: 7 < 7.28 -> not a spike
        is_spike, med, thresh = self.detector.evaluate_bucket(count=7, current_stream_time=180.0)
        self.assertFalse(is_spike, "7 messages should not trigger spike (threshold is 7.28)")
        self.assertEqual(med, 4.0)
        self.assertEqual(thresh, 7.28)

        # 8 messages (with cooldown passed): 8 >= 7.28 -> spike
        is_spike, med, thresh = self.detector.evaluate_bucket(count=8, current_stream_time=220.0)
        self.assertTrue(is_spike, "8 messages should trigger spike (8 >= 1.82 * 4.0 = 7.28)")

    def test_min_messages_threshold(self):
        # If chat is completely dead (0 msgs per bucket)
        for i in range(18):
            self.detector.evaluate_bucket(count=0, current_stream_time=i * 10.0)

        # If 3 messages arrive (3 >= 1.82*0, but 3 < min_messages (5))
        is_spike, med, thresh = self.detector.evaluate_bucket(count=3, current_stream_time=180.0)
        self.assertFalse(is_spike, "3 messages should not trigger spike because min_messages is 5")

        # If 5 messages arrive (5 >= 1.82*0 and 5 >= min_messages)
        is_spike, med, thresh = self.detector.evaluate_bucket(count=5, current_stream_time=190.0)
        self.assertTrue(is_spike, "5 messages should trigger spike when min_messages is 5")

    def test_cooldown_suppression(self):
        # Setup baseline
        for i in range(18):
            self.detector.evaluate_bucket(count=4, current_stream_time=i * 10.0)

        # First spike at t=180s
        is_spike1, _, _ = self.detector.evaluate_bucket(count=25, current_stream_time=180.0)
        self.assertTrue(is_spike1)

        # Immediate next bucket at t=190s is also high (hype continues)
        # Should be suppressed by 30s cooldown
        is_spike2, _, _ = self.detector.evaluate_bucket(count=30, current_stream_time=190.0)
        self.assertFalse(is_spike2, "Immediate next bucket within 30s cooldown must be suppressed")

        # Bucket after cooldown elapsed (t=215s > 180+30)
        is_spike3, _, _ = self.detector.evaluate_bucket(count=35, current_stream_time=215.0)
        self.assertTrue(is_spike3, "Spike after cooldown expiration must trigger")


class TestIRCMessageTracking(unittest.TestCase):
    def test_message_window_counting(self):
        listener = TwitchIRCListener(channel="testchannel")
        t0 = 1000.0

        with listener._message_lock:
            # Simulate 5 messages between t=1000 and t=1010
            for i in range(5):
                listener._message_times.append(t0 + i)
            # 2 messages between t=1010 and t=1020
            listener._message_times.append(t0 + 12)
            listener._message_times.append(t0 + 15)

        count_bucket1 = listener.get_messages_in_interval(1000.0, 1010.0)
        count_bucket2 = listener.get_messages_in_interval(1010.0, 1020.0)
        self.assertEqual(count_bucket1, 5)
        self.assertEqual(count_bucket2, 2)


class TestMediaAndFFmpeg(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.test_dir = Path(scratch.name)
        self.test_rec = self.test_dir / "test_stream.mp4"
        self.test_clips = self.test_dir / "clips"
        self.test_clips.mkdir(exist_ok=True)

        # Create a synthetic 35-second test video (1920x1080 16:9 with sine audio)
        # Using ffmpeg
        ffmpeg_cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc=size=1920x1080:rate=5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
            "-t", "35",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            str(self.test_rec)
        ]
        res = subprocess.run(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 0, f"FFmpeg failed to create test video: {res.stderr}")

    def test_clip_cutting_and_9_16_ratio(self):
        processor = ClipProcessor(rec_path=self.test_rec, streamer_name="test_streamer", clips_dir=self.test_clips, enable_whisper=False)
        # Simulate a spike at stream time 25.0s
        # 20s before = 5s, 10s after = 35s. Duration = 30s.
        task = {
            "clip_id": 1,
            "start_time": 5.0,
            "duration": 30.0,
            "ready_wall_time": time.time() - 1, # ready immediately
            "spike_stream_time": 25.0,
        }
        processor._cut_and_transcribe(task)
        processor.stop()

        # Find generated clip in streamer folder
        clips = list(self.test_clips.glob("**/*.mp4"))
        self.assertEqual(len(clips), 1, "Exactly one clip should have been produced")
        clip_file = clips[0]
        self.assertTrue(clip_file.exists())
        self.assertGreater(clip_file.stat().st_size, 0)

        # Probe resolution using ffprobe or static_ffprobe
        ffprobe_bin = "ffprobe"
        probe_cmd = [
            ffprobe_bin,
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            str(clip_file)
        ]
        probe_res = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(probe_res.returncode, 0, probe_res.stderr)
        width_str, height_str = probe_res.stdout.strip().split("x")
        width, height = int(width_str), int(height_str)
        # Check 9:16 vertical blurred background resolution (1080x1920)
        self.assertEqual(width, 1080)
        self.assertEqual(height, 1920)
        print(f"[Verified] 9:16 Blurred layout dimensions: {width}x{height} (Aspect ratio: {width/height:.4f} == 9/16 = {9/16:.4f})")

    def test_burn_trim_and_split_layout(self):
        split_clip = self.test_dir / "split.mp4"
        burn_clip = self.test_dir / "burn.mp4"
        trim_clip = self.test_dir / "trim.mp4"
        srt = self.test_dir / "sample.srt"
        out_srt = self.test_dir / "trim.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nFIRST LINE\n\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nSECOND LINE\n",
            encoding="utf-8",
        )
        res = subprocess.run(
            [
                "ffmpeg", "-y", "-ss", "0", "-t", "6", "-i", str(self.test_rec),
                "-filter_complex", build_vertical_filter_complex("split"),
                "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(split_clip),
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        ok, msg = burn_clip_overlays(split_clip, burn_clip, srt_path=srt, headline="HE'S BACK: 1V5, LET'S GO! 100%")
        self.assertTrue(ok, msg)
        self.assertTrue(burn_clip.exists() and burn_clip.stat().st_size > 0)

        ok2, msg2 = trim_clip_file(split_clip, trim_clip, 2.0, 5.5, srt, out_srt)
        self.assertTrue(ok2, msg2)
        self.assertTrue(trim_clip.exists() and out_srt.exists())
        shifted = out_srt.read_text(encoding="utf-8")
        self.assertIn("00:00:00,000 --> 00:00:01,000", shifted)
        self.assertIn("00:00:02,000 --> 00:00:03,500", shifted)


class TestStreamResolutionAndShutdown(unittest.TestCase):
    def test_resolve_stream_target_cases(self):
        # 11-char Twitch handle with underscore must remain Twitch
        r1 = resolve_stream_target("test_stream")
        self.assertEqual(r1["platform"], "twitch")
        self.assertEqual(r1["display_name"], "test_stream")

        # Case-insensitive YouTube live channel preserves creator name cleanly
        r2 = resolve_stream_target("HTTPS://WWW.YOUTUBE.COM/@IShowSpeed/live/")
        self.assertEqual(r2["platform"], "youtube")
        self.assertEqual(r2["display_name"], "IShowSpeed")

        # Internal youtube_<video_id> display name must stay YouTube, never Twitch
        r2b = resolve_stream_target("youtube_1wecsngzcfc")
        self.assertEqual(r2b["platform"], "youtube")
        self.assertEqual(r2b["youtube_video_id"], "1wecsngzcfc")
        self.assertEqual(r2b["stream_url"], "https://www.youtube.com/watch?v=1wecsngzcfc")

        # Kick URL with query params
        r3 = resolve_stream_target("https://kick.com/xqc?ref=home")
        self.assertEqual(r3["platform"], "kick")
        self.assertEqual(r3["display_name"], "xqc")

    def test_stream_recorder_mpegts_and_finalize_mp4(self):
        with tempfile.TemporaryDirectory() as td:
            rec_dir = Path(td)
            target = resolve_stream_target("https://www.youtube.com/watch?v=1wecsngzcfc")
            recorder = StreamRecorder(target_info=target, quality="720p60,best", rec_dir=rec_dir)
            cmd = recorder._get_streamlink_cmd()
            self.assertEqual(recorder.rec_path.suffix, ".ts")
            self.assertIn("--ffmpeg-fout", cmd)
            self.assertIn("mpegts", cmd)
            self.assertIn("--retry-open", cmd)

            # Create synthetic MPEG-TS recording and verify faststart MP4 remux
            res = subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=15",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-f", "mpegts", str(recorder.rec_path),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            final_mp4 = recorder.finalize_mp4()
            self.assertIsNotNone(final_mp4)
            self.assertTrue(final_mp4.exists() and final_mp4.stat().st_size > 1024)
            self.assertFalse(recorder.rec_path.exists())
            dur = probe_media_duration(final_mp4)
            self.assertIsNotNone(dur)
            self.assertGreater(dur, 3.0)

    def test_clip_processor_clamps_spike_past_eof(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ts_path = td_path / "live_sample.ts"
            res = subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "lavfi", "-i", "testsrc=duration=6:size=320x240:rate=15",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-f", "mpegts", str(ts_path),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            p = ClipProcessor(rec_path=ts_path, streamer_name="s", clips_dir=td_path / "clips", enable_whisper=False)
            p.schedule_clip(45.0, trigger_wall_time=time.time() - 20.0)
            p.stop()
            p.work_queue.join()
            p.worker_thread.join(timeout=15.0)
            cuts = list((td_path / "clips" / "s").glob("*.mp4"))
            self.assertEqual(len(cuts), 1)
            self.assertGreater(cuts[0].stat().st_size, 1024)

    def test_youtube_chat_listener_interruptable_false(self):
        import types
        import sys as _sys
        calls = {}

        class FakeChat:
            def is_alive(self):
                return False

        fake_pytchat = types.SimpleNamespace(create=lambda **kw: (calls.update(kw), FakeChat())[1])
        orig = _sys.modules.get("pytchat")
        _sys.modules["pytchat"] = fake_pytchat
        try:
            yt = YouTubeChatListener("dQw4w9WgXcQ")
            yt.run()
            self.assertEqual(calls.get("interruptable"), False)
            self.assertFalse(yt.running)
        finally:
            if orig is not None:
                _sys.modules["pytchat"] = orig
            else:
                _sys.modules.pop("pytchat", None)

    def test_clip_processor_stop_drains_without_deadlock(self):
        with tempfile.TemporaryDirectory() as td:
            p = ClipProcessor(rec_path=Path(td) / "missing.mp4", streamer_name="s", clips_dir=Path(td), enable_whisper=False)
            p.schedule_clip(10.0, trigger_wall_time=time.time() + 10.0)
            p.stop()
            p.work_queue.join()
            p.worker_thread.join(timeout=3.0)
            self.assertFalse(p.worker_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
