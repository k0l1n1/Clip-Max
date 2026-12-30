import subprocess

from recover import recover


def test_salvage_is_non_destructive(tmp_path):
    source = tmp_path / "interrupted.ts"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=s=160x90:d=1", "-c:v", "libx264", str(source)], check=True)
    data = source.read_bytes()
    assert recover(source) == "recovered"
    assert source.with_suffix(".mp4").stat().st_size
    assert recover(source) == "already present"
    assert data == source.read_bytes()
