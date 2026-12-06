"""첫 영상 스트림의 표시 시계를 읽는다. 첫 표시 프레임이 클립 0초다."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from fractions import Fraction
import json
import math
from pathlib import Path
import subprocess
from typing import Sequence


class TimelineError(ValueError):
    """프레임의 표시 시각을 확인할 수 없다."""


@dataclass(frozen=True)
class FrameTimeline:
    first_pts_sec: float
    times: tuple[float, ...]
    duration_sec: float | None = None

    def select(self, segments, sample_fps=None) -> list[int]:
        """반열린 구간에 속하는 표시 순번. 표본 시각에 표시 중인 프레임을 한 번만 고른다."""
        if sample_fps is not None and (type(sample_fps) not in (int, float)
                or not math.isfinite(sample_fps) or sample_fps <= 0):
            raise ValueError("invalid sample rate")
        chosen = set()
        for start, end in segments:
            if (not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end))
                    or not 0 <= start < end):
                raise ValueError("invalid segment bounds")
            first, stop = bisect_left(self.times, start), bisect_left(self.times, end)
            if first == stop:
                continue
            if sample_fps is None:
                chosen.update(range(first, stop))
                continue
            # 구간 시작이 프레임 사이면 구간 안의 첫 PTS로 제한한다.
            chosen.add(first)
            anchor = Fraction(str(start))
            limit = Fraction(str(end))
            rate = Fraction(str(sample_fps))
            for i in range(first + 1, stop):
                left = Fraction(str(self.times[i]))
                tick = anchor + math.ceil((left - anchor) * rate) / rate
                right = self.times[i + 1] if i + 1 < len(self.times) else self.duration_sec
                # 마지막 프레임의 지속 시간이 없으면 알려진 PTS까지만 사용한다.
                contains_tick = tick == left if right is None else tick < min(limit, Fraction(str(right)))
                if contains_tick:
                    chosen.add(i)
        return sorted(chosen)


def _probe(path: Path, timeout_sec: float, origin_only: bool, interval: str | None = None):
    command = ["ffprobe", "-v", "error", "-select_streams", "v:0"]
    if origin_only:
        # 초기 B 프레임 재정렬에 필요한 패킷을 허용하고 긴 영상 전체를 디코딩하지 않는다.
        interval = "%+#64"
    if interval is not None:
        command += ["-read_intervals", interval]
    command += ["-show_frames", "-show_entries", "frame=pts,duration:frame_side_data=:stream=time_base",
                "-of", "json", str(path)]
    try:
        result = subprocess.run(command, capture_output=True, check=True, timeout=timeout_sec)
        if result.stderr.strip():
            raise TimelineError("video decode error")
        data = json.loads(result.stdout)
        if not data["streams"]:
            return None
        base = Fraction(data["streams"][0]["time_base"])
        frames = data["frames"][:1] if origin_only else data["frames"]
        ticks = [row["pts"] for row in frames]
        if (base <= 0 or not ticks or any(type(t) is not int for t in ticks)
                or any(b <= a for a, b in zip(ticks, ticks[1:]))):
            raise TimelineError("invalid presentation timestamps")
        tail = frames[-1].get("duration")
        duration = float((ticks[-1] - ticks[0] + tail) * base) if type(tail) is int and tail > 0 else None
        return FrameTimeline(float(ticks[0] * base), tuple(float((t - ticks[0]) * base) for t in ticks), duration)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
        raise TimelineError("unverified presentation timestamps") from exc


def read_video_origin(path: Path, timeout_sec: float = 120) -> float | None:
    timeline = _probe(path, timeout_sec, origin_only=True)
    return None if timeline is None else timeline.first_pts_sec


def read_video_timeline(path: Path, timeout_sec: float = 120, *, interval: str | None = None) -> FrameTimeline:
    """구간 probe의 times는 그 구간에서 디코딩한 첫 표시 PTS(first_pts_sec)를 기준으로 한다."""
    timeline = _probe(path, timeout_sec, origin_only=False, interval=interval)
    if timeline is None:
        raise TimelineError("missing video stream")
    return timeline


def decoded_frames(capture, timeline: FrameTimeline, indices: Sequence[int]):
    """OpenCV의 FFmpeg 디코더와 ffprobe의 표시 순번·상대 PTS가 일치할 때만 표본을 낸다."""
    import cv2

    wanted = set(indices)
    decoder_origin = None
    for i, expected in enumerate(timeline.times):
        if not capture.grab():
            raise TimelineError("video decoder stopped before last PTS")
        pts = capture.get(cv2.CAP_PROP_POS_MSEC) / 1000
        if decoder_origin is None:
            decoder_origin = pts
        if not math.isclose(pts - decoder_origin, expected, rel_tol=0, abs_tol=1e-6):
            raise TimelineError("decoder and probe PTS disagree")
        if i in wanted:
            ok, frame = capture.retrieve()
            if not ok:
                raise TimelineError("video frame unavailable")
            yield i, expected, frame
    if capture.grab():
        raise TimelineError("video decoder produced additional frames")
