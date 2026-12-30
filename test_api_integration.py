import json
import os
import time
import urllib.request

BASE_URL = os.getenv("CLIP_MAX_TEST_URL", "http://127.0.0.1:8000")
AUTH_TOKEN = None

def req(path, method="GET", data=None, token=None):
    url = f"{BASE_URL}{path}"
    headers = {"Content-Type": "application/json"} if data is not None else {}
    tok = token if token is not None else AUTH_TOKEN
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    body = json.dumps(data).encode("utf-8") if data is not None else None
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read().decode("utf-8", errors="replace")
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, {"raw": raw}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"detail": raw}
    except Exception as e:
        return 0, str(e)

def run_tests():
    global AUTH_TOKEN
    print("=== STARTING FULL API INTEGRATION TEST ===")

    # 0a. Direct access without login must succeed (200)
    code, res = req("/api/status", token="")
    print(f"0a. Direct GET /api/status (no login): code={code}")
    assert code == 200, f"Expected 200 without login, got {code}"

    code, res = req("/api/settings/ai", token="")
    assert code == 200, f"Expected 200 on /api/settings/ai without login, got {code}"

    # 0b. Register User A and verify login token
    ts = int(time.time() * 1000)
    user_a = f"test_a_{ts}"
    user_b = f"test_b_{ts}"
    code, res = req("/api/auth/register", method="POST", data={"username": user_a, "password": "password123"}, token="")
    print(f"0b. Register User A ({user_a}): code={code}")
    assert code == 200 and res.get("token")
    AUTH_TOKEN = res["token"]
    user_a_id = res["user"]["id"]

    # 0c. Register User B and verify isolation from User A
    code, res_b = req("/api/auth/register", method="POST", data={"username": user_b, "password": "password123"}, token="")
    assert code == 200 and res_b.get("token")
    token_b = res_b["token"]
    code, _ = req(f"/clips/user_{user_a_id}/nonexistent.mp4", token=token_b)
    print(f"0c. Cross-user media access blocked: code={code}")
    assert code == 403, f"Expected 403 when User B accesses User A's clip path, got {code}"
    
    # 1. Test GET /api/status
    code, res = req("/api/status")
    print(f"1. GET /api/status: code={code}, creators={len(res.get('creators', []))}, clips={len(res.get('clips', []))}")
    assert code == 200, f"Expected 200, got {code}"
    
    # 2. Test POST /api/creators (Add new test creator)
    test_creator = "testbot_verify"
    code, res = req("/api/creators", method="POST", data={
        "name": test_creator,
        "platform": "twitch",
        "handle": "testbot_verify"
    })
    print(f"2. POST /api/creators: code={code}, res={res}")
    assert code in (200, 400), f"Unexpected status {code}"

    # 3. Test POST /api/creators/select
    code, res = req("/api/creators/select", method="POST", data={"name": test_creator})
    print(f"3. POST /api/creators/select: code={code}, res={res}")
    assert code == 200

    # 4. Test POST /api/custom-record/start
    code, res = req("/api/custom-record/start", method="POST", data={"target": test_creator})
    print(f"4. POST /api/custom-record/start: code={code}, res={res}")
    assert code == 200

    # 5. Check status custom_rec_active
    time.sleep(1)
    code, res = req("/api/status")
    creator_obj = next((c for c in res["creators"] if c["name"] == test_creator), None)
    print(f"5. GET /api/status during custom rec: is_custom_rec={creator_obj.get('is_custom_recording') if creator_obj else False}")
    assert creator_obj and creator_obj.get("is_custom_recording") is True

    # 6. Test POST /api/custom-record/stop
    code, res = req("/api/custom-record/stop", method="POST", data={"target": test_creator})
    print(f"6. POST /api/custom-record/stop: code={code}, res={res}")
    assert code == 200

    # 7. Test POST /api/clip-now when not watching (should return 400 or proper feedback)
    code, res = req("/api/clip-now", method="POST", data={"target": test_creator})
    print(f"7. POST /api/clip-now: code={code}, res={res}")
    assert code in (200, 400)

    # 8. Test POST /api/clips/title with existing clip
    status_code, status_res = req("/api/status")
    clips = status_res.get("clips", [])
    if clips:
        first_clip = clips[0]
        code, res = req("/api/clips/title", method="POST", data={
            "clip_url": first_clip["url"],
            "title": "UPDATED VERIFIED HEADLINE TITLE"
        })
        print(f"8. POST /api/clips/title: code={code}, res={res}")
        assert code == 200

    # 9. Test POST /api/stop
    code, res = req("/api/stop", method="POST", data={"target": test_creator})
    print(f"9. POST /api/stop: code={code}, res={res}")
    assert code == 200

    # 10. Test DELETE /api/videos/session/{streamer}
    code, res = req(f"/api/videos/session/{test_creator}", method="DELETE")
    print(f"10. DELETE /api/videos/session: code={code}, res={res}")
    assert code == 200

    # 11. Test DELETE /api/creators/{name}
    code, res = req(f"/api/creators/{test_creator}", method="DELETE")
    print(f"11. DELETE /api/creators/{test_creator}: code={code}, res={res}")
    assert code == 200

    # 12. Test Gemini API Key Settings
    code, res = req("/api/settings/gemini")
    print(f"12. GET /api/settings/gemini: code={code}, res={res}")
    assert code == 200

    code, res = req("/api/settings/gemini", method="POST", data={"api_key": "AIzaSyTestMockKey12345", "model": "gemini-1.5-flash", "validate_key": False})
    print(f"13. POST /api/settings/gemini: code={code}, res={res}")
    assert code == 200
    assert res.get("has_key") is True

    code, res = req("/api/settings/gemini")
    print(f"14. GET /api/settings/gemini (after save): code={code}, masked_key={res.get('masked_key')}")
    assert code == 200 and res.get("has_key") is True

    # 15. Test DELETE /api/settings/gemini
    code, res = req("/api/settings/gemini", method="DELETE")
    print(f"15. DELETE /api/settings/gemini: code={code}, res={res}")
    assert code == 200

    # 16. Test GET /api/settings/ai
    code, res = req("/api/settings/ai")
    print(f"16. GET /api/settings/ai: code={code}, provider={res.get('provider')}, ollama_models={res.get('ollama_models')}")
    assert code == 200

    # 17. Test POST /api/settings/ai (Save local ollama provider)
    code, res = req("/api/settings/ai", method="POST", data={
        "provider": "ollama",
        "local_host": "http://127.0.0.1:11434",
        "local_model": "gemma2:9b"
    })
    print(f"17. POST /api/settings/ai: code={code}, res={res}")
    assert code == 200

    # 18. Test GET /api/settings/ollama/models
    code, res = req("/api/settings/ollama/models")
    print(f"18. GET /api/settings/ollama/models: code={code}, available={res.get('available')}, count={len(res.get('models', []))}")
    assert code == 200

    # 19. Test POST /api/settings/ai/test for builtin engine
    code, res = req("/api/settings/ai/test", method="POST", data={"provider": "builtin"})
    print(f"19. POST /api/settings/ai/test (builtin): code={code}, res={res}")
    assert code == 200

    # 20. Test POST /api/settings/ai/detect for multiple types (Ollama, Gemini, LM Studio, Builtin)
    code, res = req("/api/settings/ai/detect", method="POST", data={"api_link": "http://127.0.0.1:11434"})
    print(f"20a. Detect Ollama: code={code}, provider={res.get('detection', {}).get('provider')}")
    assert code == 200 and res["detection"]["provider"] == "ollama"

    code, res = req("/api/settings/ai/detect", method="POST", data={"api_link": "AIzaSyTestMockKey12345"})
    print(f"20b. Detect Gemini: code={code}, provider={res.get('detection', {}).get('provider')}")
    assert code == 200 and res["detection"]["provider"] == "gemini"
    assert "AIzaSyTestMockKey12345" not in json.dumps(res), "Raw API key must not be echoed in detect response!"

    # 20d. Verify saved secret keys are never leaked in /api/settings/ai or /api/settings/ai/universal
    code, res = req("/api/settings/ai/universal", method="POST", data={
        "api_link": "AIzaSySecretLeakCheck9876",
        "model": "gemini-1.5-flash",
        "validate_connection": False
    })
    assert code == 200
    assert "AIzaSySecretLeakCheck9876" not in json.dumps(res), "Raw API key leaked in /universal response!"

    code, res = req("/api/settings/ai")
    assert code == 200
    assert "AIzaSySecretLeakCheck9876" not in json.dumps(res), "Raw API key leaked in GET /api/settings/ai!"
    assert res.get("has_saved_secret") is True and "••••" in (res.get("masked_link") or "")
    print(f"20d. Secret masking check passed: masked_link={res.get('masked_link')}")

    # Clean up mock Gemini key after test
    req("/api/settings/gemini", method="DELETE")

    code, res = req("/api/settings/ai/detect", method="POST", data={"api_link": "http://localhost:1234/v1"})
    print(f"20c. Detect LM Studio: code={code}, provider={res.get('detection', {}).get('provider')}")
    assert code == 200 and res["detection"]["provider"] == "openai_compat"

    # 21. Test POST /api/settings/ai/universal (Single place to post API link)
    code, res = req("/api/settings/ai/universal", method="POST", data={
        "api_link": "http://127.0.0.1:11434",
        "model": "gemma2:9b",
        "validate_connection": False
    })
    print(f"21. Universal save (Ollama): code={code}, res={res.get('message')}")
    assert code == 200

    # 22. Test POST /api/settings/ai/test with api_link (builtin)
    code, res = req("/api/settings/ai/test", method="POST", data={
        "api_link": "builtin"
    })
    print(f"22. Test connection with api_link (builtin): code={code}, res={res}")
    assert code == 200

    # 23. Test Universal reset to Built-in
    code, res = req("/api/settings/ai/universal", method="POST", data={
        "api_link": "builtin",
        "validate_connection": False
    })
    print(f"23. Universal save (Builtin): code={code}, res={res.get('message')}")
    assert code == 200

    # 24. Direct access without session token falls back to default studio user
    AUTH_TOKEN = None
    code, _ = req("/api/status")
    print(f"24. GET /api/status without token: code={code}")
    assert code == 200, f"Expected 200 without token, got {code}"

    # 25. Test Fix 3 security validations (path traversal & SSRF metadata block)

    code, _ = req("/api/creators", method="POST", data={"name": "../escape", "platform": "twitch", "handle": "x"})
    print(f"25a. Path traversal creator rejected: code={code}")
    assert code == 400

    code, _ = req("/api/clips/title", method="POST", data={"clip_url": "../../secret.mp4", "title": "bad"})
    print(f"25b. Path traversal clip title rejected: code={code}")
    assert code == 404

    code, _ = req("/api/settings/ai/test", method="POST", data={"api_link": "http://169.254.169.254/latest/meta-data/"})
    print(f"25c. SSRF metadata URL rejected: code={code}")
    assert code == 400

    # 26. Test Trash / Recovery endpoints
    code, res = req("/api/trash")
    print(f"26a. GET /api/trash: code={code}, count={len(res.get('items', []))}")
    assert code == 200 and "items" in res

    code, _ = req("/api/trash/restore/nonexistent_id", method="POST")
    assert code == 400

    code, res = req("/api/trash", method="DELETE")
    print(f"26b. DELETE /api/trash: code={code}, res={res.get('message')}")
    assert code == 200

    # 27. Test Burn Captions MP4 endpoint (path safety & 404 on missing clip)
    code, _ = req("/api/clips/burn", method="POST", data={"clip_url": "../../secret.mp4"})
    print(f"27. POST /api/clips/burn path safety: code={code}")
    assert code == 404

    # 28. Test Storage Stats & Auto-Cleanup endpoints
    code, res = req("/api/storage/stats")
    print(f"28a. GET /api/storage/stats: code={code}, stats={res.get('stats')}")
    assert code == 200 and "clips_mb" in res.get("stats", {})

    code, res = req("/api/storage/cleanup", method="POST", data={"clean_all_recordings": False})
    print(f"28b. POST /api/storage/cleanup: code={code}, cleanup={res.get('cleanup')}")
    assert code == 200 and "freed_mb" in res.get("cleanup", {})

    # 29. Test Clip Trimmer endpoint (path safety & 404 on missing clip)
    code, _ = req("/api/clips/trim", method="POST", data={"clip_url": "../../secret.mp4", "start_sec": 0, "end_sec": 5})
    print(f"29. POST /api/clips/trim path safety: code={code}")
    assert code == 404

    # 30. Test Background Job Queue endpoint
    code, res = req("/api/jobs")
    print(f"30. GET /api/jobs: code={code}, jobs={len(res.get('jobs', []))}")
    assert code == 200 and "jobs" in res

    print("=== ALL 30 API TESTS PASSED SUCCESSFULLY! ===")

if __name__ == "__main__":
    run_tests()
