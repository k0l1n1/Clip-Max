"""End-to-end smoke test. Run from the repository root with Playwright and FFmpeg."""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import sync_playwright


def verify(root, source):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
        )
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(60000)
        page.goto(root)
        page.wait_for_selector("#connection[data-online=true]")
        page.evaluate("openGeminiModal()")
        page.wait_for_selector('#btn-universal-save:enabled')
        page.fill('#modal-input-universal-link', 'http://127.0.0.1:1234/v1')
        page.wait_for_function("document.getElementById('detect-provider-desc').textContent.includes('1234')")
        page.wait_for_selector('#btn-universal-save:enabled')
        page.click('#btn-universal-save')
        page.wait_for_selector('#modal-gemini-key', state='hidden')
        page.evaluate("openGeminiModal()")
        page.wait_for_function("document.getElementById('modal-input-universal-link').value.includes('1234')")
        page.fill('#modal-input-universal-link', '')
        page.wait_for_function("document.getElementById('detect-provider-desc').textContent.includes('transcript')")
        page.click('#btn-universal-save')
        page.wait_for_selector('#modal-gemini-key', state='hidden')
        assert page.request.get(root.rstrip('/') + '/api/settings/ai').json()['provider'] == 'builtin'
        page.set_input_files("#file-uploader", source)
        page.wait_for_function("document.querySelector('#stat-clips-today').textContent === '1'")
        page.click("#menu-button")
        page.click("#nav-btn-all")
        page.click(".star-clip")
        page.select_option("#library-filter", "star")
        page.fill("#library-search", "no-such-upload")
        assert page.locator("#all-sessions-container video").count() == 0
        page.fill("#library-search", "")
        page.select_option("#library-filter", "all")
        assert page.evaluate("timeToSeconds('00:01:02,250')") == 62.25
        page.locator("#all-sessions-container video").first.locator("..").click()
        page.wait_for_function("Number(document.querySelector('#trim-end-sec').value) === 2")
        page.fill("#clip-title-input", "Sam's best: 100%")
        page.click("#title-editor button")
        page.wait_for_function("""document.getElementById('modal-review-title').textContent === "SAM'S BEST: 100%" """)
        for width in (320, 390, 768, 1366):
            page.set_viewport_size({"width": width, "height": 800})
            assert page.locator("#modal-review-player > div").evaluate("n => n.scrollWidth <= n.clientWidth")
            if os.getenv("CLIP_MAX_SCREENSHOTS") and width in (390, 1366):
                page.screenshot(path=f"{os.environ['CLIP_MAX_SCREENSHOTS']}/editor-{width}.png")
        page.locator("#cut-end").press("ArrowLeft")
        assert page.input_value("#trim-end-sec") == "1.999"
        page.click(".export-settings summary")
        page.fill("#watermark", "QA 100%")
        page.select_option("#export-quality", "compact")
        page.fill("#collection", "Test reel")
        page.locator("#collection").press("Tab")
        page.click(".export-settings summary")
        page.fill("#trim-end-sec", "1")
        page.click("#btn-modal-trim-save")
        page.wait_for_function("document.getElementById('modal-video-player').src.includes('_trim_')")
        with page.expect_download() as download:
            page.click("#btn-modal-burn-export")
        assert download.value.path().stat().st_size > 0
        page.click('button[onclick="deleteModalClip()"]')
        page.wait_for_selector("#modal-review-player", state="hidden")
        page.click("#nav-btn-trash")
        page.locator('button[onclick^="restoreTrashItem"]').click()
        page.wait_for_function("document.querySelector('#stat-clips-today').textContent === '2'")
        page.keyboard.press("Escape")
        page.click("#nav-btn-home")
        page.fill("#home-input-link", "bad target")
        page.click("#view-home [data-start]")
        page.locator("#toast-container").get_by_text("Enter a channel handle or a stream URL.").wait_for()
        assert page.is_visible("#view-home")
        assert not errors, errors
        browser.close()


def main():
    with tempfile.TemporaryDirectory() as scratch:
        base = Path(scratch)
        app = base / "studio"
        app.mkdir()
        for file in ("server.py", "clip_watcher.py", "highlights.py"):
            shutil.copy(file, app)
        shutil.copytree("static", app / "static")
        # Exercise the optional transcription fallback without downloading models.
        (app / "whisper.py").write_text("raise ImportError('No model in UI check')\n")
        source = base / "test-pattern.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=640x360:rate=5", "-t", "2", str(source)], check=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        root = f"http://127.0.0.1:{port}"
        server = subprocess.Popen([sys.executable, "server.py", "--no-browser", "--port", str(port)], cwd=app)
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError("Studio exited during startup")
                try:
                    with urlopen(root, timeout=2):
                        break
                except OSError:
                    time.sleep(.2)
            verify(root, source)
        finally:
            server.terminate()
            server.wait(timeout=15)
    print("Studio smoke test passed")


if __name__ == "__main__":
    main()
