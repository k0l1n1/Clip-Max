import subprocess

import pytest

from highlights import loudest_window, pan_filter


def test_audio_window_and_portrait_pan(tmp_path):
    audio = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=duration=45:sample_rate=8000", "-af",
                    "volume='if(lt(t,38),0.01,1)':eval=frame", str(audio)], check=True)
    assert loudest_window(audio, 45) == 15
    assert loudest_window(audio, 20) == 0
    for samples in [[], [(0, 0.3), (1, 0.7), (2, 0.4)]]:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=s=640x360:r=1:d=1", "-filter_complex", pan_filter(samples),
                        "-map", "[v]", "-f", "null", "-"], check=True)


def test_inaudible_upload(tmp_path):
    audio = tmp_path / "quiet.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc",
                    "-t", "1", str(audio)], check=True)
    with pytest.raises(ValueError, match="No audible"):
        loudest_window(audio, 35)
