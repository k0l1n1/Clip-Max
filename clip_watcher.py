#!/usr/bin/env python3
"""
clip-watcher: Autonomous Twitch & YouTube stream recorder, chat spike detector,
vertical 9:16 clip cutter, and Whisper subtitle generator.

Usage:
    ./watch.sh <twitch_or_youtube_target> [options]
    python clip_watcher.py <twitch_or_youtube_target> [options]

Workflow:
    1) streamlink records the live broadcast (Twitch or YouTube) to rec/.
    2) Reads live chat in real time:
       - Twitch: Anonymous IRC (irc.chat.twitch.tv:6667, NICK justinfan12345)
       - YouTube: Live Chat stream via pytchat
    3) Counts messages in 10 s buckets; a spike = 1.82x the median of the last 3 min and >= --min messages.
    4) For each spike, ffmpeg cuts 20 s before + 10 s after into clips/, center-cropped to 9:16.
    5) Whisper writes an .srt for each clip.
"""

import argparse
import collections
import datetime
import json
import os
import queue
import re
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

# Force unbuffered UTF-8 stdout/stderr for immediate live logging on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

# Dedicated recordings directory outside app folder (Desktop/Recordings)
DEFAULT_RECORDINGS_BASE = (Path(__file__).resolve().parent.parent / "Recordings").resolve()
DEFAULT_REC_DIR = DEFAULT_RECORDINGS_BASE / "rec"
DEFAULT_CLIPS_DIR = DEFAULT_RECORDINGS_BASE / "clips"


def extract_youtube_video_id(url_or_id: str) -> str | None:
    """Extract 11-char YouTube video ID from various URL formats."""
    text = url_or_id.strip()
    if re.fullmatch(r"[a-zA-Z0-9_-]{11}", text):
        return text

    m = re.search(r"[?&]v=([a-zA-Z0-9_-]{11})", text)
    if m:
        return m.group(1)

    m = re.search(r"(?:youtu\.be/|/live/|/embed/|/v/|/shorts/)([a-zA-Z0-9_-]{11})", text)
    if m:
        return m.group(1)

    return None


def resolve_stream_target(target: str, platform: str | None = None) -> dict:
    """Normalize exact channel handles and supported public stream URLs."""
    raw = (target or "").strip()
    if re.fullmatch(r"youtube_[a-zA-Z0-9_-]{11}", raw, re.I):
        raw = "https://youtu.be/" + raw[8:]
    elif "-" in raw and re.fullmatch(r"[a-zA-Z0-9_-]{11}", raw) and not platform:
        raw = "https://youtu.be/" + raw
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("Enter a channel handle or a stream URL.")
    if "/" in raw or "." in raw:
        url = urlsplit(raw if "://" in raw else "https://" + raw)
        host = (url.hostname or "").lower().removeprefix("www.")
        if url.scheme not in ("http", "https") or url.netloc.lower() != url.hostname:
            raise ValueError("Use a standard Twitch, YouTube or Kick URL.")
        sites = {"twitch.tv": "twitch", "kick.com": "kick", "youtube.com": "youtube",
                 "m.youtube.com": "youtube", "youtu.be": "youtube"}
        platform = sites.get(host)
        if not platform:
            raise ValueError("Only Twitch, YouTube and Kick URLs are supported.")
        handle = url.path.strip("/")
    else:
        handle = raw
        platform = platform or "twitch"

    if platform == "youtube":
        video_id = extract_youtube_video_id(raw)
        if video_id:
            return {"platform": platform, "stream_url": f"https://www.youtube.com/watch?v={video_id}",
                    "display_name": f"youtube_{video_id}", "youtube_video_id": video_id}
        handle = handle.removesuffix("/live")
        if handle in ("watch", "live", "shorts") or not re.fullmatch(r"(?:@|channel/|c/|user/)?[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}", handle):
            raise ValueError("Use a YouTube channel or live video link.")
        if "/" not in handle and not handle.startswith("@"):
            handle = "@" + handle
        return {"platform": platform, "stream_url": f"https://www.youtube.com/{handle}/live",
                "display_name": handle.split("/")[-1].lstrip("@"), "youtube_video_id": None}

    channel = handle.lstrip("@#").lower()
    if platform not in ("twitch", "kick") or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", channel):
        raise ValueError("Enter a single Twitch or Kick channel name.")
    domain = "kick.com" if platform == "kick" else "twitch.tv"
    return {"platform": platform, "stream_url": f"https://{domain}/{channel}",
            "display_name": channel, "channel": channel}


class TwitchIRCListener(threading.Thread):
    """
    Connects anonymously to Twitch IRC over port 6667 as 'justinfan12345'
    without token, joins the specified channel, and tracks incoming PRIVMSG counts.
    """

    IRC_SERVER = "irc.chat.twitch.tv"
    IRC_PORT = 6667

    def __init__(self, channel: str, nick: str = "justinfan12345", on_log=None):
        super().__init__(daemon=True, name="TwitchIRCListener")
        self.channel = channel.lower().lstrip("#")
        self.nick = nick
        self.on_log = on_log
        self.running = False
        self._stop_event = threading.Event()
        self._sock_lock = threading.Lock()
        self.sock = None
        self._message_lock = threading.Lock()
        self._message_times = collections.deque()
        self.connected_event = threading.Event()
        self.reconnect_delay = 5

    def _log(self, msg: str):
        print(msg)
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def stop(self):
        self.running = False
        self._stop_event.set()
        with self._sock_lock:
            sock = self.sock
            self.sock = None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def run(self):
        self.running = True
        self._stop_event.clear()
        while self.running:
            sock = None
            try:
                print(f"[Twitch IRC] Connecting anonymously to {self.IRC_SERVER}:{self.IRC_PORT} as {self.nick}...")
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(15)
                sock.connect((self.IRC_SERVER, self.IRC_PORT))
                with self._sock_lock:
                    if not self.running:
                        sock.close()
                        break
                    self.sock = sock

                sock.sendall(b"CAP REQ :twitch.tv/tags twitch.tv/commands\r\n")
                sock.sendall(b"PASS oauth:none\r\n")
                sock.sendall(f"NICK {self.nick}\r\n".encode("utf-8"))
                sock.sendall(f"USER {self.nick} 8 * :{self.nick}\r\n".encode("utf-8"))
                sock.sendall(f"JOIN #{self.channel}\r\n".encode("utf-8"))

                print(f"[Twitch IRC] Joined #{self.channel}. Listening to chat...")
                self.connected_event.set()

                byte_buffer = b""
                awaiting_pong = False
                sock.settimeout(60)
                channel_marker = f" PRIVMSG #{self.channel} "
                while self.running:
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        if awaiting_pong:
                            print("[Twitch IRC] PING timeout. Reconnecting...")
                            break
                        awaiting_pong = True
                        sock.sendall(b"PING :tmi.twitch.tv\r\n")
                        continue
                    if not chunk:
                        print("[Twitch IRC] Connection closed by server.")
                        break

                    byte_buffer += chunk
                    raw_lines = byte_buffer.split(b"\r\n")
                    byte_buffer = raw_lines.pop()

                    for raw_line in raw_lines:
                        if not raw_line:
                            continue
                        line = raw_line.decode("utf-8", errors="ignore")
                        if line.startswith("PING"):
                            pong = line.replace("PING", "PONG", 1)
                            sock.sendall(f"{pong}\r\n".encode("utf-8"))
                            continue
                        if " PONG " in line or line.startswith("PONG"):
                            awaiting_pong = False
                            continue

                        cmd_part = line.split(" :", 1)[0]
                        if cmd_part.endswith(f" PRIVMSG #{self.channel}") or channel_marker in f"{cmd_part} ":
                            now = time.time()
                            with self._message_lock:
                                self._message_times.append(now)

                if self.running:
                    self._stop_event.wait(self.reconnect_delay)
            except Exception as e:
                if self.running:
                    self._log(f"[Twitch IRC] Connection warning ({e}). Reconnecting in {self.reconnect_delay}s...")
                    self._stop_event.wait(self.reconnect_delay)
            finally:
                with self._sock_lock:
                    if self.sock is sock:
                        self.sock = None
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
                self.connected_event.clear()

    def get_messages_in_interval(self, start_time: float, end_time: float) -> int:
        with self._message_lock:
            cutoff = start_time - 600
            while self._message_times and self._message_times[0] < cutoff:
                self._message_times.popleft()
            return sum(1 for t in self._message_times if start_time <= t < end_time)


class YouTubeChatListener(threading.Thread):
    """
    Connects to YouTube Live Chat using pytchat,
    streaming messages and tracking timestamps for bucket evaluation.
    """

    def __init__(self, video_id: str, on_log=None):
        super().__init__(daemon=True, name="YouTubeChatListener")
        self.video_id = video_id
        self.on_log = on_log
        self.running = False
        self._stop_event = threading.Event()
        self._message_lock = threading.Lock()
        self._message_times = collections.deque()
        self.chat = None
        self.connected_event = threading.Event()

    def _log(self, msg: str):
        print(msg)
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def stop(self):
        self.running = False
        self._stop_event.set()
        chat = self.chat
        if chat:
            try:
                chat.terminate()
            except Exception:
                pass

    def run(self):
        self.running = True
        self._stop_event.clear()
        chat = None
        try:
            import pytchat

            print(f"[YouTube Chat] Connecting to live chat for video: {self.video_id}...")
            chat = pytchat.create(video_id=self.video_id, interruptable=False)
            self.chat = chat
            if not self.running:
                return
            self._log(f"[YouTube Chat] Connected to live chat ({self.video_id}).")
            self.connected_event.set()

            while self.running and chat.is_alive():
                data = chat.get()
                now = time.time()
                items = getattr(data, "items", None) if data else None
                if items:
                    with self._message_lock:
                        for _ in items:
                            self._message_times.append(now)
                if self._stop_event.wait(0.8):
                    break

            if self.running and callable(getattr(chat, "raise_for_status", None)):
                chat.raise_for_status()
        except Exception as e:
            if self.running:
                self._log(f"[YouTube Chat] Live chat error ({e})")
        finally:
            self.running = False
            self.connected_event.clear()
            if chat:
                try:
                    chat.terminate()
                except Exception:
                    pass
            if self.chat is chat:
                self.chat = None

    def get_messages_in_interval(self, start_time: float, end_time: float) -> int:
        with self._message_lock:
            cutoff = start_time - 600
            while self._message_times and self._message_times[0] < cutoff:
                self._message_times.popleft()
            return sum(1 for t in self._message_times if start_time <= t < end_time)


def find_streamlink_base_cmd() -> list[str]:
    """Resolve the streamlink executable command across PATH and active virtualenvs."""
    which_sl = shutil.which("streamlink")
    if which_sl:
        return [which_sl]
    py_dir = Path(sys.executable).parent
    for candidate in (
        py_dir / "streamlink.exe",
        py_dir / "streamlink",
        py_dir / "Scripts" / "streamlink.exe",
        py_dir / "bin" / "streamlink",
    ):
        if candidate.exists():
            return [str(candidate)]
    return [sys.executable, "-m", "streamlink"]


def probe_media_duration(path: Path) -> float | None:
    """Return actual recorded media duration in seconds using ffprobe, or None if unavailable."""
    if not path or not path.exists():
        return None
    try:
        if path.stat().st_size <= 0:
            return None
        output = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                str(path),
            ],
            stderr=subprocess.DEVNULL,
            timeout=5,
            text=True,
        )
        val = float(output.strip())
        if val > 0 and val < 86400 * 7:
            return val
    except Exception:
        pass
    return None


class StreamRecorder:
    """
    Spawns streamlink to record the live stream (Twitch, YouTube, or Kick) to MPEG-TS
    during capture so clips can be cut incrementally, then remuxes cleanly to faststart MP4.
    """

    def __init__(self, target_info: dict, quality: str = "best", rec_dir: Path | None = None, on_log=None):
        self.target_info = target_info
        self.stream_url = target_info["stream_url"]
        self.display_name = target_info["display_name"]
        self.quality = quality
        self.rec_dir = rec_dir if rec_dir is not None else DEFAULT_REC_DIR
        self.rec_dir.mkdir(parents=True, exist_ok=True)
        self.on_log = on_log
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.rec_path = self.rec_dir / f"{self.display_name}_{timestamp}.ts"
        self.final_mp4_path = self.rec_path.with_suffix(".mp4")
        self.process = None
        self.start_time = None
        self.first_bytes_time = None
        self.last_error = ""
        self._logger_thread = None

    def _log(self, msg: str):
        print(msg)
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def _get_streamlink_cmd(self) -> list[str]:
        base_cmd = find_streamlink_base_cmd()

        cmd = base_cmd + [
            self.stream_url,
            self.quality,
            "-o",
            str(self.rec_path),
            "--force",
            "--ffmpeg-fout",
            "mpegts",
            "--retry-open",
            "3",
        ]

        if self.target_info["platform"] == "twitch":
            cmd.append("--twitch-low-latency")

        return cmd

    def start(self) -> bool:
        cmd = self._get_streamlink_cmd()
        self._log(f"[Streamlink] Recording: {self.stream_url} ({self.quality}) -> {self.rec_path.name}")
        self.start_time = time.time()
        self.first_bytes_time = None
        self.last_error = ""
        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as e:
            self.last_error = str(e)
            self._log(f"[Streamlink Error] Failed to spawn streamlink ({e})")
            return False

        def _read_output():
            proc = self.process
            if not proc or not proc.stdout:
                return
            try:
                for line in proc.stdout:
                    line_str = line.strip()
                    if line_str:
                        low = line_str.lower()
                        if "error:" in low or "no playable streams" in low or "protected videos" in low:
                            self.last_error = line_str
                        if (
                            "error:" in low
                            or "warning" in low
                            or "available streams" in low
                            or "opening stream:" in low
                            or "writing output" in low
                            or "protected videos" in low
                        ):
                            self._log(f"[Streamlink] {line_str}")
            except Exception:
                pass
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        self._logger_thread = threading.Thread(target=_read_output, daemon=True, name="StreamlinkLogger")
        self._logger_thread.start()
        return True

    def is_alive(self) -> bool:
        if self.process is None:
            return False
        return self.process.poll() is None

    def get_elapsed_stream_time(self) -> float:
        if not self.start_time:
            return 0.0
        # Prefer actual buffered media timestamp when written so Streamlink handshake delay doesn't overshoot EOF
        if self.rec_path.exists():
            try:
                size = self.rec_path.stat().st_size
                if size > 0 and self.first_bytes_time is None:
                    self.first_bytes_time = time.time()
            except OSError:
                pass
        if self.first_bytes_time is not None:
            return max(0.0, time.time() - self.first_bytes_time)
        return 0.0

    def stop(self):
        if self.process and self.is_alive():
            self._log("[Streamlink] Stopping recording...")
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=2)
                except Exception:
                    pass
        if self._logger_thread and self._logger_thread.is_alive():
            self._logger_thread.join(timeout=1.5)

    def finalize_mp4(self, keep_source: bool = False) -> Path | None:
        """Remux finished MPEG-TS capture into a browser-playable faststart MP4."""
        if not self.rec_path.exists() or self.rec_path.stat().st_size < 1024:
            if self.rec_path.exists() and self.rec_path.stat().st_size == 0 and not keep_source:
                try:
                    self.rec_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return None
        if self.rec_path.suffix.lower() == ".mp4":
            return self.rec_path

        out_mp4 = self.final_mp4_path
        staging = out_mp4.with_suffix(".mp4.tmp")
        cmd = [
            "ffmpeg", "-y",
            "-i", str(self.rec_path),
            "-c", "copy",
            "-movflags", "+faststart",
            "-f", "mp4",
            str(staging),
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
            if res.returncode == 0 and staging.exists() and staging.stat().st_size > 1024:
                staging.replace(out_mp4)
                if not keep_source:
                    self.rec_path.unlink(missing_ok=True)
                self._log(f"[Streamlink] Finalized playable MP4: {out_mp4.name}")
                return out_mp4
            self._log(f"[Streamlink Warning] Could not remux TS to MP4 cleanly: {res.stderr[-250:]}")
        except Exception as e:
            self._log(f"[Streamlink Warning] MP4 finalization skipped: {e}")
        finally:
            if staging.exists():
                staging.unlink(missing_ok=True)
        return None


class SpikeDetector:
    """
    Counts chat messages in 10s buckets.
    Maintains a 3-minute sliding window (18 buckets).
    Detects spike when bucket count >= 1.82 * median(last 3 min) and count >= min_messages.
    """

    def __init__(self, min_messages: int = 5, bucket_seconds: int = 10, window_minutes: int = 3, cooldown_seconds: int = 30, multiplier: float = 1.82):
        self.min_messages = min_messages
        self.bucket_seconds = bucket_seconds
        self.history_size = int((window_minutes * 60) / bucket_seconds)
        self.bucket_history = collections.deque(maxlen=self.history_size)
        self.cooldown_seconds = cooldown_seconds
        self.multiplier = multiplier
        self.last_spike_time = -999.0

    def evaluate_bucket(self, count: int, current_stream_time: float) -> tuple[bool, float, float]:
        if len(self.bucket_history) > 0:
            med = statistics.median(self.bucket_history)
        else:
            med = 0.0

        threshold = max(float(self.min_messages), self.multiplier * med)
        is_spike = False

        if count >= (self.multiplier * med) and count >= self.min_messages:
            if current_stream_time - self.last_spike_time >= self.cooldown_seconds:
                is_spike = True
                self.last_spike_time = current_stream_time
            else:
                print(f"[Spike Detector] Cooldown active ({current_stream_time - self.last_spike_time:.1f}s < {self.cooldown_seconds}s)")

        self.bucket_history.append(count)
        return is_spike, med, threshold


_WHISPER_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def nvenc_available():
    """Probe a real encode once. Some FFmpeg builds list NVENC on hosts without a GPU."""
    try:
        result = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                                 "color=s=1080x1920", "-frames:v", "1", "-c:v", "h264_nvenc",
                                 "-f", "null", "-"], capture_output=True, timeout=8)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def encoder_args(quality=22):
    if os.getenv("CLIP_MAX_ENCODER") == "nvenc" and nvenc_available():
        return ["-c:v", "h264_nvenc", "-pix_fmt", "yuv420p", "-preset", "p4",
                "-rc", "vbr", "-cq", str(quality), "-b:v", "0"]
    return ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", str(quality)]


def build_vertical_filter_complex(layout: str = "blur") -> str:
    """
    Returns the FFmpeg filter_complex string for 1080x1920 9:16 vertical output.
    - 'blur': Full uncropped center video with blurred 9:16 background (clamped to <=1080x1920).
    - 'split': Facecam (top-left corner crop -> 1080x640) stacked above center gameplay (1080x1280).
    """
    mode = (layout or "blur").strip().lower()
    if mode == "split":
        return (
            "[0:v]crop=iw*0.28:ih*0.28:0:0,"
            "scale=1080:640:force_original_aspect_ratio=increase,"
            "crop=1080:640,setsar=1[cam];"
            "[0:v]scale=1080:1280:force_original_aspect_ratio=increase,"
            "crop=1080:1280,setsar=1[game];"
            "[cam][game]vstack=inputs=2,format=yuv420p[v]"
        )
    return (
        "[0:v]scale=270:480:force_original_aspect_ratio=increase,"
        "crop=270:480,"
        "boxblur=8:2,"
        "scale=1080:1920,setsar=1[bg];"
        "[0:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
        "scale='trunc(iw/2)*2':'trunc(ih/2)*2',setsar=1[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
    )


class ClipProcessor:
    """
    Cuts clips with FFmpeg (20s before + 10s after spike), crops to 9:16 vertical,
    and runs Whisper to generate .srt subtitles.
    Organizes clips into per-streamer directories under clips/<streamer>/.
    """

    def __init__(
        self,
        rec_path: Path,
        streamer_name: str,
        clips_dir: Path | None = None,
        whisper_model: str = "base",
        enable_whisper: bool = True,
        on_log=None,
        layout: str = "blur",
    ):
        self.rec_path = rec_path
        self.streamer_name = streamer_name
        base_clips = clips_dir if clips_dir is not None else DEFAULT_CLIPS_DIR
        self.clips_dir = base_clips / self.streamer_name
        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self.whisper_model_name = whisper_model
        self.enable_whisper = enable_whisper
        self.on_log = on_log
        self.layout = (layout or "blur").strip().lower()
        self.work_queue = queue.Queue()
        self.running = True
        self._stop_event = threading.Event()
        self.worker_thread = threading.Thread(target=self._worker, daemon=True, name="ClipProcessorWorker")
        self.worker_thread.start()
        self._whisper_model = None
        self.clip_counter = 0

    def log(self, text: str):
        print(text)
        if self.on_log:
            try:
                self.on_log(text)
            except Exception:
                pass

    def schedule_clip(self, spike_stream_time: float, trigger_wall_time: float):
        start_time = max(0.0, spike_stream_time - 20.0)
        end_time = spike_stream_time + 10.0
        duration = end_time - start_time
        ready_wall_time = trigger_wall_time + 12.0
        self._enqueue(start_time, duration, spike_stream_time, ready_wall_time)

    def schedule_recent(self, stream_time: float):
        """Manual cuts end at the click, independently of spike lookahead."""
        duration = min(30.0, stream_time)
        self._enqueue(stream_time - duration, duration, stream_time, time.time())

    def _enqueue(self, start_time, duration, spike_stream_time, ready_wall_time):
        if self._stop_event.is_set():
            return
        self.clip_counter += 1
        clip_id = self.clip_counter

        self.log(f"[Queue] Scheduled Clip #{clip_id} from {start_time:.1f}s to {start_time + duration:.1f}s (duration: {duration:.1f}s)")
        self.work_queue.put({
            "clip_id": clip_id,
            "start_time": start_time,
            "duration": duration,
            "ready_wall_time": ready_wall_time,
            "spike_stream_time": spike_stream_time,
        })

    def _worker(self):
        while self.running or not self.work_queue.empty():
            try:
                task = self.work_queue.get(timeout=0.5)
            except queue.Empty:
                if not self.running:
                    break
                continue

            now = time.time()
            wait_needed = task["ready_wall_time"] - now
            if wait_needed > 0 and self.running:
                self.log(f"[Clip #{task['clip_id']}] Waiting {wait_needed:.1f}s for recording buffer...")
                while self.running:
                    rem = task["ready_wall_time"] - time.time()
                    # Wait in capped chunks so distant trigger times don't exceed Windows _TIMEOUT_MAX.
                    if rem <= 0 or self._stop_event.wait(min(rem, 60.0)):
                        break

            try:
                self._cut_and_transcribe(task)
            except Exception as e:
                self.log(f"[Clip #{task['clip_id']}] Error: {e}")
            finally:
                self.work_queue.task_done()

    def _cut_and_transcribe(self, task: dict):
        clip_id = task["clip_id"]
        start_time = task["start_time"]
        duration = task["duration"]
        stem = f"{self.rec_path.stem}_clip_{clip_id}_{int(task['spike_stream_time'])}s"
        out_clip_path = self.clips_dir / f"{stem}.mp4"
        staging_clip_path = self.clips_dir / f"{stem}.mp4.tmp"
        out_srt_path = self.clips_dir / f"{stem}.srt"

        source_path = self.rec_path if self.rec_path.exists() else self.rec_path.with_suffix(".mp4")
        if not source_path.exists() or source_path.stat().st_size == 0:
            self.log(f"[Clip #{clip_id}] Recording file {source_path.name} empty or missing.")
            return

        actual_dur = probe_media_duration(source_path)
        if actual_dur is not None:
            if actual_dur < 1.5:
                self.log(f"[Clip #{clip_id}] Skipped: recording only has {actual_dur:.1f}s of buffered media.")
                return
            end_time = min(start_time + duration, actual_dur)
            if end_time - start_time < 5.0:
                end_time = actual_dur
                start_time = max(0.0, actual_dur - duration)
            duration = max(1.0, end_time - start_time)

        self.log(f"[FFmpeg] Cutting Clip #{clip_id}: {out_clip_path.name} (start: {start_time:.1f}s, dur: {duration:.1f}s, 9:16 layout={self.layout})...")

        filter_complex = build_vertical_filter_complex(self.layout)

        ffmpeg_cmd = [
            "ffmpeg",
            "-y",
            "-ss", f"{start_time:.2f}",
            "-t", f"{duration:.2f}",
            "-i", str(source_path),
            "-filter_complex", filter_complex,
            "-map", "[v]",
            "-map", "0:a?",
            *encoder_args(),
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            "-f", "mp4",
            str(staging_clip_path),
        ]

        try:
            result = subprocess.run(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if result.returncode != 0 or not staging_clip_path.exists():
                self.log(f"[FFmpeg Error] Clip #{clip_id} failed: {result.stderr[-400:]}")
                return
            staging_clip_path.replace(out_clip_path)
        finally:
            if staging_clip_path.exists():
                staging_clip_path.unlink(missing_ok=True)

        self.log(f"[FFmpeg] 9:16 Clip #{clip_id} generated: {out_clip_path.name} ({out_clip_path.stat().st_size / (1024*1024):.2f} MB)")

        if self.enable_whisper:
            self._generate_subtitles(out_clip_path, out_srt_path, clip_id)

    def _generate_subtitles(self, clip_path: Path, srt_path: Path, clip_id: int):
        self.log(f"[Whisper] Transcribing subtitles for Clip #{clip_id} ({self.whisper_model_name})...")
        try:
            import whisper
            from whisper.utils import get_writer

            with _WHISPER_LOCK:
                if self._whisper_model is None:
                    self._whisper_model = whisper.load_model(self.whisper_model_name)
                transcription = self._whisper_model.transcribe(str(clip_path))
                writer = get_writer("srt", str(srt_path.parent))
                # Pass full clip filename so creators with '.' keep the full stem before .srt
                writer(transcription, str(clip_path))
            self.log(f"[Whisper] Subtitles written successfully: {srt_path.name}")
        except Exception as e:
            self.log(f"[Whisper Error] Transcription failed: {e}")

    def stop(self):
        self.running = False
        self._stop_event.set()


def _escape_filter_value(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def burn_clip_overlays(
    mp4_path: Path,
    output_path: Path,
    srt_path: Path | None = None,
    headline: str = "",
    caption_style: str = "white",
    quality: str = "standard",
    watermark: str = "",
) -> tuple[bool, str]:
    """
    Burns the viral headline banner and/or .srt subtitles directly into a 9:16 MP4 export
    so the downloaded clip is ready for TikTok, YouTube Shorts, and Reels.
    """
    if not mp4_path.exists():
        return False, "Source clip file not found."

    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = output_path.with_suffix(".mp4.tmp")

    font_opt = ""
    fonts_dir_opt = ""
    for candidate in (
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ):
        if candidate.exists():
            escaped_font = str(candidate).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
            escaped_dir = str(candidate.parent).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
            font_opt = f"fontfile='{escaped_font}':"
            fonts_dir_opt = f":fontsdir='{escaped_dir}'"
            break

    use_srt = bool(srt_path and srt_path.exists() and srt_path.stat().st_size > 0)
    run_cwd = str(srt_path.parent.resolve()) if use_srt else str(mp4_path.parent.resolve())
    brand_file = None
    headline_file = None
    vf_parts = []
    try:
        clean_headline = " ".join((headline or "").split())[:64]
        if clean_headline:
            headline_file = Path(run_cwd) / f".headline_{output_path.stem}.txt"
            headline_file.write_text(clean_headline, encoding="utf-8")
            font_sz = 34 if len(clean_headline) <= 32 else 26
            escaped_hf = _escape_filter_value(headline_file.name)
            vf_parts.append(
                f"drawtext={font_opt}textfile='{escaped_hf}':expansion=none:fontcolor=black:fontsize={font_sz}:"
                f"box=1:boxcolor=white@0.95:boxborderw=18:x=(w-text_w)/2:y=h*0.10"
            )

        if use_srt:
            color = "&H0000E5FF" if caption_style == "yellow" else "&H00FFFFFF"
            size = 26 if caption_style == "large" else 20
            escaped_srt = _escape_filter_value(srt_path.name)
            vf_parts.append(
                f"subtitles=filename='{escaped_srt}'{fonts_dir_opt}:force_style='"
                f"FontName=Arial,FontSize={size},PrimaryColour={color},"
                "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,Bold=1,Alignment=2,MarginV=65'"
            )

        if watermark.strip():
            brand_file = Path(run_cwd) / f"brand_{output_path.stem}.txt"
            brand_file.write_text(" ".join(watermark.split())[:32], encoding="utf-8")
            vf_parts.append(
                f"drawtext={font_opt}textfile='{_escape_filter_value(brand_file.name)}':"
                "expansion=none:fontcolor=white@0.85:fontsize=h/50:"
                "shadowcolor=black:shadowx=1:shadowy=1:x=w-text_w-w*0.04:y=h*0.93"
            )
        if quality != "standard" and not vf_parts:
            vf_parts.append("null")
        if not vf_parts:
            shutil.copy2(str(mp4_path), str(staging_path))
            staging_path.replace(output_path)
            return True, "Exported clip."

        cmd = [
            "ffmpeg", "-y",
            "-i", str(mp4_path.resolve()),
            "-vf", ",".join(vf_parts),
            *encoder_args({"compact": 28, "high": 18}.get(quality, 22)),
            "-c:a", "copy",
            "-movflags", "+faststart",
            "-f", "mp4",
            str(staging_path.resolve()),
        ]
        res = subprocess.run(cmd, cwd=run_cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode != 0 or not staging_path.exists():
            return False, f"FFmpeg burn error: {res.stderr[-300:]}"
        staging_path.replace(output_path)
        return True, "Exported clip with burned-in captions & headline."
    finally:
        if staging_path.exists():
            staging_path.unlink(missing_ok=True)
        if brand_file:
            brand_file.unlink(missing_ok=True)
        if headline_file and headline_file.exists():
            headline_file.unlink(missing_ok=True)


def _srt_ts_to_seconds(ts: str) -> float | None:
    m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", ts.strip())
    if not m:
        return None
    h, mi, s, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4).ljust(3, "0")[:3])
    return h * 3600 + mi * 60 + s + ms / 1000.0


def _seconds_to_srt_ts(sec: float) -> str:
    sec = max(0.0, sec)
    ms = int(round((sec - int(sec)) * 1000))
    total = int(sec)
    if ms >= 1000:
        total += 1
        ms -= 1000
    h = total // 3600
    mi = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{mi:02d}:{s:02d},{ms:03d}"


def _shift_srt(src_srt: Path, dest_srt: Path, start_sec: float, end_sec: float):
    if not src_srt.exists():
        return
    raw_text = src_srt.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw_text:
        return
    blocks = re.split(r"\r?\n\s*\r?\n", raw_text)
    out_blocks = []
    idx = 1
    for block in blocks:
        lines = [line.rstrip("\r") for line in block.split("\n")]
        if len(lines) < 2:
            continue
        tline = next((l for l in lines if "-->" in l), None)
        if not tline:
            continue
        parts = tline.split("-->")
        if len(parts) != 2:
            continue
        s0 = _srt_ts_to_seconds(parts[0])
        s1 = _srt_ts_to_seconds(parts[1])
        if s0 is None or s1 is None:
            continue
        if s1 <= start_sec or s0 >= end_sec:
            continue
        new_s0 = max(0.0, s0 - start_sec)
        new_s1 = min(end_sec - start_sec, s1 - start_sec)
        if new_s1 <= new_s0:
            continue
        text_lines = lines[lines.index(tline) + 1:]
        if text_lines:
            out_blocks.append(f"{idx}\n{_seconds_to_srt_ts(new_s0)} --> {_seconds_to_srt_ts(new_s1)}\n" + "\n".join(text_lines))
            idx += 1
    if out_blocks:
        dest_srt.write_text("\n\n".join(out_blocks) + "\n", encoding="utf-8")


def trim_clip_file(
    mp4_path: Path,
    output_path: Path,
    start_sec: float,
    end_sec: float,
    srt_path: Path | None = None,
    out_srt_path: Path | None = None,
) -> tuple[bool, str]:
    """Trims a clip to [start_sec, end_sec] and shifts subtitles to stay synchronized."""
    if not mp4_path.exists():
        return False, "Source clip file not found."
    if start_sec < 0 or end_sec <= start_sec or (end_sec - start_sec) < 0.5:
        return False, "End time must be at least 0.5 seconds after start time."

    duration = probe_media_duration(mp4_path)
    if duration is not None and start_sec >= duration:
        return False, "Trim starts beyond the end of the video."

    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = output_path.with_suffix(".mp4.tmp")
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start_sec:.2f}",
        "-to", f"{end_sec:.2f}",
        "-i", str(mp4_path.resolve()),
        *encoder_args(),
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        "-f", "mp4",
        str(staging_path.resolve()),
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode != 0 or not staging_path.exists():
            return False, f"FFmpeg trim error: {res.stderr[-300:]}"
        staging_path.replace(output_path)
    finally:
        if staging_path.exists():
            staging_path.unlink(missing_ok=True)

    if srt_path and srt_path.exists() and out_srt_path:
        try:
            _shift_srt(srt_path, out_srt_path, start_sec, end_sec)
        except Exception:
            pass
    return True, f"Trimmed clip ({end_sec - start_sec:.1f}s) saved."


def main():
    parser = argparse.ArgumentParser(
        description="clip-watcher: Record live stream (Twitch or YouTube), detect chat spikes, crop 9:16 vertical clips, and generate Whisper subtitles."
    )
    parser.add_argument("target", help="Twitch channel or YouTube URL/video_id (e.g. 'shroud' or 'https://www.youtube.com/watch?v=...')")
    parser.add_argument(
        "--min",
        dest="min_messages",
        type=int,
        default=5,
        help="Minimum messages in a 10s bucket to qualify as a spike. Default: 5",
    )
    parser.add_argument(
        "--multiplier",
        type=float,
        default=1.82,
        help="Multiplier over rolling median to trigger spike (default: 1.82)",
    )
    parser.add_argument(
        "--quality",
        default="best",
        help="Streamlink stream quality (default: best)",
    )
    parser.add_argument(
        "--model",
        dest="whisper_model",
        default="base",
        help="Whisper model for subtitles (default: base, options: tiny, base, small, medium)",
    )
    parser.add_argument(
        "--cooldown",
        type=int,
        default=30,
        help="Cooldown in seconds between clips. Default: 30s",
    )
    parser.add_argument(
        "--rec-dir",
        type=Path,
        default=DEFAULT_REC_DIR,
        help="Directory to store recordings (default: outside app folder in Recordings/rec)",
    )
    parser.add_argument(
        "--clips-dir",
        type=Path,
        default=DEFAULT_CLIPS_DIR,
        help="Directory to store 9:16 clips & srt (default: outside app folder in Recordings/clips)",
    )
    parser.add_argument(
        "--no-whisper",
        action="store_true",
        help="Disable Whisper subtitles",
    )

    args = parser.parse_args()
    try:
        target_info = resolve_stream_target(args.target)
    except ValueError as error:
        parser.error(str(error))

    # If YouTube target has no video_id yet (e.g. @Channel/live), probe streamlink for metadata
    if target_info["platform"] == "youtube" and not target_info.get("youtube_video_id"):
        print(f"[YouTube] Resolving live video ID for {target_info['stream_url']}...")
        try:
            probe = subprocess.run(
                find_streamlink_base_cmd() + ["--json", target_info["stream_url"]],
                capture_output=True, text=True, timeout=15,
            )
            meta = json.loads(probe.stdout)
            yt_id = meta.get("metadata", {}).get("id")
            if yt_id:
                target_info["youtube_video_id"] = yt_id
                target_info["display_name"] = f"youtube_{yt_id}"
                print(f"[YouTube] Found active live stream ID: {yt_id}")
        except Exception:
            pass

    print("=" * 70)
    print("                    CLIP-WATCHER                    ")
    print("=" * 70)
    print(f" Platform         : {target_info['platform'].upper()}")
    print(f" Target Stream    : {target_info['stream_url']}")
    print(f" Spike Threshold  : >= {args.multiplier}x (median of last 3 min) AND >= {args.min_messages} messages")
    print(" Clip Parameters  : 20s before + 10s after, center-cropped 9:16")
    print(f" Subtitles        : Whisper ({args.whisper_model}) -> .srt")
    print(f" Output Folders   : {args.rec_dir}/ (full stream), {args.clips_dir}/ (clips & srt)")
    print("=" * 70)

    # 1. Start Chat Listener (Twitch IRC or YouTube Live Chat)
    chat_listener = None
    if target_info["platform"] == "youtube":
        yt_id = target_info.get("youtube_video_id")
        if not yt_id:
            print("[Error] Could not determine YouTube live video ID for chat.")
            sys.exit(1)
        chat_listener = YouTubeChatListener(video_id=yt_id)
        chat_listener.start()
    elif target_info["platform"] == "kick":
        print("[Notice] Kick chat spike detection is not natively supported; recording stream only.")
    else:
        chat_listener = TwitchIRCListener(channel=target_info["channel"])
        chat_listener.start()

    # 2. Start Streamlink recording
    recorder = StreamRecorder(target_info=target_info, quality=args.quality, rec_dir=args.rec_dir)
    if not recorder.start():
        if chat_listener:
            chat_listener.stop()
        sys.exit(1)

    # 3. Setup Clip Processor & Spike Detector
    clip_processor = ClipProcessor(
        rec_path=recorder.rec_path,
        streamer_name=target_info["display_name"],
        clips_dir=args.clips_dir,
        whisper_model=args.whisper_model,
        enable_whisper=not args.no_whisper,
    )
    detector = SpikeDetector(
        min_messages=args.min_messages,
        bucket_seconds=10,
        window_minutes=3,
        cooldown_seconds=args.cooldown,
        multiplier=args.multiplier,
    )

    print("[Init] Stabilizing recording & chat (5s)...")
    time.sleep(5)

    if not recorder.is_alive():
        print("\n[Notice] Stream appears offline or streamlink exited.")
        if chat_listener:
            chat_listener.stop()
        recorder.stop()
        clip_processor.stop()
        sys.exit(0)

    print("\n[Monitoring] Live analysis running. Press Ctrl+C to stop.\n")

    bucket_interval = 10.0
    next_bucket_time = time.time() + bucket_interval

    try:
        while True:
            if not recorder.is_alive():
                print("\n[Streamlink] Stream ended or disconnected.")
                break

            now = time.time()
            sleep_time = next_bucket_time - now
            if sleep_time > 0:
                time.sleep(min(1.0, sleep_time))
                continue

            bucket_end = next_bucket_time
            bucket_start = bucket_end - bucket_interval
            next_bucket_time += bucket_interval

            msg_count = chat_listener.get_messages_in_interval(bucket_start, bucket_end) if chat_listener else 0
            stream_time = recorder.get_elapsed_stream_time()

            is_spike, med, threshold = detector.evaluate_bucket(msg_count, stream_time)

            now_str = datetime.datetime.now().strftime("%H:%M:%S")
            elapsed_str = str(datetime.timedelta(seconds=int(stream_time)))

            spike_badge = " [*** CHAT SPIKE! ***]" if is_spike else ""
            print(
                f"[{now_str} | +{elapsed_str}] "
                f"Bucket (10s): {msg_count:3d} msgs | "
                f"3m Median: {med:4.1f} | "
                f"Threshold: {threshold:4.1f}{spike_badge}"
            )

            if is_spike:
                spike_center = max(0.0, stream_time - 5.0)
                clip_processor.schedule_clip(spike_center, trigger_wall_time=time.time())

    except KeyboardInterrupt:
        print("\n[Shutdown] Stopping...")
    finally:
        if chat_listener:
            chat_listener.stop()
        recorder.stop()
        clip_processor.stop()
        clip_processor.work_queue.join()
        recorder.finalize_mp4()
        print("[Shutdown] Complete.")


if __name__ == "__main__":
    main()
