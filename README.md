# Clip Max

**Clip Max** is a local-first **Live Stream Highlighter & 9:16 Vertical Shorts Studio** powered by FastAPI, Streamlink, FFmpeg, and OpenAI Whisper. It monitors live streams in real time, detects audience hype spikes from live chat velocity, cuts vertical **1080×1920** highlights with synchronized `.srt` captions, and gives creators an in-browser editing, trimming, AI titling, and caption-burning workflow — without locking your media into the cloud.

---

## ✨ What Clip Max Does

### 1. Autonomous Live Stream Monitoring & Spike Detection
- **Multi-Creator Control Room**: Track multiple creators concurrently in the web studio, inspect live embedded previews, and watch a live **Chat Velocity** chart updated in 10-second buckets.
- **No-Token Live Chat Listeners**:
  - **Twitch**: Connects anonymously to Twitch IRC (`irc.chat.twitch.tv:6667`, `NICK justinfan12345`) — no OAuth token needed.
  - **YouTube Live**: Connects to YouTube Live Chat via `pytchat` — no YouTube Data API key required.
  - **Stream URL Resolution**: Accepts Twitch channels/URLs, YouTube Live URLs/IDs, and Kick URLs via `streamlink`.
- **Statistical Spike Formula**: A highlight is automatically queued when a 10-second chat window exceeds both your baseline and minimum floor:
  $$\text{Bucket Messages} \ge 1.82 \times \text{Median}(\text{last 3 minutes}) \quad \text{AND} \quad \text{Bucket Messages} \ge \text{--min}$$
- **Shared Idle-Aware Live Checker**: A single background `SharedLiveCheckerThread` deduplicates creator live checks and pauses external uptime polling after 120 seconds of UI inactivity when no recordings are running.

### 2. Instant Clipping, Custom Segments & Video Uploads
- **Auto-Spike Clips**: Automatically slices **20 seconds before + 10 seconds after** each detected hype spike (`30s` total) from the live DVR recording.
- **Manual Cut Clip (30s)**: Trigger an on-demand 30-second vertical clip from the active live buffer at any moment.
- **Point A → Point B Segment Recording**: Start and stop custom time-range recordings cleanly in the background.
- **Drag-and-Drop Video Upload**: Upload local `.mp4`, `.mov`, `.mkv`, `.webm`, `.avi`, or `.m4v` files (up to **250 MB**) to transcode full videos into `9:16` shorts with Whisper subtitles and headlines.

### 3. 9:16 Vertical Production, In-Browser Editor & Burned Export
- **Two 9:16 Video Layouts (`1080×1920`, H.264/AAC)**:
  - **Blurred 9:16 (`blur`)**: Full uncropped 16:9 frame centered over a blurred `9:16` backdrop.
  - **Split-Screen (`split`)**: Top-left facecam region cropped and scaled (`1080×640`) stacked above centered gameplay (`1080×1280`).
- **Whisper Speech-to-Text (`openai-whisper`)**: Automatically transcribes clip audio (`tiny`, `base`, `small`, or `medium`) into synchronized `.srt` subtitle files.
- **In-Browser Review Player**: Play clips in `9:16` with live yellow subtitle overlays, top headline banners, loop mode, seek bar, and `-10s` / `+10s` skip controls.
- **Clip Trimmer (`POST /api/clips/trim`)**: Trim start/end timestamps right inside the review modal; `.srt` caption cues are automatically shifted to match the trimmed cut.
- **Burn Captions MP4 (`POST /api/clips/burn`)**: Bake the top headline and subtitles permanently into a downloadable ready-to-post `.mp4`.

### 4. Universal AI Headline Engine
Paste any API key or local endpoint into a **single auto-detecting input** (`POST /api/settings/ai/universal`) to generate punchy vertical clip headlines from transcripts:
- **Local Ollama** (e.g. `http://127.0.0.1:11434`, with installed model discovery via `/api/settings/ollama/models`)
- **Google Gemini** (`AIza...` keys, `gemini-1.5-flash` and compatible models)
- **OpenAI-Compatible Endpoints** (LM Studio `localhost:1234/v1`, OpenRouter, Groq, OpenAI)
- **Built-in Offline Heuristics** (zero network required)

### 5. Background Jobs, Trash Recovery & Storage Retention
- **Live Job Queue (`GET /api/jobs`)**: Tracks background uploads, clip trims, and caption burns with progress bars.
- **Soft-Delete Trash (`/api/trash`)**: Deleted clips and cleared sessions move to `_trash/` first so you can restore mistakes or empty Trash permanently.
- **Automatic Storage Cleanup**: Periodically removes expired raw stream recordings (`REC_RETENTION_HOURS=24`), temporary burned exports (`EXPORTS_RETENTION_HOURS=24`), and aged Trash (`TRASH_RETENTION_DAYS=7`) while skipping any file currently recording.
- **External Media Root**: Recordings and finished clips live outside the repository under `../Recordings/{rec,clips}/user_<id>/`, while settings, creator lists, and metadata live in local SQLite (`clipmax.db`).

---

## 🏗️ Project Architecture

```text
Clipper3/
├── server.py               # FastAPI web studio, API routes, SQLite store, WatcherManager, job queue & cleanup
├── clip_watcher.py         # Core CLI & engine: streamlink DVR, Twitch IRC / YouTube chat, SpikeDetector, FFmpeg & Whisper
├── static/
│   ├── index.html          # Studio UI (Home Command Center, Streamer Control Room, All Sessions, Review/AI/Trash modals)
│   ├── studio.js           # Client state, polling, Chart.js chat velocity graph, video/subtitle sync & modals
│   ├── studio.css          # Studio theme, layout & responsive mobile drawer styling
│   ├── avatars/            # Creator & default SVG avatars
│   └── vendor/             # Bundled Tailwind utilities, Chart.js, and Inter font assets (offline-ready)
├── watch.sh / .bat / .ps1  # One-command CLI watcher launchers (Linux/macOS/Windows)
├── web.sh / .bat / .ps1    # One-command Web Studio launchers
├── test_server.py          # Pytest FastAPI & editor unit tests
├── test_clip_watcher.py    # Pytest spike detection, FFmpeg filter, burn & trim tests
├── test_api_integration.py # End-to-end live server API integration test suite
└── LICENSE                 # MIT License
```

---

## 🚀 Start the Studio

### Prerequisites
1. **Python 3.10+**
2. **FFmpeg & FFprobe** on your system `PATH`:
   - **Windows**: `winget install Gyan.FFmpeg` or download from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/)
   - **Linux (Ubuntu/Debian)**: `sudo apt update && sudo apt install -y ffmpeg`
   - **macOS**: `brew install ffmpeg`

### Install & Launch
From the project root, use a virtual environment and run:

```bash
python -m pip install -r requirements.txt
python server.py
```

Or use the platform launcher scripts:
- **Windows CMD / Explorer**: `web.bat`
- **Windows PowerShell**: `.\web.ps1`
- **Linux / macOS / Git Bash**: `./web.sh`

Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)** in your browser.
Use `python server.py --port 3000 --no-browser` to bind a different port or disable auto-opening the browser. Frontend dependencies ship under `static/vendor/` so the UI works offline; Whisper downloads speech models only on first use.

---

## 💻 Command-Line Watcher (Headless Mode)

Run **Clip Max** directly from your terminal without launching the web UI:

```bash
# Linux / macOS / Git Bash
./watch.sh <twitch_channel_or_youtube_url>

# Windows PowerShell
.\watch.ps1 <twitch_channel_or_youtube_url>

# Windows CMD
watch.bat <twitch_channel_or_youtube_url>
```

### CLI Options

| Option | Default | Description |
|---|---|---|
| `<target>` | *(Required)* | Twitch username/URL, YouTube Live URL/ID, or Kick URL |
| `--min <N>` | `5` | Minimum messages in a 10s bucket to qualify as a spike |
| `--multiplier <N>` | `1.82` | Spike multiplier over the rolling 3-minute median |
| `--quality <quality>` | `best` | Streamlink stream quality (e.g. `best`, `1080p60`, `720p60`, `480p`) |
| `--model <model>` | `base` | Whisper transcription model (`tiny`, `base`, `small`, `medium`) |
| `--cooldown <sec>` | `30` | Minimum cooldown seconds between consecutive auto-clips |
| `--rec-dir <dir>` | `../Recordings/rec` | Output folder for full raw live recordings |
| `--clips-dir <dir>` | `../Recordings/clips` | Output folder for `9:16` clips and `.srt` subtitles |
| `--no-whisper` | `false` | Disable Whisper transcription (video clips only) |

### CLI Examples

```bash
# Quiet chat threshold adjustment
./watch.sh smallstreamer --min 5

# High-traffic stream at 720p60
./watch.sh tarik --min 20 --quality 720p60

# Fast CPU transcription with Whisper tiny
./watch.sh shroud --model tiny

# Video clips only (no .srt generation)
./watch.sh shroud --no-whisper
```

---

## 🔒 Security, Storage & Retention Notes

- **Keep the server on loopback (`127.0.0.1`)**: Clip Max is built for trusted local use; anyone who can reach its bound interface shares the local default workspace unless authenticated via registered API accounts (`/api/auth/*`).
- **Backups before updates**: Database state lives in `clipmax.db` and media lives in `../Recordings/{clips,rec}/user_<id>/`. Back up both before migrating or upgrading.
- **Retention environment variables**: Adjust `REC_RETENTION_HOURS` (`24`), `EXPORTS_RETENTION_HOURS` (`24`), and `TRASH_RETENTION_DAYS` (`7`) in the environment before starting `server.py`.
- **Keep secrets out of Git**: Never commit API keys or local database files; rotate any API key previously stored in local config files.
- **Only clip permitted streams**: Live monitoring requires an active broadcast and streamer permission to record/clip content.

---

## 🛠️ Verification & Testing

With runtime dependencies, FFmpeg, `pytest`, and `httpx` installed, run the unit test suite:

```bash
python -m pip install pytest httpx
python -m pytest -q
```

To run the end-to-end HTTP integration suite, start a disposable studio instance from a separate checkout and run:

```bash
python test_api_integration.py
```

Set `CLIP_MAX_TEST_URL` if testing on a non-default port (these checks create temporary accounts/creators and exercise cleanup and deletion endpoints).

### Updating Frontend Assets
Edit `static/index.html`, `static/studio.css`, and `static/studio.js`. After changing Tailwind utility classes or frontend dependencies, rebuild and check `static/vendor/`:

```bash
npm ci
npm run build
node --check static/studio.js
```

---

## 📄 License

Clip Max is licensed under the [MIT License](LICENSE).
