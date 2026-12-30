"""Create a portable source distribution from tracked runtime files only."""
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

root = Path(__file__).resolve().parents[1]
version = "1.0.0-rc.1"
out = Path(sys.argv[1] if len(sys.argv) > 1 else f"dist/Clip-Max-{version}.zip").resolve()
out.parent.mkdir(parents=True, exist_ok=True)
files = ["README.md", "LICENSE", "server.py", "clip_watcher.py", "highlights.py", "recover.py",
         "requirements.txt", "requirements-face.txt", "web.sh", "web.bat", "web.ps1",
         "watch.sh", "watch.bat", "watch.ps1", "static/index.html", "static/studio.css", "static/studio.js",
         "static/vendor", "static/avatars"]
subprocess.run(["git", "archive", "--format=zip", "--prefix=Clip-Max/", "-o", str(out),
                "HEAD", "--", *files], cwd=root, check=True)
with ZipFile(out) as archive:
    assert archive.testzip() is None
    for filename in files:
        assert any(name.startswith("Clip-Max/" + filename) for name in archive.namelist()), filename
print(out)
