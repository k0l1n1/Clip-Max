#!/usr/bin/env python3
"""
Clip Max - Viral Shorts Studio Web Dashboard:
- Clean, modern Black and White monochrome theme
- Sidebar styled with Creators Hub:
  - 'Home' view with drag-and-drop link/video upload
  - 'All videos' review grid with 9:16 vertical blurred cards
  - 'Creators' section with circular avatars & delete option
  - '⊕ New creator' modal to add streamers
- Per-streamer clip folders (clips/<creator>/)
- 9:16 vertical blurred background layout matching TikTok/Shorts
- Full replay controls (↺ Replay, Loop, Play/Pause, Subtitles overlay)
"""

import argparse
import collections
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, UploadFile, File, Form, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Import core watcher components
from clip_watcher import (
    ClipProcessor,
    SpikeDetector,
    StreamRecorder,
    TwitchIRCListener,
    YouTubeChatListener,
    build_vertical_filter_complex,
    burn_clip_overlays,
    extract_youtube_video_id,
    resolve_stream_target,
    trim_clip_file,
)

app = FastAPI(title="clip-watcher Studio")

_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000").split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)

WORKSPACE_DIR = Path(__file__).resolve().parent
# Dedicated recordings directory outside the app folder (on Desktop):
RECORDINGS_BASE_DIR = (WORKSPACE_DIR.parent / "Recordings").resolve()
REC_DIR = RECORDINGS_BASE_DIR / "rec"
CLIPS_DIR = RECORDINGS_BASE_DIR / "clips"
STATIC_DIR = WORKSPACE_DIR / "static"
CREATORS_FILE = WORKSPACE_DIR / "creators.json"
SETTINGS_FILE = WORKSPACE_DIR / "settings.json"
DB_PATH = WORKSPACE_DIR / "clipmax.db"
SESSION_COOKIE_NAME = "clipmax_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days

RECORDINGS_BASE_DIR.mkdir(parents=True, exist_ok=True)
REC_DIR.mkdir(parents=True, exist_ok=True)
CLIPS_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(exist_ok=True)

_DB_LOCK = threading.RLock()


@contextmanager
def get_db():
    with _DB_LOCK:
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS creators (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                platform TEXT NOT NULL,
                handle TEXT NOT NULL,
                avatar TEXT NOT NULL,
                UNIQUE(user_id, name),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_ai_settings (
                user_id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL DEFAULT 'builtin',
                gemini_api_key TEXT NOT NULL DEFAULT '',
                gemini_model TEXT NOT NULL DEFAULT 'gemini-1.5-flash',
                local_host TEXT NOT NULL DEFAULT 'http://127.0.0.1:11434',
                local_model TEXT NOT NULL DEFAULT 'gemma2:9b',
                universal_link TEXT NOT NULL DEFAULT '',
                api_endpoint TEXT NOT NULL DEFAULT 'https://api.openai.com/v1',
                api_key TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT 'gpt-4o-mini',
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)


init_db()

_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS: dict[str, collections.deque] = {}
MAX_UPLOAD_BYTES = 250 * 1024 * 1024  # 250 MB hard cap
ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


def _check_rate_limit(bucket_key: str, max_calls: int, window_sec: int = 60):
    now = time.time()
    with _RATE_LIMIT_LOCK:
        q = _RATE_LIMIT_BUCKETS.setdefault(bucket_key, collections.deque())
        cutoff = now - window_sec
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= max_calls:
            raise HTTPException(
                status_code=429,
                detail=f"Too many requests. Please wait a moment before trying again (limit: {max_calls}/{window_sec}s).",
            )
        q.append(now)


def _sanitize_creator_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or clean.startswith((".", "_")):
        raise ValueError("Invalid creator name. Avoid '/', '\\', '..', or leading '.'/'_'.")
    if not re.fullmatch(r"[a-zA-Z0-9 _.-]{1,40}", clean):
        raise ValueError("Creator name must be 1-40 characters (letters, numbers, spaces, '.', '_', '-').")
    return clean


def _validate_ai_url(url: str) -> None:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return
    import urllib.parse
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise HTTPException(status_code=400, detail="Invalid AI endpoint URL.")
    if host in ("169.254.169.254", "metadata.google.internal", "metadata"):
        raise HTTPException(status_code=400, detail="Blocked metadata endpoint URL.")


def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    s = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 200_000).hex()
    return digest, s


def _verify_password(password: str, expected_hash: str, salt: str) -> bool:
    actual_hash, _ = _hash_password(password, salt)
    return hmac.compare_digest(actual_hash, expected_hash)


def _extract_session_token(request: Request) -> str:
    token = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if not token:
        auth_header = (request.headers.get("Authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
    return token


def get_optional_user(request: Request) -> dict | None:
    token = _extract_session_token(request)
    if not token:
        return None
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username, s.expires_at
            FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            return None
        if float(row["expires_at"]) <= now:
            conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
            return None
        return {"id": int(row["id"]), "username": str(row["username"])}


def get_current_user(request: Request) -> dict:
    user = get_optional_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required. Please sign in.")
    return user


def get_user_dirs(user_id: int) -> tuple[Path, Path]:
    user_clips = CLIPS_DIR / f"user_{user_id}"
    user_rec = REC_DIR / f"user_{user_id}"
    user_clips.mkdir(parents=True, exist_ok=True)
    user_rec.mkdir(parents=True, exist_ok=True)
    return user_clips, user_rec


def load_settings(user_id: int | None = None) -> dict:
    data = {
        "provider": "builtin",
        "gemini_api_key": "",
        "gemini_model": "gemini-1.5-flash",
        "local_host": "http://127.0.0.1:11434",
        "local_model": "gemma2:9b",
        "universal_link": "",
        "api_endpoint": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
    }
    if user_id is not None:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM user_ai_settings WHERE user_id = ?", (user_id,)).fetchone()
            if row:
                for k in data.keys():
                    if k in row.keys() and row[k] is not None:
                        data[k] = row[k]
        return data

    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                file_data = json.load(f)
                if isinstance(file_data, dict):
                    data.update(file_data)
        except Exception as e:
            print(f"[Settings] Read error: {e}")
    return data


def save_settings(new_data: dict, user_id: int | None = None) -> dict:
    current = load_settings(user_id)
    current.update(new_data)
    if user_id is not None:
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO user_ai_settings (
                    user_id, provider, gemini_api_key, gemini_model,
                    local_host, local_model, universal_link, api_endpoint, api_key, model
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    provider = excluded.provider,
                    gemini_api_key = excluded.gemini_api_key,
                    gemini_model = excluded.gemini_model,
                    local_host = excluded.local_host,
                    local_model = excluded.local_model,
                    universal_link = excluded.universal_link,
                    api_endpoint = excluded.api_endpoint,
                    api_key = excluded.api_key,
                    model = excluded.model
                """,
                (
                    user_id,
                    current.get("provider", "builtin"),
                    current.get("gemini_api_key", ""),
                    current.get("gemini_model", "gemini-1.5-flash"),
                    current.get("local_host", "http://127.0.0.1:11434"),
                    current.get("local_model", "gemma2:9b"),
                    current.get("universal_link", ""),
                    current.get("api_endpoint", "https://api.openai.com/v1"),
                    current.get("api_key", ""),
                    current.get("model", "gpt-4o-mini"),
                ),
            )
        return current

    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2)
    except Exception as e:
        print(f"[Settings] Write error: {e}")
    return current


def _mask_secret(value: str) -> str:
    """Mask an API key or secret so raw credentials are never returned to the browser."""
    val = (value or "").strip()
    if not val:
        return ""
    if len(val) > 8:
        return val[:4] + "••••••••" + val[-4:]
    return "••••••••"


def _mask_universal_link(link: str, known_secrets: list[str] | None = None) -> str:
    """Return a display-safe version of a link or key with any embedded secret masked."""
    raw = (link or "").strip()
    if not raw:
        return ""
    masked = raw
    for sec in (known_secrets or []):
        s = (sec or "").strip()
        if s and s != "lm-studio" and s in masked:
            masked = masked.replace(s, _mask_secret(s))
    if masked.startswith(("AIza", "sk-")) or (not masked.startswith(("http://", "https://")) and len(masked) > 16 and "••••••••" not in masked):
        return _mask_secret(masked)
    if "key=" in masked:
        masked = re.sub(r"([?&]key=)([^&]+)", lambda m: m.group(1) + _mask_secret(m.group(2)), masked)
    return masked


def _sanitize_detection(det: dict) -> dict:
    """Strip raw secret values from detection payloads before sending to the browser."""
    clean = dict(det)
    raw_api_key = (clean.pop("api_key", "") or "").strip()
    is_real_secret = bool(raw_api_key and raw_api_key != "lm-studio")
    clean["has_api_key"] = is_real_secret
    clean["masked_api_key"] = _mask_secret(raw_api_key) if is_real_secret else ""
    if clean.get("endpoint"):
        clean["endpoint"] = _mask_universal_link(clean["endpoint"], [raw_api_key])
    return clean


def _sanitize_settings(settings: dict) -> dict:
    """Return a copy of settings with all saved API keys masked."""
    clean = dict(settings)
    raw_gemini = (clean.get("gemini_api_key") or "").strip()
    raw_api = (clean.get("api_key") or "").strip()
    secrets = [s for s in [raw_gemini, raw_api] if s and s != "lm-studio"]
    if raw_gemini:
        clean["gemini_api_key"] = _mask_secret(raw_gemini)
    if raw_api and raw_api != "lm-studio":
        clean["api_key"] = _mask_secret(raw_api)
    if clean.get("universal_link"):
        clean["universal_link"] = _mask_universal_link(clean["universal_link"], secrets)
    return clean


def test_gemini_key(api_key: str, model_name: str = "gemini-1.5-flash") -> tuple[bool, str]:
    if not api_key:
        return False, "API key cannot be empty."
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": "Respond with OK."}]}],
        "generationConfig": {"maxOutputTokens": 10}
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status == 200:
                return True, f"Connected to Google Gemini ({model_name}) successfully!"
            return False, f"Unexpected response status: {resp.status}"
    except urllib.error.HTTPError as he:
        try:
            err_body = json.loads(he.read().decode("utf-8"))
            err_msg = err_body.get("error", {}).get("message", str(he))
            return False, f"Gemini error: {err_msg}"
        except Exception:
            return False, f"HTTP Error {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Connection failed: {str(e)}"


def get_ollama_models(host: str = "http://127.0.0.1:11434") -> list[str]:
    try:
        url = f"{host.rstrip('/')}/api/tags"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return [m["name"] for m in data.get("models", [])]
    except Exception:
        return []


def test_ollama_model(model_name: str = "gemma2:9b", host: str = "http://127.0.0.1:11434") -> tuple[bool, str]:
    try:
        url = f"{host.rstrip('/')}/api/tags"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=6) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                models = [m["name"] for m in data.get("models", [])]
                clean_target = model_name.split(":")[0] if ":" in model_name else model_name
                matched = [m for m in models if model_name in m or clean_target in m]
                if matched:
                    return True, f"Connected to local Ollama! Model '{matched[0]}' verified and ready."
                elif models:
                    return True, f"Connected to local Ollama! Found models: {', '.join(models)}."
                return True, f"Connected to local Ollama at {host}."
            return False, f"Ollama returned HTTP {resp.status}"
    except urllib.error.URLError as e:
        return False, f"Could not connect to Ollama at {host}. Is Ollama running? ({e.reason})"
    except Exception as e:
        return False, f"Local model error: {str(e)}"


def test_openai_compat(endpoint: str, api_key: str = "", model: str = "gpt-4o-mini") -> tuple[bool, str]:
    try:
        url = f"{endpoint.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key and api_key != "lm-studio":
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model or "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Respond with OK."}],
            "max_tokens": 8
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                ans = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                return True, f"Connected to OpenAI-compatible endpoint ({model or 'default'})! Response: {ans[:30]}"
            return False, f"Endpoint returned HTTP {resp.status}"
    except urllib.error.HTTPError as he:
        try:
            err = json.loads(he.read().decode("utf-8"))
            msg = err.get("error", {}).get("message", str(he))
            return False, f"API error: {msg}"
        except Exception:
            return False, f"HTTP Error {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Connection failed: {str(e)}"


def parse_and_detect_ai_link(api_link: str) -> dict:
    """
    Intelligently analyzes any input string (API key, local host URL, cloud endpoint)
    and identifies the provider, host/endpoint, API key, and suggested model.
    Accepts:
      - Google Gemini: 'AIzaSy...', full Google API URL, 'gemini-1.5-flash'
      - Local Ollama: 'http://localhost:11434', 'http://127.0.0.1:11434', 'ollama'
      - LM Studio: 'http://localhost:1234', 'http://127.0.0.1:1234/v1', 'lmstudio'
      - OpenAI / OpenRouter / Groq: 'sk-...', 'https://openrouter.ai/api/v1', 'https://api.groq.com/openai/v1', 'https://api.openai.com/v1'
      - Built-in / Offline: '', 'builtin', 'offline'
    """
    raw = (api_link or "").strip()
    if not raw or raw.lower() in ("builtin", "offline", "none", "local_heuristic"):
        return {
            "provider": "builtin",
            "type_label": "Built-in Offline Engine",
            "type_badge": "Offline",
            "color": "neutral",
            "endpoint": "",
            "api_key": "",
            "model": "rule-based",
            "description": "Zero network, instant local heuristic viral title engine."
        }

    # Gemini check: starts with AIza or contains googleapis.com or gemini keyword
    if raw.startswith("AIza") or "generativelanguage.googleapis.com" in raw.lower() or ("gemini" in raw.lower() and not raw.startswith("http")):
        key = raw
        if "key=" in raw:
            try:
                import urllib.parse
                parsed = urllib.parse.urlparse(raw)
                qs = urllib.parse.parse_qs(parsed.query)
                if "key" in qs:
                    key = qs["key"][0]
            except Exception:
                pass
        return {
            "provider": "gemini",
            "type_label": "Google Gemini Cloud",
            "type_badge": "Gemini API",
            "color": "indigo",
            "endpoint": "https://generativelanguage.googleapis.com",
            "api_key": key,
            "model": "gemini-1.5-flash",
            "description": "Google Generative Language API for viral titles."
        }

    # Ollama check: contains :11434 or ollama
    if ":11434" in raw or "ollama" in raw.lower():
        host = raw
        if not host.startswith("http://") and not host.startswith("https://"):
            host = f"http://{host}"
        for suffix in ["/api/generate", "/api/tags", "/api", "/v1"]:
            if host.endswith(suffix):
                host = host[:-len(suffix)]
        host = host.rstrip("/")
        models = get_ollama_models(host)
        model = models[0] if models else "gemma2:9b"
        return {
            "provider": "ollama",
            "type_label": "Local Ollama LLM",
            "type_badge": "Local Ollama",
            "color": "emerald",
            "endpoint": host,
            "api_key": "",
            "model": model,
            "models": models,
            "description": f"Local offline Ollama instance at {host} (Found {len(models)} model(s))."
        }

    # LM Studio check: :1234 or lmstudio
    if ":1234" in raw or "lmstudio" in raw.lower():
        endpoint = raw
        if not endpoint.startswith("http://") and not endpoint.startswith("https://"):
            endpoint = f"http://{endpoint}"
        if not endpoint.endswith("/v1"):
            endpoint = endpoint.rstrip("/") + "/v1"
        return {
            "provider": "openai_compat",
            "type_label": "LM Studio (Local)",
            "type_badge": "LM Studio",
            "color": "violet",
            "endpoint": endpoint,
            "api_key": "lm-studio",
            "model": "local-model",
            "description": f"Local LM Studio OpenAI-compatible endpoint at {endpoint}."
        }

    # OpenAI / OpenRouter / Groq / OpenAI-compatible check: starts with sk- or domain keywords
    if raw.startswith("sk-") or any(dom in raw.lower() for dom in ["openai.com", "openrouter.ai", "groq.com", "/v1"]):
        endpoint = "https://api.openai.com/v1"
        api_key = ""
        model = "gpt-4o-mini"
        if raw.startswith("sk-"):
            api_key = raw
            if "openrouter" in raw.lower():
                endpoint = "https://openrouter.ai/api/v1"
                model = "meta-llama/llama-3.3-70b-instruct"
        elif raw.startswith("http"):
            endpoint = raw.rstrip("/")
            if "groq.com" in raw.lower():
                model = "llama-3.3-70b-versatile"
            elif "openrouter.ai" in raw.lower():
                model = "meta-llama/llama-3.3-70b-instruct"
        return {
            "provider": "openai_compat",
            "type_label": "OpenAI / OpenRouter / Groq",
            "type_badge": "OpenAI API",
            "color": "sky",
            "endpoint": endpoint,
            "api_key": api_key,
            "model": model,
            "description": f"OpenAI-compatible chat completions endpoint ({endpoint})."
        }

    # Generic HTTP/HTTPS URL
    if raw.startswith("http://") or raw.startswith("https://"):
        return {
            "provider": "openai_compat",
            "type_label": "Custom AI API Endpoint",
            "type_badge": "Custom Endpoint",
            "color": "amber",
            "endpoint": raw.rstrip("/"),
            "api_key": "",
            "model": "default",
            "description": f"Custom AI HTTP endpoint at {raw}."
        }

    # Default fallback: Treat unrecognized string as an API Key
    return {
        "provider": "gemini",
        "type_label": "Google Gemini (Key)",
        "type_badge": "API Key",
        "color": "indigo",
        "endpoint": "https://generativelanguage.googleapis.com",
        "api_key": raw,
        "model": "gemini-1.5-flash",
        "description": "API Key detected for viral title generation."
    }


def call_gemini_title_generator(dialogue: str, creator_name: str, user_id: int | None = None) -> str | None:
    settings = load_settings(user_id)
    api_key = settings.get("gemini_api_key", "").strip()
    if not api_key or not dialogue:
        return None
    model_name = settings.get("gemini_model", "gemini-1.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    prompt = (
        f"You are a viral YouTube Shorts and TikTok headline editor for live stream clips.\n"
        f"Creator: {creator_name}\n"
        f"Clip Dialogue Transcript:\n\"\"\"{dialogue[:1500]}\"\"\"\n\n"
        f"Task: Write ONE high-CTR, punchy clickbait headline in ALL CAPS for this vertical short video.\n"
        f"Rules:\n"
        f"- Exactly 3 to 7 words.\n"
        f"- ALL CAPS ONLY.\n"
        f"- Dramatic, funny, or shocking hook.\n"
        f"- No punctuation, no quotes, no hashtags, no emojis.\n"
        f"- Return ONLY the headline."
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 30
        }
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates", [])
            if candidates:
                text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                clean = text.replace('"', '').replace("'", "").replace("\n", " ").strip().upper()
                for pfx in ["HEADLINE:", "TITLE:", "SHORT TITLE:"]:
                    if clean.startswith(pfx):
                        clean = clean[len(pfx):].strip()
                if clean:
                    print(f"[Gemini AI] Generated viral headline: '{clean}'")
                    return clean
    except Exception as e:
        print(f"[Gemini AI] Headline gen error: {e}")
    return None


def call_ollama_title_generator(dialogue: str, creator_name: str, user_id: int | None = None) -> str | None:
    settings = load_settings(user_id)
    model_name = settings.get("local_model", "gemma2:9b").strip()
    host = settings.get("local_host", "http://127.0.0.1:11434").strip()
    if not dialogue:
        return None
    prompt = (
        f"You are a viral YouTube Shorts and TikTok headline editor for live stream clips.\n"
        f"Creator: {creator_name}\n"
        f"Clip Dialogue Transcript:\n\"\"\"{dialogue[:1500]}\"\"\"\n\n"
        f"Task: Write ONE high-CTR, punchy clickbait headline in ALL CAPS for this vertical short video.\n"
        f"Rules:\n"
        f"- Exactly 3 to 7 words.\n"
        f"- ALL CAPS ONLY.\n"
        f"- Dramatic, funny, or shocking hook.\n"
        f"- No punctuation, no quotes, no hashtags, no emojis.\n"
        f"- Return ONLY the headline."
    )
    payload = {
        "model": model_name,
        "prompt": prompt,
        "stream": False
    }
    try:
        url = f"{host.rstrip('/')}/api/generate"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw = data.get("response", "").strip()
            clean = raw.replace('"', '').replace("'", "").replace("\n", " ").strip().upper()
            for pfx in ["HEADLINE:", "TITLE:", "SHORT TITLE:"]:
                if clean.startswith(pfx):
                    clean = clean[len(pfx):].strip()
            if clean:
                print(f"[Local Ollama: {model_name}] Generated headline: '{clean}'")
                return clean
    except Exception as e:
        print(f"[Local Ollama] Headline gen error: {e}")
    return None


def call_openai_compat_title_generator(dialogue: str, creator_name: str, user_id: int | None = None) -> str | None:
    settings = load_settings(user_id)
    endpoint = settings.get("api_endpoint", "https://api.openai.com/v1").strip()
    api_key = settings.get("api_key", "").strip()
    model = settings.get("model", "gpt-4o-mini").strip()
    if not dialogue or not endpoint:
        return None
    url = f"{endpoint.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key and api_key != "lm-studio":
        headers["Authorization"] = f"Bearer {api_key}"
    prompt = (
        f"You are a viral YouTube Shorts and TikTok headline editor for live stream clips.\n"
        f"Creator: {creator_name}\n"
        f"Clip Dialogue Transcript:\n\"\"\"{dialogue[:1500]}\"\"\"\n\n"
        f"Task: Write ONE high-CTR, punchy clickbait headline in ALL CAPS for this vertical short video.\n"
        f"Rules:\n"
        f"- Exactly 3 to 7 words.\n"
        f"- ALL CAPS ONLY.\n"
        f"- Dramatic, funny, or shocking hook.\n"
        f"- No punctuation, no quotes, no hashtags, no emojis.\n"
        f"- Return ONLY the headline."
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You write short viral all-caps YouTube short headlines."},
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.7,
        "max_tokens": 30
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            clean = raw.replace('"', '').replace("'", "").replace("\n", " ").strip().upper()
            for pfx in ["HEADLINE:", "TITLE:", "SHORT TITLE:"]:
                if clean.startswith(pfx):
                    clean = clean[len(pfx):].strip()
            if clean:
                print(f"[OpenAI-Compat: {model}] Generated headline: '{clean}'")
                return clean
    except Exception as e:
        print(f"[OpenAI-Compat] Headline error: {e}")
    return None


def call_ai_title_generator(dialogue: str, creator_name: str, user_id: int | None = None) -> str | None:
    settings = load_settings(user_id)
    provider = settings.get("provider", "gemini" if settings.get("gemini_api_key") else "ollama")

    if provider == "builtin":
        return None

    if provider == "ollama":
        res = call_ollama_title_generator(dialogue, creator_name, user_id=user_id)
        if res:
            return res
        if settings.get("gemini_api_key"):
            return call_gemini_title_generator(dialogue, creator_name, user_id=user_id)
    elif provider == "openai_compat":
        res = call_openai_compat_title_generator(dialogue, creator_name, user_id=user_id)
        if res:
            return res
        return call_ollama_title_generator(dialogue, creator_name, user_id=user_id)
    else:
        # Default or Gemini
        res = call_gemini_title_generator(dialogue, creator_name, user_id=user_id)
        if res:
            return res
        # Fall back to local Ollama if gemini failed or has no key
        return call_ollama_title_generator(dialogue, creator_name, user_id=user_id)

    return None


# Migrate any clips or recordings found inside the app folder to the outside directory
try:
    legacy_clips = WORKSPACE_DIR / "clips"
    if legacy_clips.exists():
        for item in legacy_clips.iterdir():
            if item.is_dir():
                dest_dir = CLIPS_DIR / item.name
                dest_dir.mkdir(parents=True, exist_ok=True)
                for f in item.iterdir():
                    if f.is_file() and not (dest_dir / f.name).exists():
                        shutil.move(str(f), str(dest_dir / f.name))
            elif item.is_file() and item.name != ".gitkeep":
                dest_file = CLIPS_DIR / item.name
                if not dest_file.exists():
                    shutil.move(str(item), str(dest_file))
    legacy_rec = WORKSPACE_DIR / "rec"
    if legacy_rec.exists():
        for f in legacy_rec.iterdir():
            if f.is_file() and f.name != ".gitkeep":
                dest_file = REC_DIR / f.name
                if not dest_file.exists():
                    shutil.move(str(f), str(dest_file))
except Exception as _e:
    print(f"[Storage Migration] Warning: {_e}")

# Static assets (default avatars/icons) remain public; user clips and recordings require authentication.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _serve_protected_media(base_dir: Path, owner_id: int, file_path: str, current_user: dict):
    if int(current_user["id"]) != int(owner_id):
        raise HTTPException(status_code=403, detail="Access denied: you do not own this file.")
    user_root = (base_dir / f"user_{owner_id}").resolve()
    target = (user_root / file_path).resolve()
    if not str(target).startswith(str(user_root) + os.sep) and target != user_root:
        raise HTTPException(status_code=403, detail="Invalid file path.")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Media file not found.")
    return FileResponse(path=str(target))


@app.get("/clips/user_{owner_id}/{file_path:path}")
def serve_user_clip(owner_id: int, file_path: str, user: dict = Depends(get_current_user)):
    return _serve_protected_media(CLIPS_DIR, owner_id, file_path, user)


@app.get("/rec/user_{owner_id}/{file_path:path}")
def serve_user_recording(owner_id: int, file_path: str, user: dict = Depends(get_current_user)):
    return _serve_protected_media(REC_DIR, owner_id, file_path, user)


def generate_eye_catching_title(c_name: str, mp4_stem: str, srt_file: Path | None = None, user_id: int | None = None, allow_ai: bool = False) -> str:
    """
    Generates high-converting, eye-catching, audience-attracting viral short titles
    tailored specifically to the clip's transcript, context, creator, and key moments.
    """
    # 1. Check if an explicit custom title was saved (.title file)
    if srt_file:
        title_file = srt_file.with_suffix(".title")
        if title_file.exists():
            try:
                custom_t = title_file.read_text(encoding="utf-8").strip()
                if custom_t:
                    return custom_t.upper()
            except Exception:
                pass

    stem_lower = mp4_stem.lower()

    # 2. Known curated titles for recognizable video slugs
    if "best_friend" in stem_lower or "fight_for_money" in stem_lower or "money" in stem_lower:
        return "BEST FRIENDS FIGHT FOR MONEY"
    if "dont_call" in stem_lower or "your_mom" in stem_lower:
        return "DON'T CALL YOUR MOM"
    if "run_from" in stem_lower or "fog" in stem_lower:
        return "RUN FROM THE FOG"
    if "nolan" in stem_lower or "high_stake" in stem_lower or "duel" in stem_lower:
        return "NOLAN'S HIGH STAKES DUEL"
    if "revenge" in stem_lower:
        return "REVENGE FOR HIS MOM"
    if "cheat_code" in stem_lower:
        return "THE ULTIMATE CHEAT CODE"
    if "hunger_game" in stem_lower:
        return "$250,000 HUNGER GAMES IN REAL LIFE"

    # 3. Read dialogue from SRT to extract peak moments & semantic hooks
    dialogue = ""
    spoken_sentences = []
    if srt_file and srt_file.exists():
        try:
            with open(srt_file, "r", encoding="utf-8", errors="ignore") as sf:
                for line in sf:
                    s_line = line.strip()
                    if s_line and not s_line.isdigit() and "-->" not in s_line:
                        spoken_sentences.append(s_line)
            dialogue = " ".join(spoken_sentences).strip()
        except Exception:
            pass

    # 4. Try AI Title Generation only when explicitly allowed (never inside /api/status polling)
    if allow_ai and dialogue and srt_file:
        ai_title = call_ai_title_generator(dialogue, c_name, user_id=user_id)
        if ai_title:
            try:
                title_file = srt_file.with_suffix(".title")
                title_file.write_text(ai_title, encoding="utf-8")
            except Exception:
                pass
            return ai_title

    # 5. Semantic Dialogue-Driven Viral Hooks
    if dialogue:
        if any(w in dialogue for w in ["fight", "money", "dollar", "cash", "bet", "sword", "weapon", "best friend"]):
            return "BEST FRIENDS FIGHT FOR MONEY"
        if any(w in dialogue for w in ["autofocus", "camera", "lens", "blurry", "focus"]):
            return "THE WORST CAMERA FAIL OF ALL TIME!"
        if any(w in dialogue for w in ["tomorrow", "come out", "release date", "time zone"]):
            return "DOES IT REALLY COME OUT TOMORROW?!"
        if any(w in dialogue for w in ["shower", "take a shot", "step away", "brb"]):
            return "HE SUDDENLY STEPPED AWAY FROM STREAM?!"
        if any(w in dialogue for w in ["cheat", "glitch", "secret", "hack", "hidden", "code"]):
            return "THE UNTOLD SECRET REVEALED!"
        if any(w in dialogue for w in ["rage", "angry", "scream", "broke", "controller", "smash"]):
            return "HE COMPLETELY LOST HIS MIND!"
        if any(w in dialogue for w in ["clutch", "1v1", "1v5", "headshot", "kill streak", "lobby"]):
            return "THE GREATEST 1V1 CLUTCH IN HISTORY!"
        if any(w in dialogue for w in ["survive", "escape", "trap", "death", "died", "fall"]):
            return "HOW DID HE ACTUALLY SURVIVE THIS?!"
        if any(w in dialogue for w in ["omg", "oh my god", "no way", "impossible", "insane", "crazy", "what did"]):
            return "DID HE ACTUALLY JUST SAY THAT?!"

    # 5. Creator Specific High-CTR Rotation
    hash_val = sum(ord(ch) for ch in mp4_stem)
    c_lower = c_name.lower()
    if "speed" in c_lower:
        hooks = [
            "SPEED'S CRAZIEST STREAM MOMENT",
            "HE BROKE HIS SETUP LIVE!",
            "THE COPS ACTUALLY SHOWED UP?!",
            "SPEED COULD NOT BELIEVE THIS!",
            "THE MOMENT SPEED COMPLETELY LOST IT"
        ]
        return hooks[hash_val % len(hooks)]
    elif "kai" in c_lower:
        hooks = [
            "KAI CENAT'S WILDEST MOMENT",
            "EVERYONE WAS IN TOTAL SHOCK!",
            "THIS GOT OUT OF HAND FAST!",
            "HE COULD NOT STOP LAUGHING!",
            "THE STREAM WAS NOT READY FOR THIS"
        ]
        return hooks[hash_val % len(hooks)]
    elif "jynxzi" in c_lower:
        hooks = [
            "THE GREATEST 1V5 CLUTCH IN HISTORY",
            "HE BROKE HIS CONTROLLER LIVE!",
            "THE ROUND OF A LIFETIME",
            "HOW DID HE PULL THIS OFF?!",
            "JYNXZI HITS AN IMPOSSIBLE CLUTCH"
        ]
        return hooks[hash_val % len(hooks)]
    elif "mrbeast" in c_lower:
        hooks = [
            "BEST FRIENDS FIGHT FOR MONEY",
            "DON'T CALL YOUR MOM",
            "RUN FROM THE FOG",
            "NOLAN'S HIGH STAKES DUEL",
            "REVENGE FOR HIS MOM",
            "THE ULTIMATE CHEAT CODE"
        ]
        return hooks[hash_val % len(hooks)]
    elif "typical" in c_lower:
        hooks = [
            "DOES IT REALLY COME OUT TOMORROW?!",
            "THE WORST CAMERA FAIL OF ALL TIME!",
            "HOW DID HE SURVIVE THIS?!",
            "THE GREATEST FORTNITE VICTORY EVER",
            "HE SUDDENLY STEPPED AWAY FROM STREAM?!"
        ]
        return hooks[hash_val % len(hooks)]

    # 6. Fallback based on clean stem
    clean = re.sub(r"_\d{8}_\d{6}.*", "", mp4_stem)
    clean = re.sub(r"_\d+s$", "", clean)
    clean = re.sub(r"clip_\d+.*", "", clean)
    clean = clean.replace(f"{c_name}_", "").replace("_", " ").strip().upper()
    return clean or "BEST FRIENDS FIGHT FOR MONEY"


THUMBS_DIR = STATIC_DIR / "thumbs"
THUMBS_DIR.mkdir(parents=True, exist_ok=True)
STREAM_INFO_CACHE = {}


def get_stream_reference_info(creator_name: str, platform: str = "twitch") -> tuple[str, str]:
    """
    Returns (stream_title, stream_category) for the stream being recorded.
    """
    c_lower = creator_name.lower()
    if c_lower in STREAM_INFO_CACHE:
        return STREAM_INFO_CACHE[c_lower]

    title = None
    category = "Live Stream"

    if platform == "twitch" or ("youtube" not in c_lower and "mrbeast" not in c_lower):
        try:
            url = f"https://decapi.me/twitch/title/{creator_name}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            t = urllib.request.urlopen(req, timeout=2.5).read().decode().strip()
            if t and "not found" not in t.lower() and "error" not in t.lower():
                title = t
            url_g = f"https://decapi.me/twitch/game/{creator_name}"
            req_g = urllib.request.Request(url_g, headers={"User-Agent": "Mozilla/5.0"})
            g = urllib.request.urlopen(req_g, timeout=2.5).read().decode().strip()
            if g and "not found" not in g.lower():
                category = g
        except Exception:
            pass

    if not title:
        if "mrbeast" in c_lower:
            title = "$250,000 Hunger Games In Real Life"
            category = "YouTube"
        elif "typical" in c_lower:
            title = "GTA 6 Marathon (Early Access Coverage)"
            category = "Grand Theft Auto VI"
        elif "speed" in c_lower:
            title = "Speed Live in Brazil (Special Event Stream)"
            category = "IRL Stream"
        elif "kai" in c_lower:
            title = "Playing GTA 6 For The First Time With Guests"
            category = "Just Chatting"
        elif "jynxzi" in c_lower:
            title = "Grinding Legends Division Top 100 Push"
            category = "Rainbow Six Siege"
        else:
            title = f"{creator_name} Live Stream Recording"
            category = "Live Broadcast"

    STREAM_INFO_CACHE[c_lower] = (title, category)
    return title, category


def get_session_thumbnail(creator_name: str, user_id: int | None = None, clips_dir: Path | None = None, rec_dir: Path | None = None) -> str:
    """
    Extracts an actual 16:9 thumbnail frame from the recording or clip of the stream.
    """
    c_root = clips_dir or CLIPS_DIR
    r_root = rec_dir or REC_DIR
    if user_id is not None:
        thumbs_root = c_root / "_thumbs"
        thumbs_root.mkdir(parents=True, exist_ok=True)
        out_thumb = thumbs_root / f"{creator_name.lower()}_session.jpg"
        thumb_url = f"/clips/user_{user_id}/_thumbs/{out_thumb.name}"
    else:
        out_thumb = THUMBS_DIR / f"{creator_name.lower()}_session.jpg"
        thumb_url = f"/static/thumbs/{out_thumb.name}"

    if out_thumb.exists() and out_thumb.stat().st_size > 1000:
        return thumb_url

    # Try rec file first
    rec_files = sorted(list(r_root.glob(f"{creator_name}_*.mp4")), key=lambda f: f.stat().st_size, reverse=True)
    video_source = None
    if rec_files and rec_files[0].stat().st_size > 100000:
        video_source = rec_files[0]
    else:
        # Fallback to clip
        c_clips = list((c_root / creator_name).glob("*.mp4"))
        if c_clips:
            video_source = c_clips[0]

    if video_source and video_source.exists():
        try:
            cmd = ["ffmpeg", "-y", "-ss", "00:00:04", "-i", str(video_source), "-vframes", "1", "-q:v", "2", str(out_thumb)]
            subprocess.run(cmd, capture_output=True, timeout=10)
            if out_thumb.exists():
                return thumb_url
        except Exception:
            pass

    return f"/static/avatars/{creator_name.lower()}.png"


def get_session_duration(creator_name: str, clips_dir: Path | None = None, rec_dir: Path | None = None) -> str:
    """
    Gets the actual duration of the stream recording using ffprobe.
    """
    c_root = clips_dir or CLIPS_DIR
    r_root = rec_dir or REC_DIR
    rec_files = sorted(list(r_root.glob(f"{creator_name}_*.mp4")), key=lambda f: f.stat().st_size, reverse=True)
    if rec_files and rec_files[0].stat().st_size > 100000:
        target = rec_files[0]
        try:
            cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(target)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            data = json.loads(res.stdout)
            dur = float(data["format"]["duration"])
            mins = int(dur // 60)
            secs = int(dur % 60)
            return f"{mins:02d}:{secs:02d} long"
        except Exception:
            pass

    c_clips = list((c_root / creator_name).glob("*.mp4"))
    total_sec = max(30, len(c_clips) * 30)
    return f"{total_sec // 60:02d}:{total_sec % 60:02d} long"


class CreatorSession:
    """Manages recording, chat monitoring, spike detection and clipping for an individual creator."""

    def __init__(self, name: str, info: dict, manager: "WatcherManager"):
        self.name = name
        self.info = info
        self.manager = manager
        self.platform = info.get("platform", "twitch")
        self.handle = info.get("handle", name)
        self.stream_url = ""
        self.youtube_video_id = None
        self.is_running = False
        self.is_monitoring_chat = False
        self.recorder = None
        self.chat_listener = None
        self.detector = None
        self.clip_processor = None
        self.bucket_history = collections.deque(maxlen=30)
        self.current_live_count = 0
        self.last_bucket_time = time.time()
        self.min_messages = 5
        self.quality = "720p60,best"
        self.whisper_model = "tiny"
        self.layout = "blur"
        self.cooldown = 30
        self.started_at = None

        # Custom Range Recording (Point A -> Point B)
        self.custom_rec_active = False
        self.custom_rec_start_stream_time = 0.0
        self.custom_rec_start_wall_time = 0.0

        self._seed_buckets()

    def _seed_buckets(self):
        self.bucket_history.clear()
        now = datetime.datetime.now()
        for i in range(18):
            t_bucket = now - datetime.timedelta(seconds=(18 - i) * 10)
            self.bucket_history.append({
                "time": t_bucket.strftime("%H:%M:%S"),
                "stream_time": i * 10,
                "count": 0,
                "median": 0.0,
                "threshold": float(self.min_messages),
                "is_spike": False,
            })

    def ensure_chat_listener(self):
        if self.chat_listener and getattr(self.chat_listener, "running", False):
            return

        target_info = resolve_stream_target(self.handle or self.name)
        self.platform = target_info["platform"]
        self.stream_url = target_info["stream_url"]

        if not self.detector:
            self.detector = SpikeDetector(
                min_messages=self.min_messages,
                bucket_seconds=10,
                window_minutes=3,
                cooldown_seconds=self.cooldown,
                multiplier=1.82,
            )

        if self.platform == "youtube":
            yt_id = target_info.get("youtube_video_id")
            if yt_id:
                self.youtube_video_id = yt_id
                self.chat_listener = YouTubeChatListener(video_id=yt_id)
                self.chat_listener.start()
                self.is_monitoring_chat = True
                self.manager.add_log(f"[YouTube Chat] Connected to live chat ({yt_id}) for {self.name}.")
            else:
                self.manager.add_log(f"Selected {self.name}. YouTube live ID will resolve when video stream connects.")
        else:
            channel = target_info.get("channel", self.name)
            self.chat_listener = TwitchIRCListener(channel=channel)
            self.chat_listener.start()
            self.is_monitoring_chat = True
            self.manager.add_log(f"[Twitch IRC] Connected to #{channel} chat for {self.name}.")

    def start(self, min_messages: int = 5, quality: str = "720p60,best", whisper_model: str = "tiny", layout: str = "blur") -> tuple[bool, str]:
        if self.is_running and self.recorder and self.recorder.is_alive():
            return True, f"Recording already running for {self.name}"

        self.ensure_chat_listener()
        self.min_messages = min_messages
        self.quality = quality
        self.whisper_model = whisper_model
        self.layout = (layout or "blur").strip().lower()

        target_info = resolve_stream_target(self.handle or self.name)
        self.manager.add_log(f"▶️ Starting stream recording for {self.platform.upper()}: {self.stream_url} ({self.name})...")

        self.recorder = StreamRecorder(target_info=target_info, quality=self.quality, rec_dir=self.manager.rec_dir)
        started = self.recorder.start()
        if not started:
            self.is_running = False
            self.manager.add_log(f"Notice: Video stream appears offline for {self.name}, but chat velocity is active.")
            return True, f"Chat velocity active for {self.name} (stream offline)."

        self.clip_processor = ClipProcessor(
            rec_path=self.recorder.rec_path,
            streamer_name=self.name,
            clips_dir=self.manager.clips_dir,
            whisper_model=self.whisper_model,
            enable_whisper=True,
            on_log=self.manager.add_log,
            layout=self.layout,
        )
        self.is_running = True
        self.started_at = time.time()
        return True, f"Started recording stream & tracking chat for {self.name}"

    def stop(self) -> tuple[bool, str]:
        if not self.is_running:
            return False, f"Stream recording is not currently running for {self.name}."

        self.is_running = False
        self.manager.add_log(f"⏹️ Stopping stream recorder for {self.name}...")
        if self.recorder:
            self.recorder.stop()
        if self.clip_processor:
            self.clip_processor.stop()
        self.manager.add_log(f"Stream recorder stopped for {self.name}. Chat velocity remains active.")
        return True, f"Stream recorder stopped for {self.name}."

    def manual_clip(self) -> tuple[bool, str]:
        if not self.is_running or not self.recorder or not self.recorder.is_alive():
            return False, f"Stream recording is not active for {self.name}. Click '▶ Start Recording' first."

        stream_time = self.recorder.get_elapsed_stream_time()
        if stream_time < 3:
            return False, "Stream has just connected. Please allow ~5 seconds for the video buffer."

        spike_center = max(0.0, stream_time - 5.0)
        self.manager.add_log(f"[Manual Clip] Triggered for {self.name} at {stream_time:.1f}s. Cutting 30s 9:16 vertical video...")
        self.clip_processor.schedule_clip(spike_center, trigger_wall_time=time.time())
        return True, f"Manual clip scheduled for {self.name}! 9:16 vertical render will be ready in ~12s."

    def get_elapsed(self) -> float:
        if self.recorder and self.is_running and self.recorder.is_alive():
            return self.recorder.get_elapsed_stream_time()
        return 0.0

    def get_custom_rec_elapsed(self) -> int:
        if self.custom_rec_active and self.custom_rec_start_wall_time > 0:
            return int(time.time() - self.custom_rec_start_wall_time)
        return 0

    def start_custom_record(self) -> tuple[bool, str]:
        if self.custom_rec_active:
            return True, f"Custom recording already active for {self.name}."

        # If primary stream recording isn't running yet, start it in the background
        if not (self.is_running and self.recorder and self.recorder.is_alive()):
            started, msg = self.start(min_messages=self.min_messages, quality=self.quality, whisper_model=self.whisper_model)
            if not started:
                return False, f"Could not connect stream for {self.name}: {msg}"

        self.custom_rec_active = True
        self.custom_rec_start_stream_time = self.get_elapsed()
        self.custom_rec_start_wall_time = time.time()
        self.manager.add_log(f"[{self.name}] Custom recording started at {self.custom_rec_start_stream_time:.1f}s.")
        return True, f"Custom recording started for {self.name} (Point A marked)."

    def stop_custom_record(self) -> tuple[bool, str]:
        if not self.custom_rec_active:
            return False, f"No active custom recording for {self.name}."

        self.custom_rec_active = False
        start_t = self.custom_rec_start_stream_time
        end_t = self.get_elapsed()
        dur = max(3.0, end_t - start_t)
        now_wall = time.time()

        self.manager.add_log(f"⏹️ [{self.name}] Custom Video Recording STOPPED (Point B marked, duration: {dur:.1f}s). Video is saving in background...")

        submit_media_job(
            self.manager.user_id,
            f"Segment: {self.name} ({int(dur)}s)",
            lambda cb: self._process_custom_recording(start_t, end_t, dur, now_wall, progress_cb=cb),
        )

        return True, f"Custom video segment ({int(dur)}s) queued! Processing and subtitles are generating in background."

    def _process_custom_recording(self, start_t: float, end_t: float, duration: float, wall_t: float, progress_cb=None):
        if progress_cb:
            progress_cb(20, "Waiting for stream buffer...")
        time.sleep(4.0)

        if not self.recorder or not self.recorder.rec_path or not self.recorder.rec_path.exists():
            self.manager.add_log(f"[Custom Rec Error] Recording source for {self.name} not found.")
            if progress_cb:
                progress_cb(100, "Recording source missing")
            return

        rec_path = self.recorder.rec_path
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = self.manager.clips_dir / self.name
        target_dir.mkdir(parents=True, exist_ok=True)
        out_mp4 = target_dir / f"{self.name}_{timestamp}_custom_record_{int(duration)}s.mp4"
        out_srt = out_mp4.with_suffix(".srt")

        self.manager.add_log(f"[{self.name}] Exporting custom recording ({duration:.1f}s) to {out_mp4.name}...")
        if progress_cb:
            progress_cb(45, "Encoding 9:16 vertical clip...")

        filter_complex = build_vertical_filter_complex(self.layout)

        ffmpeg_cmd = [
            "ffmpeg",
            "-y",
            "-ss", f"{start_t:.2f}",
            "-to", f"{end_t:.2f}",
            "-i", str(rec_path),
            "-filter_complex", filter_complex,
            "-map", "[v]",
            "-map", "0:a?",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "22",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_mp4),
        ]

        try:
            res = subprocess.run(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0 and out_mp4.exists():
                size_mb = out_mp4.stat().st_size / (1024 * 1024)
                self.manager.add_log(f"[{self.name}] Custom recording ready: {out_mp4.name} ({size_mb:.2f} MB)")
                if self.clip_processor and self.clip_processor.enable_whisper:
                    self.clip_processor._generate_subtitles(out_mp4, out_srt, clip_id=999)
            else:
                self.manager.add_log(f"[FFmpeg Error] Custom recording failed: {res.stderr[-300:]}")
        except Exception as e:
            self.manager.add_log(f"[Custom Recording Error] {e}")

    def tick(self, now: float):
        elapsed_in_bucket = now - self.last_bucket_time
        if self.chat_listener and hasattr(self.chat_listener, "get_messages_in_interval"):
            current_msgs = self.chat_listener.get_messages_in_interval(self.last_bucket_time, now)
        else:
            current_msgs = 0

        self.current_live_count = current_msgs

        if elapsed_in_bucket >= 10.0:
            self.last_bucket_time = now
            count = current_msgs
            stream_time = self.get_elapsed()

            if self.detector:
                is_spike, med, threshold = self.detector.evaluate_bucket(count, stream_time)
            else:
                med = 0.0
                threshold = float(self.min_messages)
                is_spike = count >= threshold

            bucket_entry = {
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
                "stream_time": int(stream_time),
                "count": count,
                "median": round(med, 1),
                "threshold": round(threshold, 1),
                "is_spike": is_spike,
            }
            self.bucket_history.append(bucket_entry)

            if is_spike:
                self.manager.add_log(f"[{self.name}] Chat spike detected ({count} msgs >= {threshold:.1f} threshold).")
                if self.is_running and self.recorder and self.recorder.is_alive() and self.clip_processor:
                    spike_center = max(0.0, stream_time - 5.0)
                    self.manager.add_log(f"[{self.name}] Cutting 9:16 vertical clip into clips/{self.name}/...")
                    self.clip_processor.schedule_clip(spike_center, trigger_wall_time=time.time())


class WatcherManager:
    """Manages multi-creator concurrent recording, chat monitoring, and parallel clipping per user."""

    def __init__(self, user_id: int):
        self.user_id = int(user_id)
        self.clips_dir, self.rec_dir = get_user_dirs(self.user_id)
        self.trash_dir = self.clips_dir / "_trash"
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.active_creator = ""
        self.log_messages = collections.deque(maxlen=100)
        self.live_status = {}
        self.last_active_at = time.time()
        self._ai_titled_stems = set()
        self.creators = self._load_creators()
        self.sessions = {}

        # Initialize session for each creator
        for c_name, c_info in self.creators.items():
            self.sessions[c_name.lower()] = CreatorSession(c_name, c_info, self)

        # Set first creator active by default
        if self.creators:
            first_c = next(iter(self.creators.keys()))
            self.active_creator = first_c
            self.sessions[first_c.lower()].ensure_chat_listener()

        # Background thread for chat velocity ticking across all active sessions
        self.velocity_thread_running = True
        self.velocity_thread = threading.Thread(
            target=self._chat_velocity_loop, daemon=True, name="ChatVelocityThread"
        )
        self.velocity_thread.start()

    def _chat_velocity_loop(self):
        while self.velocity_thread_running:
            time.sleep(1.0)
            now = time.time()
            with self.lock:
                sessions_list = list(self.sessions.values())
            for session in sessions_list:
                try:
                    if session.is_monitoring_chat or session.is_running:
                        session.tick(now)
                except Exception as e:
                    print(f"[Velocity Loop Error] {session.name}: {e}")

    def is_creator_live(self, c_name: str, platform: str = "twitch") -> bool:
        """Returns whether creator is currently broadcasting live."""
        key = c_name.lower()
        with self.lock:
            s = self.sessions.get(key)
            if s and s.is_running and s.recorder and s.recorder.is_alive():
                return True
        with _SHARED_LIVE_LOCK:
            if key in _SHARED_LIVE_STATUS:
                return _SHARED_LIVE_STATUS[key]
        return self.live_status.get(key, False)

    def _load_creators(self) -> dict:
        """Loads this user's creators from the SQLite database (seeding defaults on first sign-up)."""
        default_creators = {
            "IShowSpeed": {"name": "IShowSpeed", "platform": "youtube", "handle": "https://www.youtube.com/@IShowSpeed/live", "avatar": "/static/avatars/ishowspeed.png"},
            "Jynxzi": {"name": "Jynxzi", "platform": "twitch", "handle": "jynxzi", "avatar": "/static/avatars/jynxzi.png"},
            "KaiCenat": {"name": "KaiCenat", "platform": "twitch", "handle": "kaicenat", "avatar": "/static/avatars/kaicenat.png"},
            "MrBeast": {"name": "MrBeast", "platform": "youtube", "handle": "https://www.youtube.com/@MrBeast", "avatar": "/static/avatars/mrbeast.png"},
        }
        loaded = {}
        with get_db() as conn:
            rows = conn.execute(
                "SELECT name, platform, handle, avatar FROM creators WHERE user_id = ? ORDER BY id ASC",
                (self.user_id,),
            ).fetchall()
            for r in rows:
                loaded[r["name"]] = {
                    "name": r["name"],
                    "platform": r["platform"],
                    "handle": r["handle"],
                    "avatar": r["avatar"],
                }
            if not loaded:
                for c in default_creators.values():
                    conn.execute(
                        "INSERT OR IGNORE INTO creators (user_id, name, platform, handle, avatar) VALUES (?, ?, ?, ?, ?)",
                        (self.user_id, c["name"], c["platform"], c["handle"], c["avatar"]),
                    )
                return default_creators
        return loaded

    def _save_creators(self):
        with get_db() as conn:
            conn.execute("DELETE FROM creators WHERE user_id = ?", (self.user_id,))
            for c in self.creators.values():
                conn.execute(
                    "INSERT INTO creators (user_id, name, platform, handle, avatar) VALUES (?, ?, ?, ?, ?)",
                    (self.user_id, c["name"], c.get("platform", "twitch"), c.get("handle", c["name"]), c.get("avatar", "")),
                )

    def add_creator(self, name: str, handle: str, platform: str = "twitch", avatar: str = None):
        with self.lock:
            try:
                clean_name = _sanitize_creator_name(name)
            except ValueError as e:
                return False, str(e)

            creator_folder = (self.clips_dir / clean_name).resolve()
            if not str(creator_folder).startswith(str(self.clips_dir.resolve())):
                return False, "Invalid creator folder path."
            creator_folder.mkdir(parents=True, exist_ok=True)

            if not avatar:
                if platform == "youtube" or "youtube" in handle:
                    avatar = f"https://unavatar.io/youtube/{clean_name}"
                else:
                    avatar = f"https://unavatar.io/twitch/{clean_name}"

            info = {
                "name": clean_name,
                "platform": platform,
                "handle": handle.strip(),
                "avatar": avatar,
            }
            self.creators[clean_name] = info
            self._save_creators()
            self.sessions[clean_name.lower()] = CreatorSession(clean_name, info, self)
            self.add_log(f"Added creator '{clean_name}' (clips/{clean_name}/)")
            return True, f"Creator '{clean_name}' added successfully."

    def remove_creator(self, name: str, delete_clips: bool = False):
        with self.lock:
            clean_name = name.strip()
            if clean_name not in self.creators:
                return False, f"Creator '{clean_name}' not found."

            s = self.sessions.get(clean_name.lower())
            if s and s.is_running:
                s.stop()
            if clean_name.lower() in self.sessions:
                del self.sessions[clean_name.lower()]

            del self.creators[clean_name]
            self._save_creators()

            if delete_clips:
                creator_folder = self.clips_dir / clean_name
                if creator_folder.exists() and creator_folder.is_dir():
                    shutil.rmtree(creator_folder, ignore_errors=True)

            self.add_log(f"[Creator] Removed creator '{clean_name}'.")
            return True, f"Creator '{clean_name}' removed successfully."

    def _move_clip_to_trash(self, mp4_path: Path, creator_name: str) -> str:
        trash_id = f"{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        dest_dir = self.trash_dir / trash_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        size_mb = round(mp4_path.stat().st_size / (1024 * 1024), 2) if mp4_path.exists() else 0.0
        shutil.move(str(mp4_path), str(dest_dir / mp4_path.name))
        for ext in (".srt", ".title"):
            side = mp4_path.with_suffix(ext)
            if side.exists() and side.is_file():
                shutil.move(str(side), str(dest_dir / side.name))
        meta = {
            "trash_id": trash_id,
            "creator": creator_name,
            "filename": mp4_path.name,
            "size_mb": size_mb,
            "deleted_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        (dest_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return trash_id

    def list_trash(self) -> list[dict]:
        items = []
        if not self.trash_dir.exists():
            return items
        with self.lock:
            for entry in sorted(self.trash_dir.iterdir(), key=os.path.getmtime, reverse=True):
                if not entry.is_dir():
                    continue
                meta_file = entry / "meta.json"
                if meta_file.exists():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8"))
                        items.append(meta)
                    except Exception:
                        pass
        return items

    def restore_from_trash(self, trash_id: str) -> tuple[bool, str]:
        if not re.fullmatch(r"[a-zA-Z0-9_]+", trash_id or ""):
            return False, "Invalid trash item ID."
        with self.lock:
            src_dir = (self.trash_dir / trash_id).resolve()
            if not str(src_dir).startswith(str(self.trash_dir.resolve())) or not src_dir.exists():
                return False, "Trash item not found."
            meta_file = src_dir / "meta.json"
            if not meta_file.exists():
                return False, "Trash metadata missing."
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            creator = _sanitize_creator_name(meta.get("creator", "uploads"))
            dest_dir = (self.clips_dir / creator).resolve()
            if not str(dest_dir).startswith(str(self.clips_dir.resolve())):
                return False, "Invalid destination folder."
            dest_dir.mkdir(parents=True, exist_ok=True)
            for f in src_dir.iterdir():
                if f.is_file() and f.name != "meta.json":
                    target = dest_dir / f.name
                    if target.exists():
                        target = dest_dir / f"restored_{int(time.time())}_{f.name}"
                    shutil.move(str(f), str(target))
            shutil.rmtree(src_dir, ignore_errors=True)
            self.add_log(f"[Trash] Restored '{meta.get('filename')}' to {creator}.")
            return True, f"Restored '{meta.get('filename')}'."

    def delete_from_trash(self, trash_id: str) -> tuple[bool, str]:
        if not re.fullmatch(r"[a-zA-Z0-9_]+", trash_id or ""):
            return False, "Invalid trash item ID."
        with self.lock:
            src_dir = (self.trash_dir / trash_id).resolve()
            if not str(src_dir).startswith(str(self.trash_dir.resolve())) or not src_dir.exists():
                return False, "Trash item not found."
            shutil.rmtree(src_dir, ignore_errors=True)
            return True, "Permanently deleted from Trash."

    def empty_trash(self) -> tuple[bool, str]:
        with self.lock:
            count = 0
            if self.trash_dir.exists():
                for entry in list(self.trash_dir.iterdir()):
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                        count += 1
            return True, f"Permanently deleted {count} item(s) from Trash."

    def delete_session_videos(self, streamer_name: str):
        with self.lock:
            try:
                clean_name = _sanitize_creator_name(streamer_name)
            except ValueError as e:
                return False, str(e)

            deleted_count = 0
            creator_folder = (self.clips_dir / clean_name).resolve()
            if not str(creator_folder).startswith(str(self.clips_dir.resolve())):
                return False, "Invalid streamer folder path."
            if creator_folder.exists() and creator_folder.is_dir():
                for mp4 in list(creator_folder.glob("*.mp4")):
                    try:
                        self._move_clip_to_trash(mp4, clean_name)
                        deleted_count += 1
                    except Exception as e:
                        print(f"Error trashing {mp4}: {e}")

            self.add_log(f"[Trash] Moved {deleted_count} video(s) for '{clean_name}' to Trash.")
            return True, f"Moved {deleted_count} video(s) for '{clean_name}' to Trash. Creator was preserved."

    def delete_clip(self, clip_path_rel: str):
        with self.lock:
            clean_rel = clip_path_rel.strip().lstrip("/").replace("\\", "/")
            user_prefix = f"clips/user_{self.user_id}/"
            if user_prefix in clean_rel:
                clean_rel = clean_rel.split(user_prefix, 1)[1]
            elif "clips/" in clean_rel:
                clean_rel = clean_rel.split("clips/", 1)[1]

            target_file = (self.clips_dir / clean_rel).resolve()
            if not str(target_file).startswith(str(self.clips_dir.resolve())):
                return False, "Invalid clip path."

            if not target_file.exists():
                return False, "Clip file not found."

            try:
                creator_name = target_file.parent.name
                self._move_clip_to_trash(target_file, creator_name)
                self.add_log(f"[Trash] Moved clip '{target_file.name}' to Trash.")
                return True, f"Moved clip '{target_file.name}' to Trash."
            except Exception as e:
                return False, f"Failed to move clip to Trash: {e}"

    def add_log(self, text: str):
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.log_messages.append(f"[{now_str}] {text}")

    def get_session(self, name_or_target: str) -> CreatorSession:
        with self.lock:
            key = name_or_target.lower().strip()
            if key in self.sessions:
                return self.sessions[key]

            for c_name, c_info in self.creators.items():
                if c_name.lower() == key or c_info.get("handle", "").lower() == key or key in c_info.get("handle", "").lower():
                    if c_name.lower() not in self.sessions:
                        self.sessions[c_name.lower()] = CreatorSession(c_name, c_info, self)
                    return self.sessions[c_name.lower()]

            target_info = resolve_stream_target(name_or_target)
            disp_name = target_info["display_name"]
            if disp_name.lower() not in self.sessions:
                info = {
                    "name": disp_name,
                    "platform": target_info["platform"],
                    "handle": target_info["stream_url"],
                    "avatar": f"https://unavatar.io/twitch/{disp_name}" if target_info["platform"] == "twitch" else "/static/avatars/ishowspeed.png",
                }
                self.creators[disp_name] = info
                self._save_creators()
                self.sessions[disp_name.lower()] = CreatorSession(disp_name, info, self)
            return self.sessions[disp_name.lower()]

    def set_active_creator(self, name_or_target: str):
        with self.lock:
            session = self.get_session(name_or_target)
            self.active_creator = session.name
            session.ensure_chat_listener()
            return True, f"Now monitoring chat for {session.name}"

    def start(self, target: str, min_messages: int = 5, quality: str = "720p60,best", whisper_model: str = "tiny", layout: str = "blur"):
        with self.lock:
            session = self.get_session(target)
            self.active_creator = session.name
            return session.start(min_messages=min_messages, quality=quality, whisper_model=whisper_model, layout=layout)

    def stop(self, target: Optional[str] = None):
        with self.lock:
            if target:
                session = self.get_session(target)
            else:
                if not self.active_creator:
                    return False, "No active creator selected."
                session = self.get_session(self.active_creator)
            return session.stop()

    def manual_clip(self, target: Optional[str] = None):
        with self.lock:
            if target:
                session = self.get_session(target)
            else:
                if not self.active_creator:
                    return False, "No active creator selected."
                session = self.get_session(self.active_creator)
            return session.manual_clip()

    def start_custom_record(self, target: Optional[str] = None):
        with self.lock:
            if target:
                session = self.get_session(target)
            else:
                if not self.active_creator:
                    return False, "No active creator selected."
                session = self.get_session(self.active_creator)
            return session.start_custom_record()

    def stop_custom_record(self, target: Optional[str] = None):
        with self.lock:
            if target:
                session = self.get_session(target)
            else:
                if not self.active_creator:
                    return False, "No active creator selected."
                session = self.get_session(self.active_creator)
            return session.stop_custom_record()

    def get_status(self):
        now = time.time()
        self.last_active_at = now
        _touch_ui_activity(now)
        with self.lock:
            active_session = self.get_session(self.active_creator) if self.active_creator else None
            recording_sessions = [s for s in self.sessions.values() if s.is_running and s.recorder and s.recorder.is_alive()]
            recording_names = [s.name for s in recording_sessions]

            if active_session:
                is_running = bool(active_session.is_running and active_session.recorder and active_session.recorder.is_alive())
                is_monitoring_chat = active_session.is_monitoring_chat
                elapsed = active_session.get_elapsed()
                target_name = active_session.name
                platform = active_session.platform
                stream_url = active_session.stream_url
                youtube_video_id = active_session.youtube_video_id
                min_messages = active_session.min_messages
                quality = active_session.quality
                whisper_model = active_session.whisper_model
                chart_buckets = list(active_session.bucket_history)
                current_live_count = active_session.current_live_count
                custom_rec_active = active_session.custom_rec_active
                custom_rec_elapsed = active_session.get_custom_rec_elapsed()
            else:
                is_running = False
                is_monitoring_chat = False
                elapsed = 0.0
                target_name = ""
                platform = "twitch"
                stream_url = ""
                youtube_video_id = None
                min_messages = 5
                quality = "720p60,best"
                whisper_model = "tiny"
                chart_buckets = []
                current_live_count = 0
                custom_rec_active = False
                custom_rec_elapsed = 0

            # Scan clips directory recursively for per-creator folders
            clips = []
            creator_counts = {name: 0 for name in self.creators}

            for creator_dir in self.clips_dir.iterdir():
                if creator_dir.is_dir() and not creator_dir.name.startswith((".", "_")):
                    c_name = creator_dir.name
                    if c_name not in creator_counts:
                        creator_counts[c_name] = 0

                    for mp4 in sorted(creator_dir.glob("*.mp4"), key=os.path.getmtime, reverse=True):
                        creator_counts[c_name] += 1
                        srt_file = mp4.with_suffix(".srt")
                        rel_path = f"{c_name}/{mp4.name}"
                        srt_rel = f"{c_name}/{srt_file.name}" if srt_file.exists() else None

                        headline = generate_eye_catching_title(c_name, mp4.stem, srt_file, user_id=self.user_id, allow_ai=False)
                        if srt_file.exists() and not srt_file.with_suffix(".title").exists():
                            stem_key = f"{c_name}/{mp4.stem}"
                            if stem_key not in self._ai_titled_stems:
                                self._ai_titled_stems.add(stem_key)
                                threading.Thread(
                                    target=generate_eye_catching_title,
                                    args=(c_name, mp4.stem, srt_file, self.user_id, True),
                                    daemon=True,
                                ).start()
                        hash_val = sum(ord(ch) for ch in mp4.name)
                        score = 80 + (hash_val % 15)
                        dur_sec = 15 + (hash_val % 25)

                        clips.append({
                            "name": mp4.name,
                            "streamer": c_name,
                            "url": f"/clips/user_{self.user_id}/{rel_path}",
                            "size_mb": round(mp4.stat().st_size / (1024 * 1024), 2),
                            "created_at": datetime.datetime.fromtimestamp(mp4.stat().st_mtime).strftime("%H:%M:%S"),
                            "has_srt": srt_file.exists(),
                            "srt_url": f"/clips/user_{self.user_id}/{srt_rel}" if srt_rel else None,
                            "headline": headline,
                            "score": score,
                            "duration_str": f"0:{dur_sec:02d}",
                        })

            clips.sort(key=lambda c: c["created_at"], reverse=True)

            # Build creators list
            creators_list = []
            for c_name, info in self.creators.items():
                s = self.sessions.get(c_name.lower())
                c_is_recording = bool(s and s.is_running and s.recorder and s.recorder.is_alive())
                c_is_custom_recording = bool(s and s.custom_rec_active)
                c_custom_rec_elapsed = s.get_custom_rec_elapsed() if s else 0
                is_active = (self.active_creator.lower() == c_name.lower())
                is_live = self.is_creator_live(c_name, info.get("platform", "twitch"))
                creators_list.append({
                    "name": info["name"],
                    "platform": info.get("platform", "twitch"),
                    "handle": info.get("handle", c_name),
                    "avatar": info.get("avatar", f"https://unavatar.io/twitch/{c_name}"),
                    "clip_count": creator_counts.get(c_name, 0),
                    "is_active": is_active,
                    "is_live": is_live,
                    "is_recording": c_is_recording,
                    "is_custom_recording": c_is_custom_recording,
                    "custom_rec_elapsed": c_custom_rec_elapsed,
                })

            # Group into recorded sessions
            sessions = []
            creators_with_clips = sorted(list(set(c["streamer"] for c in clips)))
            for creator_name in creators_with_clips:
                c_clips = [c for c in clips if c["streamer"] == creator_name]
                c_info = self.creators.get(creator_name, {})
                c_platform = c_info.get("platform", "twitch")

                title, category = get_stream_reference_info(creator_name, c_platform)
                dur_str = get_session_duration(creator_name, clips_dir=self.clips_dir, rec_dir=self.rec_dir)
                thumb = get_session_thumbnail(creator_name, user_id=self.user_id, clips_dir=self.clips_dir, rec_dir=self.rec_dir)
                is_live = self.is_creator_live(creator_name, c_platform)

                rec_files = sorted(list(self.rec_dir.glob(f"{creator_name}_*.mp4")), key=lambda f: f.stat().st_size, reverse=True)
                rec_url = f"/rec/user_{self.user_id}/{rec_files[0].name}" if (rec_files and rec_files[0].stat().st_size > 100000) else (c_clips[0]["url"] if c_clips else "")

                sessions.append({
                    "streamer": creator_name,
                    "title": title,
                    "category": category,
                    "platform": c_platform,
                    "thumb": thumb,
                    "duration": dur_str,
                    "clip_count": len(c_clips),
                    "clips": c_clips,
                    "recording_url": rec_url,
                    "is_live": is_live,
                    "is_recording": bool(self.sessions.get(creator_name.lower()) and self.sessions[creator_name.lower()].is_running),
                })

            if chart_buckets:
                latest_med = chart_buckets[-1]["median"]
                latest_thresh = chart_buckets[-1]["threshold"]
            else:
                latest_med = 0.0
                latest_thresh = float(min_messages)

            cur_entry = {
                "time": datetime.datetime.now().strftime("%H:%M:%S"),
                "stream_time": int(elapsed),
                "count": current_live_count,
                "median": latest_med,
                "threshold": latest_thresh,
                "is_spike": False,
                "is_live": True,
            }
            full_buckets = chart_buckets + [cur_entry]

            return {
                "is_running": is_running,
                "is_monitoring_chat": is_monitoring_chat,
                "active_creator": self.active_creator,
                "platform": platform,
                "target_name": target_name,
                "stream_url": stream_url,
                "youtube_video_id": youtube_video_id,
                "min_messages": min_messages,
                "quality": quality,
                "whisper_model": whisper_model,
                "ai_provider": load_settings(self.user_id).get("provider", "builtin"),
                "ai_active_label": (
                    f"Gemini ({(load_settings(self.user_id).get('gemini_model') or '1.5-flash').replace('gemini-', '')})"
                    if (load_settings(self.user_id).get("provider") == "gemini" and load_settings(self.user_id).get("gemini_api_key"))
                    else (
                        f"Local ({load_settings(self.user_id).get('local_model', 'gemma2:9b')})"
                        if load_settings(self.user_id).get("provider") == "ollama"
                        else (
                            f"AI ({load_settings(self.user_id).get('model', 'OpenAI')})"
                            if load_settings(self.user_id).get("provider") == "openai_compat"
                            else ("Built-in Heuristics" if load_settings(self.user_id).get("provider") == "builtin" else "Configure AI")
                        )
                    )
                ),
                "gemini_configured": bool(load_settings(self.user_id).get("gemini_api_key")),
                "gemini_model": load_settings(self.user_id).get("gemini_model", "gemini-1.5-flash"),
                "local_model": load_settings(self.user_id).get("local_model", "gemma2:9b"),
                "elapsed_seconds": int(elapsed),
                "bucket_history": full_buckets,
                "current_live_count": current_live_count,
                "recording_count": len(recording_sessions),
                "recording_creators": recording_names,
                "custom_rec_active": custom_rec_active,
                "custom_rec_elapsed": custom_rec_elapsed,
                "logs": list(self.log_messages),
                "creators": creators_list,
                "clips": clips,
                "sessions": sessions,
                "trash_count": len(self.list_trash()),
                "jobs": get_user_jobs(self.user_id),
            }


_MANAGERS_LOCK = threading.RLock()
_USER_MANAGERS: dict[int, WatcherManager] = {}
_SHARED_LIVE_LOCK = threading.Lock()
_SHARED_LIVE_STATUS: dict[str, bool] = {}
_LAST_UI_ACTIVITY: float = time.time()
_SHARED_LIVE_THREAD_STARTED = False


def _touch_ui_activity(ts: float | None = None):
    global _LAST_UI_ACTIVITY
    now = ts if ts is not None else time.time()
    with _SHARED_LIVE_LOCK:
        _LAST_UI_ACTIVITY = now


def _shared_live_checker_loop():
    """Single shared background checker that deduplicates Twitch live checks and pauses when idle."""
    import concurrent.futures

    def check_twitch_creator(c_name: str) -> tuple[str, bool]:
        key = c_name.lower()
        try:
            url = f"https://decapi.me/twitch/uptime/{c_name}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            res = urllib.request.urlopen(req, timeout=3.0).read().decode().strip().lower()
            if "offline" not in res and "not found" not in res and len(res) > 3:
                return key, True
        except Exception:
            pass
        return key, False

    while True:
        try:
            now = time.time()
            with _SHARED_LIVE_LOCK:
                idle_seconds = now - _LAST_UI_ACTIVITY

            with _MANAGERS_LOCK:
                managers = list(_USER_MANAGERS.values())

            unique_creators: dict[str, str] = {}
            recording_keys: set[str] = set()

            for mgr in managers:
                with mgr.lock:
                    for c_name, info in mgr.creators.items():
                        key = c_name.lower()
                        s = mgr.sessions.get(key)
                        if s and s.is_running and s.recorder and s.recorder.is_alive():
                            recording_keys.add(key)
                        plat = (info.get("platform") or "twitch").lower()
                        if plat == "twitch" or ("youtube" not in key and "mrbeast" not in key):
                            unique_creators.setdefault(key, c_name)
                        else:
                            unique_creators.setdefault(key, "")

            if idle_seconds > 120 and not recording_keys:
                time.sleep(15)
                continue

            results: dict[str, bool] = {key: True for key in recording_keys}
            to_check = [
                c_name
                for key, c_name in unique_creators.items()
                if c_name and key not in recording_keys
            ]

            if to_check:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(to_check))) as executor:
                    for key, is_live in executor.map(check_twitch_creator, to_check):
                        results[key] = is_live

            for key, c_name in unique_creators.items():
                if not c_name and key not in results:
                    results[key] = False

            if results:
                with _SHARED_LIVE_LOCK:
                    _SHARED_LIVE_STATUS.update(results)
        except Exception as e:
            print(f"[SharedLiveChecker Error] {e}")
        time.sleep(15)


def _ensure_shared_live_checker():
    global _SHARED_LIVE_THREAD_STARTED
    with _SHARED_LIVE_LOCK:
        if not _SHARED_LIVE_THREAD_STARTED:
            _SHARED_LIVE_THREAD_STARTED = True
            threading.Thread(
                target=_shared_live_checker_loop,
                daemon=True,
                name="SharedLiveCheckerThread",
            ).start()


def get_user_manager(user_id: int) -> WatcherManager:
    _ensure_shared_live_checker()
    with _MANAGERS_LOCK:
        if user_id not in _USER_MANAGERS:
            _USER_MANAGERS[user_id] = WatcherManager(user_id)
        return _USER_MANAGERS[user_id]


REC_RETENTION_HOURS = int(os.environ.get("REC_RETENTION_HOURS", "24"))
TRASH_RETENTION_DAYS = int(os.environ.get("TRASH_RETENTION_DAYS", "7"))
EXPORTS_RETENTION_HOURS = int(os.environ.get("EXPORTS_RETENTION_HOURS", "24"))


def _active_recording_paths() -> set[Path]:
    active = set()
    with _MANAGERS_LOCK:
        for mgr in _USER_MANAGERS.values():
            with mgr.lock:
                for sess in mgr.sessions.values():
                    if sess.is_running and sess.recorder and getattr(sess.recorder, "rec_path", None):
                        try:
                            active.add(Path(sess.recorder.rec_path).resolve())
                        except Exception:
                            pass
    return active


def _dir_size_bytes(folder: Path) -> int:
    total = 0
    if not folder.exists():
        return 0
    for f in folder.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except Exception:
                pass
    return total


def get_user_storage_stats(user_id: int) -> dict:
    user_clips, user_rec = get_user_dirs(user_id)
    trash_bytes = _dir_size_bytes(user_clips / "_trash")
    exports_bytes = _dir_size_bytes(user_clips / "_exports")
    total_clips_bytes = _dir_size_bytes(user_clips)
    active_clips_bytes = max(0, total_clips_bytes - trash_bytes - exports_bytes)
    rec_bytes = _dir_size_bytes(user_rec)
    mb = 1024 * 1024
    return {
        "clips_mb": round(active_clips_bytes / mb, 2),
        "recordings_mb": round(rec_bytes / mb, 2),
        "trash_mb": round(trash_bytes / mb, 2),
        "exports_mb": round(exports_bytes / mb, 2),
        "retention_rec_hours": REC_RETENTION_HOURS,
        "retention_trash_days": TRASH_RETENTION_DAYS,
    }


def run_storage_cleanup(
    rec_hours: int = REC_RETENTION_HOURS,
    trash_days: int = TRASH_RETENTION_DAYS,
    exports_hours: int = EXPORTS_RETENTION_HOURS,
    user_id: int | None = None,
) -> dict:
    """
    Removes expired full-stream recordings, temporary _exports, and aged _trash items
    while skipping any file actively being recorded.
    """
    now = time.time()
    rec_cutoff = now - max(0, rec_hours) * 3600
    trash_cutoff = now - max(0, trash_days) * 86400
    exports_cutoff = now - max(0, exports_hours) * 3600
    active_paths = _active_recording_paths()

    deleted_recordings = 0
    deleted_trash = 0
    deleted_exports = 0
    freed_bytes = 0

    rec_dirs = [REC_DIR / f"user_{user_id}"] if user_id is not None else [d for d in REC_DIR.iterdir() if d.is_dir() and d.name.startswith("user_")]
    for rdir in rec_dirs:
        if not rdir.exists():
            continue
        for f in list(rdir.iterdir()):
            if f.is_file():
                try:
                    if f.resolve() in active_paths:
                        continue
                    if f.stat().st_mtime < rec_cutoff:
                        freed_bytes += f.stat().st_size
                        f.unlink()
                        deleted_recordings += 1
                except Exception:
                    pass

    clip_dirs = [CLIPS_DIR / f"user_{user_id}"] if user_id is not None else [d for d in CLIPS_DIR.iterdir() if d.is_dir() and d.name.startswith("user_")]
    for cdir in clip_dirs:
        if not cdir.exists():
            continue
        trash_dir = cdir / "_trash"
        if trash_dir.exists():
            for entry in list(trash_dir.iterdir()):
                if entry.is_dir():
                    try:
                        if entry.stat().st_mtime < trash_cutoff:
                            freed_bytes += _dir_size_bytes(entry)
                            shutil.rmtree(entry, ignore_errors=True)
                            deleted_trash += 1
                    except Exception:
                        pass
        exports_dir = cdir / "_exports"
        if exports_dir.exists():
            for f in list(exports_dir.iterdir()):
                if f.is_file():
                    try:
                        if f.stat().st_mtime < exports_cutoff:
                            freed_bytes += f.stat().st_size
                            f.unlink()
                            deleted_exports += 1
                    except Exception:
                        pass

    return {
        "deleted_recordings": deleted_recordings,
        "deleted_trash": deleted_trash,
        "deleted_exports": deleted_exports,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }


def _storage_cleanup_loop():
    while True:
        try:
            res = run_storage_cleanup()
            if res["deleted_recordings"] or res["deleted_trash"] or res["deleted_exports"]:
                print(f"[AutoCleanup] Cleaned {res}")
        except Exception as e:
            print(f"[AutoCleanup] Warning: {e}")
        time.sleep(3600)


threading.Thread(target=_storage_cleanup_loop, daemon=True, name="StorageCleanupThread").start()


import concurrent.futures as _cf

MAX_CONCURRENT_MEDIA_JOBS = int(os.environ.get("MAX_CONCURRENT_MEDIA_JOBS", "2"))
_MEDIA_JOB_EXECUTOR = _cf.ThreadPoolExecutor(max_workers=MAX_CONCURRENT_MEDIA_JOBS, thread_name_prefix="MediaJob")
_JOBS_LOCK = threading.Lock()
_MEDIA_JOBS: dict[str, dict] = {}


def _update_job(job_id: str, status: str | None = None, progress: int | None = None, message: str | None = None):
    with _JOBS_LOCK:
        job = _MEDIA_JOBS.get(job_id)
        if not job:
            return
        if status is not None:
            job["status"] = status
        if progress is not None:
            job["progress"] = max(0, min(100, int(progress)))
        if message is not None:
            job["message"] = message
        job["updated_at"] = time.time()


def submit_media_job(user_id: int, label: str, fn) -> str:
    job_id = f"job_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
    now = time.time()
    with _JOBS_LOCK:
        _MEDIA_JOBS[job_id] = {
            "id": job_id,
            "user_id": int(user_id),
            "label": label,
            "status": "queued",
            "progress": 5,
            "message": "Queued for processing...",
            "created_at": now,
            "updated_at": now,
        }
        # Keep only the 30 most recent jobs per user
        user_jobs = sorted([j for j in _MEDIA_JOBS.values() if j["user_id"] == int(user_id)], key=lambda x: x["created_at"])
        for old in user_jobs[:-30]:
            _MEDIA_JOBS.pop(old["id"], None)

    def _runner():
        _update_job(job_id, status="running", progress=15, message="Starting...")
        try:
            fn(lambda pct, msg: _update_job(job_id, status="running", progress=pct, message=msg))
            with _JOBS_LOCK:
                cur_status = _MEDIA_JOBS.get(job_id, {}).get("status")
            if cur_status not in ("done", "error"):
                _update_job(job_id, status="done", progress=100, message="Completed")
        except Exception as e:
            _update_job(job_id, status="error", progress=100, message=f"Failed: {e}")

    _MEDIA_JOB_EXECUTOR.submit(_runner)
    return job_id


def get_user_jobs(user_id: int) -> list[dict]:
    now = time.time()
    with _JOBS_LOCK:
        items = [
            dict(j)
            for j in _MEDIA_JOBS.values()
            if j["user_id"] == int(user_id)
            and (j["status"] in ("queued", "running") or (now - j["updated_at"]) < 120)
        ]
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return items[:5]


class AuthRequest(BaseModel):
    username: str
    password: str


@app.post("/api/auth/register")
def api_auth_register(req: AuthRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(f"auth:{client_ip}", max_calls=15, window_sec=60)
    username = req.username.strip()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,32}", username):
        raise HTTPException(
            status_code=400,
            detail="Username must be 3-32 characters using only letters, numbers, '.', '_' or '-'.",
        )
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")

    pwd_hash, pwd_salt = _hash_password(req.password)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, password_salt, created_at) VALUES (?, ?, ?, ?)",
                (username, pwd_hash, pwd_salt, now_iso),
            )
            user_id = int(cur.lastrowid)
            token = secrets.token_urlsafe(32)
            now = time.time()
            conn.execute(
                "INSERT INTO auth_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now, now + SESSION_TTL_SECONDS),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="That username is already taken.")

    get_user_manager(user_id)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )
    return {"status": "ok", "user": {"id": user_id, "username": username}, "token": token}


@app.post("/api/auth/login")
def api_auth_login(req: AuthRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(f"auth:{client_ip}", max_calls=15, window_sec=60)
    username = req.username.strip()
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash, password_salt FROM users WHERE LOWER(username) = LOWER(?)",
            (username,),
        ).fetchone()
        if not row or not _verify_password(req.password, row["password_hash"], row["password_salt"]):
            raise HTTPException(status_code=401, detail="Invalid username or password.")

        user_id = int(row["id"])
        token = secrets.token_urlsafe(32)
        now = time.time()
        conn.execute(
            "INSERT INTO auth_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user_id, now, now + SESSION_TTL_SECONDS),
        )

    get_user_manager(user_id)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
        path="/",
    )
    return {"status": "ok", "user": {"id": user_id, "username": str(row["username"])}, "token": token}


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response):
    token = _extract_session_token(request)
    if token:
        with get_db() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"status": "ok", "message": "Signed out."}


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    user = get_optional_user(request)
    if not user:
        return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": user}


class StartRequest(BaseModel):
    target: str
    min_messages: int = 5
    quality: str = "720p60,best"
    whisper_model: str = "tiny"
    layout: str = "blur"


class SelectCreatorRequest(BaseModel):
    name: str


class AddCreatorRequest(BaseModel):
    name: str
    handle: str
    platform: str = "twitch"


@app.post("/api/start")
def api_start(req: StartRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    success, msg = manager.start(
        target=req.target,
        min_messages=req.min_messages,
        quality=req.quality,
        whisper_model=req.whisper_model,
        layout=req.layout,
    )
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/stop")
async def api_stop(request: Request, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    target = None
    try:
        body = await request.json()
        target = body.get("target")
    except Exception:
        pass
    success, msg = manager.stop(target=target)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/clip-now")
async def api_clip_now(request: Request, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    target = None
    try:
        body = await request.json()
        target = body.get("target")
    except Exception:
        pass
    success, msg = manager.manual_clip(target=target)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/custom-record/start")
async def api_custom_record_start(request: Request, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    target = None
    try:
        body = await request.json()
        target = body.get("target")
    except Exception:
        pass
    success, msg = manager.start_custom_record(target=target)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/custom-record/stop")
async def api_custom_record_stop(request: Request, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    target = None
    try:
        body = await request.json()
        target = body.get("target")
    except Exception:
        pass
    success, msg = manager.stop_custom_record(target=target)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/upload-video")
async def api_upload_video(
    file: UploadFile = File(...),
    creator: str = Form("uploads"),
    whisper_model: str = Form("tiny"),
    layout: str = Form("blur"),
    user: dict = Depends(get_current_user),
):
    _check_rate_limit(f"upload:{user['id']}", max_calls=6, window_sec=60)
    manager = get_user_manager(user["id"])
    try:
        try:
            clean_creator = _sanitize_creator_name(creator or "uploads")
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

        raw_filename = file.filename or "upload.mp4"
        ext = Path(raw_filename).suffix.lower()
        if ext not in ALLOWED_VIDEO_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type '{ext}'. Allowed video types: {', '.join(sorted(ALLOWED_VIDEO_EXTENSIONS))}.",
            )
        content_type = (file.content_type or "").lower()
        if content_type and not (content_type.startswith("video/") or content_type == "application/octet-stream"):
            raise HTTPException(status_code=400, detail="Uploaded file must be a video.")

        target_dir = (manager.clips_dir / clean_creator).resolve()
        if not str(target_dir).startswith(str(manager.clips_dir.resolve())):
            raise HTTPException(status_code=400, detail="Invalid creator folder path.")
        target_dir.mkdir(parents=True, exist_ok=True)

        # Ensure creator exists in manager
        if clean_creator not in manager.creators:
            manager.add_creator(name=clean_creator, handle=clean_creator, platform="upload")

        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_filename = re.sub(r"[^a-zA-Z0-9_.-]", "_", raw_filename)
        temp_input = manager.rec_dir / f"upload_{timestamp}_{safe_filename}"

        total_bytes = 0
        try:
            with open(temp_input, "wb") as f:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="Video exceeds 250 MB upload limit.")
                    f.write(chunk)
        except HTTPException:
            if temp_input.exists():
                temp_input.unlink(missing_ok=True)
            raise

        base_stem = safe_filename.rsplit(".", 1)[0]
        out_clip_name = f"{base_stem}_{timestamp}_9_16_blur.mp4"
        out_clip_path = target_dir / out_clip_name
        out_srt_path = target_dir / f"{out_clip_name.rsplit('.', 1)[0]}.srt"

        def process_upload(progress_cb=None):
            try:
                if progress_cb:
                    progress_cb(30, f"Encoding 9:16 ({layout}) video...")
                manager.add_log(f"[Upload] Processing video '{safe_filename}' into 9:16 vertical short (layout={layout})...")
                filter_complex = build_vertical_filter_complex(layout)
                cmd = [
                    "ffmpeg", "-y", "-i", str(temp_input),
                    "-filter_complex", filter_complex,
                    "-map", "[v]", "-map", "0:a?",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "22",
                    "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart",
                    str(out_clip_path),
                ]
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if res.returncode == 0:
                    manager.add_log(f"[Upload] Generated 9:16 video: {out_clip_name} ({out_clip_path.stat().st_size / (1024*1024):.2f} MB)")
                    try:
                        if progress_cb:
                            progress_cb(70, "Transcribing subtitles (Whisper)...")
                        import whisper
                        from whisper.utils import get_writer
                        manager.add_log(f"[Whisper] Transcribing subtitles ({whisper_model})...")
                        model = whisper.load_model(whisper_model)
                        transcription = model.transcribe(str(out_clip_path))
                        writer = get_writer("srt", str(out_srt_path.parent))
                        writer(transcription, out_clip_path.stem)
                        manager.add_log(f"[Whisper] Subtitles created: {out_srt_path.name}")
                        if progress_cb:
                            progress_cb(90, "Generating viral headline...")
                        generate_eye_catching_title(clean_creator, out_clip_path.stem, out_srt_path, user_id=user["id"], allow_ai=True)
                    except Exception as e:
                        manager.add_log(f"Whisper transcription error: {e}")
                else:
                    manager.add_log(f"FFmpeg error on upload: {res.stderr[-200:].decode('utf-8', errors='ignore')}")
            finally:
                if temp_input.exists():
                    temp_input.unlink(missing_ok=True)

        job_id = submit_media_job(user["id"], f"Upload: {safe_filename}", process_upload)
        manager.add_log(f"[Upload] Received video: {safe_filename}. Queued for 9:16 conversion...")
        return {
            "status": "ok",
            "message": f"Queued '{safe_filename}' for 9:16 blurred short...",
            "creator": clean_creator,
            "job_id": job_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/creators/select")
def api_select_creator(req: SelectCreatorRequest, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.set_active_creator(req.name)
    return {"status": "ok" if success else "error", "message": msg}


@app.post("/api/creators")
def api_add_creator(req: AddCreatorRequest, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.add_creator(
        name=req.name,
        handle=req.handle,
        platform=req.platform,
    )
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.delete("/api/creators/{name}")
def api_remove_creator(name: str, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.remove_creator(name)
    if not success:
        raise HTTPException(status_code=404, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/creators/remove")
def api_remove_creator_post(req: dict, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    name = req.get("name", "")
    success, msg = manager.remove_creator(name)
    if not success:
        raise HTTPException(status_code=404, detail=msg)
    return {"status": "ok", "message": msg}


@app.delete("/api/videos/session/{streamer_name}")
def api_delete_session_videos(streamer_name: str, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.delete_session_videos(streamer_name)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


class UpdateTitleRequest(BaseModel):
    clip_url: str
    title: str


@app.post("/api/clips/title")
def api_update_clip_title(req: UpdateTitleRequest, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    clean_url = req.clip_url.lstrip("/")
    user_prefix = f"clips/user_{user['id']}/"
    if clean_url.startswith(user_prefix):
        clean_url = clean_url[len(user_prefix):]
    elif clean_url.startswith("clips/"):
        clean_url = clean_url[6:]
    mp4_path = (manager.clips_dir / clean_url).resolve()
    if not str(mp4_path).startswith(str(manager.clips_dir.resolve())) or not mp4_path.exists():
        raise HTTPException(status_code=404, detail="Clip not found")
    title_path = mp4_path.with_suffix(".title")
    title_path.write_text(req.title.strip().upper(), encoding="utf-8")
    return {"status": "ok", "title": req.title.strip().upper()}


class BurnClipRequest(BaseModel):
    clip_url: str
    include_headline: bool = True
    include_subtitles: bool = True


@app.post("/api/clips/burn")
def api_burn_clip(req: BurnClipRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    clean_url = req.clip_url.lstrip("/")
    user_prefix = f"clips/user_{user['id']}/"
    if clean_url.startswith(user_prefix):
        clean_url = clean_url[len(user_prefix):]
    elif clean_url.startswith("clips/"):
        clean_url = clean_url[6:]
    mp4_path = (manager.clips_dir / clean_url).resolve()
    if not str(mp4_path).startswith(str(manager.clips_dir.resolve())) or not mp4_path.exists():
        raise HTTPException(status_code=404, detail="Clip not found")

    creator_name = mp4_path.parent.name
    srt_file = mp4_path.with_suffix(".srt") if req.include_subtitles else None
    headline = generate_eye_catching_title(creator_name, mp4_path.stem, mp4_path.with_suffix(".srt"), user_id=user["id"], allow_ai=False) if req.include_headline else ""
    exports_dir = manager.clips_dir / "_exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    out_name = f"{mp4_path.stem}_captioned.mp4"
    out_path = exports_dir / out_name

    ok, msg = burn_clip_overlays(mp4_path, out_path, srt_path=srt_file, headline=headline)
    if not ok:
        raise HTTPException(status_code=500, detail=msg)

    return {
        "status": "ok",
        "message": msg,
        "download_url": f"/clips/user_{user['id']}/_exports/{out_name}",
        "filename": out_name,
    }


class TrimClipRequest(BaseModel):
    clip_url: str
    start_sec: float
    end_sec: float


@app.post("/api/clips/trim")
def api_trim_clip(req: TrimClipRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    clean_url = req.clip_url.lstrip("/")
    user_prefix = f"clips/user_{user['id']}/"
    if clean_url.startswith(user_prefix):
        clean_url = clean_url[len(user_prefix):]
    elif clean_url.startswith("clips/"):
        clean_url = clean_url[6:]
    mp4_path = (manager.clips_dir / clean_url).resolve()
    if not str(mp4_path).startswith(str(manager.clips_dir.resolve())) or not mp4_path.exists():
        raise HTTPException(status_code=404, detail="Clip not found")

    creator_dir = mp4_path.parent
    out_name = f"{mp4_path.stem}_trim_{int(req.start_sec)}s_{int(req.end_sec)}s.mp4"
    out_path = creator_dir / out_name
    if out_path.exists():
        out_name = f"{mp4_path.stem}_trim_{int(time.time())}.mp4"
        out_path = creator_dir / out_name

    out_srt = out_path.with_suffix(".srt")
    ok, msg = trim_clip_file(
        mp4_path,
        out_path,
        start_sec=float(req.start_sec),
        end_sec=float(req.end_sec),
        srt_path=mp4_path.with_suffix(".srt"),
        out_srt_path=out_srt,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    src_title = mp4_path.with_suffix(".title")
    if src_title.exists():
        try:
            out_path.with_suffix(".title").write_text(src_title.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass

    return {
        "status": "ok",
        "message": msg,
        "clip_url": f"/clips/user_{user['id']}/{creator_dir.name}/{out_name}",
        "srt_url": f"/clips/user_{user['id']}/{creator_dir.name}/{out_srt.name}" if out_srt.exists() else None,
        "filename": out_name,
    }


@app.post("/api/videos/delete-session")
def api_delete_session_videos_post(req: dict, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    streamer_name = req.get("streamer", req.get("name", ""))
    success, msg = manager.delete_session_videos(streamer_name)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.delete("/api/clips/{clip_rel_path:path}")
def api_delete_clip(clip_rel_path: str, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.delete_clip(clip_rel_path)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.post("/api/clips/delete")
def api_delete_clip_post(req: dict, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    clip_path = req.get("clip_path", req.get("path", req.get("url", "")))
    success, msg = manager.delete_clip(clip_path)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.get("/api/status")
def api_status(user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    return manager.get_status()


@app.get("/api/jobs")
def api_list_jobs(user: dict = Depends(get_current_user)):
    return {"status": "ok", "jobs": get_user_jobs(user["id"])}


@app.get("/api/trash")
def api_list_trash(user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    return {"status": "ok", "items": manager.list_trash()}


@app.post("/api/trash/restore/{trash_id}")
def api_restore_trash(trash_id: str, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.restore_from_trash(trash_id)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.delete("/api/trash/{trash_id}")
def api_delete_trash_item(trash_id: str, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.delete_from_trash(trash_id)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.delete("/api/trash")
def api_empty_trash(user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    success, msg = manager.empty_trash()
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


class StorageCleanupRequest(BaseModel):
    clean_all_recordings: bool = False


@app.get("/api/storage/stats")
def api_storage_stats(user: dict = Depends(get_current_user)):
    return {"status": "ok", "stats": get_user_storage_stats(user["id"])}


@app.post("/api/storage/cleanup")
def api_storage_cleanup(req: StorageCleanupRequest, user: dict = Depends(get_current_user)):
    rec_hours = 0 if req.clean_all_recordings else REC_RETENTION_HOURS
    result = run_storage_cleanup(rec_hours=rec_hours, user_id=user["id"])
    return {"status": "ok", "cleanup": result, "stats": get_user_storage_stats(user["id"])}


@app.post("/api/open-folder")
@app.get("/api/open-folder")
def api_open_folder(user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    try:
        if sys.platform == "win32":
            os.startfile(manager.clips_dir)
        else:
            subprocess.Popen(["xdg-open", str(manager.clips_dir)])
        return {"status": "ok", "path": str(manager.clips_dir)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


class UniversalAISettingsRequest(BaseModel):
    api_link: str
    model: Optional[str] = None
    validate_connection: Optional[bool] = False


class AIDetectRequest(BaseModel):
    api_link: str


class AISettingsRequest(BaseModel):
    provider: Optional[str] = "gemini"
    gemini_api_key: Optional[str] = None
    gemini_model: Optional[str] = "gemini-1.5-flash"
    local_host: Optional[str] = "http://127.0.0.1:11434"
    local_model: Optional[str] = "gemma2:9b"
    universal_link: Optional[str] = None
    api_endpoint: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


class AITestRequest(BaseModel):
    provider: Optional[str] = None
    api_link: Optional[str] = None
    gemini_api_key: Optional[str] = None
    gemini_model: Optional[str] = "gemini-1.5-flash"
    local_host: Optional[str] = "http://127.0.0.1:11434"
    local_model: Optional[str] = "gemma2:9b"
    api_endpoint: Optional[str] = "https://api.openai.com/v1"
    api_key: Optional[str] = None
    model: Optional[str] = None


@app.post("/api/settings/ai/detect")
def api_detect_ai(req: AIDetectRequest, user: dict = Depends(get_current_user)):
    detection = parse_and_detect_ai_link(req.api_link)
    return {"status": "ok", "detection": _sanitize_detection(detection)}


@app.post("/api/settings/ai/universal")
def api_save_universal_ai(req: UniversalAISettingsRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"ai:{user['id']}", max_calls=20, window_sec=60)
    raw_link = (req.api_link or "").strip()
    _validate_ai_url(raw_link)
    if not raw_link:
        settings = load_settings(user["id"])
        provider = settings.get("provider", "builtin")
        model = (req.model or "").strip()
        updates = {}
        if model:
            if provider == "gemini":
                updates["gemini_model"] = model
            elif provider == "ollama":
                updates["local_model"] = model
            elif provider == "openai_compat":
                updates["model"] = model
        saved = save_settings(updates, user["id"]) if updates else settings
        return {
            "status": "ok",
            "message": f"Updated {provider} model to {model or 'default'}.",
            "detection": _sanitize_detection(parse_and_detect_ai_link(saved.get("universal_link", ""))),
            "settings": _sanitize_settings(saved),
        }

    detection = parse_and_detect_ai_link(raw_link)
    provider = detection["provider"]
    model = (req.model or detection.get("model") or "").strip()

    if req.validate_connection:
        if provider == "gemini":
            key = detection.get("api_key") or ""
            ok, msg = test_gemini_key(key, model or "gemini-1.5-flash")
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
        elif provider == "ollama":
            host = detection.get("endpoint") or "http://127.0.0.1:11434"
            ok, msg = test_ollama_model(model or "gemma2:9b", host)
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
        elif provider == "openai_compat":
            endpoint = detection.get("endpoint") or "https://api.openai.com/v1"
            key = detection.get("api_key") or ""
            ok, msg = test_openai_compat(endpoint, key, model or "gpt-4o-mini")
            if not ok:
                raise HTTPException(status_code=400, detail=msg)

    updates = {
        "provider": provider,
        "universal_link": raw_link,
    }
    if provider == "gemini":
        updates["gemini_api_key"] = detection.get("api_key", "").strip()
        if model:
            updates["gemini_model"] = model
    elif provider == "ollama":
        updates["local_host"] = detection.get("endpoint", "http://127.0.0.1:11434")
        if model:
            updates["local_model"] = model
    elif provider == "openai_compat":
        updates["api_endpoint"] = detection.get("endpoint", "https://api.openai.com/v1")
        updates["api_key"] = detection.get("api_key", "")
        if model:
            updates["model"] = model

    saved = save_settings(updates, user["id"])
    return {
        "status": "ok",
        "message": f"Connected to {detection['type_label']} ({model or 'default'}).",
        "detection": _sanitize_detection(detection),
        "settings": _sanitize_settings(saved)
    }


@app.get("/api/settings/ai")
def api_get_ai_settings(user: dict = Depends(get_current_user)):
    settings = load_settings(user["id"])
    raw_key = settings.get("gemini_api_key", "").strip()
    raw_api_key = settings.get("api_key", "").strip()
    masked = _mask_secret(raw_key)
    host = settings.get("local_host", "http://127.0.0.1:11434")
    installed_ollama_models = get_ollama_models(host)

    universal_link = settings.get("universal_link", "")
    if not universal_link:
        if raw_key:
            universal_link = raw_key
        elif settings.get("provider") == "ollama":
            universal_link = host
        elif settings.get("provider") == "openai_compat":
            universal_link = settings.get("api_endpoint", "")

    active_provider = settings.get("provider", "gemini" if raw_key else "ollama")
    masked_link = _mask_universal_link(universal_link, [raw_key, raw_api_key])
    has_saved_secret = bool(
        (active_provider == "gemini" and raw_key)
        or (active_provider == "openai_compat" and raw_api_key and raw_api_key != "lm-studio")
        or ("••••••••" in masked_link)
    )
    current_detection = _sanitize_detection(parse_and_detect_ai_link(universal_link))

    return {
        "provider": settings.get("provider", "gemini" if raw_key else "ollama"),
        "universal_link": masked_link,
        "masked_link": masked_link,
        "has_saved_secret": has_saved_secret,
        "detection": current_detection,
        "gemini_has_key": bool(raw_key),
        "gemini_masked_key": masked,
        "gemini_model": settings.get("gemini_model", "gemini-1.5-flash"),
        "local_host": host,
        "local_model": settings.get("local_model", "gemma2:9b"),
        "api_endpoint": settings.get("api_endpoint", "https://api.openai.com/v1"),
        "model": settings.get("model", "gpt-4o-mini"),
        "ollama_available": len(installed_ollama_models) > 0,
        "ollama_models": installed_ollama_models,
    }


@app.post("/api/settings/ai")
def api_save_ai_settings(req: AISettingsRequest, user: dict = Depends(get_current_user)):
    updates = {}
    if req.provider:
        updates["provider"] = req.provider
    if req.gemini_api_key is not None:
        updates["gemini_api_key"] = req.gemini_api_key.strip()
    if req.gemini_model:
        updates["gemini_model"] = req.gemini_model.strip()
    if req.local_host:
        updates["local_host"] = req.local_host.strip()
    if req.local_model:
        updates["local_model"] = req.local_model.strip()
    if req.universal_link is not None:
        updates["universal_link"] = req.universal_link.strip()
    if req.api_endpoint:
        updates["api_endpoint"] = req.api_endpoint.strip()
    if req.api_key is not None:
        updates["api_key"] = req.api_key.strip()
    if req.model:
        updates["model"] = req.model.strip()

    saved = save_settings(updates, user["id"])
    return {
        "status": "ok",
        "message": f"AI Settings saved (Provider: {saved.get('provider')}).",
        "settings": _sanitize_settings(saved)
    }


@app.post("/api/settings/ai/test")
def api_test_ai(req: AITestRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"ai:{user['id']}", max_calls=20, window_sec=60)
    if req.api_link:
        _validate_ai_url(req.api_link)
    if req.local_host:
        _validate_ai_url(req.local_host)
    if req.api_endpoint:
        _validate_ai_url(req.api_endpoint)
    provider = req.provider
    settings = load_settings(user["id"])
    if req.api_link:
        det = parse_and_detect_ai_link(req.api_link)
        provider = det["provider"]
        if provider == "gemini":
            key = det.get("api_key") or ""
            model = req.model or req.gemini_model or det.get("model") or "gemini-1.5-flash"
            ok, msg = test_gemini_key(key, model)
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
            return {"status": "ok", "message": msg}
        elif provider == "ollama":
            host = det.get("endpoint") or req.local_host or "http://127.0.0.1:11434"
            model = req.model or req.local_model or det.get("model") or "gemma2:9b"
            ok, msg = test_ollama_model(model, host)
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
            return {"status": "ok", "message": msg}
        elif provider == "openai_compat":
            endpoint = det.get("endpoint") or req.api_endpoint or "https://api.openai.com/v1"
            key = det.get("api_key") or req.api_key or ""
            model = req.model or det.get("model") or "gpt-4o-mini"
            ok, msg = test_openai_compat(endpoint, key, model)
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
            return {"status": "ok", "message": msg}
        elif provider == "builtin":
            return {"status": "ok", "message": "Built-in offline heuristic rule engine is ready (zero network needed)."}

    if not provider:
        provider = settings.get("provider", "builtin")

    if provider == "gemini":
        key = (req.gemini_api_key or "").strip() or settings.get("gemini_api_key", "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="No Gemini API key provided or saved.")
        model = req.model or req.gemini_model or settings.get("gemini_model") or "gemini-1.5-flash"
        ok, msg = test_gemini_key(key, model)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"status": "ok", "message": msg}
    elif provider == "ollama":
        host = (req.local_host or settings.get("local_host") or "http://127.0.0.1:11434").strip()
        model = (req.model or req.local_model or settings.get("local_model") or "gemma2:9b").strip()
        ok, msg = test_ollama_model(model, host)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"status": "ok", "message": msg}
    elif provider == "openai_compat":
        endpoint = (req.api_endpoint or settings.get("api_endpoint") or "https://api.openai.com/v1").strip()
        key = (req.api_key or settings.get("api_key") or "").strip()
        model = (req.model or settings.get("model") or "gpt-4o-mini").strip()
        ok, msg = test_openai_compat(endpoint, key, model)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"status": "ok", "message": msg}
    elif provider == "builtin":
        return {"status": "ok", "message": "Built-in offline heuristic rule engine is ready (zero network needed)."}
    else:
        raise HTTPException(status_code=400, detail=f"Unknown AI provider '{provider}'")


@app.get("/api/settings/ollama/models")
def api_get_ollama_models(host: Optional[str] = "http://127.0.0.1:11434", user: dict = Depends(get_current_user)):
    _validate_ai_url(host or "")
    models = get_ollama_models(host)
    return {"status": "ok", "models": models, "available": len(models) > 0}


class GeminiSettingsRequest(BaseModel):
    api_key: str
    model: Optional[str] = "gemini-1.5-flash"
    validate_key: Optional[bool] = False


class GeminiTestRequest(BaseModel):
    api_key: Optional[str] = None
    model: Optional[str] = "gemini-1.5-flash"


@app.get("/api/settings/gemini")
def api_get_gemini_settings(user: dict = Depends(get_current_user)):
    settings = load_settings(user["id"])
    raw_key = settings.get("gemini_api_key", "").strip()
    masked = _mask_secret(raw_key)
    return {
        "has_key": bool(raw_key),
        "masked_key": masked,
        "model": settings.get("gemini_model", "gemini-1.5-flash"),
        "status": "connected" if raw_key else "not_configured"
    }


@app.post("/api/settings/gemini")
def api_save_gemini_settings(req: GeminiSettingsRequest, user: dict = Depends(get_current_user)):
    key = req.api_key.strip()
    model = (req.model or "gemini-1.5-flash").strip()
    if not key:
        raise HTTPException(status_code=400, detail="Gemini API key cannot be empty.")
    if req.validate_key:
        ok, msg = test_gemini_key(key, model)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
    save_settings({"gemini_api_key": key, "gemini_model": model}, user["id"])
    masked = _mask_secret(key)
    return {
        "status": "ok",
        "message": f"Gemini API key saved successfully ({model}).",
        "has_key": True,
        "masked_key": masked,
        "model": model
    }


@app.post("/api/settings/gemini/test")
def api_test_gemini(req: GeminiTestRequest, user: dict = Depends(get_current_user)):
    key = (req.api_key or "").strip()
    if not key:
        settings = load_settings(user["id"])
        key = settings.get("gemini_api_key", "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="No Gemini API key provided or saved.")
    model = (req.model or "gemini-1.5-flash").strip()
    ok, msg = test_gemini_key(key, model)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.delete("/api/settings/gemini")
def api_delete_gemini_settings(user: dict = Depends(get_current_user)):
    save_settings({"gemini_api_key": ""}, user["id"])
    return {"status": "ok", "message": "Gemini API key removed."}


@app.get("/", response_class=HTMLResponse)
def index_page():
    return r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Clip Max - Viral Shorts Broadcast Studio</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800;900&family=JetBrains+Mono:wght@400;500;700&display=swap" rel="stylesheet">
  <style>
    body { background-color: #070709; color: #f4f4f5; font-family: 'Inter', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    .custom-scroll::-webkit-scrollbar { width: 5px; height: 5px; }
    .custom-scroll::-webkit-scrollbar-track { background: transparent; }
    .custom-scroll::-webkit-scrollbar-thumb { background: #27272a; border-radius: 4px; }
    .custom-scroll::-webkit-scrollbar-thumb:hover { background: #3f3f46; }
    .hero-glow {
      background: radial-gradient(circle at 50% 0%, rgba(99, 102, 241, 0.12) 0%, rgba(244, 63, 94, 0.05) 35%, rgba(7, 7, 9, 0.98) 75%);
    }
    .glass-card {
      background: rgba(18, 18, 22, 0.72);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid rgba(255, 255, 255, 0.08);
    }
    .glass-card-hover {
      transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1);
    }
    .glass-card-hover:hover {
      border-color: rgba(255, 255, 255, 0.18);
      box-shadow: 0 12px 40px rgba(0, 0, 0, 0.6);
      transform: translateY(-2px);
    }
    .live-badge-glow {
      box-shadow: 0 0 14px rgba(239, 35, 60, 0.85);
    }
  </style>
</head>
<body class="h-screen flex overflow-hidden select-none bg-[#070709] text-white font-sans antialiased">

  <!-- LEFT SIDEBAR: Minimalist Professional Suite -->
  <aside class="w-64 bg-[#09090b] border-r border-white/[0.08] flex flex-col p-3.5 space-y-3.5 shrink-0 overflow-y-auto custom-scroll shadow-2xl z-20">
    
    <!-- Brand Header -->
    <div class="flex items-center justify-between px-2 pt-1 pb-1">
      <div class="flex items-center gap-2.5">
        <div class="w-8 h-8 rounded-lg bg-white flex items-center justify-center text-black font-black text-xs tracking-tight shadow-md">
          CM
        </div>
        <div class="flex flex-col">
          <div class="flex items-center gap-1.5">
            <span class="font-bold text-white text-sm tracking-tight">Clip Max</span>
            <span class="text-[9px] uppercase tracking-wider font-semibold px-1.5 py-0.2 rounded bg-white/10 text-neutral-300 border border-white/10">STUDIO</span>
          </div>
          <span class="text-[10px] font-mono text-neutral-400">Broadcast Suite</span>
        </div>
      </div>
      <div class="w-2 h-2 rounded-full bg-emerald-400" title="System Online"></div>
    </div>

    <!-- Home Button -->
    <button onclick="switchView('HOME')" id="nav-btn-home"
      class="w-full bg-white text-black font-bold px-4 py-2.5 rounded-xl flex items-center gap-3 text-xs tracking-tight transition cursor-pointer shadow-sm">
      <svg class="w-4 h-4 fill-current" viewBox="0 0 24 24"><path d="M10 20v-6h4v6h5v-8h3L12 3 2 12h3v8z"/></svg>
      <span>Home Hub</span>
    </button>

    <!-- All Videos Button with Count Badge -->
    <button onclick="switchView('ALL')" id="nav-btn-all"
      class="w-full bg-[#121216] hover:bg-[#18181d] text-neutral-300 font-medium px-4 py-2 rounded-xl flex items-center justify-between text-xs transition cursor-pointer border border-white/[0.06] hover:border-white/10">
      <div class="flex items-center gap-3">
        <svg class="w-4 h-4 fill-neutral-400" viewBox="0 0 24 24"><path d="M18 4l2 4h-3l-2-4h-2l2 4h-3l-2-4H8l2 4H7L5 4H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V4h-4z"/></svg>
        <span>All Sessions</span>
      </div>
      <span id="all-videos-count-badge" class="font-mono text-[10px] bg-white/10 text-neutral-200 font-bold px-2 py-0.5 rounded-md border border-white/10">0</span>
    </button>

    <!-- Trash / Recovery Button -->
    <button onclick="openTrashModal()" id="nav-btn-trash"
      class="w-full bg-[#121216] hover:bg-[#18181d] text-neutral-400 hover:text-neutral-200 font-medium px-4 py-2 rounded-xl flex items-center justify-between text-xs transition cursor-pointer border border-white/[0.06] hover:border-white/10">
      <div class="flex items-center gap-3">
        <svg class="w-4 h-4 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
        <span>Trash</span>
      </div>
      <span id="trash-count-badge" class="font-mono text-[10px] bg-white/5 text-neutral-400 font-bold px-2 py-0.5 rounded-md border border-white/10">0</span>
    </button>

    <!-- Creators Section -->
    <div class="pt-2 space-y-2">
      <div class="px-2 text-neutral-400 text-[10px] font-bold tracking-wider uppercase flex items-center justify-between">
        <span>Active Creators</span>
        <span class="text-[9px] font-mono text-neutral-500">DVR MULTI</span>
      </div>

      <!-- Dynamic Creators List -->
      <div id="creators-sidebar-list" class="space-y-1.5">
        <!-- Populated dynamically via JS -->
      </div>

      <!-- + New Creator Button -->
      <button onclick="openNewCreatorModal()"
        class="w-full text-left px-3 py-2 rounded-xl text-xs font-medium text-neutral-300 hover:text-white bg-white/[0.02] hover:bg-white/[0.06] border border-white/[0.06] hover:border-white/15 transition flex items-center gap-2.5 cursor-pointer group">
        <span class="text-neutral-400 group-hover:text-white font-mono text-sm leading-none">+</span>
        <span>Add Creator</span>
      </button>
    </div>

    <!-- Recordings Folder Shortcut (Outside App Directory on Desktop) -->
    <div class="pt-3 border-t border-white/[0.06] space-y-1.5">
      <button onclick="openRecordingsFolder()"
        title="Open Recordings folder on Desktop in Windows Explorer"
        class="w-full text-left px-3 py-2 rounded-xl text-xs font-medium text-neutral-400 hover:text-white bg-white/[0.02] hover:bg-white/[0.06] border border-white/[0.06] hover:border-white/15 transition flex items-center justify-between cursor-pointer group">
        <div class="flex items-center gap-2">
          <svg class="w-3.5 h-3.5 fill-neutral-400 group-hover:fill-white transition" viewBox="0 0 24 24"><path d="M20 6h-8l-2-2H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2zm0 12H4V8h16v10z"/></svg>
          <span class="text-[11px] font-medium text-neutral-300 group-hover:text-white">Recordings</span>
        </div>
        <span class="text-[9px] font-mono text-neutral-400 uppercase font-semibold">DESKTOP</span>
      </button>

      <!-- Gemini AI Key Shortcut -->
      <button onclick="openGeminiModal()"
        title="Configure Google Gemini API key for AI viral titles"
        class="w-full text-left px-3 py-2 rounded-xl text-xs font-medium text-neutral-400 hover:text-white bg-white/[0.02] hover:bg-white/[0.06] border border-white/[0.06] hover:border-indigo-500/30 transition flex items-center justify-between cursor-pointer group">
        <div class="flex items-center gap-2">
          <svg class="w-3.5 h-3.5 fill-indigo-400 group-hover:fill-indigo-300 transition" viewBox="0 0 24 24"><path d="M19 9l1.25-2.75L23 5l-2.75-1.25L19 1l-1.25 2.75L15 5l2.75 1.25L19 9zm-7.5.5L9 4 6.5 9.5 1 12l5.5 2.5L9 20l2.5-5.5L17 12l-5.5-2.5zM19 15l-1.25 2.75L15 19l2.75 1.25L19 23l1.25-2.75L23 19l-2.75-1.25L19 15z"/></svg>
          <span class="text-[11px] font-medium text-neutral-300 group-hover:text-white">Gemini AI</span>
        </div>
        <span id="sidebar-gemini-badge" class="text-[9px] font-mono text-neutral-500 group-hover:text-indigo-300 uppercase font-semibold">KEY</span>
      </button>
    </div>

  </aside>

  <!-- MAIN VIEW CONTAINER -->
  <main class="flex-1 flex flex-col overflow-hidden relative bg-[#070709]">

    <!-- ========================================== -->
    <!-- VIEW 1: HOME (Ultra-Premium Broadcast Hub) -->
    <!-- ========================================== -->
    <div id="view-home" class="flex-1 overflow-y-auto custom-scroll bg-[#070709] text-white flex flex-col justify-between p-6 md:p-10 relative hero-glow">
      
      <!-- Top Bar: Title & Status Badges -->
      <div class="flex items-center justify-between z-10 flex-wrap gap-4">
        <div>
          <div class="flex items-center gap-2">
            <h1 class="text-xl md:text-2xl font-bold text-white tracking-tight">Broadcast Control Room</h1>
            <span class="bg-emerald-500/10 text-emerald-400 border border-emerald-500/20 text-[10px] font-mono font-medium px-2 py-0.5 rounded-md">ONLINE</span>
          </div>
          <p class="text-xs text-neutral-400 font-medium mt-0.5">Autonomous chat velocity spikes (<span class="font-mono text-neutral-200 font-semibold">1.82x</span>) &bull; Multi-stream DVR &bull; <span id="home-creator-count">4</span> creators tracked.</p>
        </div>

        <div class="flex items-center gap-2.5 flex-wrap">
          <!-- Account Badge & Logout -->
          <div id="user-account-pill" class="hidden flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-[#121216] border border-white/10 text-neutral-300">
            <span class="w-2 h-2 rounded-full bg-emerald-400"></span>
            <span id="current-username-label" class="font-semibold text-white"></span>
            <button onclick="logoutUser()" class="ml-1 text-[11px] text-neutral-400 hover:text-rose-400 cursor-pointer transition border-l border-white/10 pl-2">
              Sign out
            </button>
          </div>

          <!-- Gemini AI Key Button -->
          <button onclick="openGeminiModal()" id="btn-top-gemini"
            title="Configure Gemini API Key for viral title generation"
            class="flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-indigo-500/10 hover:bg-indigo-500/20 border border-indigo-500/30 text-indigo-300 transition cursor-pointer">
            <svg class="w-3.5 h-3.5 fill-indigo-400" viewBox="0 0 24 24"><path d="M19 9l1.25-2.75L23 5l-2.75-1.25L19 1l-1.25 2.75L15 5l2.75 1.25L19 9zm-7.5.5L9 4 6.5 9.5 1 12l5.5 2.5L9 20l2.5-5.5L17 12l-5.5-2.5zM19 15l-1.25 2.75L15 19l2.75 1.25L19 23l1.25-2.75L23 19l-2.75-1.25L19 15z"/></svg>
            <span id="top-gemini-label">Add Gemini Key</span>
          </button>

          <a href="https://github.com/k0l1n1/Clip-Max" target="_blank"
            class="flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-[#121216] border border-white/10 text-neutral-300 hover:text-white hover:bg-neutral-800 transition">
            <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z"/></svg>
            <span>GitHub</span>
          </a>

          <div class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-emerald-500/10 border border-emerald-500/30 text-emerald-300">
            <span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>
            <span class="font-semibold">Auto Push: ON</span>
          </div>

          <div class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-white/5 border border-white/10 text-neutral-300">
            <span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>
            <span>Live Sync 60fps</span>
          </div>
        </div>
      </div>

      <!-- Center Hero: Clean Minimal Input -->
      <div class="my-auto max-w-2xl mx-auto w-full z-10 py-8">
        <div class="text-center mb-6">
          <div class="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-white/[0.04] border border-white/10 text-[11px] font-mono text-neutral-300 mb-3">
            <span class="w-2 h-2 rounded-full bg-rose-500"></span>
            <span>Autonomous Clipping &bull; 9:16 Vertical Subtitles</span>
          </div>
          <h2 class="text-2xl md:text-4xl font-extrabold text-white tracking-tight">
            Clip Broadcast Streams
          </h2>
          <p class="text-neutral-400 text-xs md:text-sm mt-1.5 font-normal">
            Paste a Twitch, Kick, or YouTube stream link to generate captioned 9:16 vertical shorts.
          </p>
        </div>

        <!-- Main Input Card with Drag & Drop -->
        <div id="drop-zone"
          class="glass-card rounded-2xl p-4 flex flex-col gap-3 transition-all border border-white/10 hover:border-white/20">
          
          <!-- Input Row -->
          <div class="flex items-center gap-3 px-3 py-2 bg-black/50 rounded-xl border border-white/[0.08] focus-within:border-white/30 transition">
            <input id="home-input-link" type="text"
              placeholder="Paste Twitch, Kick or YouTube link (e.g. https://twitch.tv/tarik)"
              onkeydown="if(event.key==='Enter') makeClipsFromHome()"
              class="w-full text-sm text-white placeholder-neutral-500 focus:outline-none bg-transparent font-normal" />
          </div>

          <!-- Bottom Action Bar -->
          <div class="flex flex-wrap items-center justify-between gap-3 pt-2 border-t border-white/[0.08]">
            <div class="flex items-center gap-2 flex-wrap">
              
              <!-- Upload Video Button -->
              <input type="file" id="file-uploader" accept="video/*" class="hidden" onchange="handleFileUpload(event)" />
              <button onclick="document.getElementById('file-uploader').click()"
                class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-neutral-300 bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 transition cursor-pointer">
                <span>Upload Video</span>
              </button>

              <!-- Creator Selector Dropdown -->
              <div class="relative">
                <select id="home-select-creator"
                  class="px-3 py-1.5 rounded-lg text-xs font-medium text-neutral-300 bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 transition cursor-pointer outline-none appearance-none pr-6">
                  <option value="">No creator selected</option>
                </select>
              </div>

              <!-- Options Button (Quality, Threshold, Whisper) -->
              <button onclick="toggleOptionsDrawer()"
                class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-neutral-300 bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 transition cursor-pointer">
                <span>Tuning & Whisper</span>
              </button>
            </div>

            <!-- Make Clips Button -->
            <div class="flex items-center gap-3">
              <span class="text-xs text-neutral-500 hidden sm:inline">or drop video file</span>
              <button onclick="makeClipsFromHome()"
                class="bg-white text-black font-bold px-5 py-2 rounded-xl text-xs flex items-center gap-2 hover:bg-neutral-200 transition cursor-pointer">
                <span>Make Clips</span>
              </button>
            </div>
          </div>

          <!-- Options Drawer -->
          <div id="options-drawer" class="hidden pt-3 border-t border-white/[0.08] grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
            <div class="bg-black/40 p-2.5 rounded-lg border border-white/10">
              <span class="block text-neutral-400 font-medium mb-1 text-[11px]">Stream Quality</span>
              <select id="home-opt-quality" class="w-full bg-[#18181e] border border-white/10 rounded p-1 font-mono text-white text-xs">
                <option value="720p60,720p,best">720p60 (Default)</option>
                <option value="480p30,480p,best">480p (Fast)</option>
                <option value="1080p60,1080p,best">1080p60 (High)</option>
                <option value="best">Best Source</option>
              </select>
            </div>
            <div class="bg-black/40 p-2.5 rounded-lg border border-white/10">
              <span class="block text-neutral-400 font-medium mb-1 text-[11px]">Min Chat Count</span>
              <input id="home-opt-min" type="number" value="5" min="1" max="100" class="w-full bg-[#18181e] border border-white/10 rounded p-1 font-mono text-white text-xs" />
            </div>
            <div class="bg-black/40 p-2.5 rounded-lg border border-white/10">
              <span class="block text-neutral-400 font-medium mb-1 text-[11px]">Whisper Subtitles</span>
              <select id="home-opt-model" class="w-full bg-[#18181e] border border-white/10 rounded p-1 font-mono text-white text-xs">
                <option value="tiny">Tiny (Fastest)</option>
                <option value="base">Base (Balanced)</option>
                <option value="small">Small (High Accuracy)</option>
              </select>
            </div>
            <div class="bg-black/40 p-2.5 rounded-lg border border-white/10">
              <span class="block text-neutral-400 font-medium mb-1 text-[11px]">9:16 Clip Layout</span>
              <select id="home-opt-layout" class="w-full bg-[#18181e] border border-white/10 rounded p-1 font-mono text-white text-xs">
                <option value="blur">Blurred 9:16 (Default)</option>
                <option value="split">Split-Screen (Facecam + Game)</option>
              </select>
            </div>
            <div class="bg-black/40 p-2.5 rounded-lg border border-white/10 flex flex-col justify-between">
              <div>
                <span class="block text-neutral-400 font-medium mb-1 text-[11px]">Gemini AI Headlines</span>
                <span id="drawer-gemini-status" class="text-xs font-mono text-neutral-400">Not configured</span>
              </div>
              <button onclick="openGeminiModal()" class="mt-2 w-full bg-white/5 hover:bg-white/10 border border-white/10 text-neutral-200 hover:text-white rounded py-1 px-2 text-[11px] font-medium transition cursor-pointer">
                Configure Key &rarr;
              </button>
            </div>
          </div>

        </div>

        <!-- Active Background Job Queue Progress Bar -->
        <div id="active-jobs-bar" class="hidden mt-4 glass-card rounded-2xl p-3.5 border border-white/10 space-y-2">
          <div class="flex items-center justify-between text-[10px] font-mono uppercase tracking-wider text-neutral-400">
            <span>Processing Queue</span>
            <span id="active-jobs-count">0 active</span>
          </div>
          <div id="active-jobs-list" class="space-y-2"></div>
        </div>

      </div>

      <!-- Bottom 4 Stat Cards Row (Minimalist Design) -->
      <div class="grid grid-cols-2 md:grid-cols-4 gap-3 max-w-3xl mx-auto w-full z-10 pt-2">
        
        <div class="glass-card p-3.5 rounded-xl flex flex-col gap-1 border border-white/[0.07]">
          <span class="text-[10px] font-mono text-neutral-400 uppercase tracking-wider">Active Streams</span>
          <div id="stat-recording" class="text-2xl font-bold text-white">0</div>
        </div>

        <div class="glass-card p-3.5 rounded-xl flex flex-col gap-1 border border-white/[0.07]">
          <span class="text-[10px] font-mono text-neutral-400 uppercase tracking-wider">Clips Today</span>
          <div id="stat-clips-today" class="text-2xl font-bold text-white">0</div>
        </div>

        <div class="glass-card p-3.5 rounded-xl flex flex-col gap-1 border border-white/[0.07]">
          <span class="text-[10px] font-mono text-neutral-400 uppercase tracking-wider">Spike Multiplier</span>
          <div class="text-2xl font-bold text-white">1.82x</div>
        </div>

        <div class="glass-card p-3.5 rounded-xl flex flex-col gap-1 border border-white/[0.07]">
          <span class="text-[10px] font-mono text-neutral-400 uppercase tracking-wider">Pending Posts</span>
          <div class="text-2xl font-bold text-white">0</div>
        </div>

      </div>

    </div>

    <!-- ============================================================== -->
    <!-- VIEW 2: STREAMER PROFILE & STUDIO (Broadcast Control Room)    -->
    <!-- ============================================================== -->
    <div id="view-streamer" class="hidden flex-1 flex flex-col overflow-hidden bg-[#070709]">

      <!-- Streamer Profile Director Header Bar -->
      <div class="px-6 py-3 bg-[#09090b] border-b border-white/[0.08] flex items-center justify-between shrink-0 shadow-lg z-10 flex-wrap gap-3">
        <div class="flex items-center gap-3">
          <div class="relative">
            <img id="streamer-avatar-header" src="/static/avatars/ishowspeed.png"
              class="w-9 h-9 rounded-full object-cover border border-white/40 shadow-sm" />
            <div class="absolute -bottom-0.5 -right-0.5 w-2.5 h-2.5 rounded-full bg-emerald-500 border border-black"></div>
          </div>
          <div>
            <div class="flex items-center gap-2">
              <h2 id="streamer-name-header" class="text-sm font-bold text-white tracking-tight">Streamer Profile</h2>
              <!-- Red Live Badge -->
              <span id="streamer-live-badge" class="hidden bg-[#ef233c] text-white font-black text-[10px] px-2 py-0.5 rounded uppercase tracking-wider live-badge-glow border border-red-400/50">LIVE</span>
              <span id="streamer-platform-header" class="px-2 py-0.5 rounded text-[10px] font-mono font-medium bg-white/10 text-neutral-300 uppercase border border-white/10">TWITCH</span>
              <div id="streamer-status-pill" class="flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-mono bg-white/[0.04] text-neutral-400 border border-white/10">
                <span class="w-1.5 h-1.5 rounded-full bg-neutral-500"></span>
                <span>Standby</span>
              </div>
            </div>
            <p id="streamer-url-header" class="text-[11px] text-neutral-500 font-mono truncate max-w-sm mt-0.5">No active stream</p>
          </div>
        </div>

        <div class="flex items-center gap-2 flex-wrap">
          <!-- Manual Clip Action Button -->
          <button id="btn-manual-clip-streamer" onclick="triggerManualClip()"
            class="bg-white hover:bg-neutral-200 text-black font-bold px-3.5 py-1.5 rounded-lg text-xs flex items-center gap-2 cursor-pointer shadow-sm transition active:scale-95">
            <span id="label-clip-button">Cut Clip (30s)</span>
          </button>

          <!-- Custom Range Recording (Point A -> Point B) -->
          <button id="btn-custom-rec-start" onclick="toggleCustomRecording()"
            class="bg-[#18181e] hover:bg-[#22222a] text-neutral-200 hover:text-white border border-rose-500/30 font-medium px-3 py-1.5 rounded-lg text-xs flex items-center gap-2 cursor-pointer transition"
            title="Record custom video segment in background">
            <span class="w-2 h-2 rounded-full bg-rose-500"></span>
            <span id="label-custom-rec">Record Segment</span>
          </button>
          
          <button id="btn-custom-rec-stop" onclick="toggleCustomRecording()"
            class="hidden bg-rose-600 hover:bg-rose-700 text-white font-bold px-3 py-1.5 rounded-lg text-xs flex items-center gap-2 cursor-pointer transition animate-pulse"
            title="Click to stop and save custom video segment">
            <span class="w-2 h-2 rounded-full bg-white"></span>
            <span id="label-custom-rec-stop">Stop Segment (00:00)</span>
          </button>

          <!-- Start / Stop Primary Watcher -->
          <button id="btn-streamer-start" onclick="startStreamerWatcher()"
            class="bg-emerald-500 hover:bg-emerald-400 text-black font-bold px-3.5 py-1.5 rounded-lg text-xs transition cursor-pointer shadow-sm active:scale-95">
            Start Monitor
          </button>
          <button id="btn-streamer-stop" onclick="stopWatcher()"
            class="hidden bg-neutral-800 hover:bg-neutral-700 text-white font-medium px-3.5 py-1.5 rounded-lg text-xs transition cursor-pointer border border-neutral-600">
            Stop Monitor
          </button>

          <!-- Remove Creator Button -->
          <button id="btn-remove-streamer" onclick="removeCurrentCreator()"
            class="text-neutral-400 hover:text-red-400 border border-white/10 hover:border-red-500/30 px-2.5 py-1.5 rounded-lg text-xs flex items-center gap-1.5 transition cursor-pointer" title="Remove this creator">
            <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
            <span>Remove</span>
          </button>
        </div>
      </div>

      <!-- Studio Body Grid -->
      <div class="flex-1 p-5 grid grid-cols-1 xl:grid-cols-12 gap-5 overflow-y-auto custom-scroll">

        <!-- Left Column: Live Stream Player & Chat Frequency (8 cols) -->
        <div class="xl:col-span-8 flex flex-col gap-4">
          
          <!-- Stream Video Embed -->
          <div class="glass-card rounded-xl overflow-hidden flex flex-col border border-white/10">
            <div class="px-4 py-2 bg-[#09090b] border-b border-white/[0.08] flex items-center justify-between text-xs">
              <span class="text-neutral-300 font-medium flex items-center gap-2">
                <span id="player-live-dot" class="w-1.5 h-1.5 rounded-full bg-neutral-500"></span>
                <span class="font-semibold tracking-tight text-xs">Live Broadcast Feed</span>
                <span class="text-[10px] font-mono px-1.5 py-0.2 rounded bg-white/5 text-neutral-400 border border-white/10">60 FPS</span>
              </span>
              <div class="flex items-center gap-2">
                <span class="text-[10px] font-mono text-neutral-500">TIMECODE:</span>
                <span id="elapsed-timer" class="font-mono text-neutral-200 text-xs font-semibold">00:00:00</span>
              </div>
            </div>

            <div class="relative w-full aspect-video bg-black flex items-center justify-center">
              <div id="stream-placeholder" class="text-center p-8 text-neutral-500 flex flex-col items-center gap-1.5">
                <p class="text-xs text-neutral-400">Click <strong class="text-white">Start Monitor</strong> above to connect live stream.</p>
              </div>
              <iframe id="stream-frame" src="" class="w-full h-full border-0 hidden" allowfullscreen="true"></iframe>
            </div>
          </div>

          <!-- Real-Time Chat Frequency Radar Chart -->
          <div class="glass-card rounded-xl p-4 flex flex-col gap-2.5 border border-white/10">
            <div class="flex items-center justify-between flex-wrap gap-2">
              <div class="flex items-center gap-2">
                <h3 class="font-bold text-xs text-white tracking-wide uppercase">Chat Velocity</h3>
                <span id="chat-live-badge" class="flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-mono bg-white/5 text-neutral-300 border border-white/10">
                  <span class="w-1.5 h-1.5 rounded-full bg-white"></span>
                  <span id="chat-live-channel">Live Chat</span>
                </span>
              </div>

              <!-- Spike Formula Display Pill -->
              <div class="flex items-center gap-3 text-xs font-mono text-[11px]">
                <div class="flex items-center gap-1.5 px-2.5 py-0.5 rounded-md bg-neutral-900 border border-neutral-800 text-neutral-300">
                  <span class="text-neutral-400">Threshold:</span>
                  <span class="text-white font-semibold">10s count ≥ 1.82 × 3-min median</span>
                </div>
                <div class="flex items-center gap-1"><span class="w-2 h-2 rounded-sm bg-white"></span><span class="text-neutral-400">Messages</span></div>
                <div class="flex items-center gap-1"><span class="w-2.5 h-0.5 bg-neutral-400"></span><span class="text-neutral-400">Median</span></div>
                <div class="flex items-center gap-1"><span class="w-2.5 h-0.5 bg-neutral-500"></span><span class="text-neutral-400">Spike</span></div>
              </div>
            </div>
            <div class="h-40 w-full"><canvas id="chatChart"></canvas></div>
          </div>

          <!-- Activity Log -->
          <div class="glass-card rounded-xl p-3 flex flex-col gap-2 border border-white/10">
            <div class="flex items-center justify-between text-xs text-neutral-400 border-b border-white/[0.08] pb-1">
              <span class="font-bold text-neutral-300 uppercase tracking-wider text-[10px]">Activity Log</span>
              <span class="font-mono text-[10px] text-neutral-500">Auto-scrolling</span>
            </div>
            <div id="log-box" class="h-20 overflow-y-auto font-mono text-xs text-neutral-400 space-y-0.5 custom-scroll bg-black/50 p-2 rounded-lg border border-white/[0.04]">
              <div class="text-neutral-500">[System] Clip Max Studio online. Ready to clip.</div>
            </div>
          </div>

        </div>

        <!-- Right Column: 9:16 Vertical Video Player (4 cols) -->
        <div class="xl:col-span-4 flex flex-col gap-4">
          
          <div class="glass-card rounded-xl p-4 flex flex-col gap-2.5 border border-white/10">
            <div class="flex items-center justify-between">
              <h3 class="font-bold text-xs text-white uppercase tracking-wider">Vertical Player</h3>
              <span id="preview-badge" class="text-xs font-mono text-neutral-400 truncate max-w-[160px]">Select a clip</span>
            </div>

            <!-- Vertical Video Container -->
            <div class="relative w-full aspect-[9/16] max-h-[380px] bg-black rounded-xl border border-neutral-800 overflow-hidden mx-auto flex items-center justify-center group shadow-xl">
              <video id="clip-player" playsinline class="w-full h-full object-contain hidden"></video>

              <div id="player-placeholder" class="text-center p-6 text-neutral-500 flex flex-col items-center gap-1.5">
                <p class="text-xs text-neutral-400">Select any clip below to preview.</p>
              </div>

              <!-- Top Floating Header Badge -->
              <div id="clip-header-badge" class="hidden absolute top-[12%] inset-x-3 flex justify-center z-20 pointer-events-none transition-all">
                <div id="clip-header-title" class="bg-white text-black font-black text-xs px-3 py-1 rounded shadow-lg tracking-wide uppercase text-center truncate max-w-[90%]">
                  BEST FRIENDS FIGHT FOR MONEY
                </div>
              </div>

              <!-- Subtitle Banner Overlay -->
              <div id="sub-overlay" class="hidden absolute bottom-[12%] inset-x-2 text-center pointer-events-none z-20 transition-all">
                <span id="sub-text" class="inline-block text-[#FFE500] font-black text-base md:text-lg tracking-wider uppercase px-2 py-0.5"
                      style="text-shadow: 2.5px 2.5px 0 #000, -2.5px -2.5px 0 #000, 2.5px -2.5px 0 #000, -2.5px 2.5px 0 #000, 0 4px 10px rgba(0,0,0,0.95); font-family: system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
                  OH!
                </span>
              </div>
            </div>

            <!-- Controls Bar -->
            <div id="replay-controls" class="hidden flex flex-col gap-1.5 pt-1">
              
              <!-- Seekbar & Time Display -->
              <div class="flex items-center gap-2 text-[10px] font-mono text-neutral-400 px-1">
                <span id="time-current">0:00</span>
                <input type="range" id="seek-bar" min="0" max="100" value="0" step="0.1" oninput="onSeekChange(this.value)"
                  class="flex-1 accent-white h-1.5 bg-[#252528] rounded-lg cursor-pointer" />
                <span id="time-duration">0:00</span>
              </div>

              <!-- Playback Control Icons -->
              <div class="flex items-center justify-between px-2 pt-0.5">
                <button onclick="shuffleClip()" title="Shuffle" class="text-neutral-400 hover:text-white transition p-1 cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M10.59 9.17L5.41 4 4 5.41l5.17 5.17 1.42-1.41zM14.5 4l2.04 2.04L4 18.59 5.41 20 17.96 7.46 20 9.5V4h-5.5zm.33 9.41l-1.41 1.41 3.13 3.13L14.5 20H20v-5.5l-2.04 2.04-3.13-3.13z"/></svg>
                </button>

                <button onclick="prevClip()" title="Previous" class="text-neutral-400 hover:text-white transition p-1 cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 6h2v12H6zm3.5 6l8.5 6V6z"/></svg>
                </button>

                <button onclick="seekRelative(-10)" title="Rewind 10s" class="text-neutral-300 hover:text-white text-[11px] font-mono font-bold transition p-1 cursor-pointer">
                  -10s
                </button>

                <!-- Center Play/Pause White Circle -->
                <button onclick="togglePlay()" id="btn-main-play" title="Play/Pause"
                  class="w-9 h-9 rounded-full bg-white hover:bg-neutral-200 text-black active:scale-95 transition-transform flex items-center justify-center shadow cursor-pointer">
                  <span id="main-play-icon" class="text-xs font-bold ml-0.5">▶</span>
                </button>

                <button onclick="seekRelative(30)" title="Forward 30s" class="text-neutral-300 hover:text-white text-[11px] font-mono font-bold transition p-1 cursor-pointer">
                  +30s
                </button>

                <button onclick="nextClip()" title="Next" class="text-neutral-400 hover:text-white transition p-1 cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z"/></svg>
                </button>

                <button onclick="toggleLoop()" id="btn-player-loop" title="Toggle Loop" class="text-neutral-400 hover:text-white transition p-1 cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z"/></svg>
                </button>
              </div>

            </div>

            <!-- Download Action Links -->
            <div id="clip-actions" class="hidden flex items-center justify-between gap-2 pt-1 border-t border-white/[0.08]">
              <a id="btn-download-video" href="#" download class="flex-1 bg-white/5 hover:bg-white/10 border border-white/10 text-neutral-200 text-xs py-1.5 rounded-lg text-center font-medium transition">
                Download MP4
              </a>
              <a id="btn-download-srt" href="#" download class="flex-1 bg-white/5 hover:bg-white/10 border border-white/10 text-neutral-200 text-xs py-1.5 rounded-lg text-center font-medium transition">
                Download SRT
              </a>
            </div>

          </div>

          <!-- Generated Clips List for this Streamer -->
          <div class="glass-card rounded-xl p-4 flex flex-col gap-2.5 flex-1 border border-white/10">
            <div class="flex items-center justify-between border-b border-white/[0.08] pb-1.5">
              <div class="flex items-center gap-2">
                <h3 id="clips-heading" class="font-bold text-xs text-white uppercase tracking-wider">Clips</h3>
                <span id="filtered-count-badge" class="px-2 py-0.5 rounded-md text-[10px] font-mono bg-white/10 text-neutral-200 border border-white/10">0</span>
              </div>
              <span id="current-creator-filter-label" class="text-[11px] font-mono text-neutral-500">Clips</span>
            </div>

            <div id="clips-list" class="space-y-1.5 overflow-y-auto max-h-[260px] custom-scroll pr-1">
              <div class="text-center py-6 text-xs text-neutral-500">No clips yet for this creator.</div>
            </div>
          </div>

        </div>

      </div>

    </div>

    <!-- ============================================================== -->
    <!-- VIEW 3: ALL VIDEOS / SESSIONS (Cinematic Studio Pro Grid)       -->
    <!-- ============================================================== -->
    <div id="view-all-videos" class="hidden flex-1 overflow-y-auto custom-scroll bg-[#070709] text-white p-6 md:p-8 flex flex-col gap-6 hero-glow">

      <!-- Top Input Card with Options & Drop support -->
      <div id="all-drop-zone"
        class="glass-card rounded-2xl p-4 flex flex-col gap-3 shadow-xl border border-white/10">
        
        <!-- Input Row -->
        <div class="flex items-center gap-3 px-3 py-2 bg-black/50 rounded-xl border border-white/[0.08] focus-within:border-white/30 transition">
          <input id="all-input-link" type="text"
            placeholder="Paste Twitch, Kick or YouTube link to cut clips across any stream"
            onkeydown="if(event.key==='Enter') makeClipsFromAllVideos()"
            class="w-full text-sm text-white placeholder-neutral-500 focus:outline-none bg-transparent font-normal" />
        </div>

        <!-- Action Bar -->
        <div class="flex flex-wrap items-center justify-between gap-3 pt-2 border-t border-white/[0.08]">
          <div class="flex items-center gap-2 flex-wrap">
            <button onclick="document.getElementById('file-uploader').click()"
              class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-neutral-300 bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 transition cursor-pointer">
              <span>Upload Video</span>
            </button>

            <select id="all-select-creator"
              class="px-3 py-1.5 rounded-lg text-xs font-medium text-neutral-300 bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 transition cursor-pointer outline-none">
              <option value="">No creator selected</option>
            </select>

            <button onclick="toggleOptionsDrawer()"
              class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-neutral-300 bg-white/[0.06] hover:bg-white/[0.12] border border-white/10 transition cursor-pointer">
              <span>Options</span>
            </button>
          </div>

          <div class="flex items-center gap-3">
            <span class="text-xs text-neutral-500 hidden sm:inline">or drop video file</span>
            <button onclick="makeClipsFromAllVideos()"
              class="bg-white text-black font-bold px-5 py-2 rounded-xl text-xs flex items-center gap-2 hover:bg-neutral-200 transition cursor-pointer">
              <span>Make Clips</span>
            </button>
          </div>
        </div>

      </div>

      <!-- Recorded Sessions & Clips List -->
      <div id="all-sessions-container" class="space-y-6 pb-12">
        <!-- Rendered dynamically -->
      </div>

    </div>

  </main>


  <!-- MODAL: 9:16 Video Review Player (Subtitles + Replay + Loop + Controls) -->
  <div id="modal-review-player" class="hidden fixed inset-0 z-50 bg-black/85 backdrop-blur-md flex items-center justify-center p-4">
    <div class="bg-[#121214] border border-neutral-800 rounded-2xl p-4 max-w-md w-full shadow-2xl flex flex-col gap-3 relative">
      
      <!-- Modal Header -->
      <div class="flex items-center justify-between border-b border-neutral-800 pb-2">
        <h3 id="modal-review-title" class="font-bold text-xs text-white uppercase tracking-wider truncate max-w-xs">Clip Review</h3>
        <button onclick="closeReviewModal()" class="text-neutral-400 hover:text-white text-xl p-1 cursor-pointer leading-none">&times;</button>
      </div>

      <!-- 9:16 Vertical Video Container -->
      <div class="relative w-full aspect-[9/16] max-h-[420px] bg-black rounded-xl border border-neutral-800 overflow-hidden mx-auto flex items-center justify-center shadow-2xl">
        <video id="modal-video-player" playsinline class="w-full h-full object-contain"></video>

        <!-- Top Floating Headline Banner -->
        <div id="modal-header-badge" class="absolute top-[12%] inset-x-3 flex justify-center z-20 pointer-events-none transition-all">
          <div id="modal-header-title" class="bg-white text-black font-black text-xs px-3 py-1 rounded shadow-lg tracking-wide uppercase text-center truncate max-w-[90%]">
            BEST FRIENDS FIGHT FOR MONEY
          </div>
        </div>

        <!-- Lower Blur Yellow Subtitle Banner -->
        <div id="modal-sub-overlay" class="hidden absolute bottom-[12%] inset-x-2 text-center pointer-events-none z-20 transition-all">
          <span id="modal-sub-text" class="inline-block text-[#FFE500] font-black text-base md:text-lg tracking-wider uppercase px-2 py-0.5"
                style="text-shadow: 2.5px 2.5px 0 #000, -2.5px -2.5px 0 #000, 2.5px -2.5px 0 #000, -2.5px 2.5px 0 #000, 0 4px 10px rgba(0,0,0,0.95); font-family: system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
            OH!
          </span>
        </div>
      </div>

      <!-- Media Controls Bar -->
      <div class="flex flex-col gap-1.5 pt-0.5">
        <div class="flex items-center gap-2 text-[10px] font-mono text-neutral-400 px-1">
          <span id="modal-time-cur">0:00</span>
          <input type="range" id="modal-seek" min="0" max="100" value="0" step="0.1" oninput="onModalSeek(this.value)"
            class="flex-1 accent-white h-1.5 bg-[#252528] rounded-lg cursor-pointer" />
          <span id="modal-time-dur">0:00</span>
        </div>

        <div class="flex items-center justify-between px-3 pt-0.5">
          <button onclick="modalSeekRel(-10)" title="Rewind 10s" class="text-neutral-400 hover:text-white text-xs font-mono font-bold transition p-1 cursor-pointer">
            -10s
          </button>

          <button onclick="toggleModalPlay()" id="btn-modal-play"
            class="w-9 h-9 rounded-full bg-white hover:bg-neutral-200 text-black active:scale-95 transition-transform flex items-center justify-center shadow cursor-pointer">
            <span id="modal-play-icon" class="text-xs font-bold ml-0.5">▶</span>
          </button>

          <button onclick="modalSeekRel(10)" title="Forward 10s" class="text-neutral-400 hover:text-white text-xs font-mono font-bold transition p-1 cursor-pointer">
            +10s
          </button>

          <button onclick="toggleModalLoop()" id="btn-modal-loop" title="Toggle Loop" class="text-neutral-400 hover:text-white transition p-1 cursor-pointer">
            <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z"/></svg>
          </button>
        </div>
      </div>

      <!-- Trim Clip Controls -->
      <div class="p-2.5 rounded-xl bg-black/50 border border-neutral-800 space-y-2">
        <div class="flex items-center justify-between text-[11px] text-neutral-400">
          <span class="font-semibold text-neutral-300">Trim Clip (seconds)</span>
          <span id="trim-feedback" class="font-mono text-[10px] text-emerald-400 hidden"></span>
        </div>
        <div class="flex items-center gap-1.5 text-xs">
          <input id="trim-start-sec" type="number" min="0" step="0.5" value="0"
            class="w-16 bg-neutral-900 border border-neutral-700 rounded-lg px-2 py-1 text-xs text-white font-mono" />
          <button type="button" onclick="setTrimPoint('start')" class="px-2 py-1 rounded-lg bg-neutral-800 hover:bg-neutral-700 text-[10px] text-neutral-300 cursor-pointer">
            Set Start
          </button>
          <input id="trim-end-sec" type="number" min="0.5" step="0.5" value="30"
            class="w-16 bg-neutral-900 border border-neutral-700 rounded-lg px-2 py-1 text-xs text-white font-mono" />
          <button type="button" onclick="setTrimPoint('end')" class="px-2 py-1 rounded-lg bg-neutral-800 hover:bg-neutral-700 text-[10px] text-neutral-300 cursor-pointer">
            Set End
          </button>
          <button type="button" id="btn-modal-trim-save" onclick="trimModalClip()" class="ml-auto px-2.5 py-1 rounded-lg bg-indigo-500/20 hover:bg-indigo-500/30 border border-indigo-500/40 text-indigo-300 text-[11px] font-bold cursor-pointer transition">
            Save Trim
          </button>
        </div>
      </div>

      <!-- Action buttons -->
      <div class="flex items-center gap-2 pt-1 border-t border-neutral-800">
        <a id="btn-modal-dl-video" href="#" download class="flex-1 bg-neutral-800 hover:bg-neutral-700 border border-neutral-700 text-neutral-200 text-xs py-1.5 rounded-lg text-center font-medium transition">
          Download MP4
        </a>
        <button id="btn-modal-burn-export" onclick="exportCaptionedModalClip()" class="flex-1 bg-white hover:bg-neutral-200 text-black text-xs py-1.5 rounded-lg text-center font-bold transition cursor-pointer">
          Burn Captions MP4
        </button>
        <a id="btn-modal-dl-srt" href="#" download class="px-3 bg-neutral-800 hover:bg-neutral-700 border border-neutral-700 text-neutral-200 text-xs py-1.5 rounded-lg text-center font-medium transition">
          SRT
        </a>
        <button onclick="deleteModalClip()" title="Delete this video" class="p-2 bg-neutral-800 hover:bg-red-600/80 border border-neutral-700 text-white text-xs rounded-lg transition cursor-pointer">
          <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
        </button>
      </div>

    </div>
  </div>

  <!-- MODAL: + New Creator -->
  <div id="modal-new-creator" class="hidden fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="bg-[#121214] border border-neutral-800 rounded-2xl p-5 w-full max-w-sm shadow-2xl space-y-3.5">
      <div class="flex items-center justify-between border-b border-neutral-800 pb-2.5">
        <h3 class="font-bold text-sm text-white">Add New Creator</h3>
        <button onclick="closeNewCreatorModal()" class="text-neutral-400 hover:text-white text-lg cursor-pointer">&times;</button>
      </div>

      <div class="space-y-3">
        <div>
          <label class="block text-xs font-medium text-neutral-300 mb-1">Creator Name</label>
          <input id="modal-input-name" type="text" placeholder="e.g. Tarik, Pokimane, Shroud"
            class="w-full bg-black border border-neutral-700 rounded-lg px-3 py-2 text-xs text-white placeholder-neutral-500 focus:outline-none focus:border-white" />
        </div>

        <div>
          <label class="block text-xs font-medium text-neutral-300 mb-1">Platform</label>
          <select id="modal-select-platform" class="w-full bg-black border border-neutral-700 rounded-lg px-3 py-2 text-xs text-neutral-300 focus:outline-none focus:border-white">
            <option value="twitch">Twitch</option>
            <option value="youtube">YouTube</option>
            <option value="kick">Kick</option>
          </select>
        </div>

        <div>
          <label class="block text-xs font-medium text-neutral-300 mb-1">Channel Handle or URL</label>
          <input id="modal-input-handle" type="text" placeholder="e.g. tarik or https://kick.com/tarik"
            class="w-full bg-black border border-neutral-700 rounded-lg px-3 py-2 text-xs text-white placeholder-neutral-500 focus:outline-none focus:border-white" />
        </div>
      </div>

      <div class="flex items-center justify-end gap-2 pt-2 border-t border-neutral-800">
        <button onclick="closeNewCreatorModal()" class="px-3.5 py-1.5 rounded-lg text-xs font-medium text-neutral-400 hover:text-white transition cursor-pointer">Cancel</button>
        <button onclick="submitNewCreator()" class="bg-white hover:bg-neutral-200 text-black font-bold px-3.5 py-1.5 rounded-lg text-xs transition cursor-pointer">Add Creator</button>
      </div>
    </div>
  </div>

  <!-- MODAL: Universal AI Engine (Single Place for All API Links & Keys) -->
  <div id="modal-gemini-key" class="hidden fixed inset-0 z-50 bg-black/85 backdrop-blur-md flex items-center justify-center p-4">
    <div class="bg-[#0f1015] border border-white/15 rounded-3xl p-6 w-full max-w-lg shadow-2xl space-y-4">
      
      <!-- Modal Header -->
      <div class="flex items-center justify-between border-b border-white/10 pb-3.5">
        <div class="flex items-center gap-3">
          <div class="w-9 h-9 rounded-xl bg-gradient-to-br from-indigo-500/20 via-purple-500/20 to-emerald-500/20 border border-white/15 flex items-center justify-center text-indigo-300">
            <svg class="w-5 h-5 fill-current" viewBox="0 0 24 24"><path d="M19 9l1.25-2.75L23 5l-2.75-1.25L19 1l-1.25 2.75L15 5l2.75 1.25L19 9zm-7.5.5L9 4 6.5 9.5 1 12l5.5 2.5L9 20l2.5-5.5L17 12l-5.5-2.5zM19 15l-1.25 2.75L15 19l2.75 1.25L19 23l1.25-2.75L23 19l-2.75-1.25L19 15z"/></svg>
          </div>
          <div>
            <h3 class="font-extrabold text-sm text-white flex items-center gap-2">
              <span>Universal AI Titling Engine</span>
              <span id="header-engine-chip" class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 font-bold uppercase">Ready</span>
            </h3>
            <p class="text-[11px] text-neutral-400">One single place to paste any API link, key, or local endpoint</p>
          </div>
        </div>
        <button onclick="closeGeminiModal()" class="text-neutral-400 hover:text-white text-xl cursor-pointer leading-none">&times;</button>
      </div>

      <!-- SINGLE UNIVERSAL INPUT -->
      <div class="space-y-2">
        <label class="block font-semibold text-xs text-neutral-300 flex items-center justify-between">
          <span>API Link, Key, or Local Host URL</span>
          <span id="universal-active-pill" class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-white/5 border border-white/10 text-neutral-400">
            Auto-Detects All Types
          </span>
        </label>

        <div class="relative flex items-center">
          <div class="absolute left-3.5 text-neutral-500 pointer-events-none" id="universal-input-icon">
            <svg class="w-4 h-4 fill-current" viewBox="0 0 20 20"><path fill-rule="evenodd" d="M12.586 4.586a2 2 0 112.828 2.828l-3 3a2 2 0 01-2.828 0 1 1 0 00-1.414 1.414 4 4 0 005.656 0l3-3a4 4 0 00-5.656-5.656l-1.5 1.5a1 1 0 101.414 1.414l1.5-1.5zm-5 5a2 2 0 012.828 0 1 1 0 101.414-1.414 4 4 0 00-5.656 0l-3 3a4 4 0 105.656 5.656l1.5-1.5a1 1 0 10-1.414-1.414l-1.5 1.5a2 2 0 11-2.828-2.828l3-3z" clip-rule="evenodd"/></svg>
          </div>
          <input id="modal-input-universal-link" type="text"
            oninput="onUniversalLinkInput(this.value)"
            placeholder="Paste Gemini key (AIza...), Ollama URL (http://127.0.0.1:11434), OpenAI, or Groq..."
            class="w-full bg-black/80 border border-white/15 rounded-xl pl-10 pr-24 py-3 text-xs text-white placeholder-neutral-500 focus:outline-none focus:border-indigo-400 font-mono transition shadow-inner" />
          <div class="absolute right-2 flex items-center gap-1">
            <button type="button" onclick="pasteFromClipboard()" class="text-[10px] font-bold text-neutral-300 hover:text-white px-2 py-1 rounded-lg bg-white/10 hover:bg-white/15 cursor-pointer transition border border-white/10">
              PASTE
            </button>
            <button type="button" onclick="clearUniversalInput()" class="text-neutral-500 hover:text-rose-400 p-1 text-sm cursor-pointer" title="Clear input">
              &times;
            </button>
          </div>
        </div>
      </div>

      <!-- LIVE AUTO-DETECTION CARD -->
      <div id="universal-detect-card" class="p-3.5 rounded-2xl bg-white/[0.04] border border-white/10 text-xs transition flex items-center justify-between">
        <div class="flex items-center gap-3 overflow-hidden">
          <span id="detect-status-dot" class="w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse shrink-0"></span>
          <div class="overflow-hidden">
            <div class="flex items-center gap-2">
              <span id="detect-provider-title" class="font-bold text-white truncate">Local Ollama Engine</span>
              <span id="detect-provider-badge" class="text-[9px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 font-bold uppercase shrink-0">LOCAL</span>
            </div>
            <p id="detect-provider-desc" class="text-[11px] text-neutral-400 mt-0.5 truncate">Found at http://127.0.0.1:11434 &bull; Model: gemma2:9b</p>
          </div>
        </div>
        <button type="button" onclick="testUniversalAI()" id="btn-detect-test"
          class="shrink-0 bg-white/10 hover:bg-white/20 text-white font-semibold px-3 py-1.5 rounded-lg text-xs cursor-pointer transition border border-white/10 flex items-center gap-1">
          <span>Test</span>
        </button>
      </div>

      <!-- 1-CLICK QUICK PRESET CHIPS -->
      <div class="space-y-1.5">
        <div class="text-[10px] font-semibold text-neutral-400 uppercase tracking-wider">Quick Preset Buttons (Accepts All):</div>
        <div class="flex flex-wrap gap-1.5">
          <button type="button" onclick="fillPresetLink('ollama')"
            class="px-2.5 py-1 rounded-lg bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-300 border border-emerald-500/30 text-[11px] font-medium transition cursor-pointer flex items-center gap-1.5">
            <span>⚡ Local Ollama</span>
            <span class="text-[9px] font-mono opacity-70">11434</span>
          </button>
          <button type="button" onclick="fillPresetLink('gemini')"
            class="px-2.5 py-1 rounded-lg bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-300 border border-indigo-500/30 text-[11px] font-medium transition cursor-pointer flex items-center gap-1.5">
            <span>💎 Google Gemini</span>
            <span class="text-[9px] font-mono opacity-70">Cloud</span>
          </button>
          <button type="button" onclick="fillPresetLink('lmstudio')"
            class="px-2.5 py-1 rounded-lg bg-purple-500/10 hover:bg-purple-500/20 text-purple-300 border border-purple-500/30 text-[11px] font-medium transition cursor-pointer flex items-center gap-1.5">
            <span>🧠 LM Studio</span>
            <span class="text-[9px] font-mono opacity-70">1234</span>
          </button>
          <button type="button" onclick="fillPresetLink('openrouter')"
            class="px-2.5 py-1 rounded-lg bg-sky-500/10 hover:bg-sky-500/20 text-sky-300 border border-sky-500/30 text-[11px] font-medium transition cursor-pointer flex items-center gap-1.5">
            <span>🚀 OpenRouter / Groq</span>
          </button>
          <button type="button" onclick="fillPresetLink('builtin')"
            class="px-2.5 py-1 rounded-lg bg-white/5 hover:bg-white/10 text-neutral-300 border border-white/10 text-[11px] font-medium transition cursor-pointer flex items-center gap-1.5">
            <span>⚙ Built-in Offline</span>
          </button>
        </div>
      </div>

      <!-- DYNAMIC MODEL SELECTION -->
      <div id="universal-model-container" class="space-y-1.5">
        <div class="flex items-center justify-between text-xs">
          <label class="font-medium text-neutral-300">Target Model</label>
          <span id="model-count-label" class="text-[10px] font-mono text-neutral-400">Auto-Detected</span>
        </div>
        <div class="flex items-center gap-2">
          <select id="universal-select-model" onchange="onModelSelectChange(this.value)"
            class="w-full bg-black/70 border border-white/15 rounded-xl px-3 py-2 text-xs text-neutral-200 focus:outline-none focus:border-indigo-400 cursor-pointer font-mono">
            <option value="gemma2:9b">gemma2:9b (Installed Local)</option>
          </select>
          <input id="universal-custom-model" type="text" placeholder="Or custom model name..."
            class="hidden w-1/2 bg-black/70 border border-white/15 rounded-xl px-3 py-2 text-xs text-white font-mono" />
        </div>
      </div>

      <!-- FEEDBACK MESSAGE ALERT BOX -->
      <div id="universal-feedback" class="hidden p-3 rounded-xl text-xs font-mono"></div>

      <!-- ACTION FOOTER -->
      <div class="flex items-center justify-between pt-3 border-t border-white/10">
        <button type="button" onclick="resetToBuiltin()" class="text-xs text-neutral-400 hover:text-rose-400 font-medium transition cursor-pointer">
          Reset to Built-in Offline
        </button>
        <div class="flex items-center gap-2">
          <button type="button" onclick="closeGeminiModal()" class="px-3.5 py-2 rounded-xl text-xs font-semibold text-neutral-400 hover:text-white transition cursor-pointer">
            Cancel
          </button>
          <button type="button" onclick="saveUniversalAI()" id="btn-universal-save"
            class="bg-white hover:bg-neutral-200 text-black font-bold px-5 py-2 rounded-xl text-xs transition cursor-pointer shadow-lg hover:shadow-white/20">
            Save & Connect
          </button>
        </div>
      </div>

    </div>
  </div>

  <script>
    let currentView = 'HOME';
    let activeCreator = null;
    let chartInstance = null;
    let selectedClip = null;
    let currentParsedSubtitles = [];
    let isLooping = false;
    let allClipsData = [];
    let allCreatorsData = [];
    let activeWatcherTarget = '';

    function initChart() {
      const canvas = document.getElementById('chatChart');
      if (!canvas) return;
      const ctx = canvas.getContext('2d');
      chartInstance = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: [],
          datasets: [
            {
              type: 'bar',
              label: 'Messages',
              data: [],
              backgroundColor: 'rgba(255, 255, 255, 0.85)',
              borderColor: 'rgba(255, 255, 255, 1)',
              borderWidth: 1,
              borderRadius: 4,
              order: 2
            },
            {
              type: 'line',
              label: '3m Median',
              data: [],
              borderColor: 'rgba(212, 212, 216, 0.9)',
              borderWidth: 2,
              pointRadius: 0,
              fill: false,
              tension: 0.1,
              order: 1
            },
            {
              type: 'line',
              label: 'Threshold',
              data: [],
              borderColor: 'rgba(255, 255, 255, 0.45)',
              borderWidth: 2,
              borderDash: [5, 5],
              pointRadius: 0,
              fill: false,
              tension: 0.1,
              order: 0
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          scales: {
            x: {
              grid: { color: 'rgba(255, 255, 255, 0.05)' },
              ticks: { color: '#a1a1aa', font: { size: 10 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 12 }
            },
            y: {
              beginAtZero: true,
              suggestedMax: 8,
              grid: { color: 'rgba(255, 255, 255, 0.05)' },
              ticks: { color: '#a1a1aa', font: { size: 10 }, precision: 0 }
            }
          },
          plugins: { legend: { display: false } }
        }
      });
    }

    // View Routing: 'HOME' | 'STREAMER' | 'ALL'
    function switchView(viewName, creatorData = null) {
      currentView = viewName;
      const homeView = document.getElementById('view-home');
      const streamerView = document.getElementById('view-streamer');
      const homeBtn = document.getElementById('nav-btn-home');
      const allBtn = document.getElementById('nav-btn-all');

      const activeBtnClass = "w-full bg-gradient-to-r from-white via-neutral-100 to-neutral-200 text-black font-extrabold px-4 py-3 rounded-2xl flex items-center gap-3.5 text-sm shadow-[0_0_20px_rgba(255,255,255,0.2)] transition cursor-pointer";
      const inactiveBtnClass = "w-full bg-[#121216]/80 hover:bg-[#1a1a20] text-neutral-400 hover:text-white font-semibold px-4 py-2.5 rounded-2xl flex items-center justify-between text-sm transition cursor-pointer border border-white/[0.06] hover:border-white/10";

      if (viewName === 'HOME') {
        homeView.classList.remove('hidden');
        streamerView.classList.add('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        homeBtn.className = activeBtnClass;
        allBtn.className = inactiveBtnClass;
      } else if (viewName === 'STREAMER') {
        homeView.classList.add('hidden');
        streamerView.classList.remove('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        homeBtn.className = "w-full bg-[#121216]/80 hover:bg-[#1a1a20] text-neutral-400 hover:text-white font-semibold px-4 py-3 rounded-2xl flex items-center gap-3.5 text-sm transition cursor-pointer border border-white/[0.06]";
        allBtn.className = inactiveBtnClass;

        if (creatorData) {
          setupStreamerProfile(creatorData);
        }
        if (!chartInstance) initChart();
      } else if (viewName === 'ALL') {
        homeView.classList.add('hidden');
        streamerView.classList.add('hidden'); document.getElementById('view-all-videos')?.classList.add('hidden');
        const allVideosView = document.getElementById('view-all-videos');
        if (allVideosView) allVideosView.classList.remove('hidden');

        homeBtn.className = "w-full bg-[#121216]/80 hover:bg-[#1a1a20] text-neutral-400 hover:text-white font-semibold px-4 py-3 rounded-2xl flex items-center gap-3.5 text-sm transition cursor-pointer border border-white/[0.06]";
        allBtn.className = "w-full bg-gradient-to-r from-white via-neutral-100 to-neutral-200 text-black font-extrabold px-4 py-2.5 rounded-2xl flex items-center justify-between text-sm transition cursor-pointer shadow-[0_0_20px_rgba(255,255,255,0.2)]";
        activeCreator = 'ALL';
        renderAllVideosView();
      }
    }

    function setupStreamerProfile(c) {
      activeCreator = c.name;
      activeWatcherTarget = c.handle || c.name;

      document.getElementById('streamer-name-header').textContent = c.name;
      const liveBadge = document.getElementById('streamer-live-badge');
      if (liveBadge) {
        if (c.is_live) liveBadge.classList.remove('hidden');
        else liveBadge.classList.add('hidden');
      }
      document.getElementById('streamer-avatar-header').src = c.avatar || `/static/avatars/ishowspeed.png`;
      document.getElementById('streamer-platform-header').textContent = (c.platform || 'TWITCH').toUpperCase();
      document.getElementById('streamer-url-header').textContent = c.handle || c.name;
      document.getElementById('current-creator-filter-label').textContent = `${c.name} Clips`;

      updatePlayerEmbed(c.handle || c.name);
      renderClipsList();

      // Immediately connect live chat velocity monitoring to this creator
      fetch('/api/creators/select', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: c.name })
      }).then(() => pollStatus()).catch(e => console.error(e));
    }

    // Home Card Action: Paste link and Click Make Clips -> Redirects to Streamer Profile & Starts
    async function makeClipsFromHome() {
      const link = document.getElementById('home-input-link').value.trim();
      const creatorDropdown = document.getElementById('home-select-creator').value;

      let target = link || creatorDropdown;
      if (!target) {
        alert("Please paste a Twitch, YouTube or Kick link, or select a creator.");
        return;
      }

      // Find or create creator info
      let matchedCreator = allCreatorsData.find(c => c.handle === target || c.name.toLowerCase() === target.toLowerCase() || target.includes(c.name.toLowerCase()));
      if (!matchedCreator) {
        let name = target.split('/').pop().replace(/[@?#].*/, '') || "Streamer";
        let platform = target.includes("youtube") ? "youtube" : (target.includes("kick") ? "kick" : "twitch");
        matchedCreator = { name: name, handle: target, platform: platform, avatar: `/static/avatars/ishowspeed.png` };
      }

      // 1. Redirect to Streamer View
      switchView('STREAMER', matchedCreator);

      // 2. Start Watching automatically
      startStreamerWatcher(target);
    }

    async function startStreamerWatcher(targetOverride = null) {
      const target = targetOverride || activeWatcherTarget;
      if (!target) return;

      const minMsgs = parseInt(document.getElementById('home-opt-min').value) || 5;
      const quality = document.getElementById('home-opt-quality').value || "720p60,720p,best";
      const model = document.getElementById('home-opt-model').value || "tiny";
      const layout = document.getElementById('home-opt-layout')?.value || "blur";

      updatePlayerEmbed(target);

      try {
        const res = await fetch('/api/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            target: target,
            min_messages: minMsgs,
            quality: quality,
            whisper_model: model,
            layout: layout
          })
        });
        const data = await res.json();
        pollStatus();
      } catch (err) {
        console.error("Start watcher error:", err);
      }
    }

    async function stopWatcher(targetOverride = null) {
      const target = targetOverride || activeCreator;
      try {
        await fetch('/api/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target: target })
        });
        pollStatus();
      } catch (err) {
        console.error("Stop watcher error:", err);
      }
    }

    // Manual Clipping Action: Works with 10s wait buffer feedback
    async function triggerManualClip() {
      const btn = document.getElementById('btn-manual-clip-streamer');
      const label = document.getElementById('label-clip-button');
      
      try {
        label.textContent = "Requesting Clip...";
        const res = await fetch('/api/clip-now', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target: activeCreator })
        });
        const data = await res.json();

        if (!res.ok) {
          alert(data.detail || "Manual clip failed.");
          label.textContent = "Cut Clip Now (Manual)";
          return;
        }

        // Live countdown visual feedback for 12 seconds buffer
        let countdown = 12;
        btn.classList.add('animate-pulse');
        const interval = setInterval(() => {
          countdown--;
          if (countdown > 0) {
            label.textContent = `Rendering 9:16 (${countdown}s buffer)...`;
          } else {
            clearInterval(interval);
            btn.classList.remove('animate-pulse');
            label.textContent = "Clip Ready!";
            setTimeout(() => {
              label.textContent = "Cut Clip (30s)";
            }, 3000);
            pollStatus();
          }
        }, 1000);

      } catch (err) {
        alert("Error triggering manual clip: " + err);
        label.textContent = "Cut Clip Now (Manual)";
      }
    }

    // Custom Range Recording Action (Point A to Point B)
    async function toggleCustomRecording() {
      const curCreatorObj = allCreatorsData.find(c => c.name.toLowerCase() === (activeCreator || '').toLowerCase());
      const isCustomRecActive = curCreatorObj ? curCreatorObj.is_custom_recording : false;

      if (!isCustomRecActive) {
        // Start Point A
        try {
          const res = await fetch('/api/custom-record/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: activeCreator })
          });
          const data = await res.json();
          pollStatus();
        } catch (err) {
          console.error("Start custom rec error:", err);
        }
      } else {
        // Stop Point B and save
        try {
          const res = await fetch('/api/custom-record/stop', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ target: activeCreator })
          });
          const data = await res.json();
          pollStatus();
        } catch (err) {
          console.error("Stop custom rec error:", err);
        }
      }
    }

    // Video File Upload Support (Drag & Drop or File Picker)
    async function handleFileUpload(event) {
      const file = event.target.files[0];
      if (!file) return;
      uploadVideoFile(file);
    }

    async function uploadVideoFile(file) {
      const creator = activeCreator && activeCreator !== 'ALL' ? activeCreator : (document.getElementById('home-select-creator').value || "uploads");
      const model = document.getElementById('home-opt-model').value || "tiny";
      const layout = document.getElementById('home-opt-layout')?.value || "blur";
      
      const formData = new FormData();
      formData.append("file", file);
      formData.append("creator", creator);
      formData.append("whisper_model", model);
      formData.append("layout", layout);

      alert(`Uploading '${file.name}' to creator '${creator}' for 9:16 vertical conversion...`);

      try {
        const res = await fetch('/api/upload-video', {
          method: 'POST',
          body: formData
        });
        const data = await res.json();
        if (res.ok) {
          switchView('STREAMER', { name: creator, handle: creator, platform: "upload" });
          pollStatus();
        } else {
          alert(`Upload error: ${data.detail || 'Failed'}`);
        }
      } catch (err) {
        alert("Upload network error: " + err);
      }
    }

    // Drag and Drop handling on Home Card
    const dropZone = document.getElementById('drop-zone');
    if (dropZone) {
      ['dragenter', 'dragover'].forEach(name => {
        dropZone.addEventListener(name, (e) => { e.preventDefault(); dropZone.classList.add('border-black', 'bg-neutral-100'); });
      });
      ['dragleave', 'drop'].forEach(name => {
        dropZone.addEventListener(name, (e) => { e.preventDefault(); dropZone.classList.remove('border-black', 'bg-neutral-100'); });
      });
      dropZone.addEventListener('drop', (e) => {
        const dt = e.dataTransfer;
        const files = dt.files;
        if (files.length > 0) uploadVideoFile(files[0]);
      });
    }

    function toggleOptionsDrawer() {
      const drawer = document.getElementById('options-drawer');
      drawer.classList.toggle('hidden');
    }

    async function pollStatus() {
      if (!isAuthenticated) return;
      try {
        const res = await fetch('/api/status');
        if (res.status === 401) {
          handleUnauthorized();
          return;
        }
        if (!res.ok) return;
        const data = await res.json();
        updateUI(data);
      } catch (err) {
        console.error("Status poll error:", err);
      }
    }

    function renderJobsBar(jobs) {
      const bar = document.getElementById('active-jobs-bar');
      const list = document.getElementById('active-jobs-list');
      const countEl = document.getElementById('active-jobs-count');
      if (!bar || !list) return;
      if (!jobs || jobs.length === 0) {
        bar.classList.add('hidden');
        return;
      }
      bar.classList.remove('hidden');
      const activeCount = jobs.filter(j => j.status === 'queued' || j.status === 'running').length;
      if (countEl) countEl.textContent = activeCount > 0 ? `${activeCount} running` : 'Completed';
      list.innerHTML = jobs.map(j => {
        const badgeColor = j.status === 'error'
          ? 'text-rose-400 bg-rose-500/10 border-rose-500/30'
          : (j.status === 'done'
            ? 'text-emerald-400 bg-emerald-500/10 border-emerald-500/30'
            : 'text-indigo-300 bg-indigo-500/10 border-indigo-500/30');
        const fillColor = j.status === 'error' ? 'bg-rose-500' : (j.status === 'done' ? 'bg-emerald-500' : 'bg-indigo-500');
        return `
          <div class="space-y-1">
            <div class="flex items-center justify-between text-xs gap-2">
              <span class="font-medium text-white truncate">${escapeHtml(j.label)}</span>
              <div class="flex items-center gap-2 shrink-0">
                <span class="text-[10px] text-neutral-400 font-mono">${escapeHtml(j.message || '')}</span>
                <span class="text-[9px] font-mono px-1.5 py-0.5 rounded border uppercase ${badgeColor}">${escapeHtml(j.status)} ${j.progress}%</span>
              </div>
            </div>
            <div class="w-full h-1.5 rounded-full bg-white/10 overflow-hidden">
              <div class="h-full ${fillColor} transition-all duration-300" style="width: ${Number(j.progress) || 0}%"></div>
            </div>
          </div>
        `;
      }).join('');
    }

    function updateUI(data) {
      allClipsData = data.clips || [];
      allCreatorsData = data.creators || [];
      allSessionsData = data.sessions || [];

      // 1. Home stats update
      document.getElementById('stat-recording').textContent = data.recording_count !== undefined ? data.recording_count : (data.is_running ? "1" : "0");
      document.getElementById('stat-clips-today').textContent = allClipsData.length;
      document.getElementById('home-creator-count').textContent = allCreatorsData.length;
      document.getElementById('all-videos-count-badge').textContent = allClipsData.length;
      const trashBadge = document.getElementById('trash-count-badge');
      if (trashBadge && data.trash_count !== undefined) {
        trashBadge.textContent = data.trash_count;
      }

      // Gemini & Local AI Indicator update
      if (data.ai_active_label) {
        updateAISummaryBadges(data.ai_provider, data.ai_active_label, data.gemini_configured);
      }

      // Background Job Queue Progress Bar
      renderJobsBar(data.jobs || []);

      // 2. Streamer header state
      const streamerPill = document.getElementById('streamer-status-pill');
      const btnStart = document.getElementById('btn-streamer-start');
      const btnStop = document.getElementById('btn-streamer-stop');
      const timer = document.getElementById('elapsed-timer');
      const liveDot = document.getElementById('player-live-dot');

      const curCreatorObj = allCreatorsData.find(c => c.name.toLowerCase() === (activeCreator || '').toLowerCase());
      const isCurRecording = curCreatorObj ? curCreatorObj.is_recording : data.is_running;

      if (isCurRecording) {
        streamerPill.className = "flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-red-950/80 text-red-200 border border-red-800 shadow-sm";
        streamerPill.innerHTML = `<span class="w-2 h-2 rounded-full bg-red-500 animate-ping"></span><span class="font-bold">RECORDING #${escapeHtml(activeCreator)}</span>`;
        btnStart.classList.add('hidden');
        btnStop.classList.remove('hidden');
        liveDot.className = "w-2 h-2 rounded-full bg-red-500 animate-pulse";

        const hrs = String(Math.floor(data.elapsed_seconds / 3600)).padStart(2, '0');
        const mins = String(Math.floor((data.elapsed_seconds % 3600) / 60)).padStart(2, '0');
        const secs = String(data.elapsed_seconds % 60).padStart(2, '0');
        timer.textContent = `${hrs}:${mins}:${secs}`;
      } else {
        streamerPill.className = "flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-neutral-900 text-neutral-400 border border-neutral-800";
        streamerPill.innerHTML = `<span class="w-2 h-2 rounded-full bg-neutral-600"></span><span>Standby</span>`;
        btnStart.classList.remove('hidden');
        btnStop.classList.add('hidden');
        liveDot.className = "w-2 h-2 rounded-full bg-neutral-600";
        timer.textContent = "00:00:00";
      }

      // Update streamer live badge
      const liveBadge = document.getElementById('streamer-live-badge');
      if (liveBadge) {
        if (curCreatorObj && curCreatorObj.is_live) liveBadge.classList.remove('hidden');
        else liveBadge.classList.add('hidden');
      }

      // Update Custom Range Recording button state
      const btnCustomStart = document.getElementById('btn-custom-rec-start');
      const btnCustomStop = document.getElementById('btn-custom-rec-stop');
      const labelCustomStop = document.getElementById('label-custom-rec-stop');
      const isCustomRecActive = curCreatorObj ? curCreatorObj.is_custom_recording : (data.custom_rec_active || false);
      const customSec = curCreatorObj ? (curCreatorObj.custom_rec_elapsed || 0) : (data.custom_rec_elapsed || 0);

      if (btnCustomStart && btnCustomStop) {
        if (isCustomRecActive) {
          btnCustomStart.classList.add('hidden');
          btnCustomStop.classList.remove('hidden');
          const m = String(Math.floor(customSec / 60)).padStart(2, '0');
          const s = String(customSec % 60).padStart(2, '0');
          if (labelCustomStop) labelCustomStop.textContent = `⏹ Stop & Save Segment (${m}:${s})`;
        } else {
          btnCustomStart.classList.remove('hidden');
          btnCustomStop.classList.add('hidden');
        }
      }

      // 3. Chart update
      if (data.bucket_history && data.bucket_history.length > 0) {
        if (!chartInstance) initChart();
        if (chartInstance) {
          chartInstance.data.labels = data.bucket_history.map(b => b.time);
          chartInstance.data.datasets[0].data = data.bucket_history.map(b => b.count);
          chartInstance.data.datasets[0].backgroundColor = data.bucket_history.map(b => 
            b.is_spike ? 'rgba(255, 255, 255, 1)' : (b.is_live ? 'rgba(212, 212, 216, 0.95)' : 'rgba(255, 255, 255, 0.8)')
          );
          chartInstance.data.datasets[1].data = data.bucket_history.map(b => b.median);
          chartInstance.data.datasets[2].data = data.bucket_history.map(b => b.threshold);
          chartInstance.update();
        }
      }

      // Live Chat Badge update
      const liveChan = document.getElementById('chat-live-channel');
      if (liveChan) {
        const plat = (data.platform || 'TWITCH').toUpperCase();
        const target = data.target_name || activeCreator || 'LIVE';
        liveChan.textContent = `${plat}: #${target}`;
      }

      // 4. Log Box
      const logBox = document.getElementById('log-box');
      if (data.logs && data.logs.length > 0) {
        logBox.innerHTML = data.logs.map(l => `<div class="leading-relaxed">${escapeHtml(l)}</div>`).join('');
        logBox.scrollTop = logBox.scrollHeight;
      }

      // 5. Sidebar creators list
      updateSidebarCreators(allCreatorsData);

      // 6. Home dropdown creator selector
      updateHomeCreatorDropdown(allCreatorsData);

      // 7. Clips List
      renderClipsList();
    }

    function updateSidebarCreators(creators) {
      const container = document.getElementById('creators-sidebar-list');
      if (!container) return;

      if (!creators || creators.length === 0) {
        container.innerHTML = `<div class="text-xs text-neutral-500 px-3 py-2">No creators yet.</div>`;
        return;
      }

      container.innerHTML = creators.map(c => {
        const isSelected = (currentView === 'STREAMER' && (activeCreator || '').toLowerCase() === c.name.toLowerCase());
        const activeClass = isSelected
          ? 'bg-white/10 text-white shadow-[0_0_15px_rgba(255,255,255,0.08)] border border-white/15'
          : 'text-neutral-400 hover:text-white hover:bg-white/[0.04] border border-transparent';

        return `
          <div onclick="onSidebarCreatorClick('${escapeHtml(c.name)}')"
            class="flex items-center justify-between px-2.5 py-2 rounded-xl text-sm font-medium transition cursor-pointer group ${activeClass}">
            <div class="flex items-center gap-2.5 overflow-hidden">
              <div class="relative shrink-0">
                <img src="${c.avatar}" onerror="this.src='https://ui-avatars.com/api/?name=${encodeURIComponent(c.name)}&background=27272a&color=ffffff'"
                  class="w-7 h-7 rounded-full object-cover shrink-0 border ${c.is_recording ? 'border-red-500 ring-2 ring-red-500 animate-pulse' : (c.is_live ? 'border-red-500 ring-2 ring-red-500/40' : 'border-neutral-800')}" />
                ${c.is_recording ? `
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-500 border border-black rounded-full animate-ping"></span>
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-500 border border-black rounded-full"></span>
                ` : (c.is_live ? `
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-600 border border-black rounded-full animate-ping"></span>
                  <span class="absolute -bottom-0.5 -right-0.5 w-2 h-2 bg-red-600 border border-black rounded-full"></span>
                ` : '')}
              </div>
              <span class="truncate text-xs font-semibold">${escapeHtml(c.name)}</span>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              ${c.is_custom_recording ? `
                <span class="bg-neutral-800 text-neutral-300 font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono border border-neutral-700" title="Custom recording in progress">
                  REC-SEG
                </span>
              ` : ''}
              ${c.is_recording ? `
                <span class="bg-red-600 text-white font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono" title="Recording & clipping in progress">
                  REC
                </span>
              ` : (c.is_live ? `
                <span class="bg-[#ef233c] text-white font-bold text-[9px] px-1.5 py-0.5 rounded uppercase tracking-wider font-mono border border-red-400/50">
                  LIVE
                </span>
              ` : '')}
              ${c.clip_count > 0 ? `<span class="text-[10px] font-mono font-bold text-neutral-400 bg-white/5 border border-white/10 px-1.5 py-0.5 rounded">${c.clip_count}</span>` : ''}
              <button onclick="event.stopPropagation(); removeCreator('${escapeHtml(c.name)}')"
                title="Remove creator"
                class="opacity-0 group-hover:opacity-100 p-1 hover:text-red-400 text-neutral-500 rounded transition cursor-pointer">
                <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
              </button>
            </div>
          </div>
        `;
      }).join('');
    }

    function updateHomeCreatorDropdown(creators) {
      ['home-select-creator', 'all-select-creator'].forEach(id => {
        const select = document.getElementById(id);
        if (!select) return;
        const cur = select.value;
        select.innerHTML = `<option value="">No creator selected</option>` + creators.map(c => `
          <option value="${escapeHtml(c.handle || c.name)}" ${cur === (c.handle || c.name) ? 'selected' : ''}>
            ${c.is_live ? '[LIVE] ' : ''}${escapeHtml(c.name)} (${(c.platform || 'Twitch').toUpperCase()})
          </option>
        `).join('');
      });
    }

    function onSidebarCreatorClick(name) {
      const c = allCreatorsData.find(item => item.name === name);
      if (c) {
        switchView('STREAMER', c);
      }
    }

    function renderClipsList() {
      const clipsList = document.getElementById('clips-list');
      const countBadge = document.getElementById('filtered-count-badge');
      if (!clipsList) return;

      const filtered = (!activeCreator || activeCreator === 'ALL')
        ? allClipsData
        : allClipsData.filter(c => c.streamer === activeCreator);

      if (countBadge) countBadge.textContent = filtered.length;

      if (filtered.length === 0) {
        clipsList.innerHTML = `<div class="text-center py-6 text-xs text-neutral-500">No clips found for ${activeCreator || 'this creator'}.</div>`;
        return;
      }

      clipsList.innerHTML = filtered.map(c => `
        <div onclick="playClip('${c.url}', '${c.srt_url || ''}', '${escapeHtml(c.name)}', '${escapeHtml(c.headline || '')}')"
          class="p-2.5 rounded-lg border border-neutral-800/80 hover:border-neutral-600 bg-[#121215] hover:bg-[#18181c] transition flex items-center justify-between cursor-pointer group text-left">
          <div class="truncate pr-2">
            <div class="text-xs font-medium text-neutral-200 truncate group-hover:text-white">${c.name}</div>
            <div class="text-[10px] text-neutral-500 font-mono mt-0.5">${c.streamer} &bull; ${c.created_at} &bull; ${c.size_mb} MB ${c.has_srt ? '&bull; <span class="text-neutral-300 font-semibold">SRT</span>' : ''}</div>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button onclick="event.stopPropagation(); deleteSingleClip('${c.url}')" title="Delete clip" class="opacity-0 group-hover:opacity-100 p-1 hover:text-red-400 text-neutral-500 rounded transition cursor-pointer">
              <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
            </button>
            <span class="text-xs text-neutral-500 group-hover:text-white font-mono transition">&rarr;</span>
          </div>
        </div>
      `).join('');
    }

    async function playClip(videoUrl, srtUrl, clipName, headline = null) {
      selectedClip = clipName;
      const player = document.getElementById('clip-player');
      const placeholder = document.getElementById('player-placeholder');
      const badge = document.getElementById('preview-badge');
      const replayBar = document.getElementById('replay-controls');
      const actions = document.getElementById('clip-actions');
      const btnVideo = document.getElementById('btn-download-video');
      const btnSrt = document.getElementById('btn-download-srt');
      const subOverlay = document.getElementById('sub-overlay');
      const headerBadge = document.getElementById('clip-header-badge');
      const headerTitle = document.getElementById('clip-header-title');

      badge.textContent = clipName;
      player.src = videoUrl;
      player.loop = isLooping;
      player.classList.remove('hidden');
      placeholder.classList.add('hidden');
      replayBar.classList.remove('hidden');
      actions.classList.remove('hidden');

      const found = allClipsData.find(c => c.name === clipName || c.url === videoUrl);
      const cleanTitle = clipName.replace(/_\d{8}_\d{6}.*/, '').replace(/clip_\d+_.*/, '').replace(/_/g, ' ').toUpperCase();
      const displayTitle = headline || (found && found.headline) || cleanTitle || "BEST FRIENDS FIGHT FOR MONEY";
      headerTitle.textContent = displayTitle;
      headerBadge.classList.remove('hidden');

      btnVideo.href = videoUrl;
      if (srtUrl) {
        btnSrt.href = srtUrl;
        btnSrt.classList.remove('hidden');
        loadSubtitles(srtUrl);
      } else {
        btnSrt.classList.add('hidden');
        subOverlay.classList.add('hidden');
        currentParsedSubtitles = [];
      }

      try {
        await player.play();
        document.getElementById('main-play-icon').textContent = "⏸";
      } catch (err) {
        document.getElementById('main-play-icon').textContent = "▶";
      }

      player.onloadedmetadata = () => {
        const dur = player.duration || 0;
        document.getElementById('time-duration').textContent = formatSeconds(dur);
        document.getElementById('seek-bar').value = 0;
      };

      player.ontimeupdate = () => {
        const cur = player.currentTime || 0;
        const dur = player.duration || 1;
        document.getElementById('time-current').textContent = formatSeconds(cur);
        document.getElementById('seek-bar').value = ((cur / dur) * 100).toFixed(1);

        if (currentParsedSubtitles.length > 0) {
          const activeSub = currentParsedSubtitles.find(s => cur >= s.start && cur <= s.end);
          const subText = document.getElementById('sub-text');
          if (activeSub) {
            subText.textContent = activeSub.text.toUpperCase();
            subOverlay.classList.remove('hidden');
          } else {
            subOverlay.classList.add('hidden');
          }
        }
      };

      player.onended = () => {
        if (!isLooping) {
          document.getElementById('main-play-icon').textContent = "↺";
        }
      };
    }

    function togglePlay() {
      const player = document.getElementById('clip-player');
      if (player.paused) {
        player.play();
        document.getElementById('main-play-icon').textContent = "⏸";
      } else {
        player.pause();
        document.getElementById('main-play-icon').textContent = "▶";
      }
    }

    function seekRelative(sec) {
      const player = document.getElementById('clip-player');
      if (!player.src) return;
      player.currentTime = Math.max(0, Math.min(player.duration || 0, player.currentTime + sec));
    }

    function onSeekChange(percent) {
      const player = document.getElementById('clip-player');
      if (!player.duration) return;
      player.currentTime = (percent / 100) * player.duration;
    }

    function toggleLoop() {
      const player = document.getElementById('clip-player');
      isLooping = !isLooping;
      player.loop = isLooping;
      const btn = document.getElementById('btn-player-loop');
      if (isLooping) {
        btn.className = "text-white font-bold transition p-1 cursor-pointer scale-110";
      } else {
        btn.className = "text-neutral-400 hover:text-white transition p-1 cursor-pointer";
      }
    }

    function prevClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      let idx = list.findIndex(c => c.name === selectedClip);
      if (idx <= 0) idx = list.length - 1;
      else idx -= 1;
      const c = list[idx];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function nextClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      let idx = list.findIndex(c => c.name === selectedClip);
      if (idx === -1 || idx >= list.length - 1) idx = 0;
      else idx += 1;
      const c = list[idx];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function shuffleClip() {
      const list = getFilteredClips();
      if (list.length === 0) return;
      const rnd = Math.floor(Math.random() * list.length);
      const c = list[rnd];
      playClip(c.url, c.srt_url || '', c.name, c.headline);
    }

    function getFilteredClips() {
      return (!activeCreator || activeCreator === 'ALL')
        ? allClipsData
        : allClipsData.filter(c => c.streamer === activeCreator);
    }

    function formatSeconds(sec) {
      if (isNaN(sec)) return "0:00";
      const m = Math.floor(sec / 60);
      const s = Math.floor(sec % 60);
      return `${m}:${String(s).padStart(2, '0')}`;
    }

    async function loadSubtitles(srtUrl) {
      try {
        const res = await fetch(srtUrl);
        if (!res.ok) return;
        const srtText = await res.text();
        currentParsedSubtitles = parseSRT(srtText);
      } catch (err) {
        console.error("Subtitle error:", err);
      }
    }

    function parseSRT(srt) {
      const items = [];
      const blocks = srt.trim().replace(/\r\n/g, '\n').split('\n\n');

      for (const block of blocks) {
        const lines = block.split('\n');
        if (lines.length >= 2) {
          const timeLine = lines[1].includes('-->') ? lines[1] : (lines[0].includes('-->') ? lines[0] : null);
          if (!timeLine) continue;
          const [startStr, endStr] = timeLine.split('-->').map(s => s.trim());
          const textLines = lines.slice(lines.indexOf(timeLine) + 1).join(' ').trim();

          const startSec = timeToSeconds(startStr);
          const endSec = timeToSeconds(endStr);
          if (startSec !== null && endSec !== null && textLines) {
            items.push({ start: startSec, end: endSec, text: textLines });
          }
        }
      }
      return items;
    }

    function timeToSeconds(tStr) {
      const m = tStr.match(/(\\d+):(\\d+):(\\d+)[,.](\\d+)/);
      if (!m) return null;
      return parseInt(m[1]) * 3600 + parseInt(m[2]) * 60 + parseInt(m[3]) + parseInt(m[4]) / 1000;
    }

    function updatePlayerEmbed(target) {
      const frame = document.getElementById('stream-frame');
      const placeholder = document.getElementById('stream-placeholder');
      const t = target.trim();
      if (!t) return;

      const isYt = t.includes("youtube.com") || t.includes("youtu.be");
      const isKick = t.includes("kick.com");

      if (isYt) {
        let vidId = null;
        const m1 = t.match(/[?&]v=([a-zA-Z0-9_-]{11})/);
        const m2 = t.match(/(?:youtu\.be\/|\/live\/|\/embed\/)([a-zA-Z0-9_-]{11})/);
        if (m1) vidId = m1[1];
        else if (m2) vidId = m2[1];

        if (vidId) {
          frame.src = `https://www.youtube.com/embed/${vidId}?autoplay=1`;
        }
      } else if (isKick) {
        const clean = t.replace(/^https?:\/\/(?:www\.)?kick\.com\//i, '').replace(/[@#]/g, '');
        frame.src = `https://player.kick.com/${clean}`;
      } else {
        const clean = t.replace(/^https?:\/\/(?:www\.)?twitch\.tv\//i, '').replace(/[@#]/g, '');
        frame.src = `https://player.twitch.tv/?channel=${clean}&parent=localhost&parent=127.0.0.1&muted=false`;
      }

      placeholder.classList.add('hidden');
      frame.classList.remove('hidden');
    }

    async function openRecordingsFolder() {
      try {
        await fetch('/api/open-folder', { method: 'POST' });
      } catch (err) {
        console.error("Error opening recordings folder:", err);
      }
    }

    // Modal controls for + New Creator
    function openNewCreatorModal() {
      document.getElementById('modal-new-creator').classList.remove('hidden');
      document.getElementById('modal-input-name').focus();
    }

    function closeNewCreatorModal() {
      document.getElementById('modal-new-creator').classList.add('hidden');
    }

    async function submitNewCreator() {
      const name = document.getElementById('modal-input-name').value.trim();
      const platform = document.getElementById('modal-select-platform').value;
      const handle = document.getElementById('modal-input-handle').value.trim() || name;

      if (!name) {
        alert("Please enter a creator name.");
        return;
      }

      try {
        const res = await fetch('/api/creators', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: name, handle: handle, platform: platform })
        });
        const data = await res.json();
        if (res.ok) {
          closeNewCreatorModal();
          pollStatus();
          onSidebarCreatorClick(name);
        } else {
          alert(`Error: ${data.detail || 'Could not add creator'}`);
        }
      } catch (err) {
        alert("Connection error adding creator: " + err);
      }
    }

    async function removeCreator(name) {
      if (!name) return;
      // Automatically remove creator without confirmation or notification
      allCreatorsData = allCreatorsData.filter(c => c.name.toLowerCase() !== name.toLowerCase());
      updateSidebarCreators(allCreatorsData);
      if (activeCreator === name) {
        switchView('HOME');
      }

      try {
        await fetch(`/api/creators/${encodeURIComponent(name)}`, {
          method: 'DELETE'
        });
        pollStatus();
      } catch (err) {
        console.error("Error removing creator:", err);
        pollStatus();
      }
    }

    function removeCurrentCreator() {
      if (activeCreator && activeCreator !== 'ALL') {
        removeCreator(activeCreator);
      }
    }

    async function deleteSessionVideos(streamerName) {
      if (!streamerName) return;
      // Automatically remove session videos without confirmation or notification
      allSessionsData = allSessionsData.filter(s => s.streamer.toLowerCase() !== streamerName.toLowerCase());
      renderAllVideosView();

      try {
        await fetch(`/api/videos/session/${encodeURIComponent(streamerName)}`, {
          method: 'DELETE'
        });
        pollStatus();
      } catch (err) {
        console.error("Error deleting video list:", err);
        pollStatus();
      }
    }

    async function deleteSingleClip(clipUrl) {
      if (!clipUrl) return;
      // Automatically remove single clip without confirmation or notification
      allClipsData = allClipsData.filter(c => c.url !== clipUrl);
      allSessionsData.forEach(s => {
        if (s.clips) {
          s.clips = s.clips.filter(c => c.url !== clipUrl);
          s.clip_count = s.clips.length;
        }
      });
      renderClipsList();
      renderAllVideosView();

      try {
        await fetch(`/api/clips/${encodeURIComponent(clipUrl)}`, {
          method: 'DELETE'
        });
        pollStatus();
      } catch (err) {
        console.error("Error deleting clip:", err);
        pollStatus();
      }
    }

    function escapeHtml(str) {
      if (!str) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }


    let allSessionsData = [];
    let modalParsedSubs = [];
    let modalLooping = false;

    function renderAllVideosView() {
      const container = document.getElementById('all-sessions-container');
      if (!container) return;

      if (!allSessionsData || allSessionsData.length === 0) {
        container.innerHTML = `
          <div class="text-center py-16 glass-card rounded-2xl border border-white/10">
            <p class="text-sm font-semibold text-white">No recorded broadcast sessions yet.</p>
            <p class="text-xs text-neutral-500 mt-1">Paste a stream link above or start monitoring creators to generate clips.</p>
          </div>
        `;
        return;
      }

      container.innerHTML = allSessionsData.map(session => `
        <div class="glass-card rounded-3xl p-5 shadow-2xl space-y-4 border border-white/10">
          
          <!-- Session Header Card (Cinematic Studio Header) -->
          <div class="bg-black/50 rounded-2xl border border-white/[0.08] p-3.5 shadow-lg flex items-center justify-between">
            <div class="flex items-center gap-4 overflow-hidden">
              <div class="relative w-32 md:w-40 aspect-video rounded-xl bg-neutral-900 overflow-hidden shrink-0 shadow-md cursor-pointer group border border-white/10"
                   onclick="openReviewModal('${session.recording_url || session.clips[0].url}', '${session.clips[0].srt_url || ''}', '${escapeHtml(session.title)}')">
                <img src="${session.thumb}" onerror="this.src='https://ui-avatars.com/api/?name=${encodeURIComponent(session.streamer)}&background=18181b&color=ffffff'" class="w-full h-full object-cover group-hover:scale-105 transition" />
                ${session.is_live ? `
                  <span class="absolute top-1.5 left-1.5 bg-[#ef233c] text-white font-black text-[9px] px-2 py-0.5 rounded uppercase tracking-wider live-badge-glow z-10 animate-pulse border border-red-400/50">
                    LIVE
                  </span>
                ` : ''}
                <span class="absolute bottom-1 right-1 bg-black/85 text-white font-mono text-[10px] font-bold px-1.5 py-0.5 rounded shadow border border-white/10">
                  ${session.duration.split(' ')[0]}
                </span>
                <div class="absolute inset-0 bg-black/40 opacity-0 group-hover:opacity-100 transition flex items-center justify-center text-white text-xs font-bold">
                  ▶ Review
                </div>
              </div>
              <div class="overflow-hidden">
                <div class="flex items-center gap-2.5 truncate">
                  ${session.is_live ? `
                    <span class="bg-[#ef233c] text-white font-black text-[10px] px-2 py-0.5 rounded uppercase tracking-wider live-badge-glow animate-pulse shrink-0 border border-red-400/50">
                      LIVE
                    </span>
                  ` : ''}
                  <h3 class="font-black text-sm md:text-base text-white truncate">${escapeHtml(session.title)}</h3>
                </div>
                <p class="text-xs text-neutral-400 font-medium truncate mt-1">
                  <span class="text-white font-bold">${session.streamer}</span> &bull; <span class="font-mono text-amber-300">${session.category || (session.platform ? session.platform.toUpperCase() : 'Twitch')}</span> &bull; ${session.duration} &bull; <span class="text-white font-bold">${session.clip_count} clips</span> &bull; recorded today
                </p>
              </div>
            </div>

            <!-- Header Action Icons -->
            <div class="flex items-center gap-2.5 text-neutral-400 shrink-0">
              <div class="flex items-center gap-1.5 px-3 py-1 rounded-full bg-[#052e16]/80 border border-emerald-500/40 text-[11px] font-mono text-emerald-400 font-bold shadow-sm select-none" title="Auto-push is active for this session">
                <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 20 20"><path fill-rule="evenodd" d="M16.707 5.293a1 1 0 010 1.414l-8 8a1 1 0 01-1.414 0l-4-4a1 1 0 011.414-1.414L8 12.586l7.293-7.293a1 1 0 011.414 0z" clip-rule="evenodd"/></svg>
                <span>Auto Push: ON</span>
              </div>
              <a href="${session.recording_url || session.clips[0].url}" download title="Download Full Stream Recording" class="p-2 hover:text-white hover:bg-white/10 rounded-xl transition cursor-pointer">
                <svg class="w-4 h-4 fill-current" viewBox="0 0 24 24"><path d="M19.35 10.04C18.67 6.59 15.64 4 12 4 9.11 4 6.6 5.64 5.35 8.04 2.34 8.36 0 10.91 0 14c0 3.31 2.69 6 6 6h13c2.76 0 5-2.24 5-5 0-2.64-2.05-4.78-4.65-4.96zM17 13l-5 5-5-5h3V9h4v4h3z"/></svg>
              </a>
              <button onclick="deleteSessionVideos('${escapeHtml(session.streamer)}')" title="Delete video list (keeps creator)" class="p-2 hover:text-rose-400 hover:bg-white/10 rounded-xl transition cursor-pointer">
                <svg class="w-4 h-4 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
              </button>
            </div>
          </div>

          <!-- Horizontal Grid of 9:16 Shorts Cards (Cinematic Studio Cards) -->
          <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-3.5">
            ${session.clips.map(c => `
              <div onclick="openReviewModal('${c.url}', '${c.srt_url || ''}', '${escapeHtml(c.headline || session.streamer.toUpperCase())}')"
                class="aspect-[9/16] rounded-2xl overflow-hidden relative shadow-lg hover:shadow-[0_0_25px_rgba(255,255,255,0.15)] border border-white/10 cursor-pointer group bg-black transition-all hover:scale-[1.03]">
                
                <!-- 9:16 Background Video with Blurred Extension -->
                <video src="${c.url}" playsinline muted preload="metadata" class="w-full h-full object-contain pointer-events-none"></video>

                <!-- Top-Left High-Contrast Score Badge (e.g. 85, 90) -->
                <div class="absolute top-2.5 left-2.5 z-10 pointer-events-none">
                  <span class="bg-black/90 text-white border border-white/30 font-black text-xs px-2 py-0.5 rounded-lg shadow-md tracking-tight">
                    ${c.score}
                  </span>
                </div>

                <!-- Top-Right Duration Badge (e.g. 0:17) -->
                <div class="absolute top-2.5 right-2.5 z-10 pointer-events-none">
                  <span class="bg-black/90 text-white border border-white/20 font-bold text-[10px] px-2 py-0.5 rounded-md shadow-md font-mono">
                    ${c.duration_str}
                  </span>
                </div>

                <!-- Top Floating White Headline Banner (Centered Upper Third) -->
                <div class="absolute top-11 inset-x-2 z-10 flex justify-center pointer-events-none">
                  <div class="bg-white text-black font-black text-[11px] px-3 py-1 rounded-md shadow-2xl uppercase tracking-wider text-center max-w-[85%] truncate">
                    ${escapeHtml(c.headline || session.streamer.toUpperCase())}
                  </div>
                </div>

                <!-- Hover Play Icon Overlay -->
                <div class="absolute inset-0 bg-black/25 opacity-0 group-hover:opacity-100 transition flex items-center justify-center z-20">
                  <div class="w-10 h-10 rounded-full bg-white/95 text-neutral-900 flex items-center justify-center shadow-lg font-bold">
                    ▶
                  </div>
                </div>

                <!-- Hover Delete Single Video Button -->
                <button onclick="event.stopPropagation(); deleteSingleClip('${c.url}')" title="Delete this video" class="absolute bottom-2.5 right-2.5 z-30 opacity-0 group-hover:opacity-100 p-1.5 bg-black/80 hover:bg-red-600 text-white rounded-lg transition shadow-md cursor-pointer">
                  <svg class="w-3.5 h-3.5 fill-current" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
                </button>

              </div>
            `).join('')}
          </div>

        </div>
      `).join('');
    }

    async function makeClipsFromAllVideos() {
      const link = document.getElementById('all-input-link').value.trim();
      const creatorDropdown = document.getElementById('all-select-creator').value;
      const target = link || creatorDropdown;

      if (!target) {
        alert("Please paste a Twitch, YouTube or Kick link, or select a creator.");
        return;
      }

      let matchedCreator = allCreatorsData.find(c => c.handle === target || c.name.toLowerCase() === target.toLowerCase() || target.includes(c.name.toLowerCase()));
      if (!matchedCreator) {
        let name = target.split('/').pop().replace(/[@?#].*/, '') || "Streamer";
        let platform = target.includes("youtube") ? "youtube" : (target.includes("kick") ? "kick" : "twitch");
        matchedCreator = { name: name, handle: target, platform: platform, avatar: `/static/avatars/ishowspeed.png` };
      }

      switchView('STREAMER', matchedCreator);
      startStreamerWatcher(target);
    }

    // Modal Review Controls
    let currentModalVideoUrl = '';

    async function openReviewModal(videoUrl, srtUrl, headline) {
      currentModalVideoUrl = videoUrl;
      const modal = document.getElementById('modal-review-player');
      const player = document.getElementById('modal-video-player');
      const title = document.getElementById('modal-review-title');
      const headerTitle = document.getElementById('modal-header-title');
      const subOverlay = document.getElementById('modal-sub-overlay');
      const dlVideo = document.getElementById('btn-modal-dl-video');
      const dlSrt = document.getElementById('btn-modal-dl-srt');

      title.textContent = headline || "Clip Review";
      headerTitle.textContent = headline || "BEST FRIENDS FIGHT FOR MONEY";
      dlVideo.href = videoUrl;

      if (srtUrl) {
        dlSrt.href = srtUrl;
        dlSrt.classList.remove('hidden');
        loadModalSubtitles(srtUrl);
      } else {
        dlSrt.classList.add('hidden');
        subOverlay.classList.add('hidden');
        modalParsedSubs = [];
      }

      player.src = videoUrl;
      player.loop = modalLooping;
      modal.classList.remove('hidden');

      try {
        await player.play();
        document.getElementById('modal-play-icon').textContent = "⏸";
      } catch (err) {
        document.getElementById('modal-play-icon').textContent = "▶";
      }

      player.onloadedmetadata = () => {
        const dur = player.duration || 0;
        document.getElementById('modal-time-dur').textContent = formatSeconds(dur);
        document.getElementById('modal-seek').value = 0;
        const startEl = document.getElementById('trim-start-sec');
        const endEl = document.getElementById('trim-end-sec');
        const trimFb = document.getElementById('trim-feedback');
        if (startEl) startEl.value = '0';
        if (endEl && dur > 0) endEl.value = dur.toFixed(1);
        if (trimFb) trimFb.classList.add('hidden');
      };

      player.ontimeupdate = () => {
        const cur = player.currentTime || 0;
        const dur = player.duration || 1;
        document.getElementById('modal-time-cur').textContent = formatSeconds(cur);
        document.getElementById('modal-seek').value = ((cur / dur) * 100).toFixed(1);

        if (modalParsedSubs.length > 0) {
          const activeSub = modalParsedSubs.find(s => cur >= s.start && cur <= s.end);
          const subText = document.getElementById('modal-sub-text');
          if (activeSub) {
            subText.textContent = activeSub.text.toUpperCase();
            subOverlay.classList.remove('hidden');
          } else {
            subOverlay.classList.add('hidden');
          }
        }
      };

      player.onended = () => {
        if (!modalLooping) {
          document.getElementById('modal-play-icon').textContent = "↺";
        }
      };
    }

    function closeReviewModal() {
      const modal = document.getElementById('modal-review-player');
      const player = document.getElementById('modal-video-player');
      if (player) player.pause();
      modal.classList.add('hidden');
    }

    function setTrimPoint(which) {
      const player = document.getElementById('modal-video-player');
      if (!player) return;
      const cur = (player.currentTime || 0).toFixed(1);
      const el = document.getElementById(which === 'start' ? 'trim-start-sec' : 'trim-end-sec');
      if (el) el.value = cur;
    }

    async function trimModalClip() {
      if (!currentModalVideoUrl) return;
      const startSec = parseFloat(document.getElementById('trim-start-sec')?.value || '0');
      const endSec = parseFloat(document.getElementById('trim-end-sec')?.value || '0');
      const btn = document.getElementById('btn-modal-trim-save');
      const fb = document.getElementById('trim-feedback');
      if (isNaN(startSec) || isNaN(endSec) || endSec - startSec < 0.5) {
        if (fb) {
          fb.textContent = 'End must be >= 0.5s after Start';
          fb.className = 'font-mono text-[10px] text-rose-400';
          fb.classList.remove('hidden');
        }
        return;
      }
      if (btn) {
        btn.disabled = true;
        btn.textContent = 'Trimming...';
      }
      try {
        const res = await fetch('/api/clips/trim', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            clip_url: currentModalVideoUrl,
            start_sec: startSec,
            end_sec: endSec
          })
        });
        const data = await res.json();
        if (res.ok && data.clip_url) {
          if (fb) {
            fb.textContent = 'Saved trimmed clip!';
            fb.className = 'font-mono text-[10px] text-emerald-400';
            fb.classList.remove('hidden');
          }
          await pollStatus();
          openReviewModal(data.clip_url, data.srt_url || '', document.getElementById('modal-header-title')?.textContent || 'Trimmed Clip');
        } else {
          if (fb) {
            fb.textContent = data.detail || 'Trim failed';
            fb.className = 'font-mono text-[10px] text-rose-400';
            fb.classList.remove('hidden');
          }
        }
      } catch (err) {
        if (fb) {
          fb.textContent = 'Network error';
          fb.className = 'font-mono text-[10px] text-rose-400';
          fb.classList.remove('hidden');
        }
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = 'Save Trim';
        }
      }
    }

    async function exportCaptionedModalClip() {
      if (!currentModalVideoUrl) return;
      const btn = document.getElementById('btn-modal-burn-export');
      const origText = btn ? btn.textContent : 'Burn Captions MP4';
      if (btn) {
        btn.disabled = true;
        btn.textContent = 'Rendering...';
      }
      try {
        const res = await fetch('/api/clips/burn', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            clip_url: currentModalVideoUrl,
            include_headline: true,
            include_subtitles: true
          })
        });
        const data = await res.json();
        if (res.ok && data.download_url) {
          const a = document.createElement('a');
          a.href = data.download_url;
          a.download = data.filename || 'clip_captioned.mp4';
          document.body.appendChild(a);
          a.click();
          a.remove();
        } else {
          alert(data.detail || 'Could not burn captions into clip.');
        }
      } catch (err) {
        alert('Export error: ' + err);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = origText;
        }
      }
    }

    async function deleteModalClip() {
      if (!currentModalVideoUrl) return;
      // Automatically remove modal clip without confirmation or notification
      const urlToDelete = currentModalVideoUrl;
      closeReviewModal();

      allClipsData = allClipsData.filter(c => c.url !== urlToDelete);
      allSessionsData.forEach(s => {
        if (s.clips) {
          s.clips = s.clips.filter(c => c.url !== urlToDelete);
          s.clip_count = s.clips.length;
        }
      });
      renderClipsList();
      renderAllVideosView();

      try {
        await fetch(`/api/clips/${encodeURIComponent(urlToDelete)}`, {
          method: 'DELETE'
        });
        pollStatus();
      } catch (err) {
        console.error("Error deleting clip:", err);
        pollStatus();
      }
    }

    async function loadModalSubtitles(srtUrl) {
      try {
        const res = await fetch(srtUrl);
        if (!res.ok) return;
        const srtText = await res.text();
        modalParsedSubs = parseSRT(srtText);
      } catch (err) {
        console.error("Modal sub error:", err);
      }
    }

    function toggleModalPlay() {
      const player = document.getElementById('modal-video-player');
      if (player.paused) {
        player.play();
        document.getElementById('modal-play-icon').textContent = "⏸";
      } else {
        player.pause();
        document.getElementById('modal-play-icon').textContent = "▶";
      }
    }

    function modalSeekRel(sec) {
      const player = document.getElementById('modal-video-player');
      if (!player.src) return;
      player.currentTime = Math.max(0, Math.min(player.duration || 0, player.currentTime + sec));
    }

    function onModalSeek(percent) {
      const player = document.getElementById('modal-video-player');
      if (!player.duration) return;
      player.currentTime = (percent / 100) * player.duration;
    }

    function toggleModalLoop() {
      const player = document.getElementById('modal-video-player');
      modalLooping = !modalLooping;
      player.loop = modalLooping;
      const btn = document.getElementById('btn-modal-loop');
      btn.className = modalLooping
        ? "text-white font-bold transition p-1 cursor-pointer scale-110"
        : "text-neutral-400 hover:text-white transition p-1 cursor-pointer";
    }

    // ==========================================================
    // AI & Local Model Management (Google Gemini & Local Ollama)
    // ==========================================================
    // ==========================================================
    // Universal AI Engine Management (Single Place for All Types)
    // ==========================================================
    let currentAIProvider = 'ollama';
    let currentAIDetection = null;
    let hasSavedAISecret = false;
    let detectDebounceTimer = null;

    function openGeminiModal() {
      const modal = document.getElementById('modal-gemini-key');
      if (modal) modal.classList.remove('hidden');
      const fb = document.getElementById('universal-feedback');
      if (fb) fb.classList.add('hidden');
      loadAISettings();
    }

    function closeGeminiModal() {
      const modal = document.getElementById('modal-gemini-key');
      if (modal) modal.classList.add('hidden');
    }

    function clearUniversalInput() {
      const inp = document.getElementById('modal-input-universal-link');
      if (inp) {
        inp.value = '';
        inp.placeholder = 'Paste Gemini key (AIza...), Ollama URL (http://127.0.0.1:11434), OpenAI, or Groq...';
        onUniversalLinkInput('');
      }
    }

    async function pasteFromClipboard() {
      try {
        const text = await navigator.clipboard.readText();
        const inp = document.getElementById('modal-input-universal-link');
        if (inp && text) {
          inp.value = text.trim();
          onUniversalLinkInput(inp.value);
        }
      } catch (err) {
        const inp = document.getElementById('modal-input-universal-link');
        if (inp) inp.focus();
      }
    }

    function fillPresetLink(type) {
      const inp = document.getElementById('modal-input-universal-link');
      if (!inp) return;
      if (type === 'ollama') {
        inp.value = 'http://127.0.0.1:11434';
      } else if (type === 'gemini') {
        inp.value = 'https://generativelanguage.googleapis.com';
        inp.focus();
        inp.select();
      } else if (type === 'lmstudio') {
        inp.value = 'http://127.0.0.1:1234/v1';
      } else if (type === 'openrouter') {
        inp.value = 'https://openrouter.ai/api/v1';
      } else if (type === 'builtin') {
        inp.value = '';
      }
      onUniversalLinkInput(inp.value);
    }

    function onUniversalLinkInput(val) {
      clearTimeout(detectDebounceTimer);
      detectDebounceTimer = setTimeout(async () => {
        await runClientAIDetection(val.trim());
      }, 150);
    }

    async function runClientAIDetection(val) {
      try {
        const res = await fetch('/api/settings/ai/detect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ api_link: val })
        });
        if (res.ok) {
          const data = await res.json();
          renderDetectionUI(data.detection);
        }
      } catch (e) {
        const isOllama = val.includes(':11434') || val.toLowerCase().includes('ollama');
        const isGemini = val.startsWith('AIza') || val.includes('googleapis.com') || (val.toLowerCase().includes('gemini') && !val.startsWith('http'));
        const isOffline = !val || val.toLowerCase() === 'builtin';

        renderDetectionUI({
          provider: isOffline ? 'builtin' : (isOllama ? 'ollama' : (isGemini ? 'gemini' : 'openai_compat')),
          type_label: isOffline ? 'Built-in Offline Engine' : (isOllama ? 'Local Ollama LLM' : (isGemini ? 'Google Gemini Cloud' : 'OpenAI / Custom')),
          type_badge: isOffline ? 'OFFLINE' : (isOllama ? 'LOCAL' : (isGemini ? 'GEMINI' : 'API')),
          color: isOffline ? 'neutral' : (isOllama ? 'emerald' : (isGemini ? 'indigo' : 'sky')),
          endpoint: val,
          model: isOllama ? 'gemma2:9b' : (isGemini ? 'gemini-1.5-flash' : 'default'),
          description: isOffline ? 'Zero network, instant rule-based viral title generation.' : `Target link detected: ${val}`
        });
      }
    }

    function renderDetectionUI(det) {
      currentAIDetection = det;
      const title = document.getElementById('detect-provider-title');
      const badge = document.getElementById('detect-provider-badge');
      const desc = document.getElementById('detect-provider-desc');
      const dot = document.getElementById('detect-status-dot');
      const chip = document.getElementById('header-engine-chip');
      const pill = document.getElementById('universal-active-pill');
      const modelSelect = document.getElementById('universal-select-model');
      const modelCount = document.getElementById('model-count-label');

      if (title) title.textContent = det.type_label || 'Detected Engine';
      if (badge) {
        badge.textContent = det.type_badge || det.provider.toUpperCase();
        if (det.color === 'emerald') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 font-bold uppercase shrink-0";
        } else if (det.color === 'indigo') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-indigo-500/20 text-indigo-400 border border-indigo-500/30 font-bold uppercase shrink-0";
        } else if (det.color === 'purple' || det.color === 'violet') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-purple-500/20 text-purple-400 border border-purple-500/30 font-bold uppercase shrink-0";
        } else if (det.color === 'sky') {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-sky-500/20 text-sky-400 border border-sky-500/30 font-bold uppercase shrink-0";
        } else {
          badge.className = "text-[9px] font-mono px-1.5 py-0.5 rounded bg-white/10 text-neutral-300 border border-white/20 font-bold uppercase shrink-0";
        }
      }
      if (desc) desc.textContent = det.description || `Model: ${det.model || 'auto'}`;
      if (dot) {
        if (det.provider === 'builtin') {
          dot.className = "w-2.5 h-2.5 rounded-full bg-neutral-400 shrink-0";
        } else if (det.color === 'emerald') {
          dot.className = "w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse shrink-0";
        } else {
          dot.className = "w-2.5 h-2.5 rounded-full bg-indigo-400 animate-pulse shrink-0";
        }
      }
      if (chip) chip.textContent = det.type_badge || det.provider.toUpperCase();
      if (pill) pill.textContent = `Type: ${det.type_label}`;

      if (modelSelect) {
        if (det.provider === 'ollama') {
          if (det.models && det.models.length > 0) {
            modelSelect.innerHTML = det.models.map(m => `<option value="${escapeHtml(m)}">${escapeHtml(m)} (Installed Local)</option>`).join('');
            if (modelCount) modelCount.textContent = `${det.models.length} Local Model(s)`;
          } else {
            modelSelect.innerHTML = `<option value="gemma2:9b" selected>gemma2:9b (Installed Local)</option>`;
            if (modelCount) modelCount.textContent = "1 Model Installed";
          }
        } else if (det.provider === 'gemini') {
          modelSelect.innerHTML = `
            <option value="gemini-1.5-flash" selected>gemini-1.5-flash (Fast & High Limit)</option>
            <option value="gemini-2.0-flash">gemini-2.0-flash (Next-Gen Flash)</option>
            <option value="gemini-1.5-pro">gemini-1.5-pro (Advanced Reasoning)</option>
          `;
          if (modelCount) modelCount.textContent = "Google Cloud";
        } else if (det.provider === 'openai_compat') {
          modelSelect.innerHTML = `
            <option value="${escapeHtml(det.model || 'gpt-4o-mini')}" selected>${escapeHtml(det.model || 'gpt-4o-mini')} (Default)</option>
            <option value="meta-llama/llama-3.3-70b-instruct">meta-llama/llama-3.3-70b-instruct</option>
            <option value="llama-3.3-70b-versatile">llama-3.3-70b-versatile</option>
            <option value="local-model">local-model (LM Studio)</option>
          `;
          if (modelCount) modelCount.textContent = "OpenAI Compatible";
        } else {
          modelSelect.innerHTML = `<option value="rule-based" selected>Rule-Based Offline Heuristics</option>`;
          if (modelCount) modelCount.textContent = "Zero Network";
        }
      }
    }

    function onModelSelectChange(val) {
      // Optional model change listener
    }

    async function testUniversalAI() {
      const inp = document.getElementById('modal-input-universal-link');
      const modelSelect = document.getElementById('universal-select-model');
      const fb = document.getElementById('universal-feedback');
      const btn = document.getElementById('btn-detect-test');

      const rawLink = inp ? inp.value.trim() : '';
      const model = modelSelect ? modelSelect.value : '';

      fb.className = "p-3 rounded-xl text-xs font-mono bg-indigo-500/10 text-indigo-300 border border-indigo-500/30";
      fb.textContent = "Testing connection to API link/endpoint...";
      fb.classList.remove('hidden');
      if (btn) btn.disabled = true;

      try {
        const res = await fetch('/api/settings/ai/test', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            api_link: rawLink,
            model: model
          })
        });
        const data = await res.json();
        if (res.ok) {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-emerald-500/10 text-emerald-300 border border-emerald-500/30";
          fb.textContent = "✓ " + data.message;
        } else {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
          fb.textContent = "✕ " + (data.detail || "Connection test failed");
        }
      } catch (err) {
        fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
        fb.textContent = "✕ Network error: " + err;
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function saveUniversalAI(overrideLink = null) {
      const inp = document.getElementById('modal-input-universal-link');
      const modelSelect = document.getElementById('universal-select-model');
      const fb = document.getElementById('universal-feedback');
      const saveBtn = document.getElementById('btn-universal-save');

      const typedLink = inp ? inp.value.trim() : '';
      const rawLink = overrideLink !== null ? overrideLink : ((typedLink === '' && !hasSavedAISecret) ? 'builtin' : typedLink);
      const model = modelSelect ? modelSelect.value : '';

      fb.className = "p-3 rounded-xl text-xs font-mono bg-indigo-500/10 text-indigo-300 border border-indigo-500/30";
      fb.textContent = "Connecting and saving AI engine...";
      fb.classList.remove('hidden');
      if (saveBtn) saveBtn.disabled = true;

      try {
        const res = await fetch('/api/settings/ai/universal', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            api_link: rawLink,
            model: model,
            validate_connection: false
          })
        });
        const data = await res.json();
        if (res.ok) {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-emerald-500/10 text-emerald-300 border border-emerald-500/30";
          fb.textContent = "✓ " + data.message;
          if (inp && hasSavedAISecret && rawLink !== 'builtin') {
            inp.value = '';
          }
          loadAISettings();
          setTimeout(() => closeGeminiModal(), 1100);
        } else {
          fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
          fb.textContent = "✕ " + (data.detail || "Failed to save AI configuration");
        }
      } catch (err) {
        fb.className = "p-3 rounded-xl text-xs font-mono bg-rose-500/10 text-rose-300 border border-rose-500/30";
        fb.textContent = "✕ Network error: " + err;
      } finally {
        if (saveBtn) saveBtn.disabled = false;
      }
    }

    async function resetToBuiltin() {
      hasSavedAISecret = false;
      clearUniversalInput();
      await saveUniversalAI('builtin');
    }

    function updateAISummaryBadges(provider, activeLabel, isConfigured) {
      const topLabel = document.getElementById('top-gemini-label');
      const topBtn = document.getElementById('btn-top-gemini');
      const sideBadge = document.getElementById('sidebar-gemini-badge');
      const drawerStatus = document.getElementById('drawer-gemini-status');

      if (topLabel) topLabel.textContent = activeLabel || (provider === 'ollama' ? "Local Model" : "Gemini AI");
      if (sideBadge) {
        if (provider === 'ollama') {
          sideBadge.textContent = "LOCAL";
          sideBadge.className = "text-[9px] font-mono text-emerald-400 uppercase font-semibold";
        } else if (provider === 'gemini') {
          sideBadge.textContent = isConfigured ? "GEMINI" : "KEY";
          sideBadge.className = isConfigured ? "text-[9px] font-mono text-indigo-400 uppercase font-semibold" : "text-[9px] font-mono text-neutral-500 uppercase font-semibold";
        } else if (provider === 'openai_compat') {
          sideBadge.textContent = "API";
          sideBadge.className = "text-[9px] font-mono text-sky-400 uppercase font-semibold";
        } else {
          sideBadge.textContent = "OFFLINE";
          sideBadge.className = "text-[9px] font-mono text-neutral-400 uppercase font-semibold";
        }
      }
      if (topBtn) {
        if (provider === 'ollama' || isConfigured) {
          topBtn.className = "flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-emerald-500/10 hover:bg-emerald-500/20 border border-emerald-500/30 text-emerald-300 transition cursor-pointer";
        } else {
          topBtn.className = "flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-indigo-500/10 hover:bg-indigo-500/20 border border-indigo-500/30 text-indigo-300 transition cursor-pointer";
        }
      }
      if (drawerStatus) {
        drawerStatus.innerHTML = `<span class="text-white font-semibold">${escapeHtml(activeLabel || provider)}</span>`;
      }
    }

    async function loadAISettings() {
      try {
        const res = await fetch('/api/settings/ai');
        if (!res.ok) return;
        const data = await res.json();
        
        currentAIProvider = data.provider || 'ollama';
        hasSavedAISecret = Boolean(data.has_saved_secret);

        const inp = document.getElementById('modal-input-universal-link');
        if (inp) {
          if (hasSavedAISecret) {
            inp.value = '';
            inp.placeholder = `Saved: ${data.masked_link || '••••••••'} (paste new key to replace)`;
          } else if (!inp.value && data.masked_link) {
            inp.value = data.masked_link;
          }
        }

        if (data.detection) {
          renderDetectionUI(data.detection);
        } else if (data.masked_link) {
          runClientAIDetection(data.masked_link);
        }

        const label = (currentAIProvider === 'gemini')
          ? (data.gemini_has_key ? `Gemini (${(data.gemini_model || '').replace('gemini-', '')})` : "Add Gemini Key")
          : (currentAIProvider === 'ollama' ? `Local (${data.local_model || 'gemma2:9b'})` : (currentAIProvider === 'openai_compat' ? `AI (${data.model || 'API'})` : "Built-in Offline"));
        
        updateAISummaryBadges(currentAIProvider, label, hasSavedAISecret || data.gemini_has_key || (data.masked_link && data.masked_link.length > 5));
      } catch (err) {
        console.error("AI settings load error:", err);
      }
    }

    // ==========================================================
    // Account Authentication (Sign In / Create Account)
    // ==========================================================
    let isAuthenticated = false;
    let authMode = 'login';
    let statusPollHandle = null;

    function switchAuthTab(mode) {
      authMode = mode;
      const loginTab = document.getElementById('tab-auth-login');
      const regTab = document.getElementById('tab-auth-register');
      const submitBtn = document.getElementById('btn-auth-submit');
      const errBox = document.getElementById('auth-error-box');
      if (errBox) errBox.classList.add('hidden');
      if (mode === 'login') {
        if (loginTab) loginTab.className = "flex-1 py-2 rounded-lg text-xs font-bold bg-white text-black transition cursor-pointer";
        if (regTab) regTab.className = "flex-1 py-2 rounded-lg text-xs font-semibold text-neutral-400 hover:text-white transition cursor-pointer";
        if (submitBtn) submitBtn.textContent = "Sign In";
      } else {
        if (regTab) regTab.className = "flex-1 py-2 rounded-lg text-xs font-bold bg-white text-black transition cursor-pointer";
        if (loginTab) loginTab.className = "flex-1 py-2 rounded-lg text-xs font-semibold text-neutral-400 hover:text-white transition cursor-pointer";
        if (submitBtn) submitBtn.textContent = "Create Account";
      }
    }

    function handleUnauthorized() {
      isAuthenticated = false;
      if (statusPollHandle) {
        clearInterval(statusPollHandle);
        statusPollHandle = null;
      }
      const gate = document.getElementById('auth-gate');
      if (gate) gate.classList.remove('hidden');
      const pill = document.getElementById('user-account-pill');
      if (pill) pill.classList.add('hidden');
    }

    function onAuthenticated(user) {
      isAuthenticated = true;
      const gate = document.getElementById('auth-gate');
      if (gate) gate.classList.add('hidden');
      const pill = document.getElementById('user-account-pill');
      const nameEl = document.getElementById('current-username-label');
      if (pill) pill.classList.remove('hidden');
      if (nameEl) nameEl.textContent = user.username;
      loadAISettings();
      pollStatus();
      if (!statusPollHandle) {
        statusPollHandle = setInterval(pollStatus, 1500);
      }
    }

    async function submitAuthForm(e) {
      if (e) e.preventDefault();
      const username = (document.getElementById('auth-input-username').value || '').trim();
      const password = document.getElementById('auth-input-password').value || '';
      const errBox = document.getElementById('auth-error-box');
      const btn = document.getElementById('btn-auth-submit');

      if (!username || !password) {
        errBox.textContent = "Please enter both a username and password.";
        errBox.classList.remove('hidden');
        return;
      }

      btn.disabled = true;
      errBox.classList.add('hidden');
      try {
        const endpoint = authMode === 'register' ? '/api/auth/register' : '/api/auth/login';
        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username, password })
        });
        const data = await res.json();
        if (res.ok && data.user) {
          document.getElementById('auth-input-password').value = '';
          onAuthenticated(data.user);
        } else {
          errBox.textContent = data.detail || "Authentication failed.";
          errBox.classList.remove('hidden');
        }
      } catch (err) {
        errBox.textContent = "Network error: " + err;
        errBox.classList.remove('hidden');
      } finally {
        btn.disabled = false;
      }
    }

    async function logoutUser() {
      try {
        await fetch('/api/auth/logout', { method: 'POST' });
      } catch (err) {
        console.error("Logout error:", err);
      }
      handleUnauthorized();
    }

    async function checkAuth() {
      try {
        const res = await fetch('/api/auth/me');
        if (!res.ok) {
          handleUnauthorized();
          return;
        }
        const data = await res.json();
        if (data.authenticated && data.user) {
          onAuthenticated(data.user);
        } else {
          handleUnauthorized();
        }
      } catch (err) {
        handleUnauthorized();
      }
    }

    // ==========================================================
    // Trash & Undo Recovery
    // ==========================================================
    function openTrashModal() {
      const m = document.getElementById('modal-trash');
      if (m) m.classList.remove('hidden');
      loadTrashItems();
    }

    function closeTrashModal() {
      const m = document.getElementById('modal-trash');
      if (m) m.classList.add('hidden');
    }

    async function loadTrashItems() {
      const listEl = document.getElementById('trash-items-list');
      if (!listEl) return;
      listEl.innerHTML = `<div class="text-xs text-neutral-500 py-6 text-center">Loading Trash...</div>`;
      try {
        const res = await fetch('/api/trash');
        if (!res.ok) return;
        const data = await res.json();
        const items = data.items || [];
        if (items.length === 0) {
          listEl.innerHTML = `<div class="text-xs text-neutral-500 py-8 text-center">Trash is empty. Deleted clips appear here so you can restore them anytime.</div>`;
          return;
        }
        listEl.innerHTML = items.map(item => `
          <div class="flex items-center justify-between gap-3 p-3 rounded-xl bg-black/50 border border-white/10">
            <div class="overflow-hidden">
              <div class="text-xs font-semibold text-white truncate">${escapeHtml(item.filename)}</div>
              <div class="text-[11px] text-neutral-400 font-mono truncate">${escapeHtml(item.creator)} &bull; ${item.size_mb} MB &bull; ${escapeHtml(item.deleted_at)}</div>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <button onclick="restoreTrashItem('${escapeHtml(item.trash_id)}')" class="px-2.5 py-1.5 rounded-lg text-[11px] font-bold bg-emerald-500/20 hover:bg-emerald-500/30 text-emerald-300 border border-emerald-500/30 cursor-pointer transition">
                Restore
              </button>
              <button onclick="deleteTrashItemForever('${escapeHtml(item.trash_id)}')" class="px-2.5 py-1.5 rounded-lg text-[11px] font-medium bg-rose-500/10 hover:bg-rose-500/20 text-rose-300 border border-rose-500/20 cursor-pointer transition">
                Delete Forever
              </button>
            </div>
          </div>
        `).join('');
      } catch (err) {
        listEl.innerHTML = `<div class="text-xs text-rose-400 py-6 text-center">Failed to load Trash.</div>`;
      }
    }

    async function restoreTrashItem(trashId) {
      await fetch(`/api/trash/restore/${encodeURIComponent(trashId)}`, { method: 'POST' });
      await loadTrashItems();
      pollStatus();
    }

    async function deleteTrashItemForever(trashId) {
      await fetch(`/api/trash/${encodeURIComponent(trashId)}`, { method: 'DELETE' });
      await loadTrashItems();
      pollStatus();
    }

    async function emptyAllTrash() {
      await fetch('/api/trash', { method: 'DELETE' });
      await loadTrashItems();
      pollStatus();
    }

    async function cleanOldRecordings() {
      const btn = document.getElementById('btn-clean-old-rec');
      const note = document.getElementById('trash-storage-note');
      if (btn) btn.disabled = true;
      try {
        const res = await fetch('/api/storage/cleanup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ clean_all_recordings: true })
        });
        const data = await res.json();
        if (res.ok && note && data.cleanup) {
          note.textContent = `Cleaned ${data.cleanup.deleted_recordings} raw recording(s), freed ${data.cleanup.freed_mb} MB.`;
        }
      } catch (err) {
        console.error('Cleanup error:', err);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // Startup
    window.addEventListener('DOMContentLoaded', () => {
      initChart();
      checkAuth();
    });
  </script>

  <!-- TRASH & RECOVERY MODAL -->
  <div id="modal-trash" class="hidden fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="bg-[#101014] border border-white/15 rounded-2xl p-6 w-full max-w-lg shadow-2xl space-y-4">
      <div class="flex items-center justify-between border-b border-white/10 pb-3">
        <div>
          <h3 class="font-bold text-sm text-white">Trash &amp; Clip Recovery</h3>
          <p class="text-[11px] text-neutral-400">Restore deleted clips or remove them permanently</p>
        </div>
        <button onclick="closeTrashModal()" class="text-neutral-400 hover:text-white text-lg cursor-pointer leading-none">&times;</button>
      </div>
      <div id="trash-items-list" class="max-h-72 overflow-y-auto space-y-2 custom-scroll"></div>
      <div id="trash-storage-note" class="text-[11px] font-mono text-neutral-500">
        Auto-cleanup: Trash items expire after 7 days &bull; Raw recordings expire after 24h.
      </div>
      <div class="flex items-center justify-between pt-2 border-t border-white/10 gap-2 flex-wrap">
        <div class="flex items-center gap-3">
          <button onclick="emptyAllTrash()" class="text-xs text-rose-400 hover:text-rose-300 font-medium cursor-pointer transition">
            Empty Trash Permanently
          </button>
          <button id="btn-clean-old-rec" onclick="cleanOldRecordings()" class="text-xs text-amber-400 hover:text-amber-300 font-medium cursor-pointer transition">
            Clean Raw Recordings
          </button>
        </div>
        <button onclick="closeTrashModal()" class="px-4 py-1.5 rounded-lg text-xs font-semibold bg-white/10 hover:bg-white/15 text-white cursor-pointer transition">
          Close
        </button>
      </div>
    </div>
  </div>

  <!-- AUTHENTICATION GATE OVERLAY -->
  <div id="auth-gate" class="hidden fixed inset-0 z-[100] bg-[#070709]/95 backdrop-blur-md flex items-center justify-center p-4">
    <div class="bg-[#101014] border border-white/15 rounded-3xl p-7 w-full max-w-md shadow-2xl space-y-5">
      <div class="text-center space-y-1.5">
        <div class="inline-flex items-center justify-center w-11 h-11 rounded-2xl bg-white/10 border border-white/15 text-white font-black text-lg mb-1">
          CM
        </div>
        <h2 class="text-lg font-extrabold text-white tracking-tight">Clip Max Studio</h2>
        <p class="text-xs text-neutral-400">Sign in to access your private clips, creators, and AI settings</p>
      </div>

      <div class="flex items-center gap-1.5 p-1 bg-black/60 rounded-xl border border-white/10">
        <button type="button" id="tab-auth-login" onclick="switchAuthTab('login')"
          class="flex-1 py-2 rounded-lg text-xs font-bold bg-white text-black transition cursor-pointer">
          Sign In
        </button>
        <button type="button" id="tab-auth-register" onclick="switchAuthTab('register')"
          class="flex-1 py-2 rounded-lg text-xs font-semibold text-neutral-400 hover:text-white transition cursor-pointer">
          Create Account
        </button>
      </div>

      <form onsubmit="submitAuthForm(event)" class="space-y-3.5 text-xs">
        <div>
          <label class="block font-medium text-neutral-300 mb-1">Username</label>
          <input id="auth-input-username" type="text" autocomplete="username" placeholder="3-32 chars (letters, numbers, _ . -)"
            class="w-full bg-black/70 border border-white/15 rounded-xl px-3.5 py-2.5 text-xs text-white placeholder-neutral-500 focus:outline-none focus:border-white/40" />
        </div>
        <div>
          <label class="block font-medium text-neutral-300 mb-1">Password</label>
          <input id="auth-input-password" type="password" autocomplete="current-password" placeholder="At least 6 characters"
            class="w-full bg-black/70 border border-white/15 rounded-xl px-3.5 py-2.5 text-xs text-white placeholder-neutral-500 focus:outline-none focus:border-white/40" />
        </div>

        <div id="auth-error-box" class="hidden p-2.5 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-300 text-xs font-mono"></div>

        <button type="submit" id="btn-auth-submit"
          class="w-full bg-white hover:bg-neutral-200 text-black font-bold py-2.5 rounded-xl text-xs transition cursor-pointer shadow-lg">
          Sign In
        </button>
      </form>
    </div>
  </div>
</body>
</html>
"""


def main():
    import uvicorn
    parser = argparse.ArgumentParser(description="Clip Max Studio Server")
    parser.add_argument("--port", type=int, default=8000, help="Port to run web server on")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host to bind server to")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    if not args.no_browser:
        threading.Thread(target=lambda: (time.sleep(1.2), webbrowser.open(f"http://localhost:{args.port}")), daemon=True).start()

    print(f"""=================================================================
       CLIP MAX STUDIO (CREATORS HUB & 9:16 BLUR)       
=================================================================
 URL             : http://{args.host}:{args.port}
 Streamers Hub   : Left Sidebar (Home, All Videos, Creators)
 Recordings Root : {RECORDINGS_BASE_DIR}
 Clip Folders    : {CLIPS_DIR}\\<creator_name>\\
 Video Replay    : HTTP 206 Range Streaming + Replay + Loop
 Full Stream Rec : {REC_DIR}
=================================================================""")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
