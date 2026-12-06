"""Worker가 감시하는 프로세스에서 오디오를 읽고 등록 영상의 분석 구간을 자른다."""
from __future__ import annotations

from bisect import bisect_right
import json
import subprocess
import sys
from dataclasses import astuple
from pathlib import Path

from server.gate import probe, vad
from server.gate.types import GateConfig
from server.media_timeline import TimelineError, read_video_origin, read_video_timeline
from server.ingest.speech_window import CLIP_NAME, WINDOW_SECONDS, WindowError, select_window


def _speech(path, index, duration):
    import webrtcvad

    config = GateConfig()
    detector = webrtcvad.Vad(config.vad_aggressiveness)
    cmd = vad.pcm_command(path, config.subprocess_timeout_sec, index, duration)
    frame_bytes = vad.SAMPLE_RATE * config.vad_frame_ms // 1000 * 2
    flags = bytearray()
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            while data := proc.stdout.read(frame_bytes * 128):
                flags.extend(vad.speech_flags(data, config, detector))
        finally:
            proc.stdout.close()
        if proc.wait() != 0:
            raise WindowError("media_unreadable")
    return vad.flags_to_intervals(flags, config)


def _prepare(path, duration):
    local_video = duration is None
    if local_video:
        media = probe.probe(path)
        if media is None or not media.has_audio:
            return None
        duration = media.duration_sec
    if duration <= WINDOW_SECONDS:
        return select_window(duration, ())
    config = GateConfig()
    index = vad.select_audio_index(path, config.subprocess_timeout_sec)
    window = select_window(duration, _speech(path, index, duration))
    if local_video:
        # 창이 두 PTS 사이에서 시작하면 그 순간 표시 중인 프레임을 0초에 둔다.
        # 이후 프레임과 선택 오디오는 같은 원본 시각에서 잘라 상대 간격을 보존한다.
        origin = read_video_origin(path)
        if origin is None:
            raise WindowError("media_unreadable")
        start = origin + window.start_sec
        end = origin + window.end_sec
        # 키프레임부터 창 안쪽까지 관측해 시작을 감싸는 표시 시각 쌍을 확인한다.
        if window.start_sec == 0:
            first = origin
        else:
            section = read_video_timeline(path, interval=f"{start:.6f}%{end:.6f}")
            absolute = [section.first_pts_sec + t for t in section.times]
            idx = bisect_right(absolute, start + 1e-9) - 1
            if idx < 0 or (idx == len(absolute) - 1 and absolute[idx] < start):
                raise WindowError("media_unreadable")
            first = absolute[idx]
        video_filter = (f"settb=AVTB,trim=start={first:.6f}:end={end:.6f},"
                        f"setpts='max(0,PTS-({start:.6f})/TB)'")
        audio_filter = (f"{vad.aligned_audio_filter(origin, window.end_sec)},"
                        f"atrim=start={window.start_sec}:end={window.end_sec},"
                        f"asetpts=PTS-{window.start_sec}/TB")
        seek = ["-seek_timestamp", "1", "-ss", f"{max(origin, first - 1):.6f}",
                "-noaccurate_seek"] if first - origin > 1 else []
        command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-copyts", *seek, "-i", str(path),
                   "-map", "0:v:0", "-vf", video_filter, "-fps_mode", "passthrough",
                   "-enc_time_base:v", "1:1000", "-map", f"0:{index}", "-af", audio_filter,
                   "-map_metadata", "-1", "-map_chapters", "-1", "-c:v", "libx264", "-qp", "0",
                   "-preset", "veryfast", "-c:a", "flac", str(path.parent / CLIP_NAME)]
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return window


if __name__ == "__main__":
    try:
        media_path = Path(sys.argv[1])
        duration_sec = float(sys.argv[2]) if len(sys.argv) == 3 else None
        window = _prepare(media_path, duration_sec)
        print(json.dumps(astuple(window) if window is not None else None, allow_nan=False))
    except (TimelineError, WindowError, vad.AudioDecodeError, subprocess.CalledProcessError):
        sys.exit(2)
