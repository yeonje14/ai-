"""합성 PTS와 직접 지정한 발화 시각을 대조한다. 연구 미디어·모델을 쓰지 않는다."""
import array
import shutil
import subprocess

import pytest

from server.gate import vad
from server.gate.types import GateConfig
from server.ingest import window_process

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="ffmpeg/ffprobe 필요")


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)],
                          check=True, capture_output=True).stdout


def source(path, audio_delay=0, video_delay=0, gap=False):
    # 첫 트랙은 무음, 두 번째 트랙(default)은 VAD가 잡을 고정 seed 잡음이다.
    # 20ms 패킷을 빠뜨린 채 PTS를 유지해 묵음 샘플이 없는 중간 공백도 만든다.
    audio_filter = "asetnsamples=n=320:p=0"
    if gap:
        audio_filter += ",atrim=end=2,asetpts='PTS+gte(T,1)/TB'"
    ffmpeg("-copyts", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=7",
           "-itsoffset", video_delay, "-f", "lavfi", "-i", "color=s=64x64:r=10:d=5",
           "-itsoffset", audio_delay, "-f", "lavfi", "-i",
           "anoisesrc=a=0.6:c=pink:r=16000:d=3:seed=81",
           "-map", "1:v:0", "-map", "0:a:0", "-map", "2:a:0", "-filter:a:1", audio_filter,
           "-disposition:a:0", "0", "-disposition:a:1", "default",
           "-c:v", "libx264", "-fps_mode", "passthrough", "-c:a", "pcm_s16le",
           *(["-use_editlist", "1"] if path.suffix == ".mov" else []), path)


@pytest.mark.parametrize("ext,audio_delay,video_delay,gap,expected", [
    ("mkv", 2, 0, False, [(2, 5)]),
    ("mov", 3, 1, False, [(2, 5)]),  # 두 트랙의 MOV edit list, 컨테이너 원점은 무음 트랙
    ("mkv", 1, 1, False, [(0, 3)]),
    ("mkv", 0, 1, False, [(0, 2)]),
    ("mkv", 0, 0, True, [(0, 1), (2, 3)]),
])
def test_gate_and_window_share_video_clock(tmp_path, ext, audio_delay, video_delay, gap, expected):
    pytest.importorskip("webrtcvad")
    path = tmp_path / ("source." + ext)
    source(path, audio_delay, video_delay, gap)
    config = GateConfig()
    index = vad.select_audio_index(path, 15)
    assert index == 2
    data = array.array("h", vad.decode_pcm(path, 15, index))
    # 중간 20ms에서 실제 유효 신호가 발생하는 20ms 블록만 따로 센다.
    blocks = [max(map(abs, data[i:i+320])) > 300 for i in range(0, len(data), 320)]
    starts = [i / 50 for i, active in enumerate(blocks) if active and (i == 0 or not blocks[i-1])]
    ends = [(i + 1) / 50 for i, active in enumerate(blocks)
            if active and (i + 1 == len(blocks) or not blocks[i+1])]
    assert starts == pytest.approx([a for a, b in expected], abs=.02)
    assert ends == pytest.approx([b for a, b in expected], abs=.02)
    gate = vad.detect_speech(path, config)
    selected = window_process._speech(path, index, 7)
    assert selected == gate
    assert [a for a, b in gate] == pytest.approx(starts, abs=.06)
    assert [b for a, b in gate] == pytest.approx(ends, abs=.18)


def test_syncnet_cuts_gate_interval_on_video_clock(tmp_path):
    from research.syncnet.infer_segments import cut_segment

    path = tmp_path / "edit-list.mov"
    source(path, audio_delay=3, video_delay=1)
    audio = cut_segment(path, 1, 4, tmp_path / "clip.avi", 2)
    samples = array.array("h", ffmpeg("-i", audio, "-f", "s16le", "-"))
    start = next(i for i, x in enumerate(samples) if abs(x) > 300) / 16000
    assert start == pytest.approx(1.0, abs=.001)  # (3 - 1) - 1


def test_vfr_delayed_voice_gate_waverep_and_source_window(tmp_path):
    """원본 65~68초의 흰 표지·음성이 잘린 60초 창에서 같은 구간으로 돌아온다."""
    pytest.importorskip("webrtcvad")
    from dataclasses import replace
    from server.config import Settings
    from server.gate import probe, report, segments
    from server.gate.types import Face, FrameFaces
    from server.ingest.speech_window import apply_window, prepare_window
    from server.jobs.worker import build_coverage
    from server.media_timeline import read_video_timeline

    path = tmp_path / "vfr.mkv"
    ffmpeg("-copyts", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=76",
           "-itsoffset", 1, "-f", "lavfi", "-i", "color=s=64x64:r=4:d=75",
           "-itsoffset", 66, "-f", "lavfi", "-i", "anoisesrc=a=0.6:c=pink:r=16000:d=3:seed=81",
           "-map", "1:v:0", "-map", "0:a:0", "-map", "2:a:0", "-vf",
           "drawbox=c=white:t=fill:enable='between(t,66,68.99)',select='gte(t,65)+not(mod(n,2))'",
           "-fps_mode", "passthrough", "-c:v", "libx264", "-c:a", "pcm_s16le",
           "-disposition:a:0", "0", "-disposition:a:1", "default", path)
    clip, window = prepare_window(path, tmp_path, Settings(), lambda: True)
    assert window.duration_sec == pytest.approx(75)
    assert window.start_sec == pytest.approx(8, abs=.04)
    media = probe.probe(clip)
    timing = read_video_timeline(clip)
    # 같은 표지의 실제 픽셀을 검출기 입력 대신 쓴다. Gate 판정·WaveRep 표본 선택은 실제 함수다.
    pixels = ffmpeg("-i", clip, "-map", "0:v:0", "-vf", "scale=1:1",
                    "-fps_mode", "passthrough", "-pix_fmt", "gray", "-f", "rawvideo", "-")
    assert len(pixels) == len(timing.times)
    marks = [t for t, pixel in zip(timing.times, pixels) if pixel > 200]
    assert marks[0] + window.start_sec == pytest.approx(65, abs=.002)
    face = Face(0, 0, 64, 64, 1, 100, 0)
    config = replace(GateConfig(), min_short_side_px=60, min_face_height_px=60)
    speech = vad.detect_speech(clip, config)
    frames = [FrameFaces(t, (face,) if x > 200 else ()) for t, x in zip(timing.times, pixels)]
    gate = segments.build_result(media, speech, frames, config, mouth_active=[(marks[0], 60)])
    spans = [(s.start_sec, s.end_sec) for s in gate.eligible_segments]
    assert len(spans) == 1
    indices = timing.select(spans, sample_fps=2)
    source_pts = [timing.times[i] + window.start_sec for i in indices]
    assert all(pixels[i] > 200 for i in indices)
    assert source_pts == pytest.approx([65, 65.5, 66, 66.5, 67, 67.5], abs=.002)
    result = {"coverage": build_coverage({}, tuple(spans), True, gate), "explanations": report.explanations(gate)}
    apply_window(result, window)
    [shown] = result["coverage"]["analyzed_segments"]
    assert shown["start_sec"] == pytest.approx(65, abs=.04)
    assert shown["end_sec"] == pytest.approx(68, abs=.04)


def test_audio_only_download_keeps_audio_playback_clock(tmp_path):
    # 컨테이너 PTS가 7초부터 시작한다. 분리 전 영상의 시각은 입력에 없다.
    # 오디오 파일의 재생 64~67초 잡음에서 후보 창 7~67초가 나와야 한다.
    pytest.importorskip("webrtcvad")
    from server.config import Settings
    from server.ingest.speech_window import select_audio_window

    path = tmp_path / "audio.mkv"
    ffmpeg("-f", "lavfi", "-i", "anoisesrc=r=16000:d=3:seed=81",
           "-af", "adelay=64000", "-output_ts_offset", 7, "-c:a", "pcm_s16le", path)
    window = select_audio_window(path, 75, tmp_path, Settings(), lambda: True)
    assert (window.start_sec, window.end_sec) == pytest.approx((7, 67), abs=.04)


def test_probe_shares_timeout_across_origin_and_last_gop(tmp_path, monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    from server.gate import probe

    clock = [0.]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    metadata = {"format": {"start_time": "0", "duration": "90"}}
    def header(*args, **kwargs):
        clock[0] += 2
        return SimpleNamespace(returncode=0, stdout=json.dumps(metadata))

    budgets = []
    def origin(path, timeout_sec):
        budgets.append(timeout_sec)
        clock[0] += 2
        return 0

    def tail(path, timeout_sec, *, interval):
        budgets.append(timeout_sec)
        raise ValueError("unreadable tail")

    monkeypatch.setattr(probe.subprocess, "run", header)
    monkeypatch.setattr(probe, "read_video_origin", origin)
    monkeypatch.setattr(probe, "read_video_timeline", tail)
    assert probe.probe(tmp_path / "video.mkv", 5) is None
    assert budgets == [3, 1]
