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
from contextlib import asynccontextmanager, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import unquote

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# Force unbuffered UTF-8 console output so Unicode logs don't crash cp1252 terminals
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

# Import core watcher components
from clip_watcher import (
    _WHISPER_LOCK,
    ClipProcessor,
    SpikeDetector,
    StreamRecorder,
    TwitchIRCListener,
    YouTubeChatListener,
    build_vertical_filter_complex,
    burn_clip_overlays,
    encoder_args,
    find_streamlink_base_cmd,
    probe_media_duration,
    resolve_stream_target,
    trim_clip_file,
)
from highlights import face_filter, loudest_window


def _shutdown_cleanup():
    with _MANAGERS_LOCK:
        managers = list(_USER_MANAGERS.values())
    for mgr in managers:
        mgr.velocity_thread_running = False
        with mgr.lock:
            for sess in list(mgr.sessions.values()):
                try:
                    if sess.is_running:
                        sess.stop()
                    if sess.chat_listener:
                        sess.chat_listener.stop()
                except Exception:
                    pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        _shutdown_cleanup()


app = FastAPI(title="clip-watcher Studio", lifespan=_lifespan)

_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000").split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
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
        if os.name == "posix":
            DB_PATH.chmod(0o600)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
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
            CREATE TABLE IF NOT EXISTS initialized_creators (user_id INTEGER PRIMARY KEY);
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
    cutoff = now - window_sec
    with _RATE_LIMIT_LOCK:
        if len(_RATE_LIMIT_BUCKETS) > 1000:
            stale = [k for k, dq in _RATE_LIMIT_BUCKETS.items() if not dq or dq[-1] < cutoff]
            for k in stale:
                _RATE_LIMIT_BUCKETS.pop(k, None)
        q = _RATE_LIMIT_BUCKETS.setdefault(bucket_key, collections.deque())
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
    if not raw:
        return
    import ipaddress
    import urllib.parse

    candidate = raw
    has_scheme = "://" in candidate
    if not has_scheme:
        # Check bare host:port or host/path inputs (unless recognizable API key or keyword)
        if re.fullmatch(r"[A-Za-z0-9_.-]+:\d+(/.*)?", candidate):
            candidate = f"http://{candidate}"
            has_scheme = True
        else:
            return

    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http:// and https:// AI endpoint URLs are allowed.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise HTTPException(status_code=400, detail="Invalid AI endpoint URL.")
    if host in ("169.254.169.254", "metadata.google.internal", "metadata"):
        raise HTTPException(status_code=400, detail="Blocked metadata endpoint URL.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip == ipaddress.ip_address("0.0.0.0"):
            raise HTTPException(status_code=400, detail="Blocked unsafe endpoint IP address.")
    except ValueError:
        pass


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


def _get_default_user() -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT id, username FROM users WHERE username = '!local'").fetchone()
        if row:
            return {"id": int(row["id"]), "username": str(row["username"])}
        salt = secrets.token_hex(16)
        p_hash, _ = _hash_password(secrets.token_urlsafe(24), salt)
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, password_salt, created_at) VALUES (?, ?, ?, ?)",
            ("!local", p_hash, salt, datetime.datetime.now(datetime.timezone.utc).isoformat()),
        )
        return {"id": int(cur.lastrowid), "username": "!local"}


def get_current_user(request: Request) -> dict:
    token = _extract_session_token(request)
    if token:
        user = get_optional_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or expired session token.")
        return user
    return _get_default_user()


def get_user_dirs(user_id: int) -> tuple[Path, Path]:
    user_id = int(user_id)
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
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", (model_name or "").strip()):
        return False, "Invalid Gemini model name."
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name.strip()}:generateContent"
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
        _validate_ai_url(host)
        url = f"{host.rstrip('/')}/api/tags"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return [m["name"] for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


def test_ollama_model(model_name: str = "gemma2:9b", host: str = "http://127.0.0.1:11434") -> tuple[bool, str]:
    try:
        _validate_ai_url(host)
        url = f"{host.rstrip('/')}/api/tags"
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=6) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                models = [m["name"] for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
                if not models:
                    return False, f"Ollama is reachable at {host}, but no models are installed yet (run 'ollama pull {model_name}')."
                req_norm = (model_name or "").strip().lower()
                matched = [
                    m for m in models
                    if m.lower() == req_norm or (":" not in req_norm and m.lower().split(":")[0] == req_norm)
                ]
                if matched:
                    return True, f"Connected to local Ollama! Model '{matched[0]}' verified and ready."
                return False, f"Model '{model_name}' is not installed in Ollama. Installed: {', '.join(models)}."
            return False, f"Ollama returned HTTP {resp.status}"
    except HTTPException as he:
        return False, he.detail
    except urllib.error.URLError as e:
        return False, f"Could not connect to Ollama at {host}. Is Ollama running? ({e.reason})"
    except Exception as e:
        return False, f"Local model error: {str(e)}"


def test_openai_compat(endpoint: str, api_key: str = "", model: str = "gpt-4o-mini") -> tuple[bool, str]:
    try:
        _validate_ai_url(endpoint)
        url = f"{endpoint.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key and api_key != "lm-studio":
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model or "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Respond with OK."}],
            "max_tokens": 16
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
                choices = data.get("choices") or []
                ans = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                return True, f"Connected to OpenAI-compatible endpoint ({model or 'default'})! Response: {ans[:30]}"
            return False, f"Endpoint returned HTTP {resp.status}"
    except HTTPException as he:
        return False, he.detail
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
    """
    raw = (api_link or "").strip()
    raw_low = raw.lower()
    if not raw or raw_low in ("builtin", "offline", "none", "local_heuristic"):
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

    # Gemini check: AIza API keys or native Google Generative Language URLs (not /openai OpenAI-compat)
    is_gemini_url = "generativelanguage.googleapis.com" in raw_low and "/openai" not in raw_low
    is_gemini_key = raw.startswith("AIza") or ("gemini" in raw_low and "://" not in raw and ":" not in raw and not raw_low.startswith("gemini-"))
    if is_gemini_key or is_gemini_url:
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

    # Ollama check: :11434 or ollama keyword without OpenAI /v1 path
    if ":11434" in raw or ("ollama" in raw_low and "/v1" not in raw_low):
        host = raw
        if not host.lower().startswith(("http://", "https://")):
            host = f"http://{host}"
        for suffix in ["/api/generate", "/api/tags", "/api", "/v1"]:
            if host.endswith(suffix):
                host = host[:-len(suffix)]
        host = host.rstrip("/")
        _validate_ai_url(host)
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
    if ":1234" in raw or "lmstudio" in raw_low:
        endpoint = raw
        if not endpoint.lower().startswith(("http://", "https://")):
            endpoint = f"http://{endpoint}"
        if not endpoint.endswith("/v1"):
            endpoint = endpoint.rstrip("/") + "/v1"
        _validate_ai_url(endpoint)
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

    # OpenAI / OpenRouter / Groq / OpenAI-compatible check
    if raw.startswith(("sk-", "gsk_")) or any(dom in raw_low for dom in ["openai.com", "openrouter.ai", "groq.com", "/v1", "/openai"]):
        endpoint = "https://api.openai.com/v1"
        api_key = ""
        model = "gpt-4o-mini"
        if raw.startswith("gsk_"):
            api_key = raw
            endpoint = "https://api.groq.com/openai/v1"
            model = "llama-3.3-70b-versatile"
        elif raw.startswith("sk-"):
            api_key = raw
            if raw.startswith("sk-or-") or "openrouter" in raw_low:
                endpoint = "https://openrouter.ai/api/v1"
                model = "meta-llama/llama-3.3-70b-instruct"
        elif raw_low.startswith(("http://", "https://")):
            _validate_ai_url(raw)
            endpoint = raw.rstrip("/")
            if "groq.com" in raw_low:
                model = "llama-3.3-70b-versatile"
            elif "openrouter.ai" in raw_low:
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
    if raw_low.startswith(("http://", "https://")):
        _validate_ai_url(raw)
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

    # Default fallback for bare unrecognized tokens: treat as OpenAI-compat key unless Gemini-shaped
    return {
        "provider": "openai_compat",
        "type_label": "Custom API Key",
        "type_badge": "API Key",
        "color": "sky",
        "endpoint": "https://api.openai.com/v1",
        "api_key": raw,
        "model": "gpt-4o-mini",
        "description": "API Key detected for viral title generation."
    }


def call_gemini_title_generator(dialogue: str, creator_name: str, user_id: int | None = None) -> str | None:
    settings = load_settings(user_id)
    api_key = settings.get("gemini_api_key", "").strip()
    if not api_key or not dialogue:
        return None
    model_name = settings.get("gemini_model", "gemini-1.5-flash").strip()
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", model_name):
        return None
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
            "maxOutputTokens": 64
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
            candidates = data.get("candidates") or []
            if candidates:
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = (parts[0].get("text") or "").strip() if parts else ""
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
        "max_tokens": 64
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
            choices = data.get("choices") or []
            raw = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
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
    provider = settings.get("provider", "gemini" if settings.get("gemini_api_key") else "builtin")

    if provider == "builtin":
        return None
    if provider == "ollama":
        return call_ollama_title_generator(dialogue, creator_name, user_id=user_id)
    if provider == "openai_compat":
        return call_openai_compat_title_generator(dialogue, creator_name, user_id=user_id)
    if provider == "gemini":
        return call_gemini_title_generator(dialogue, creator_name, user_id=user_id)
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
                with title_file.open("x", encoding="utf-8") as output:
                    output.write(ai_title)
            except FileExistsError:
                return title_file.read_text(encoding="utf-8").strip().upper()
            except Exception:
                pass
            return ai_title

    # Pick an actual line of dialogue when no external title provider is configured.
    if spoken_sentences:
        line = next((line for line in spoken_sentences if 12 <= len(line) <= 72), spoken_sentences[0])
        return line[:72].upper()

    # 6. Fallback based on clean stem
    clean = re.sub(r"_\d{8}_\d{6}.*", "", mp4_stem)
    clean = re.sub(r"_\d+s$", "", clean)
    clean = re.sub(r"clip_\d+.*", "", clean)
    clean = clean.replace(f"{c_name}_", "").replace("_", " ").strip().upper()
    return clean or f"{c_name.upper()} HIGHLIGHT"


@lru_cache(maxsize=2048)
def _media_duration(path: Path, modified_ns: int) -> str:
    """Cache by path and modification time so polling reuses unchanged media."""
    try:
        output = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            stderr=subprocess.DEVNULL, timeout=4, text=True,
        )
        seconds = round(float(output))
        return f"{seconds // 60}:{seconds % 60:02d}"
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return "—"


def recording_owner(path: Path) -> str:
    """Only index captures. An upload staging file is never a recording."""
    if re.match(r"upload_\d{8}_\d{6}_[a-f0-9]{10}_", path.name):
        return ""
    match = re.fullmatch(r"(.+)_\d{8}_\d{6}\.(?:mp4|ts)", path.name, re.I)
    return match.group(1) if match else ""


def get_session_thumbnail(creator_name: str, user_id: int | None = None, clips_dir: Path | None = None, rec_dir: Path | None = None) -> str:
    """
    Extracts an actual 16:9 thumbnail frame from the recording or clip of the stream.
    """
    if user_id is None:
        return "/static/avatars/default.svg"
    c_root = clips_dir or CLIPS_DIR
    r_root = rec_dir or REC_DIR
    thumbs_root = c_root / "_thumbs"
    thumbs_root.mkdir(parents=True, exist_ok=True)
    out_thumb = thumbs_root / f"{creator_name.lower()}_session.jpg"
    thumb_url = f"/clips/user_{user_id}/_thumbs/{out_thumb.name}"

    if out_thumb.exists() and out_thumb.stat().st_size > 0:
        return thumb_url

    # Match recordings case-insensitively across Twitch/YouTube display names
    rec_files = sorted(
        [
            f
            for f in r_root.glob("*.mp4")
            if f.is_file() and recording_owner(f).lower() == creator_name.lower()
        ],
        key=lambda f: f.stat().st_size,
        reverse=True,
    )
    video_source = None
    if rec_files and rec_files[0].stat().st_size > 100000:
        video_source = rec_files[0]
    else:
        c_dir = c_root / creator_name
        c_clips = list(c_dir.glob("*.mp4")) if c_dir.exists() else []
        if c_clips:
            video_source = c_clips[0]

    if video_source and video_source.exists():
        try:
            cmd = ["ffmpeg", "-y", "-i", str(video_source), "-vf", "scale=480:-2", "-vframes", "1", "-q:v", "2", str(out_thumb)]
            subprocess.run(cmd, capture_output=True, timeout=10)
            if out_thumb.exists() and out_thumb.stat().st_size > 0:
                return thumb_url
        except Exception:
            pass

    return "/static/avatars/default.svg"


_PROTECTED_RECORDINGS_LOCK = threading.Lock()
_PROTECTED_RECORDING_PATHS: set[Path] = set()
_SHARED_WHISPER_MODELS: dict[str, object] = {}


def _get_whisper_model(name: str):
    if name not in _SHARED_WHISPER_MODELS:
        import whisper
        _SHARED_WHISPER_MODELS[name] = whisper.load_model(name)
    return _SHARED_WHISPER_MODELS[name]


class CreatorSession:
    """Manages recording, chat monitoring, spike detection and clipping for an individual creator."""

    def __init__(self, name: str, info: dict, manager: "WatcherManager"):
        self.name = name
        self.info = info
        self.manager = manager
        self._state_lock = threading.RLock()
        self.platform = info.get("platform", "twitch")
        self.handle = info.get("handle", name)
        self.stream_url = ""
        self.youtube_video_id = None
        self.retry_at = 0.0
        self.retry_count = 0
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
        self._recorder_exit_logged = False
        self._yt_resolve_inflight = False
        self._last_yt_resolve_at = 0.0

        # Custom Range Recording (Point A -> Point B)
        self.custom_rec_active = False
        self.custom_rec_start_stream_time = 0.0
        self.custom_rec_start_wall_time = 0.0

        self._seed_buckets()

    def _seed_buckets(self):
        with self._state_lock:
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

    def _resolve_youtube_live_id_async(self):
        with self._state_lock:
            if self._yt_resolve_inflight or self.platform != "youtube" or self.youtube_video_id or not self.stream_url:
                return
            self._yt_resolve_inflight = True
            self._last_yt_resolve_at = time.time()
            probe_url = self.stream_url

        def _worker():
            yt_id = None
            try:
                probe = subprocess.run(
                    find_streamlink_base_cmd() + ["--json", probe_url],
                    capture_output=True, text=True, timeout=15,
                )
                if probe.returncode == 0 and probe.stdout:
                    yt_id = json.loads(probe.stdout).get("metadata", {}).get("id")
            except Exception:
                pass
            finally:
                with self._state_lock:
                    self._yt_resolve_inflight = False
                    if self.is_running and yt_id and not self.youtube_video_id and self.platform == "youtube":
                        self.youtube_video_id = yt_id
                        if not (self.chat_listener and getattr(self.chat_listener, "running", False)):
                            self.chat_listener = YouTubeChatListener(video_id=yt_id, on_log=self.manager.add_log)
                            self.chat_listener.start()
                            self.is_monitoring_chat = True
                            self.manager.add_log(f"[YouTube Chat] Resolved live broadcast ({yt_id}) and connected chat for {self.name}.")

        threading.Thread(target=_worker, daemon=True, name=f"YTLiveResolve_{self.name}").start()

    def ensure_chat_listener(self, resolve_live_id: bool = False):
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
            yt_id = target_info.get("youtube_video_id") or self.youtube_video_id
            if yt_id:
                self.youtube_video_id = yt_id
                self.chat_listener = YouTubeChatListener(video_id=yt_id, on_log=self.manager.add_log)
                self.chat_listener.start()
                self.is_monitoring_chat = True
                self.manager.add_log(f"[YouTube Chat] Connected to live chat ({yt_id}) for {self.name}.")
            else:
                self.is_monitoring_chat = False
                if resolve_live_id and self.stream_url:
                    self._resolve_youtube_live_id_async()
                else:
                    self.manager.add_log(f"Selected {self.name}. YouTube live ID will resolve when stream starts.")
        elif self.platform == "kick":
            self.is_monitoring_chat = False
            self.manager.add_log(f"Selected {self.name} (Kick stream recording ready).")
        else:
            channel = target_info.get("channel", self.name)
            self.chat_listener = TwitchIRCListener(channel=channel, on_log=self.manager.add_log)
            self.chat_listener.start()
            self.is_monitoring_chat = True
            self.manager.add_log(f"[Twitch IRC] Connected to #{channel} chat for {self.name}.")

    def stop_chat(self):
        if self.chat_listener:
            self.chat_listener.stop()
        self.chat_listener = None
        self.is_monitoring_chat = False
        self.detector = None

    def _finalize_session_async(self, rec: StreamRecorder | None, proc: ClipProcessor | None):
        if not rec:
            return

        def _worker():
            if proc:
                try:
                    proc.work_queue.join()
                except Exception:
                    pass
            try:
                rec_resolved = rec.rec_path.resolve()
                deadline = time.time() + 60.0
                while time.time() < deadline:
                    with _PROTECTED_RECORDINGS_LOCK:
                        if rec_resolved not in _PROTECTED_RECORDING_PATHS:
                            break
                    time.sleep(0.5)
            except Exception:
                pass
            rec.finalize_mp4()

        threading.Thread(target=_worker, daemon=True, name=f"FinalizeRec_{self.name}").start()

    def start(self, min_messages: int = 5, quality: str = "720p60,best", whisper_model: str = "tiny", layout: str = "blur") -> tuple[bool, str]:
        with self._state_lock:
            if self.is_running and self.recorder and self.recorder.is_alive():
                return True, f"Recording already running for {self.name}"

            self.retry_at = 0.0
            if shutil.disk_usage(REC_DIR).free < 256 * 1024**2:
                self.is_running = False
                return False, "Less than 256 MB free for recordings."
            self.retry_count = 0
            self.youtube_video_id = None
            self.min_messages = min_messages
            self.quality = quality
            self.whisper_model = whisper_model
            self.layout = (layout or "blur").strip().lower()
            self._recorder_exit_logged = False
            self.ensure_chat_listener(resolve_live_id=True)
            if self.detector:
                self.detector.min_messages = min_messages

            target_info = resolve_stream_target(self.handle or self.name)
            target_info["display_name"] = self.name
            self.manager.add_log(f"Starting stream recording for {self.platform.upper()}: {self.stream_url} ({self.name})...")

            if self.clip_processor:
                self.clip_processor.stop()
                self.clip_processor = None

            self.recorder = StreamRecorder(
                target_info=target_info,
                quality=self.quality,
                rec_dir=self.manager.rec_dir,
                on_log=self.manager.add_log,
            )
            started = self.recorder.start()
            if not started:
                self.is_running = False
                self.stop_chat()
                return False, f"Could not start recording for {self.name}. Check stream availability."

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
        with self._state_lock:
            if self.retry_at:
                self.retry_at = 0.0
                self.is_running = False
                return True, f"Cancelled reconnect for {self.name}."
            if not self.is_running:
                return False, f"Stream recording is not currently running for {self.name}."

            self.is_running = False
            rec = self.recorder
            proc = self.clip_processor
            self.manager.add_log(f"Stopping stream recorder for {self.name}...")
            self.stop_chat()
            if rec:
                rec.stop()
            if proc:
                proc.stop()
            if rec:
                self._finalize_session_async(rec, proc)
            if (self.platform or "").lower() != "twitch":
                with _SHARED_LIVE_LOCK:
                    _SHARED_LIVE_STATUS.pop(((self.platform or "youtube").lower(), self.name.lower()), None)
            self.manager.add_log(f"Stream recorder stopped for {self.name}.")
            return True, f"Stream recorder stopped for {self.name}."

    def _current_rec_media_seconds(self) -> float:
        if self.recorder and self.recorder.rec_path:
            src = self.recorder.rec_path if self.recorder.rec_path.exists() else self.recorder.final_mp4_path
            probed = probe_media_duration(src)
            if probed is not None:
                return probed
        return self.get_elapsed()

    def manual_clip(self) -> tuple[bool, str]:
        with self._state_lock:
            if not self.is_running or not self.recorder or not self.recorder.is_alive():
                return False, f"Stream recording is not active for {self.name}. Click 'Start Monitor' first."

            stream_time = self.recorder.get_elapsed_stream_time()
            if stream_time < 3:
                return False, "Stream has just connected. Please allow ~5 seconds for the video buffer."

            media_time = self._current_rec_media_seconds()
            if media_time < 2.0 and (not self.recorder.rec_path.exists() or self.recorder.rec_path.stat().st_size == 0):
                return False, "Recording is still buffering initial video frames. Please wait a few seconds."

            self.manager.add_log(f"[Manual Clip] Triggered for {self.name} at {media_time:.1f}s. Cutting 30s 9:16 vertical video...")
            self.clip_processor.schedule_recent(media_time)
            return True, f"Manual clip scheduled for {self.name}."

    def get_elapsed(self) -> float:
        if self.recorder and self.is_running and self.recorder.is_alive():
            return self.recorder.get_elapsed_stream_time()
        return 0.0

    def get_custom_rec_elapsed(self) -> int:
        if self.custom_rec_active and self.custom_rec_start_wall_time > 0:
            return int(time.time() - self.custom_rec_start_wall_time)
        return 0

    def start_custom_record(self) -> tuple[bool, str]:
        with self._state_lock:
            if self.custom_rec_active:
                return True, f"Custom recording already active for {self.name}."

            if not (self.is_running and self.recorder and self.recorder.is_alive()):
                started, msg = self.start(
                    min_messages=self.min_messages,
                    quality=self.quality,
                    whisper_model=self.whisper_model,
                    layout=self.layout,
                )
                if not started:
                    return False, f"Could not connect stream for {self.name}: {msg}"

            self.custom_rec_active = True
            self.custom_rec_start_stream_time = self._current_rec_media_seconds()
            self.custom_rec_start_wall_time = time.time()
            self.manager.add_log(f"[{self.name}] Custom recording started at {self.custom_rec_start_stream_time:.1f}s.")
            return True, f"Custom recording started for {self.name} (Point A marked)."

    def stop_custom_record(self) -> tuple[bool, str]:
        with self._state_lock:
            if not self.custom_rec_active:
                return False, f"No active custom recording for {self.name}."

            self.custom_rec_active = False
            start_t = self.custom_rec_start_stream_time
            elapsed = self._current_rec_media_seconds()
            end_t = elapsed if elapsed > start_t else start_t + max(3.0, (time.time() - self.custom_rec_start_wall_time) if self.custom_rec_start_wall_time else 3.0)
            dur = max(3.0, end_t - start_t)
            now_wall = time.time()

            rec_path = self.recorder.rec_path if self.recorder else None
            layout_snap = self.layout
            whisper_snap = self.whisper_model
            enable_whisper_snap = self.clip_processor.enable_whisper if self.clip_processor else True

            self.manager.add_log(f"[{self.name}] Custom Video Recording STOPPED (Point B marked, duration: {dur:.1f}s). Video is saving in background...")

            submit_media_job(
                self.manager.user_id,
                f"Segment: {self.name} ({int(dur)}s)",
                lambda cb: self._process_custom_recording(
                    start_t, end_t, dur, now_wall,
                    rec_path=rec_path, layout=layout_snap, whisper_model=whisper_snap,
                    enable_whisper=enable_whisper_snap, progress_cb=cb,
                ),
            )

            return True, f"Custom video segment ({int(dur)}s) queued! Processing and subtitles are generating in background."

    def _process_custom_recording(
        self,
        start_t: float,
        end_t: float,
        duration: float,
        wall_t: float,
        rec_path: Path | None = None,
        layout: str = "blur",
        whisper_model: str = "tiny",
        enable_whisper: bool = True,
        progress_cb=None,
    ):
        if progress_cb:
            progress_cb(20, "Waiting for stream buffer...")
        time.sleep(4.0)

        source_rec = rec_path or (self.recorder.rec_path if self.recorder else None)
        if source_rec and not source_rec.exists() and source_rec.with_suffix(".mp4").exists():
            source_rec = source_rec.with_suffix(".mp4")
        if not source_rec or not source_rec.exists() or source_rec.stat().st_size == 0:
            self.manager.add_log(f"[Custom Rec Error] Recording source for {self.name} not found.")
            raise RuntimeError("Recording source missing or stream offline.")

        resolved_rec = source_rec.resolve()
        with _PROTECTED_RECORDINGS_LOCK:
            _PROTECTED_RECORDING_PATHS.add(resolved_rec)

        actual_dur = probe_media_duration(source_rec)
        if actual_dur is not None and actual_dur >= 1.5:
            end_t = min(end_t, actual_dur)
            start_t = max(0.0, min(start_t, max(0.0, actual_dur - 1.0)))
            if end_t - start_t < 1.0:
                end_t = actual_dur
                start_t = max(0.0, actual_dur - duration)
            duration = max(1.0, end_t - start_t)

        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(2)
        target_dir = self.manager.clips_dir / self.name
        target_dir.mkdir(parents=True, exist_ok=True)
        out_mp4 = target_dir / f"{self.name}_{timestamp}_custom_record_{int(duration)}s.mp4"
        staging_mp4 = target_dir / f"{out_mp4.stem}.mp4.tmp"
        out_srt = out_mp4.with_suffix(".srt")

        self.manager.add_log(f"[{self.name}] Exporting custom recording ({duration:.1f}s) to {out_mp4.name}...")
        if progress_cb:
            progress_cb(45, "Encoding 9:16 vertical clip...")

        filter_complex = build_vertical_filter_complex(layout)
        ffmpeg_cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start_t:.2f}",
            "-to", f"{end_t:.2f}",
            "-i", str(source_rec),
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "0:a?",
            *encoder_args(),
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            "-f", "mp4",
            str(staging_mp4),
        ]

        try:
            res = subprocess.run(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0 and staging_mp4.exists():
                staging_mp4.replace(out_mp4)
                size_mb = out_mp4.stat().st_size / (1024 * 1024)
                self.manager.add_log(f"[{self.name}] Custom recording ready: {out_mp4.name} ({size_mb:.2f} MB)")
                if enable_whisper:
                    try:
                        if progress_cb:
                            progress_cb(75, "Transcribing subtitles (Whisper)...")
                        from whisper.utils import get_writer
                        with _WHISPER_LOCK:
                            model = _get_whisper_model(whisper_model)
                            transcription = model.transcribe(str(out_mp4))
                            writer = get_writer("srt", str(out_srt.parent))
                            writer(transcription, str(out_mp4))
                        generate_eye_catching_title(self.name, out_mp4.stem, out_srt, user_id=self.manager.user_id, allow_ai=True)
                    except Exception as we:
                        self.manager.add_log(f"[Whisper Error] {we}")
                        return "Segment saved; caption generation failed."
            else:
                self.manager.add_log(f"[FFmpeg Error] Custom recording failed: {res.stderr[-300:]}")
                raise RuntimeError("Custom segment FFmpeg encode failed.")
        finally:
            if staging_mp4.exists():
                staging_mp4.unlink(missing_ok=True)
            with _PROTECTED_RECORDINGS_LOCK:
                _PROTECTED_RECORDING_PATHS.discard(resolved_rec)

    def tick(self, now: float):
        should_resolve_yt = False
        with self._state_lock:
            if self.retry_at:
                if now >= self.retry_at:
                    attempt = self.retry_count
                    self.start(self.min_messages, self.quality, self.whisper_model, self.layout)
                    self.retry_count = attempt
                return
            if self.is_running and self.recorder and self.recorder.is_alive():
                # Track first media independently of browser polling, even on scheduled starts.
                self.recorder.get_elapsed_stream_time()
            elif self.is_running and self.recorder and not self._recorder_exit_logged:
                self.is_running = False
                self.stop_chat()
                self._recorder_exit_logged = True
                reason = self.recorder.last_error or "stream went offline or ended"
                self.manager.add_log(f"[Streamlink] Recording ended for {self.name}: {reason}")
                if self.clip_processor:
                    self.clip_processor.stop()
                captured = isinstance(self.recorder.first_bytes_time, (float, int))
                was_custom_rec = self.custom_rec_active
                self._finalize_session_async(self.recorder, self.clip_processor)
                self.clip_processor = None
                self.custom_rec_active = False
                if was_custom_rec:
                    self.manager.add_log(f"[{self.name}] Custom segment recording ended because the stream disconnected.")
                if captured:
                    self.retry_count = 0
                if (captured or self.retry_count) and self.retry_count < 3:
                    delay = (5, 15, 45)[self.retry_count]
                    self.retry_count += 1
                    self.retry_at = now + delay
                    self.is_running = True
                    self.manager.add_log(f"{self.name} disconnected. Retrying in {delay}s.")
                return

            if (
                self.is_running
                and self.platform == "youtube"
                and not self.youtube_video_id
                and not self._yt_resolve_inflight
                and (now - self._last_yt_resolve_at) >= 20.0
            ):
                should_resolve_yt = True
            elif (
                self.is_running
                and self.platform == "youtube"
                and self.youtube_video_id
                and (not self.chat_listener or not getattr(self.chat_listener, "running", False))
                and (now - self._last_yt_resolve_at) >= 20.0
            ):
                self._last_yt_resolve_at = now
                self.chat_listener = YouTubeChatListener(video_id=self.youtube_video_id, on_log=self.manager.add_log)
                self.chat_listener.start()
                self.is_monitoring_chat = True
                self.manager.add_log(f"[YouTube Chat] Reconnected live chat listener ({self.youtube_video_id}) for {self.name}.")

            elapsed_in_bucket = now - self.last_bucket_time
            if self.chat_listener and hasattr(self.chat_listener, "get_messages_in_interval"):
                current_msgs = self.chat_listener.get_messages_in_interval(self.last_bucket_time, now)
            else:
                current_msgs = 0

            self.current_live_count = current_msgs

            if elapsed_in_bucket >= 10.0:
                self.last_bucket_time = now
                count = current_msgs
                stream_time = self._current_rec_media_seconds()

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
        if should_resolve_yt:
            self._resolve_youtube_live_id_async()


class WatcherManager:
    """Manages multi-creator concurrent recording, chat monitoring, and parallel clipping per user."""

    def __init__(self, user_id: int):
        self.user_id = int(user_id)
        self.clips_dir, self.rec_dir = get_user_dirs(self.user_id)
        self.trash_dir = self.clips_dir / "_trash"
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.active_creator = ""
        self._log_lock = threading.Lock()
        self.log_messages = collections.deque(maxlen=100)
        self.scheduled = None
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

    def run_due_recording(self, now):
        with self.lock:
            if not self.scheduled or self.scheduled["at"] > now:
                return
            plan, self.scheduled = self.scheduled, None
        try:
            success, message, _ = self.start(**plan["options"])
            self.add_log(f"[Schedule] {message}")
        except Exception:
            self.add_log("[Schedule] Recording failed to start. Check the channel and disk space.")

    def _chat_velocity_loop(self):
        while self.velocity_thread_running:
            time.sleep(1.0)
            now = time.time()
            self.run_due_recording(now)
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
        plat = (platform or "twitch").lower()
        with self.lock:
            s = self.sessions.get(key)
            if s and s.is_running and s.recorder and s.recorder.is_alive():
                return True
        with _SHARED_LIVE_LOCK:
            cache_key = (plat, key)
            if cache_key in _SHARED_LIVE_STATUS:
                return _SHARED_LIVE_STATUS[cache_key]
        return False

    def _load_creators(self) -> dict:
        """Loads this user's creators from the SQLite database (seeding defaults on first sign-up)."""
        default_creators = {
            "IShowSpeed": {"name": "IShowSpeed", "platform": "youtube", "handle": "https://www.youtube.com/@IShowSpeed/live", "avatar": "/static/avatars/ishowspeed.png"},
            "Jynxzi": {"name": "Jynxzi", "platform": "twitch", "handle": "jynxzi", "avatar": "/static/avatars/jynxzi.png"},
            "KaiCenat": {"name": "KaiCenat", "platform": "twitch", "handle": "kaicenat", "avatar": "/static/avatars/kaicenat.png"},
            "MrBeast": {"name": "MrBeast", "platform": "youtube", "handle": "https://www.youtube.com/@MrBeast", "avatar": "/static/avatars/mrbeast.png"},
        }
        loaded = {}
        repaired = False
        with get_db() as conn:
            rows = conn.execute(
                "SELECT name, platform, handle, avatar FROM creators WHERE user_id = ? ORDER BY id ASC",
                (self.user_id,),
            ).fetchall()
            for r in rows:
                c_name = r["name"]
                c_plat = r["platform"]
                c_handle = r["handle"]
                c_avatar = r["avatar"]
                # Repair previously misclassified youtube_<id> records that raced against select
                yt_name_match = re.fullmatch(r"youtube_([a-zA-Z0-9_-]{11})", c_name or "", re.IGNORECASE)
                if yt_name_match and c_plat == "twitch" and f"youtube_{yt_name_match.group(1)}".lower() in (c_handle or "").lower():
                    vid = yt_name_match.group(1)
                    c_plat = "youtube"
                    c_handle = f"https://www.youtube.com/watch?v={vid}"
                    c_avatar = "/static/avatars/default.svg"
                    repaired = True
                loaded[c_name] = {
                    "name": c_name,
                    "platform": c_plat,
                    "handle": c_handle,
                    "avatar": c_avatar,
                }
            first_visit = conn.execute(
                "INSERT OR IGNORE INTO initialized_creators(user_id) VALUES (?)", (self.user_id,)
            ).rowcount
            if first_visit and not loaded:
                for c in default_creators.values():
                    conn.execute(
                        "INSERT OR IGNORE INTO creators (user_id, name, platform, handle, avatar) VALUES (?, ?, ?, ?, ?)",
                        (self.user_id, c["name"], c["platform"], c["handle"], c["avatar"]),
                    )
                return default_creators
        if repaired:
            self.creators = loaded
            self._save_creators()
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
            except ValueError:
                return False, "Invalid creator name."

            if clean_name.lower() in self.sessions:
                return False, "A creator with this name already exists."
            if platform != "upload":
                try:
                    info = resolve_stream_target(handle, platform)
                except ValueError:
                    return False, "Invalid channel handle or stream URL."
                platform = info["platform"]
                handle = info["stream_url"]

            creator_folder = (self.clips_dir / clean_name).resolve()
            if self.clips_dir.resolve() not in creator_folder.parents:
                return False, "Invalid creator folder path."
            creator_folder.mkdir(parents=True, exist_ok=True)

            if not avatar:
                if platform == "upload":
                    avatar = "/static/avatars/default.svg"
                elif platform == "youtube" or "youtube" in handle:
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
            matched_key = next((k for k in list(self.creators.keys()) if k.lower() == clean_name.lower()), None)
            if not matched_key:
                return False, f"Creator '{clean_name}' not found."

            s = self.sessions.pop(matched_key.lower(), None)
            if s:
                if s.is_running:
                    s.stop()
                if s.chat_listener:
                    s.chat_listener.stop()
                    s.is_monitoring_chat = False

            del self.creators[matched_key]
            self._save_creators()

            with _SHARED_LIVE_LOCK:
                for p in ("twitch", "youtube", "kick"):
                    _SHARED_LIVE_STATUS.pop((p, matched_key.lower()), None)

            if self.active_creator.lower() == matched_key.lower():
                self.active_creator = ""

            if delete_clips:
                creator_folder = self.clips_dir / matched_key
                if creator_folder.exists() and creator_folder.is_dir():
                    shutil.rmtree(creator_folder, ignore_errors=True)

            self.add_log(f"[Creator] Removed creator '{matched_key}'.")
            return True, f"Creator '{matched_key}' removed successfully."

    def _move_clip_to_trash(self, mp4_path: Path, creator_name: str, kind: str = "clip") -> str:
        trash_id = f"{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        dest_dir = self.trash_dir / trash_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        size_mb = round(mp4_path.stat().st_size / (1024 * 1024), 2) if mp4_path.exists() else 0.0
        shutil.move(str(mp4_path), str(dest_dir / mp4_path.name))
        if kind == "clip":
            for ext in (".srt", ".title"):
                side = mp4_path.with_suffix(ext)
                if side.exists() and side.is_file():
                    shutil.move(str(side), str(dest_dir / side.name))
        meta = {
            "trash_id": trash_id,
            "kind": kind,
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
            entries = []
            for entry in self.trash_dir.iterdir():
                if not entry.is_dir():
                    continue
                try:
                    mtime = entry.stat().st_mtime
                    entries.append((mtime, entry))
                except OSError:
                    continue
            entries.sort(key=lambda pair: pair[0], reverse=True)
            for _, entry in entries:
                meta_file = entry / "meta.json"
                if meta_file.exists():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8"))
                        if isinstance(meta, dict):
                            items.append(meta)
                    except Exception:
                        pass
        return items

    def restore_from_trash(self, trash_id: str) -> tuple[bool, str]:
        if not re.fullmatch(r"[a-zA-Z0-9_]+", trash_id or ""):
            return False, "Invalid trash item ID."
        with self.lock:
            src_dir = (self.trash_dir / trash_id).resolve()
            if self.trash_dir.resolve() not in src_dir.parents or not src_dir.exists():
                return False, "Trash item not found."
            meta_file = src_dir / "meta.json"
            if not meta_file.exists():
                return False, "Trash metadata missing."
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                creator = _sanitize_creator_name(str(meta.get("creator", "uploads")))
                kind = str(meta.get("kind", "clip"))
            except Exception:
                return False, "Corrupt trash metadata."
            if kind == "recording":
                dest_dir = self.rec_dir.resolve()
            else:
                dest_dir = (self.clips_dir / creator).resolve()
                if self.clips_dir.resolve() not in dest_dir.parents:
                    return False, "Invalid destination folder."
            dest_dir.mkdir(parents=True, exist_ok=True)
            files = [f for f in src_dir.iterdir() if f.is_file() and f.name != "meta.json"]
            if not any(f.suffix.lower() in (".mp4", ".ts") for f in files):
                return False, "The original video is missing."
            prefix = ""
            if any((dest_dir / f.name).exists() for f in files):
                prefix = f"restored_{secrets.token_hex(5)}_"
            for f in files:
                shutil.move(str(f), str(dest_dir / (prefix + f.name)))
            shutil.rmtree(src_dir, ignore_errors=True)
            self.add_log(f"[Trash] Restored '{meta.get('filename')}' to {creator}.")
            return True, f"Restored '{meta.get('filename')}'."

    def delete_from_trash(self, trash_id: str) -> tuple[bool, str]:
        if not re.fullmatch(r"[a-zA-Z0-9_]+", trash_id or ""):
            return False, "Invalid trash item ID."
        with self.lock:
            src_dir = (self.trash_dir / trash_id).resolve()
            if self.trash_dir.resolve() not in src_dir.parents or not src_dir.exists():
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
            except ValueError:
                return False, "Invalid creator name."

            deleted_count = 0
            skipped_active = False
            errors = []
            creator_folder = (self.clips_dir / clean_name).resolve()
            if self.clips_dir.resolve() not in creator_folder.parents:
                return False, "Invalid streamer folder path."
            if creator_folder.exists() and creator_folder.is_dir():
                for mp4 in list(creator_folder.glob("*.mp4")):
                    try:
                        self._move_clip_to_trash(mp4, clean_name, kind="clip")
                        deleted_count += 1
                    except Exception as e:
                        errors.append(str(e))
                        print(f"Error trashing clip {mp4}: {e}")

            active_paths = _active_recording_paths()
            if self.rec_dir.exists():
                for ext in ("*.mp4", "*.ts"):
                    for rf in list(self.rec_dir.glob(ext)):
                        if not rf.is_file() or recording_owner(rf).lower() != clean_name.lower():
                            continue
                        try:
                            if rf.resolve() in active_paths:
                                skipped_active = True
                                continue
                            self._move_clip_to_trash(rf, clean_name, kind="recording")
                            deleted_count += 1
                        except Exception as e:
                            errors.append(str(e))
                            print(f"Error trashing recording {rf}: {e}")

            thumb_file = self.clips_dir / "_thumbs" / f"{clean_name.lower()}_session.jpg"
            try:
                thumb_file.unlink(missing_ok=True)
            except OSError:
                pass

            if skipped_active and deleted_count == 0:
                return False, f"Cannot delete '{clean_name}' while stream recording is active. Stop Monitor first."
            if errors and deleted_count == 0:
                return False, f"Could not move files to Trash ({errors[0]})."

            if not skipped_active:
                with _SHARED_LIVE_LOCK:
                    for p in ("youtube", "kick"):
                        _SHARED_LIVE_STATUS.pop((p, clean_name.lower()), None)

            self.add_log(f"[Trash] Moved {deleted_count} video(s) for '{clean_name}' to Trash.")
            return True, f"Moved {deleted_count} video(s) for '{clean_name}' to Trash. Creator was preserved."

    def delete_clip(self, clip_path_rel: str):
        with self.lock:
            clean_rel = unquote((clip_path_rel or "").strip()).lstrip("/").replace("\\", "/")
            user_prefix = f"clips/user_{self.user_id}/"
            if clean_rel.startswith(user_prefix):
                clean_rel = clean_rel[len(user_prefix):]
            elif clean_rel.startswith("clips/"):
                clean_rel = clean_rel[len("clips/"):]

            target_file = (self.clips_dir / clean_rel).resolve()
            if self.clips_dir.resolve() not in target_file.parents:
                return False, "Invalid clip path."
            rel_parts = target_file.relative_to(self.clips_dir.resolve()).parts
            if any(part.startswith(("_", ".")) for part in rel_parts):
                return False, "Invalid clip path."
            if not target_file.is_file() or target_file.suffix.lower() != ".mp4":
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
        if os.getenv("CLIP_MAX_JSON_LOGS") == "1":
            print(json.dumps({"ts": time.time(), "event": "studio", "user_id": self.user_id, "message": text}))
        with self._log_lock:
            self.log_messages.append(f"[{now_str}] {text}")

    def get_session(self, target: str) -> CreatorSession:
        """Only an explicit start may create a new profile."""
        direct = self.sessions.get(target.strip().lower())
        if direct:
            return direct
        info = resolve_stream_target(target)
        name = _sanitize_creator_name(info["display_name"])
        for session in self.sessions.values():
            if session.platform == "upload":
                continue
            try:
                saved = resolve_stream_target(session.handle, session.platform)
            except ValueError:
                continue
            if saved["stream_url"] == info["stream_url"]:
                return session
        if name.lower() in self.sessions:
            name = f"{info['platform']}_{name}"[:40]
        success, message = self.add_creator(name, info["stream_url"], info["platform"])
        if not success:
            raise ValueError(message)
        return self.sessions[name.lower()]

    def set_active_creator(self, name: str):
        with self.lock:
            session = self.sessions.get(name.strip().lower())
            if not session:
                return False, "Creator not found."
            self.active_creator = session.name
            return True, f"Selected {session.name}"

    def start(self, target: str, **options):
        with self.lock:
            try:
                session = self.get_session(target)
                success, message = session.start(**options)
            except ValueError:
                return False, "Enter a channel handle or a stream URL.", None
            if success:
                self.active_creator = session.name
            return success, message, dict(session.info, youtube_video_id=session.youtube_video_id)

    def control(self, action: str, target: Optional[str]):
        with self.lock:
            session = self.sessions.get((target or self.active_creator or "").strip().lower())
            if not session:
                return False, "Select an existing creator."
            return getattr(session, action)()

    def get_status(self):
        now = time.time()
        self.last_active_at = now
        _touch_ui_activity(now)
        settings = load_settings(self.user_id)

        with self.lock:
            active_session = self.sessions.get(self.active_creator.lower()) if self.active_creator else None
            recording_sessions = [s for s in self.sessions.values() if s.is_running and s.recorder and s.recorder.is_alive()]
            recording_names = [s.name for s in recording_sessions]

            if active_session:
                with active_session._state_lock:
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

            creators_snapshot = dict(self.creators)
            sessions_snapshot = {k: v for k, v in self.sessions.items()}
            with self._log_lock:
                logs_snapshot = list(self.log_messages)
            trash_count = len(self.list_trash())

        # Scan clips and run ffprobe/ffmpeg thumbnails OUTSIDE self.lock so control routes never stall
        clips = []
        canonical = {name.lower(): name for name in creators_snapshot}
        creator_counts = {name: 0 for name in creators_snapshot}
        ai_candidates = []

        if self.clips_dir.exists():
            for creator_dir in self.clips_dir.iterdir():
                if creator_dir.is_dir() and not creator_dir.name.startswith((".", "_")):
                    folder_name = creator_dir.name
                    c_name = canonical.get(folder_name.lower(), folder_name)
                    creator_counts.setdefault(c_name, 0)
                    mp4_entries = []
                    for mp4 in creator_dir.glob("*.mp4"):
                        try:
                            st = mp4.stat()
                            mp4_entries.append((st, mp4))
                        except OSError:
                            continue
                    mp4_entries.sort(key=lambda pair: pair[0].st_mtime, reverse=True)

                    for stat, mp4 in mp4_entries:
                        creator_counts[c_name] += 1
                        srt_file = mp4.with_suffix(".srt")
                        has_srt = srt_file.exists()
                        rel_path = f"{folder_name}/{mp4.name}"
                        srt_rel = f"{folder_name}/{srt_file.name}" if has_srt else None

                        headline = generate_eye_catching_title(c_name, mp4.stem, srt_file, user_id=self.user_id, allow_ai=False)
                        if has_srt and not srt_file.with_suffix(".title").exists():
                            stem_key = f"{c_name}/{mp4.stem}"
                            with self.lock:
                                if (settings.get("provider") != "builtin" and len(ai_candidates) < 4
                                        and stem_key not in self._ai_titled_stems and len(self._ai_titled_stems) < 200):
                                    self._ai_titled_stems.add(stem_key)
                                    ai_candidates.append((stem_key, c_name, mp4.stem, srt_file))

                        clips.append({
                            "name": mp4.name,
                            "streamer": c_name,
                            "url": f"/clips/user_{self.user_id}/{rel_path}",
                            "size_mb": round(stat.st_size / (1024 * 1024), 2),
                            "created_at": datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%H:%M:%S"),
                            "has_srt": has_srt,
                            "srt_url": f"/clips/user_{self.user_id}/{srt_rel}" if srt_rel else None,
                            "headline": headline,
                            "modified": stat.st_mtime,
                            "duration_str": _media_duration(mp4, stat.st_mtime_ns),
                        })

        for stem_key, c_name, mp4_stem, srt_file in ai_candidates:
            def _bg_title(sk=stem_key, cn=c_name, st=mp4_stem, sf=srt_file):
                try:
                    if sf.is_file():
                        generate_eye_catching_title(cn, st, sf, self.user_id, allow_ai=True)
                finally:
                    with self.lock:
                        self._ai_titled_stems.discard(sk)

            _MEDIA_JOB_EXECUTOR.submit(_bg_title)

        clips.sort(key=lambda c: c["modified"], reverse=True)

        creators_list = []
        for c_name, info in creators_snapshot.items():
            s = sessions_snapshot.get(c_name.lower())
            c_is_recording = bool(s and s.is_running and s.recorder and s.recorder.is_alive())
            c_is_custom_recording = bool(s and s.custom_rec_active)
            c_custom_rec_elapsed = s.get_custom_rec_elapsed() if s else 0
            is_active = (self.active_creator.lower() == c_name.lower())
            plat = info.get("platform", "twitch")
            is_live = self.is_creator_live(c_name, plat)
            creators_list.append({
                "name": info["name"],
                "platform": plat,
                "handle": info.get("handle", c_name),
                "avatar": info.get("avatar", "/static/avatars/default.svg"),
                "clip_count": creator_counts.get(c_name, 0),
                "is_active": is_active,
                "is_live": is_live,
                "is_recording": c_is_recording,
                "elapsed_seconds": int(s.get_elapsed()) if c_is_recording else 0,
                "buffering": c_is_recording and s.recorder.first_bytes_time is None,
                "reconnecting": bool(s and s.retry_at),
                "is_custom_recording": c_is_custom_recording,
                "custom_rec_elapsed": c_custom_rec_elapsed,
            })

        # Match recordings case-insensitively across creators
        all_rec_files = []
        if self.rec_dir.exists():
            for ext in ("*.mp4", "*.ts"):
                for rf in self.rec_dir.glob(ext):
                    try:
                        rst = rf.stat()
                        if rf.is_file() and rst.st_size > 100000:
                            all_rec_files.append((rst, rf))
                    except OSError:
                        continue

        recordings = collections.defaultdict(list)
        for stat, path in all_rec_files:
            owner = recording_owner(path)
            if owner:
                recordings[canonical.get(owner.lower(), owner)].append((stat, path))

        sessions = []
        creators_with_media = sorted(list(set(c["streamer"] for c in clips) | set(recordings)))
        for creator_name in creators_with_media:
            c_clips = [c for c in clips if c["streamer"] == creator_name]
            c_info = creators_snapshot.get(creator_name, {})
            c_platform = c_info.get("platform", "youtube" if creator_name.lower().startswith("youtube_") else "twitch")

            title = f"{creator_name} clips" if c_clips else f"{creator_name} recording"
            category = c_platform.capitalize()
            thumb = get_session_thumbnail(creator_name, user_id=self.user_id, clips_dir=self.clips_dir, rec_dir=self.rec_dir)
            is_live = self.is_creator_live(creator_name, c_platform)

            matched_recs = sorted(
                recordings.get(creator_name, []),
                key=lambda pair: (pair[1].suffix.lower() == ".mp4", pair[0].st_size),
                reverse=True,
            )
            recording_pair = matched_recs[0] if matched_recs else None
            rec_url = f"/rec/user_{self.user_id}/{recording_pair[1].name}" if (recording_pair and recording_pair[1].suffix.lower() == ".mp4") else ""
            dur_str = _media_duration(recording_pair[1], recording_pair[0].st_mtime_ns) if rec_url else "—"
            sess_obj = sessions_snapshot.get(creator_name.lower())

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
                "is_recording": bool(sess_obj and sess_obj.is_running and sess_obj.recorder and sess_obj.recorder.is_alive()),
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

        provider = settings.get("provider", "builtin")
        gemini_configured = bool(settings.get("gemini_api_key"))
        if provider == "gemini" and gemini_configured:
            ai_label = f"Gemini ({(settings.get('gemini_model') or '1.5-flash').replace('gemini-', '')})"
        elif provider == "ollama":
            ai_label = f"Local ({settings.get('local_model', 'gemma2:9b')})"
        elif provider == "openai_compat":
            ai_label = f"AI ({settings.get('model', 'OpenAI')})"
        elif provider == "builtin":
            ai_label = "Built-in Heuristics"
        else:
            ai_label = "Configure AI"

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
            "ai_provider": provider,
            "ai_active_label": ai_label,
            "gemini_configured": gemini_configured,
            "gemini_model": settings.get("gemini_model", "gemini-1.5-flash"),
            "local_model": settings.get("local_model", "gemma2:9b"),
            "elapsed_seconds": int(elapsed),
            "bucket_history": full_buckets,
            "current_live_count": current_live_count,
            "recording_count": len(recording_sessions),
            "recording_creators": recording_names,
            "custom_rec_active": custom_rec_active,
            "custom_rec_elapsed": custom_rec_elapsed,
            "logs": logs_snapshot,
            "creators": creators_list,
            "clips": clips,
            "sessions": sessions,
            "trash_count": trash_count,
            "jobs": get_user_jobs(self.user_id),
        }


_MANAGERS_LOCK = threading.RLock()
_USER_MANAGERS: dict[int, WatcherManager] = {}
_SHARED_LIVE_LOCK = threading.Lock()
_SHARED_LIVE_STATUS: dict[tuple[str, str], bool] = {}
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

    def check_twitch_creator(c_name: str) -> tuple[tuple[str, str], bool]:
        key = c_name.lower()
        try:
            url = f"https://decapi.me/twitch/uptime/{c_name}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            res = urllib.request.urlopen(req, timeout=3.0).read().decode().strip().lower()
            if "offline" not in res and "not found" not in res and len(res) > 3:
                return ("twitch", key), True
        except Exception:
            pass
        return ("twitch", key), False

    while True:
        try:
            now = time.time()
            with _SHARED_LIVE_LOCK:
                idle_seconds = now - _LAST_UI_ACTIVITY

            with _MANAGERS_LOCK:
                managers = list(_USER_MANAGERS.values())

            twitch_creators: dict[str, str] = {}
            recording_keys: set[tuple[str, str]] = set()

            for mgr in managers:
                with mgr.lock:
                    for c_name, info in mgr.creators.items():
                        key = c_name.lower()
                        plat = (info.get("platform") or "twitch").lower()
                        s = mgr.sessions.get(key)
                        if s and s.is_running and s.recorder and s.recorder.is_alive():
                            recording_keys.add((plat, key))
                        if plat == "twitch":
                            twitch_creators.setdefault(key, c_name)

            if idle_seconds > 120 and not recording_keys:
                time.sleep(15)
                continue

            results: dict[tuple[str, str], bool] = {cache_key: True for cache_key in recording_keys}
            to_check = [
                c_name
                for key, c_name in twitch_creators.items()
                if ("twitch", key) not in recording_keys
            ]

            if to_check:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(to_check))) as executor:
                    for cache_key, is_live in executor.map(check_twitch_creator, to_check):
                        results[cache_key] = is_live

            with _SHARED_LIVE_LOCK:
                keep_twitch = {("twitch", k) for k in twitch_creators}
                for cache_key in list(_SHARED_LIVE_STATUS.keys()):
                    if cache_key not in recording_keys and cache_key not in keep_twitch:
                        _SHARED_LIVE_STATUS.pop(cache_key, None)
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
    with _PROTECTED_RECORDINGS_LOCK:
        active = set(_PROTECTED_RECORDING_PATHS)
    with _MANAGERS_LOCK:
        for mgr in _USER_MANAGERS.values():
            with mgr.lock:
                for sess in mgr.sessions.values():
                    has_pending = bool(sess.clip_processor and not sess.clip_processor.work_queue.empty())
                    if (sess.is_running or has_pending) and sess.recorder and getattr(sess.recorder, "rec_path", None):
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
        "free_mb": shutil.disk_usage(REC_DIR).free // mb,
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
        # Never evict a queued or running task.
        user_jobs = sorted([j for j in _MEDIA_JOBS.values() if j["user_id"] == int(user_id) and j["status"] in ("done", "warning", "error")], key=lambda x: x["created_at"])
        for old in user_jobs[:-30]:
            _MEDIA_JOBS.pop(old["id"], None)

    def _runner():
        _update_job(job_id, status="running", progress=15, message="Starting...")
        try:
            result = fn(lambda pct, msg: _update_job(job_id, status="running", progress=pct, message=msg))
            with _JOBS_LOCK:
                cur_status = _MEDIA_JOBS.get(job_id, {}).get("status")
            if cur_status not in ("done", "error"):
                if isinstance(result, str):
                    _update_job(job_id, status="warning", progress=100, message=result)
                else:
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
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=400, detail="That username is already taken.") from exc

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


WhisperModel = Literal["tiny", "base", "small", "medium", "large", "turbo"]
Layout = Literal["blur", "split"]


class StartRequest(BaseModel):
    target: str = Field(min_length=1, max_length=2048)
    min_messages: int = Field(default=5, ge=1, le=100)
    quality: str = Field(default="720p60,best", pattern=r"^[a-zA-Z0-9_,]+$")
    whisper_model: WhisperModel = "tiny"
    layout: Layout = "blur"


class SelectCreatorRequest(BaseModel):
    name: str
    handle: str = ""
    platform: str = ""


class AddCreatorRequest(BaseModel):
    name: str
    handle: str
    platform: str = "twitch"


class ScheduleRequest(StartRequest):
    at: float = Field(gt=0, allow_inf_nan=False)


@app.post("/api/schedule")
def schedule_recording(req: ScheduleRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    now = time.time()
    if not now < req.at <= now + 30 * 86400:
        raise HTTPException(400, "Choose a future time within 30 days.")
    with manager.lock:
        if manager.scheduled:
            raise HTTPException(409, "Cancel the existing scheduled start first.")
        if req.target.strip().lower() not in manager.sessions:
            try:
                resolve_stream_target(req.target)
            except ValueError:
                raise HTTPException(400, "Enter a channel handle or a stream URL.") from None
        manager.scheduled = {"at": req.at, "options": req.model_dump(exclude={"at"})}
    return {"message": "Start scheduled. Keep the studio server running."}


@app.post("/api/schedule/cancel")
def cancel_recording(user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    with manager.lock:
        if not manager.scheduled:
            raise HTTPException(409, "No pending start. Check the recording controls.")
        manager.scheduled = None
    return {"message": "Scheduled start cancelled."}


@app.post("/api/start")
def api_start(req: StartRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    success, msg, creator = manager.start(
        target=req.target,
        min_messages=req.min_messages,
        quality=req.quality,
        whisper_model=req.whisper_model,
        layout=req.layout,
    )
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg, "creator": creator}


class RecordingControl(BaseModel):
    target: str | None = None


def _control(action: str, req: RecordingControl | None, user: dict):
    if action in ("manual_clip", "start_custom_record"):
        _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    success, message = manager.control(action, req.target if req else None)
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"status": "ok", "message": message}


@app.post("/api/stop")
def api_stop(req: RecordingControl | None = None, user: dict = Depends(get_current_user)):
    return _control("stop", req, user)


@app.post("/api/clip-now")
def api_clip_now(req: RecordingControl | None = None, user: dict = Depends(get_current_user)):
    return _control("manual_clip", req, user)


@app.post("/api/custom-record/start")
def api_custom_record_start(req: RecordingControl | None = None, user: dict = Depends(get_current_user)):
    return _control("start_custom_record", req, user)


@app.post("/api/custom-record/stop")
def api_custom_record_stop(req: RecordingControl | None = None, user: dict = Depends(get_current_user)):
    return _control("stop_custom_record", req, user)


@app.post("/api/upload-video")
async def api_upload_video(
    file: UploadFile = File(...),
    creator: str = Form("uploads"),
    whisper_model: WhisperModel = Form("tiny"),
    layout: Layout = Form("blur"),
    highlight: bool = Form(False),
    face_crop: bool = Form(False),
    user: dict = Depends(get_current_user),
):
    _check_rate_limit(f"upload:{user['id']}", max_calls=6, window_sec=60)
    manager = get_user_manager(user["id"])
    try:
        try:
            clean_creator = _sanitize_creator_name(creator or "uploads")
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve)) from ve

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

        if file.size == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")
        if file.size and file.size > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Video exceeds 250 MB upload limit.")

        if shutil.disk_usage(REC_DIR).free < (file.size or 0) + 256 * 1024**2:
            raise HTTPException(status_code=507, detail="Insufficient free disk space for conversion.")
        target_dir = (manager.clips_dir / clean_creator).resolve()
        if manager.clips_dir.resolve() not in target_dir.parents:
            raise HTTPException(status_code=400, detail="Invalid creator folder path.")

        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        timestamp += "_" + secrets.token_hex(5)
        stem = re.sub(r"[^a-zA-Z0-9_.-]", "_", Path(raw_filename).stem).strip(".")[:100]
        safe_filename = (stem or "video") + ext
        temp_input = manager.rec_dir / f"upload_{timestamp}_{safe_filename}"

        total_bytes = 0
        with _PROTECTED_RECORDINGS_LOCK:
            _PROTECTED_RECORDING_PATHS.add(temp_input.resolve())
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
            if total_bytes == 0:
                raise HTTPException(status_code=400, detail="The uploaded file is empty.")
        except BaseException:
            with _PROTECTED_RECORDINGS_LOCK:
                _PROTECTED_RECORDING_PATHS.discard(temp_input.resolve())
            if temp_input.exists():
                temp_input.unlink(missing_ok=True)
            raise

        staging = None
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            with manager.lock:
                if not any(k.lower() == clean_creator.lower() for k in manager.creators):
                    manager.add_creator(name=clean_creator, handle=clean_creator, platform="upload")

            base_stem = safe_filename.rsplit(".", 1)[0]
            out_clip_name = f"{base_stem}_{timestamp}_9_16_{layout}.mp4"
            staging = manager.rec_dir / f"encoding_{timestamp}.mp4.tmp"
            out_clip_path = target_dir / out_clip_name
            out_srt_path = target_dir / f"{out_clip_name.rsplit('.', 1)[0]}.srt"

            def process_upload(progress_cb=None):
                try:
                    if progress_cb:
                        progress_cb(30, f"Encoding 9:16 ({layout}) video...")
                    manager.add_log(f"[Upload] Processing video '{safe_filename}' into 9:16 vertical short (layout={layout})...")
                    seek = []
                    filter_complex = build_vertical_filter_complex(layout)
                    if highlight or face_crop:
                        duration = probe_media_duration(temp_input)
                        if not duration or duration > 7200:
                            raise ValueError("Upload analysis needs a readable video up to two hours.")
                        start = loudest_window(temp_input, duration) if highlight else 0
                        if highlight:
                            seek = ["-ss", str(start), "-t", "30"]
                        if face_crop:
                            filter_complex = face_filter(temp_input, start, min(30, duration) if highlight else duration)
                    cmd = [
                        "ffmpeg", "-y", *seek, "-i", str(temp_input),
                        "-filter_complex", filter_complex,
                        "-map", "[v]", "-map", "0:a?",
                        *encoder_args(),
                        "-c:a", "aac", "-b:a", "128k",
                        "-movflags", "+faststart",
                        "-f", "mp4",
                        str(staging),
                    ]
                    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if res.returncode == 0 and staging.exists():
                        staging.replace(out_clip_path)
                        manager.add_log(f"[Upload] Generated 9:16 video: {out_clip_name} ({out_clip_path.stat().st_size / (1024*1024):.2f} MB)")
                        try:
                            if progress_cb:
                                progress_cb(70, "Transcribing subtitles (Whisper)...")
                            from whisper.utils import get_writer
                            manager.add_log(f"[Whisper] Transcribing subtitles ({whisper_model})...")
                            with _WHISPER_LOCK:
                                model = _get_whisper_model(whisper_model)
                                transcription = model.transcribe(str(out_clip_path))
                                writer = get_writer("srt", str(out_srt_path.parent))
                                writer(transcription, str(out_clip_path))
                            manager.add_log(f"[Whisper] Subtitles created: {out_srt_path.name}")
                            if progress_cb:
                                progress_cb(90, "Generating viral headline...")
                            generate_eye_catching_title(clean_creator, out_clip_path.stem, out_srt_path, user_id=user["id"], allow_ai=True)
                        except Exception as e:
                            manager.add_log(f"Caption or title generation failed: {e}")
                            return "Video saved. Caption or title generation failed."
                    else:
                        manager.add_log(f"FFmpeg error on upload: {res.stderr[-200:].decode('utf-8', errors='ignore')}")
                        raise RuntimeError("Video conversion failed. Check the source file and FFmpeg log.")
                finally:
                    with _PROTECTED_RECORDINGS_LOCK:
                        _PROTECTED_RECORDING_PATHS.discard(temp_input.resolve())
                        _PROTECTED_RECORDING_PATHS.discard(staging.resolve())
                    staging.unlink(missing_ok=True)
                    if temp_input.exists():
                        temp_input.unlink(missing_ok=True)

            with _PROTECTED_RECORDINGS_LOCK:
                _PROTECTED_RECORDING_PATHS.add(staging.resolve())
            job_id = submit_media_job(user["id"], f"Upload: {safe_filename}", process_upload)
        except BaseException:
            with _PROTECTED_RECORDINGS_LOCK:
                _PROTECTED_RECORDING_PATHS.discard(temp_input.resolve())
                if staging:
                    _PROTECTED_RECORDING_PATHS.discard(staging.resolve())
            temp_input.unlink(missing_ok=True)
            raise
        manager.add_log(f"[Upload] Received video: {safe_filename}. Queued for 9:16 conversion...")
        return {
            "status": "ok",
            "message": f"Queued '{safe_filename}' for 9:16 conversion ({layout})...",
            "creator": clean_creator,
            "job_id": job_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/creators/select")
def api_select_creator(req: SelectCreatorRequest, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    target = req.handle.strip() if req.handle.strip() else req.name
    success, msg = manager.set_active_creator(target)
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
    raw_name = req.get("name", "") if isinstance(req, dict) else ""
    name = raw_name if isinstance(raw_name, str) else ""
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


def _resolve_clip(root: Path, owner_id: int, url: str) -> Path:
    relative = unquote(url).lstrip("/")
    if relative.startswith("clips/"):
        relative = relative[len("clips/"):]
    if relative.startswith(f"user_{owner_id}/"):
        relative = relative[len(f"user_{owner_id}/"):]
    path = (root / relative).resolve()
    if root.resolve() not in path.parents:
        raise HTTPException(status_code=404, detail="Clip not found")
    rel_parts = path.relative_to(root.resolve()).parts
    if any(part.startswith(("_", ".")) for part in rel_parts):
        raise HTTPException(status_code=404, detail="Clip not found")
    if path.suffix.lower() != ".mp4" or not path.is_file():
        raise HTTPException(status_code=404, detail="Clip not found")
    return path


class UpdateTitleRequest(BaseModel):
    clip_url: str
    title: str


@app.post("/api/clips/title")
def api_update_clip_title(req: UpdateTitleRequest, user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    mp4_path = _resolve_clip(manager.clips_dir, user["id"], req.clip_url)
    title_path = mp4_path.with_suffix(".title")
    title_path.write_text(req.title.strip().upper(), encoding="utf-8")
    return {"status": "ok", "title": req.title.strip().upper()}


class BurnClipRequest(BaseModel):
    clip_url: str
    include_headline: bool = True
    quality: Literal["compact", "standard", "high"] = "standard"
    watermark: str = Field(default="", max_length=32)
    include_subtitles: bool = True
    caption_style: Literal["white", "yellow", "large"] = "white"


@app.post("/api/clips/burn")
def api_burn_clip(req: BurnClipRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    mp4_path = _resolve_clip(manager.clips_dir, user["id"], req.clip_url)

    creator_name = mp4_path.parent.name
    srt_file = mp4_path.with_suffix(".srt") if req.include_subtitles else None
    headline = generate_eye_catching_title(creator_name, mp4_path.stem, mp4_path.with_suffix(".srt"), user_id=user["id"], allow_ai=False) if req.include_headline else ""
    exports_dir = manager.clips_dir / "_exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    out_name = f"{mp4_path.stem}_captioned_{secrets.token_hex(3)}.mp4"
    out_path = exports_dir / out_name

    ok, msg = burn_clip_overlays(mp4_path, out_path, srt_path=srt_file, headline=headline, caption_style=req.caption_style,
                                 watermark=req.watermark, quality=req.quality)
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
    start_sec: float = Field(ge=0, allow_inf_nan=False)
    end_sec: float = Field(gt=0, allow_inf_nan=False)


@app.post("/api/clips/trim")
def api_trim_clip(req: TrimClipRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"heavy:{user['id']}", max_calls=20, window_sec=60)
    manager = get_user_manager(user["id"])
    mp4_path = _resolve_clip(manager.clips_dir, user["id"], req.clip_url)

    creator_dir = mp4_path.parent
    start_lbl = f"{req.start_sec:.1f}".rstrip("0").rstrip(".").replace(".", "_")
    end_lbl = f"{req.end_sec:.1f}".rstrip("0").rstrip(".").replace(".", "_")
    out_name = f"{mp4_path.stem}_trim_{start_lbl}s_{end_lbl}s_{secrets.token_hex(3)}.mp4"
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
    raw = (req.get("streamer") if isinstance(req.get("streamer"), str) else req.get("name")) if isinstance(req, dict) else ""
    streamer_name = raw if isinstance(raw, str) else ""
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
    raw = (req.get("clip_path") or req.get("path") or req.get("url")) if isinstance(req, dict) else ""
    clip_path = raw if isinstance(raw, str) else ""
    success, msg = manager.delete_clip(clip_path)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.get("/api/status")
def api_status(user: dict = Depends(get_current_user)):
    manager = get_user_manager(user["id"])
    status = manager.get_status()
    with manager.lock:
        plan = manager.scheduled
        status["scheduled"] = {"at": plan["at"], "target": plan["options"]["target"]} if plan else None
    return status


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
        target = manager.clips_dir
        target.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(target)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            if not shutil.which("xdg-open"):
                raise HTTPException(status_code=501, detail="No file manager launcher (xdg-open) available.")
            subprocess.Popen(["xdg-open", str(target)])
        return {"status": "ok", "path": str(target)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


class UniversalAISettingsRequest(BaseModel):
    api_link: str
    model: Optional[str] = None
    validate_connection: Optional[bool] = False


class AIDetectRequest(BaseModel):
    api_link: str


class AISettingsRequest(BaseModel):
    provider: Optional[str] = None
    gemini_api_key: Optional[str] = None
    gemini_model: Optional[str] = None
    local_host: Optional[str] = None
    local_model: Optional[str] = None
    universal_link: Optional[str] = None
    api_endpoint: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


class AITestRequest(BaseModel):
    provider: Optional[str] = None
    api_link: Optional[str] = None
    gemini_api_key: Optional[str] = None
    gemini_model: Optional[str] = None
    local_host: Optional[str] = None
    local_model: Optional[str] = None
    api_endpoint: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


@app.post("/api/settings/ai/detect")
def api_detect_ai(req: AIDetectRequest, user: dict = Depends(get_current_user)):
    _check_rate_limit(f"ai:{user['id']}", max_calls=30, window_sec=60)
    _validate_ai_url(req.api_link)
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
        "universal_link": "" if provider == "builtin" else raw_link,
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
    active_provider = settings.get("provider", "builtin")
    installed_ollama_models = get_ollama_models(host) if active_provider == "ollama" else []

    universal_link = settings.get("universal_link", "")
    if not universal_link:
        if active_provider == "gemini" and raw_key:
            universal_link = raw_key
        elif active_provider == "ollama":
            universal_link = host
        elif active_provider == "openai_compat":
            universal_link = settings.get("api_endpoint", "")

    masked_link = _mask_universal_link(universal_link, [raw_key, raw_api_key])
    has_saved_secret = bool(
        (active_provider == "gemini" and raw_key)
        or (active_provider == "openai_compat" and raw_api_key and raw_api_key != "lm-studio")
        or ("••••••••" in masked_link)
    )
    current_detection = _sanitize_detection(parse_and_detect_ai_link(universal_link))

    return {
        "provider": active_provider,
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
    _check_rate_limit(f"ai:{user['id']}", max_calls=20, window_sec=60)
    if req.local_host:
        _validate_ai_url(req.local_host)
    if req.api_endpoint:
        _validate_ai_url(req.api_endpoint)
    if req.universal_link:
        _validate_ai_url(req.universal_link)
    updates = {}
    if req.provider is not None:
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
    _check_rate_limit(f"ai:{user['id']}", max_calls=20, window_sec=60)
    key = req.api_key.strip()
    model = (req.model or "gemini-1.5-flash").strip()
    if not key:
        raise HTTPException(status_code=400, detail="Gemini API key cannot be empty.")
    if req.validate_key:
        ok, msg = test_gemini_key(key, model)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
    save_settings({
        "provider": "gemini",
        "gemini_api_key": key,
        "gemini_model": model,
        "universal_link": key,
    }, user["id"])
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
    _check_rate_limit(f"ai:{user['id']}", max_calls=20, window_sec=60)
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
    cur = load_settings(user["id"])
    updates = {"gemini_api_key": ""}
    if cur.get("provider") == "gemini":
        updates["provider"] = "builtin"
        updates["universal_link"] = ""
    save_settings(updates, user["id"])
    return {"status": "ok", "message": "Gemini API key removed."}


@app.get("/", response_class=HTMLResponse)
def index_page():
    return FileResponse(STATIC_DIR / "index.html")


def main():
    import uvicorn
    parser = argparse.ArgumentParser(description="Clip Max Studio Server")
    parser.add_argument("--port", type=int, default=8000, help="Port to run web server on")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host to bind server to")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    browser_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    if not args.no_browser:
        threading.Thread(target=lambda: (time.sleep(1.2), webbrowser.open(f"http://{browser_host}:{args.port}")), daemon=True).start()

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
