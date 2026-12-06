"""실제 모델 없이 트랙 시작·마지막 프레임, PCM 길이와 실패 격리를 검사한다."""
from pathlib import Path
from types import SimpleNamespace
import random
import wave

import pytest


def save_wav(path, pcm):
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 16_000, 0, "NONE", ""))
        out.writeframes(pcm)


def read_wav(path):
    with wave.open(str(path), "rb") as src:
        return src.readframes(src.getnframes())


@pytest.fixture
def track_case(tmp_path, monkeypatch):
    from scripts import signal_sanity_tracks as runner

    # 구간은 1.00~1.20초, 트랙은 구간의 2, 3, 4번째 25fps 프레임이다.
    original = random.Random(7).randbytes(19_200 * 2)
    shifted = random.Random(3).randbytes(19_200 * 2)
    audio = {name: str(tmp_path / f"{name}.wav") for name in ("original", "+80")}
    save_wav(audio["original"], original)
    save_wav(audio["+80"], shifted)
    item = dict(label="A", start=1.0, end=1.2, source="private-source", audio=audio)
    segment = bytearray(original[32_000:])
    expected = shifted[34_560:38_400]
    observed = []

    def cut(source, start, end, dest, index):
        save_wav(dest.with_suffix(".wav"), segment)
        return dest.with_suffix(".wav")

    class Pipeline:
        cfg = SimpleNamespace(frame_rate=25, vshift=15, batch_size=20)
        device = "cpu"

        def _crop(self, track, frames, speech, base):
            return str(base.with_suffix(".avi"))

        def inference(self, video, audio_path, cache_dir):
            cache = Path(cache_dir)
            base = cache / "cropped" / "00000"
            self._crop({"frame": [2, 3, 4]}, [], audio_path, base)
            crop = base.parent / "crop_00000"
            crop.mkdir(parents=True)
            for i in range(3):
                (crop / f"{i:06d}.jpg").write_bytes(b"same pixels")
            save_wav(crop / "audio.wav", read_wav(audio_path)[2_560:])
            return [4], [2.0], [1.0], 2.0, 1.0, "", True

        def evaluate(self, opt):
            crop = Path(opt.tmp_dir)
            observed.append((crop, read_wav(crop / "audio.wav")))
            assert all(p.read_bytes() == b"same pixels" for p in crop.glob("*.jpg"))
            return (15 if observed[-1][1] == expected else 3), 2.0, 1.0

    monkeypatch.setattr(runner, "cut_segment", cut)
    monkeypatch.setattr(runner, "audio_index_of", lambda source: 1)
    pipeline = Pipeline()
    pipeline.syncnet = pipeline
    return runner, item, pipeline, tmp_path, segment, observed, original, expected


def test_same_jpegs_and_exact_track_bounds_with_boundary_preserved(track_case):
    runner, item, pipeline, work, _, observed, _, expected = track_case
    item["audio"]["short"] = str(work / "short.wav")
    save_wav(item["audio"]["short"], bytes(30))
    result = runner.measure_segment(item, pipeline, work)
    track = result["tracks"][0]
    assert track["offsets"] == {"original": 4, "+80": 15, "short": None}
    assert track["reasons"] == {"original": None, "+80": "sync_search_boundary", "short": "audio_input_error"}
    assert track["original_pcm_check"] == "exact"
    assert track["native_offset"] == 4
    assert [pcm for _, pcm in observed] == [expected]
    assert not observed[0][0].exists()


def test_only_resampler_tail_differs_replays_paired_original(track_case):
    runner, item, pipeline, work, segment, observed, original, _ = track_case
    segment[-2:] = b"XX"
    result = runner.measure_segment(item, pipeline, work)
    track = result["tracks"][0]
    assert track["native_offset"] == 4
    assert track["offsets"]["original"] == 3
    assert track["original_pcm_check"] == "resampler_tail_replayed"
    assert observed[0][1] == original[34_560:]
    assert observed[0][0] == observed[1][0]


def test_misaligned_original_rejects_entire_pair(track_case):
    runner, item, pipeline, work, segment, observed, _, _ = track_case
    segment[3_000:3_002] = b"XX"
    result = runner.measure_segment(item, pipeline, work)
    track = result["tracks"][0]
    assert track["offsets"] == {"original": None, "+80": None}
    assert set(track["reasons"].values()) == {"original_pcm_mismatch"}
    assert observed == []


def test_original_only_needs_no_variant_or_second_inference(track_case):
    runner, item, pipeline, work, _, observed, _, _ = track_case
    del item["audio"]["+80"]
    assert runner.measure_segment(item, pipeline, work)["tracks"][0]["offsets"] == {"original": 4}
    assert observed == []


def test_cli_initializes_once_and_records_error_before_next_segment(track_case, monkeypatch):
    import json

    runner, item, pipeline, work, *_ = track_case
    monkeypatch.setattr(runner, "resolve_device", lambda name: "cpu")
    configs = []

    def load(weights, device):
        configs.append((weights, device))
        return pipeline

    monkeypatch.setattr(runner, "load_pipeline", load)
    results = work / "results.json"
    calls = []

    def audio_index(source):
        calls.append(source)
        if source.name == "bad":
            return None
        assert json.loads(results.read_text())[0]["reason"] == "inference_error"
        return 1

    monkeypatch.setattr(runner, "audio_index_of", audio_index)
    plan = work / "plan.json"
    plan.write_text(json.dumps([{**item, "label": "B", "source": "bad"}, item]))
    assert runner.main(["--plan", str(plan), "--results", str(results), "--assets", str(work),
                        "--work", str(work)]) == 0
    assert configs == [(work / "data/models/syncnet", "cpu")]
    assert calls == [Path("bad"), Path("private-source")]
    rows = json.loads(results.read_text())
    assert [(r["label"], r["reason"]) for r in rows] == [("B", "inference_error"), ("A", None)]
    assert not list(work.glob("track-*"))
    assert str(work) not in results.read_text()
    assert "private-source" not in results.read_text()
