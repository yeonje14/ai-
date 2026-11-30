"""합성 타임라인으로 구간 AVI의 프레임, 시간, 오디오를 오프라인 검증한다."""
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from research.syncnet.infer_segments import cut_segment

WIDTH, HEIGHT = 96, 64


def ffmpeg(*args):
    return subprocess.check_output(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *map(str, args)])


@pytest.fixture(scope="module", params=["mp4", "mov", "vfr"])
def sync_signal(request, tmp_path_factory):
    variant = request.param
    path = tmp_path_factory.mktemp(variant) / ("source.mov" if variant == "mov" else "source.mp4")
    # 상단 8칸에 디코딩 프레임 번호를 이진수로 표시한다(drawtext 없는 FFmpeg도 지원).
    filters = [f"drawbox=x={bit*8}:y=0:w=8:h=8:color=white:t=fill:enable='bitand(n,{1<<bit})'"
               for bit in range(8)]
    filters.insert(0, "drawbox=x=0:y=0:w=64:h=8:color=black:t=fill")
    filters.append("drawbox=x=0:y=16:w=iw:h=48:color=white:t=fill:enable='between(n,100,101)'")
    if variant == "vfr":
        filters.append("select='not(eq(mod(n,6),5))'")
    # MOV의 오디오 스트림만 160ms 늦게 시작한다. 컨테이너 표시 시각 2초에서 동기화.
    audio_start = 0.16 if variant == "mov" else 0.0
    beep = 2 - audio_start
    ffmpeg("-f", "lavfi", "-i", f"testsrc=size={WIDTH}x{HEIGHT}:rate=50:duration=5",
           "-itsoffset", audio_start, "-f", "lavfi", "-i",
           f"aevalsrc=if(between(t\\,{beep}\\,{beep+0.04})\\,0.8*sin(2*PI*1000*t)\\,0):s=48000:d=5",
           "-vf", ",".join(filters), "-fps_mode", "vfr", "-c:v", "libx264", "-g", "200", "-sc_threshold", "0",
           "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le" if variant == "mov" else "aac",
           "-movie_timescale", "48000", "-use_editlist", "1", path)
    return path


def gray(path, *options):
    pixels = ffmpeg("-i", path, "-map", "0:v:0", *options, "-fps_mode", "passthrough",
                    "-pix_fmt", "gray", "-f", "rawvideo", "-")
    return np.frombuffer(pixels, dtype=np.uint8).reshape(-1, HEIGHT, WIDTH)


@pytest.mark.parametrize("start", [0, 0.56])
def test_cut_preserves_first_frame_count_and_flash_beep(sync_signal, start, tmp_path):
    dest = tmp_path / "clip.avi"
    duration = 3.02
    audio = cut_segment(sync_signal, start, start + duration, dest, 1)
    # 고정 upstream이 실행하는 25fps AVI 변환까지 프레임 수와 번쩍임 시각을 확인한다.
    upstream_avi = tmp_path / "video.avi"
    ffmpeg("-i", dest, "-q:v", "2", "-r", "25", "-async", "1", upstream_avi)
    frames = gray(upstream_avi)
    reference = gray(sync_signal, "-vf", f"trim=start={start}", "-frames:v", "1")
    assert len(frames) == round(duration * 25)
    np.testing.assert_array_equal(gray(dest, "-frames:v", "1")[0], reference[0])
    # upstream 재인코딩 뒤에도 처음 두 번호가 원본의 50fps 시간축을 따른다.
    for i in (0, 1):
        bits = frames[i, 4, 4:64:8] > 128
        assert sum(int(bit) << pos for pos, bit in enumerate(bits)) == round(start * 50) + 2 * i
    pulse = np.frombuffer(ffmpeg("-i", audio, "-map", "0:a:0", "-ar", "16000",
                                 "-ac", "1", "-f", "s16le", "-"), dtype="<i2")
    flash = np.flatnonzero(frames[:, 20:, :].mean(axis=(1, 2)) > 245)
    beep = np.flatnonzero(np.abs(pulse.astype(float)) > 5000)[0] // 640
    assert flash.tolist() == [beep] == [round((2 - start) * 25)]


def test_window_includes_last_video_tick_when_audio_ends_later(tmp_path):
    src = tmp_path / "short_video.mov"
    ffmpeg("-f", "lavfi", "-i", f"testsrc=size={WIDTH}x{HEIGHT}:rate=25:duration=3",
           "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=3.04",
           "-c:v", "libx264", "-c:a", "pcm_s16le", src)
    dest = tmp_path / "clip.avi"
    cut_segment(src, 0, 3.04, dest, 1)
    frames = gray(dest)
    assert len(frames) == 76
    assert frames[-1].max() == 0  # 영상 종료 뒤의 음성에 얼굴 영상을 복제하지 않는다.


def test_oxford_adapter_offset(tmp_path):
    source = os.environ.get("TRINITY_SYNCNET_OXFORD_EXAMPLE")
    if not source:
        pytest.skip("공식 예제와 가중치가 필요한 오프라인 통합 검사")
    assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == (
        "1724121b3a50141cfc9e77c034f7de914024d015b92762ae12d3e1a7151b8621"
    )
    root = Path(__file__).resolve().parents[1]
    work = tmp_path / "job"
    work.mkdir()
    shutil.copyfile(source, tmp_path / "example.avi")
    request = work / "request.json"
    request.write_text(json.dumps(dict(video=str(tmp_path / "example.avi"), segments=[[0, 12.68]],
                                       weights_dir=str(root / "data/models/syncnet"), device="cpu")))
    output = work / "output.json"
    subprocess.run([root / "research/syncnet/.venv/bin/python", root / "research/syncnet/infer_segments.py",
                    "--request", request, "--output", output], check=True)
    row = json.loads(output.read_text())["segments"][0]
    assert [t["offset_frames"] for t in row["tracks"]] == [3], row
