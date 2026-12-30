"""Salvage interrupted recordings offline without replacing or deleting any originals."""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from clip_watcher import probe_media_duration


def recover(source: Path):
    if source.suffix.lower() != ".ts" or not source.is_file() or source.is_symlink():
        raise ValueError("Choose a local .ts file.")
    target = source.with_suffix(".mp4")
    if target.exists():
        return "already present"
    with tempfile.TemporaryDirectory(dir=source.parent) as scratch:
        staging = Path(scratch) / "recovered.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "mpegts",
                        "-i", str(source.resolve()), "-map", "0:v:0", "-map", "0:a?",
                        "-c", "copy", "-movflags", "+faststart", str(staging)],
                       check=True, timeout=300)
        if not (probe_media_duration(staging) or 0) > 0:
            raise ValueError("No playable media.")
        # An exclusive link avoids overwriting a file created during remux.
        os.link(staging, target)
    return "recovered"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path, nargs="+", help="Closed MPEG-TS recordings")
    failed = False
    for source in parser.parse_args().sources:
        try:
            result = recover(source)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failed = True
            result = str(error)
        print(json.dumps({"file": source.name, "result": result}))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
