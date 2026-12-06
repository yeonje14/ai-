"""합성 영상에 그린 순번을 실제 디코딩한다. 얼굴 모델과 WaveRep 가중치는 쓰지 않는다."""
from contextlib import nullcontext
from dataclasses import replace
import shutil
import subprocess
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from research.waverep import infer_frames
from server.gate import faces, mouth, probe
from server.gate.types import GateConfig
from training.features import extract


@pytest.fixture(scope="module", params=["vfr", "shifted", "cfr"])
def numbered_clip(request, tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe 필요")
    src = tmp_path_factory.mktemp(request.param) / "numbers.mp4"
    # 검은 화면 상단의 다섯 흰색 칸은 디코딩 순번의 이진 표현이다.
    filters = [f"drawbox=x={bit*16}:y=0:w=16:h=16:color=white:t=fill:enable='bitand(n,{1 << bit})'"
               for bit in range(5)]
    if request.param != "cfr":
        filters.append("setpts='if(lt(N,10),N,10+(N-10)*5)'")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=black:s=512x512:r=10:d=2", "-vf", ",".join(filters),
                    "-fps_mode", "vfr", "-c:v", "libx264", "-output_ts_offset",
                    "3" if request.param == "shifted" else "0", str(src)], check=True)
    return src


def marker(image):
    bits = np.asarray(image)[8, 8:80:16, 0] > 128
    return sum(int(on) << i for i, on in enumerate(bits))


def test_inference_selects_and_reports_pts_of_same_decoded_frames(numbered_clip, monkeypatch, tmp_path):
    pytest.importorskip("cv2")
    pytest.importorskip("PIL")

    class Batch(np.ndarray):
        def to(self, device):
            return self

        def float(self):
            return self

        def cpu(self):
            return self

    torch = SimpleNamespace(device=str, stack=lambda items, dim: np.asarray(items).view(Batch),
                            no_grad=nullcontext, __version__="synthetic")
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "utils", SimpleNamespace(create_transform=lambda size: marker))
    monkeypatch.setattr(infer_frames, "build_model", lambda *args: lambda batch: batch.reshape(-1, 1))
    weights = tmp_path / "synthetic"
    weights.touch()
    out = infer_frames.run(dict(video=numbered_clip, weights=weights, device="cpu",
                               batch_size=2, pretrained=False, segments=[[0.5, 0.9], [1, 1.01]]))
    measured = [(f["index"], f["time_sec"], f["logit"]) for f in out["frames"]]
    assert measured == [(5, 0.5, 5), (6, 0.6, 6), (7, 0.7, 7), (8, 0.8, 8), (10, 1, 10)]
    from scripts.evidence_range_stats import wave_measurements
    from scripts.seamless_first_pair import _summ_waverep
    record = {"axis_raw": {"waverep": _summ_waverep(out)}}
    assert wave_measurements(record, [(0.5, 0.9), (1, 1.01)]) == {(0.5, 0.9): 6.5, (1, 1.01): 10}


def test_gate_samples_report_pts_of_decoded_markers(numbered_clip, monkeypatch):
    pytest.importorskip("cv2")
    pytest.importorskip("mediapipe")
    from mediapipe.tasks.python import vision

    seen = []
    def detect(image):
        seen.append(marker(image.numpy_view()))
        return SimpleNamespace(detections=[], face_landmarks=[])

    detector = SimpleNamespace(detect=detect)
    for cls in (vision.FaceDetector, vision.FaceLandmarker):
        monkeypatch.setattr(cls, "create_from_options", lambda opts: nullcontext(detector))
    media = probe.probe(numbered_clip)
    config = replace(GateConfig(), face_sample_fps=10, mouth_sample_fps=10, mouth_max_reversal_gap_sec=0)
    result = faces.detect_faces(numbered_clip, media, numbered_clip, config)
    assert [(i, f.t) for i, f in zip(seen, result) if 0.5 <= f.t < 0.9] == [
        (5, 0.5), (6, 0.6), (7, 0.7), (8, 0.8)]
    seen.clear()
    samples = mouth.measure_mouth(numbered_clip, media, numbered_clip, config, within=[(0.5, 0.9)])
    assert list(zip(seen, (s.t for s in samples))) == [(5, 0.5), (6, 0.6), (7, 0.7), (8, 0.8)]


def test_waverep_version_separates_feature_cache():
    current = extract.default_settings()
    legacy = {**current, "waverep": {**current["waverep"], "version": "waverep-dinov2-G4"}}
    assert extract.feature_version(current)["waverep"]["version"] == "waverep-dinov2-G4-pts-v1"
    assert extract.cache_key("file", "waverep", current, [[0, 1]]) != extract.cache_key(
        "file", "waverep", legacy, [[0, 1]])


@pytest.mark.parametrize("ticks", [[100, None, 130], [100, 110, 110], [100, 90], []])
def test_unverified_frame_pts_fail_closed(monkeypatch, tmp_path, ticks):
    import json
    from server import media_timeline as clock

    rows = [{"pts": tick} if tick is not None else {} for tick in ticks]
    body = json.dumps(dict(streams=[dict(time_base="1/100")], frames=rows))
    monkeypatch.setattr(clock.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=body, stderr=b""))
    with pytest.raises(clock.TimelineError):
        clock.read_video_timeline(tmp_path / "synthetic")


def test_actual_vfr_duration_bounds_coverage_at_last_presentation(numbered_clip):
    from server.jobs.worker import build_coverage
    from server.media_timeline import read_video_timeline

    timeline = read_video_timeline(numbered_clip)
    if timeline.times[-1] == 1.9:
        expected_duration, bounds = 2.0, (1.0, 1.9)
    else:
        expected_duration, bounds = 6.0, (5.0, 5.55)
    info = dict(frame_count=20, fps=20 / 4.8, duration_sec=timeline.duration_sec)
    out = build_coverage(info, (bounds,), True)
    assert out["video_duration_sec"] == expected_duration
    assert out["analyzed_segments"] == [{"start_sec": bounds[0], "end_sec": bounds[1]}]


@pytest.mark.parametrize("times", [(0, 0.1), (0, 0.1, 0.2, 0.3), (0, 0.09, 0.2)])
def test_decoder_count_or_pts_mismatch_discards_frames(times):
    from server.media_timeline import FrameTimeline, TimelineError, decoded_frames

    class Capture:
        clock = iter([0, 100, 200])

        def grab(self):
            self.now = next(self.clock, None)
            return self.now is not None

        def get(self, prop):
            return self.now

    pytest.importorskip("cv2")
    with pytest.raises(TimelineError):
        list(decoded_frames(Capture(), FrameTimeline(0, times), []))


def test_sample_tick_during_last_displayed_frame():
    from server.media_timeline import FrameTimeline
    timeline = FrameTimeline(3.0, (0, 0.1, 0.2, 0.5), duration_sec=1)
    assert timeline.select([(0, 1)], sample_fps=3) == [0, 2, 3]
    assert timeline.select([(0, 2)], sample_fps=1) == [0]
