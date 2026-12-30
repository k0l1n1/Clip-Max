"""Test-only substitute for Streamlink. Produce a local, real-time MPEG-TS capture."""
import os
import sys

if __name__ == "__main__":
    dest = sys.argv[sys.argv.index("-o") + 1]
    os.execlp("ffmpeg", "ffmpeg", "-nostdin", "-loglevel", "error", "-re",
              "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=8", "-t", "60",
              "-c:v", "libx264", "-preset", "ultrafast", "-f", "mpegts", dest)
