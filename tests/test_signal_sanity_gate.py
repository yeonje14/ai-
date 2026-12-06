"""3A 조건별 VAD와 영상 표본 재사용의 합성 회귀 검사."""
import wave
from pathlib import Path

import pytest

from server.gate import run_gate
from server.gate.types import Face, FrameFaces, GateConfig, MediaInfo, MouthSample
from server.media_timeline import FrameTimeline


def test_shared_measurements_match_each_separate_gate(tmp_path, monkeypatch):
    from scripts import signal_sanity_gate as study
    import server.gate as gate

    source = tmp_path / "video"
    source.touch()
    timeline = FrameTimeline(7.25, tuple(i / 32 for i in range(128)), 4.)
    media = MediaInfo(4., 640, 480, 32., 0, True)
    config = GateConfig(mouth_sample_fps=8.)
    speech = {"original": [(1., 3.)], "shift": [(1.03125, 3.03125)], "silent": []}
    monkeypatch.setattr(study, "read_video_timeline", lambda *args: timeline)
    monkeypatch.setattr(gate, "read_video_timeline", lambda *args: timeline)
    monkeypatch.setattr(study.probe, "probe", lambda *args, **kwargs: media)
    monkeypatch.setattr(study, "read_speech", lambda path, *args: speech[path.name])
    face = Face(10, 10, 100, 110, .9, 50)
    frames = [FrameFaces(i / 4, (face,)) for i in range(16)]
    face_calls, measurements = [], []

    def detect(*args, **kwargs):
        face_calls.append(1)
        return frames

    def measure(path, media, model, config, within, *, timeline):
        # 같은 PTS는 어떤 조건에서도 같은 입 벌림 값을 낸다.
        pad = config.mouth_max_reversal_gap_sec
        chosen = timeline.select([(max(0., a - pad), b + pad) for a, b in within],
                                 config.mouth_sample_fps)
        measurements.append(chosen)
        return [MouthSample(timeline.times[i], .1 if i % 8 == 0 else 0., (10, 10, 100, 110))
                for i in chosen]

    monkeypatch.setattr(study.faces, "detect_faces", detect)
    monkeypatch.setattr(study.mouth, "measure_mouth", measure)
    plan = {"label": "test", "source": str(source), "audio": {key: key for key in speech}}
    actual = study.evaluate(plan, Path("face"), Path("mouth"), config)
    assert len(face_calls) == len(measurements) == 1
    shared = measurements.pop()
    for key, intervals in speech.items():
        monkeypatch.setattr(study.vad, "detect_speech", lambda *args, **kwargs: intervals)
        direct = run_gate(source, face_model_path=Path("face"), landmark_model_path=Path("mouth"),
                          config=config)
        assert actual["conditions"][key] == {
            "eligible": [[s.start_sec, s.end_sec] for s in direct.eligible_segments],
            "reason": direct.reason_code,
        }
    assert actual["label"] == "test"
    assert actual["conditions"]["original"]["eligible"] == [[1., 3.]]
    assert actual["conditions"]["shift"]["reason"] == "no_mouth_movement"
    assert actual["conditions"]["silent"]["reason"] == "no_speech_detected"
    assert set(shared) == set().union(*measurements)


def test_vad_receives_only_video_duration_of_mono_pcm(tmp_path, monkeypatch):
    from scripts import signal_sanity_gate as study

    path = tmp_path / "prepared.wav"
    raw = bytes(range(256)) * 100
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(raw)
    seen = []

    def flags(pcm, config):
        seen.append(pcm)
        return [True] * 12

    monkeypatch.setattr(study.vad, "speech_flags", flags)
    assert study.read_speech(path, GateConfig(), .4) == [(0., .36)]
    assert seen == [raw[:12800]]
    with wave.open(str(path), "wb") as stream:
        stream.setparams((2, 2, 16000, 0, "NONE", ""))
        stream.writeframes(raw)
    with pytest.raises(study.vad.AudioDecodeError):
        study.read_speech(path, GateConfig(), .4)
