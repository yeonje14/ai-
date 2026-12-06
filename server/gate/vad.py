"""음성 구간 검출(VAD). webrtcvad를 쓴다. torch가 필요 없다.

오디오는 FFmpeg가 표준 출력으로 넘긴 PCM을 메모리에서만 다루고 파일로 남기지 않는다.
읽을 오디오 트랙은 server/gate/audio_track.py의 규칙으로 고르고 `-map 0:<index>`로 명시한다
(SyncNet 구간 절단·압축 에뮬레이터와 같은 트랙, docs/DESIGN.md §15.3 2026-11-19).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional, Sequence

from server.gate import audio_track
from server.gate.types import GateConfig
from server.media_timeline import TimelineError, read_video_origin

SAMPLE_RATE = 16000
_BYTES_PER_SAMPLE = 2


class AudioDecodeError(RuntimeError):
    pass


def aligned_audio_filter(origin_sec: float, end_sec: float | None = None) -> str:
    # -copyts로 보존한 demuxer PTS에서 첫 표시 영상 프레임의 시각만 뺀다.
    # first_pts는 앞선 음성을 자르고 늦은 음성은 무음으로 채운다. 중간 불연속도 보존한다.
    limit = "" if end_sec is None else f"atrim=end={end_sec:.9f},"
    return (f"asetpts=PTS-({origin_sec:.9f})/TB,{limit}"
            f"aresample={SAMPLE_RATE}:async=1:min_hard_comp=0.002:first_pts=0")


def pcm_command(path: Path, timeout_sec: float, audio_index: int,
                duration_sec: float | None = None) -> list[str]:
    """Gate와 긴 영상 창 선택기가 같은 트랙·샘플 시간축을 디코딩한다."""
    try:
        origin = read_video_origin(path, timeout_sec=timeout_sec)
    except TimelineError as exc:
        raise AudioDecodeError("unreadable video timeline") from exc
    # 분리된 다운로드 오디오는 그 파일의 재생 시계를 사용한다. 원본 영상 PTS를 추정하지 않는다.
    clock = [] if origin is None else ["-copyts"]
    limit = [] if duration_sec is None else ["-t", str(duration_sec)]
    return ["ffmpeg", "-nostdin", "-v", "error", *clock, "-i", str(path),
            "-map", f"0:{int(audio_index)}", "-vn", "-af", aligned_audio_filter(origin or 0.0, duration_sec),
            *limit, "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"]


def decode_pcm(path: Path, timeout_sec: float, audio_index: int, duration_sec: float | None = None) -> bytes:
    """영상 첫 표시 프레임 기준 16kHz 모노 16비트 PCM."""
    cmd = pcm_command(path, timeout_sec, audio_index, duration_sec)
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_sec, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioDecodeError(type(exc).__name__) from exc
    if proc.returncode != 0:
        raise AudioDecodeError(f"ffmpeg exit {proc.returncode}")
    return proc.stdout


def speech_flags(pcm: bytes, config: GateConfig, detector=None) -> list[bool]:
    """vad_frame_ms 단위 프레임마다 음성 여부."""
    import webrtcvad

    vad = detector if detector is not None else webrtcvad.Vad(config.vad_aggressiveness)
    frame_bytes = SAMPLE_RATE * config.vad_frame_ms // 1000 * _BYTES_PER_SAMPLE
    return [
        vad.is_speech(pcm[i:i + frame_bytes], SAMPLE_RATE)
        for i in range(0, len(pcm) - frame_bytes + 1, frame_bytes)
    ]


def flags_to_intervals(flags: Sequence[bool], config: GateConfig) -> list[tuple[float, float]]:
    """프레임 단위 판정을 구간으로 묶는다. 짧은 쉼은 잇고, 짧은 조각은 버린다."""
    step = config.vad_frame_ms / 1000
    raw: list[list[float]] = []
    start: Optional[int] = None
    for i, flag in enumerate(list(flags) + [False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            raw.append([start * step, i * step])
            start = None

    merged: list[list[float]] = []
    for seg in raw:
        if merged and seg[0] - merged[-1][1] <= config.vad_merge_gap_sec + 1e-9:
            merged[-1][1] = seg[1]
        else:
            merged.append(seg)
    return [
        (round(a, 3), round(b, 3))
        for a, b in merged
        if b - a >= config.vad_min_speech_sec - 1e-9
    ]


def select_audio_index(path: Path, timeout_sec: float) -> int:
    """규칙이 고른 오디오 트랙 번호. 고를 트랙이 없거나 확인하지 못하면 AudioDecodeError다.

    호출자(run_gate)는 AudioDecodeError를 지금과 같이 media_unreadable로 바꾼다(원인 코드 변경 없음).
    """
    try:
        index = audio_track.select_audio_stream(path, timeout_sec=timeout_sec).index
    except audio_track.AudioTrackError as exc:
        raise AudioDecodeError("audio probe failed") from exc
    if index is None:
        raise AudioDecodeError("no decodable audio stream")
    return index


def detect_speech(path: Path, config: GateConfig, *, duration_sec: float | None = None) -> list[tuple[float, float]]:
    index = select_audio_index(path, config.subprocess_timeout_sec)
    pcm = decode_pcm(path, config.subprocess_timeout_sec, index, duration_sec)
    return flags_to_intervals(speech_flags(pcm, config), config)
