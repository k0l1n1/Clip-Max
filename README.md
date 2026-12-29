# Clip Max

Clip Max detects chat spikes on Twitch and YouTube Live and cuts vertical highlights. The local studio also converts uploaded videos up to 250 MB. Uploads convert the whole video.

## Start the studio

Install Python 3.10 or newer and FFmpeg with FFprobe. From the project folder, use a virtual environment and run

```bash
python -m pip install -r requirements.txt
python server.py
```

Open [localhost:8000](http://localhost:8000). Use `python server.py --port 3000 --no-browser` to change the port and suppress automatic browser launch. Frontend assets ship with the project. Whisper may download a model on first use.

**Keep the server on loopback.** Anyone who can reach the studio can use its shared local workspace. It is intended for trusted local use. Registered API accounts have separate workspaces. If you previously used the first registered account through anonymous access, sign in through the API to access its media.

The studio keeps its SQLite database in `clipmax.db` and media under `../Recordings/{clips,rec}/user_<id>/`. Back up both before migration. Default cleanup removes raw recordings and temporary exports after 24 hours and trash after seven days. Adjust `REC_RETENTION_HOURS`, `EXPORTS_RETENTION_HOURS` and `TRASH_RETENTION_DAYS` before launch.

Keep credentials out of Git. Rotate any key previously committed in a local settings file. Back up local settings and creator files before switching from older versions.

## Command line

With a single command:
```bash
# In Git Bash / Linux / macOS
./watch.sh <twitch_channel_or_youtube_url>

# In Windows PowerShell
.\watch.ps1 <twitch_channel_or_youtube_url>

# In Windows CMD
watch.bat <twitch_channel_or_youtube_url>
```

Or launch the visual web dashboard:
```powershell
.\web.ps1
```

---

## ⚡ How It Works

1. **Live Recording (`streamlink`)**: Records the live broadcast (Twitch or YouTube) to `rec/<name>_<timestamp>.mp4`.
2. **Real-time Live Chat Listener**:
   - **Twitch**: Connects anonymously to Twitch IRC (`irc.chat.twitch.tv:6667`, `NICK justinfan12345`, no token required).
   - **YouTube**: Connects to the YouTube Live Chat stream via `pytchat` (no API key or OAuth needed).
3. **Spike Detection Engine**: Aggregates chat message counts in **10-second buckets**. A spike is detected when:
   $$\text{Bucket Messages} \ge 1.82 \times \text{Median(last 3 minutes)} \quad \text{AND} \quad \text{Bucket Messages} \ge \text{--min}$$
4. **9:16 Vertical Clip Cutter (`ffmpeg`)**: Automatically cuts **20 seconds before + 10 seconds after** (30s total) into `clips/`, composed on a blurred background in vertical **9:16** format (ready for TikTok, YouTube Shorts, and Instagram Reels).
5. **Whisper Subtitles (`openai-whisper`)**: Transcribes the audio of each generated clip using OpenAI Whisper and writes synchronized `.srt` subtitles alongside the video.

---

## 🌐 Web Studio Dashboard

Open **[http://localhost:8000](http://localhost:8000)** in your browser:
- 📺 **Multi-Creator Live Hub**: Track multiple Twitch, YouTube, and Kick creators concurrently with a shared live-status checker that pauses external polling when idle.
- 📈 **Real-Time Chat Velocity Radar**: Live 10-second message frequency chart with rolling 3-minute median and `1.82x` spike threshold.
- ✂️ **Manual Clipping & Custom Segments**: Instant **Cut Clip Now (30s)** button plus **Point A → Point B** custom segment recording.
- 🎬 **9:16 Layouts & In-Browser Editor**: Choose between **Blurred 9:16** and **Split-Screen (Facecam + Gameplay)** layouts, trim clips with synchronized `.srt` shifting, and export `.mp4` files with **burned-in captions & headlines**.
- 📤 **Video Upload & Background Job Queue**: Drag-and-drop or upload local videos (up to 250 MB) for 9:16 conversion + Whisper transcription with live background job progress.
- 🤖 **Universal AI Title Engine**: Configure **Google Gemini**, **Local Ollama**, **OpenAI-compatible / LM Studio**, or the **Built-in Offline Engine** from a single settings flow.
- 🗑️ **Trash Recovery & Auto-Cleanup**: Deleted clips go to Trash for recovery, and expired raw recordings/exports/trash are cleaned automatically (`24h` / `7d` defaults).

---

## 📦 Prerequisites & Installation

### 1. FFmpeg
Make sure FFmpeg and FFprobe are installed and available on your system path.
- **Windows**: `winget install Gyan.FFmpeg` or download from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/)
- **Linux / Ubuntu**: `sudo apt update && sudo apt install -y ffmpeg`
- **macOS**: `brew install ffmpeg`

### 2. Python Packages
Install the required Python packages:
```bash
python -m pip install -r requirements.txt
```


---

## 🚀 Usage

### Basic Usage
```bash
# Linux / macOS / Git Bash
./watch.sh shroud

# Windows Command Prompt / PowerShell
watch.bat shroud
```

You can pass the channel name or the full Twitch URL:
```bash
./watch.sh https://twitch.tv/xqc
```

### CLI Options

| Option | Default | Description |
|---|---|---|
| `<channel>` | *(Required)* | Twitch username or channel URL |
| `--min <N>` | `5` | Minimum messages in a 10s bucket to qualify as a spike. |
| `--quality <quality>` | `best` | Streamlink stream quality (e.g. `best`, `1080p60`, `720p60`). |
| `--model <model>` | `base` | Whisper speech-to-text model (`tiny`, `base`, `small`, `medium`). |
| `--cooldown <sec>` | `30` | Cooldown period in seconds to prevent duplicate clips during prolonged hype bursts. |
| `--rec-dir <dir>` | `../Recordings/rec` | Destination directory for the full live recording. |
| `--clips-dir <dir>` | `../Recordings/clips` | Destination directory for the 9:16 clips and `.srt` subtitles. |
| `--no-whisper` | `false` | Disable Whisper subtitle generation (video clips only). |
| `--multiplier <N>` | `1.82` | Spike threshold relative to the rolling median. |

### Examples

```bash
# Quiet chat threshold adjustment
./watch.sh smallstreamer --min 5

# High-traffic streamer with 720p60 recording
./watch.sh tarik --min 20 --quality 720p60

# Lightweight Whisper model for faster transcription on CPU
./watch.sh shroud --model tiny

# Video clips only (skip Whisper transcription)
./watch.sh shroud --no-whisper
```

---

## 💡 Important Tips

- **Quiet chats need `--min 5`**: On channels with lower viewership, chat baseline may be 0-1 messages. Setting `--min 5` ensures random single chatter messages don't trigger false positives.
- **Only works while live**: Twitch does not broadcast live HLS streams or active IRC chat when a streamer is offline.
- **Streamer permissions**: Only clip streamers who permit recording and clipping of their content.

---

## 🛠️ Verification & Testing

With the runtime dependencies and FFmpeg installed, run

```bash
python -m pip install pytest httpx
python -m pytest -q
```

For the integration checks, start a disposable studio instance from a separate checkout and run `python test_api_integration.py`. Set `CLIP_MAX_TEST_URL` if using a different port. These checks create accounts and exercise cleanup and deletion operations.

### Updating the interface

Edit `static/index.html`, `static/studio.css` and `static/studio.js`. After changing utility classes or updating dependencies, regenerate and commit the files under `static/vendor`.

```bash
npm ci
npm run build
node --check static/studio.js
```

---

## 📄 License

Clip Max is licensed under the [MIT License](LICENSE).
