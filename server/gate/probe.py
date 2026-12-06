"""ffprobe로 길이·해상도·fps·회전·오디오 유무를 읽는다."""

from __future__ import annotations

import json
import math
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from typing import Optional

from server.gate.types import MediaInfo
from server.media_timeline import FrameTimeline, read_video_origin, read_video_timeline


def probe(path: Path, timeout_sec: float = 120.0, *, timeline: FrameTimeline | None = None) -> Optional[MediaInfo]:
    """읽을 수 없거나 영상 스트림이 없으면 None."""
    deadline = time.monotonic() + timeout_sec
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "format=start_time,duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,start_time,duration"
        ":stream_side_data=rotation",
        "-of", "json",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_sec, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
        if timeline is None:
            # 등록 원본은 길 수 있다. 시작 프레임과 마지막 키프레임부터 EOF까지만 확인한다.
            meta = data["format"]
            origin = read_video_origin(path, max(0, deadline - time.monotonic()))
            if origin is None:
                return None
            seek = max(origin, float(meta.get("start_time") or 0) + float(meta["duration"]) - 1)
            tail = read_video_timeline(path, max(0, deadline - time.monotonic()), interval=f"{seek:.6f}%")
        else:
            origin, tail = timeline.first_pts_sec, timeline
        if tail.duration_sec is not None:
            end = tail.first_pts_sec + tail.duration_sec
        else:
            video = next(s for s in data["streams"] if s["codec_type"] == "video")
            end = float(video["start_time"]) + float(video["duration"])
            if end <= tail.first_pts_sec + tail.times[-1]:
                return None
        return parse_probe(data, duration_sec=end - origin)
    except (ValueError, KeyError, TypeError, ZeroDivisionError, StopIteration):
        return None


def parse_probe(data: dict, *, duration_sec: float | None = None) -> Optional[MediaInfo]:
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        return None
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    duration = duration_sec
    if duration is None:
        duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    fps = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
    width, height = int(video["width"]), int(video["height"])
    if not math.isfinite(duration) or duration <= 0 or fps <= 0 or width <= 0 or height <= 0:
        return None

    rotation = 0
    for side in video.get("side_data_list", []):
        if "rotation" in side:
            rotation = int(round(float(side["rotation"]))) % 360
    if rotation in (90, 270):
        width, height = height, width
    return MediaInfo(
        duration_sec=round(duration, 3),
        width=width,
        height=height,
        fps=round(fps, 3),
        rotation=rotation,
        has_audio=has_audio,
    )


def _rate(value: Optional[str]) -> float:
    if not value or value in ("0/0", "0"):
        return 0.0
    return float(Fraction(value))
