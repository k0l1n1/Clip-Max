"""Optional upload analysis. All times are seconds relative to the input."""
import math
import re
import subprocess
from pathlib import Path


def loudest_window(source: Path, duration: float) -> float:
    """Center a 30-second window on the loudest three seconds of programme audio."""
    if duration <= 30:
        return 0.0
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-i", str(source),
        "-vn", "-af", "ebur128=framelog=info", "-f", "null", "-",
    ], capture_output=True, text=True, errors="replace", timeout=180)
    readings = re.findall(r"\bt:\s*([\d.]+).*?\bS:\s*(-?[\d.]+)", result.stderr)
    levels = [(float(db), float(t)) for t, db in readings if float(db) > -70]
    if result.returncode or not levels:
        raise ValueError("No audible highlight found. Choose whole video instead.")
    _, peak = max(levels, key=lambda item: item[0])
    return max(0.0, min(peak - 16.5, duration - 30))


def face_filter(source: Path, start: float, length: float) -> str:
    """Sample the largest frontal face and smoothly pan a portrait crop."""
    try:
        import cv2
    except ImportError as exc:
        raise ValueError("Face crop needs OpenCV 4. Disable face crop or install the optional dependency.") from exc
    if not hasattr(cv2, "CascadeClassifier"):
        raise ValueError("Install opencv-python-headless>=4.10,<5 for face crop.")
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    video = cv2.VideoCapture(str(source))
    samples = []
    try:
        if not video.isOpened():
            raise ValueError("Could not decode frames for face crop.")
        interval = max(1, length / 48)
        for i in range(min(48, math.ceil(length / interval))):
            video.set(cv2.CAP_PROP_POS_MSEC, 1000 * (start + i * interval))
            ok, frame = video.read()
            if not ok:
                continue
            h, w = frame.shape[:2]
            gray = cv2.cvtColor(cv2.resize(frame, (480, max(1, round(480*h/w)))), cv2.COLOR_BGR2GRAY)
            faces = detector.detectMultiScale(gray, 1.1, 5, minSize=(24, 24))
            if len(faces):
                x, _, width, _ = max(faces, key=lambda box: box[2])
                samples.append((i * interval, (x + width/2) / 480))
    finally:
        video.release()
    return pan_filter(samples)


def pan_filter(samples):
    position = str(samples[0][1]) if samples else "0.5"
    for (t, x), (next_t, next_x) in zip(samples, samples[1:]):
        position += f"+({next_x-x:.6f})*clip((t-{t:.3f})/{next_t-t:.3f},0,1)"
    return ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920:x='clip(iw*({position})-540,0,iw-1080)':y='(ih-oh)/2',"
            "setsar=1,format=yuv420p[v]")
