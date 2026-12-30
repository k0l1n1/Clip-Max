"""Test-only substitute for Streamlink. Produce a local, real-time MPEG-TS capture."""
import os
import subprocess
import sys

if __name__ == "__main__":
    dest = sys.argv[sys.argv.index("-o") + 1]
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error", "-re",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=8", "-t", "60",
        "-c:v", "libx264", "-preset", "ultrafast", "-f", "mpegts",
    ]
    if os.name != "nt":
        os.execlp("ffmpeg", *cmd, dest)
    # On Windows, os.execlp detaches the child; stream through Python so stop() closes cleanly.
    proc = subprocess.Popen([*cmd, "pipe:1"], stdout=subprocess.PIPE)
    try:
        with open(dest, "wb") as out:
            while proc.stdout and (chunk := proc.stdout.read(8192)):
                out.write(chunk)
                out.flush()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
