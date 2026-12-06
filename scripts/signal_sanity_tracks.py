"""3A 연구 전용. 같은 원본 얼굴 트랙에서 여러 16 kHz PCM 조건을 대조한다."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.syncnet.infer_segments import (
    audio_index_of, cut_segment, install_guard, load_pipeline, resolve_device, tracks_from_output,
)
from server.axes.alignment.report import (
    NO_LONG_SCENE, OFFSET_FPS, SEARCH_BOUNDARY, SEGMENT_TOO_SHORT, VSHIFT, validate_segments,
)

RATE = 16_000
SAMPLES_PER_FRAME = RATE // OFFSET_FPS
# v3는 리샘플러 앞에서 구간 끝을 자른다. 이 범위 안이라도 원본을 다시 측정한다.
MAX_TAIL_SAMPLES = 64


def read_pcm(path, start=0, count=None):
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (RATE, 1, 2):
            raise ValueError("invalid PCM format")
        source.setpos(start)
        if count is None:
            count = source.getnframes() - start
        data = source.readframes(count)
        if len(data) != 2 * count:
            raise ValueError("truncated PCM")
        return data


def evaluate_pcm(pipeline, crop, pcm):
    # upstream evaluate()는 tmp_dir의 JPEG들과 audio.wav만 읽는다.
    with wave.open(str(crop / "audio.wav"), "wb") as dest:
        dest.setparams((1, 2, RATE, 0, "NONE", ""))
        dest.writeframes(pcm)
    opt = SimpleNamespace(tmp_dir=str(crop), batch_size=pipeline.cfg.batch_size, vshift=pipeline.cfg.vshift)
    offset, confidence, distance = pipeline.syncnet.evaluate(opt=opt)
    # 원본과 같은 경로의 offset/거리/유한성 검사를 거친다.
    return tracks_from_output(([offset], [confidence], [distance], 0, 0, "", True))[0]["offset_frames"]


def set_offset(row, name, offset):
    if abs(offset) > VSHIFT:
        raise ValueError("invalid offset")
    row["offsets"][name] = offset
    row["reasons"][name] = SEARCH_BOUNDARY if abs(offset) == VSHIFT else None


def measure_track(item, pipeline, crop, segment_pcm, frame_bounds, native):
    first, stop = frame_bounds
    row = {
        "track_index": native["track_index"], "first_frame": first, "end_frame_exclusive": stop,
        "native_offset": native["offset_frames"], "original_pcm_check": None,
        "offsets": dict.fromkeys(item["audio"]), "reasons": dict.fromkeys(item["audio"], "original_pcm_mismatch"),
    }
    relative = first * SAMPLES_PER_FRAME
    stop_sample = stop * SAMPLES_PER_FRAME
    absolute = round(item["start"] * RATE) + relative
    try:
        native_pcm = read_pcm(crop / "audio.wav")
        if (not native_pcm or native_pcm != segment_pcm[relative * 2:stop_sample * 2]
                or len(list(crop.glob("*.jpg"))) != stop - first):
            return row
        count = len(native_pcm) // 2
        original = read_pcm(item["audio"]["original"], absolute, count)
        if original == native_pcm:
            row["original_pcm_check"] = "exact"
        else:
            # 64개까지 허용하는 구역은 트랙이 아닌 v3 구간의 맨 끝에만 둔다.
            tail_start = max(0, len(segment_pcm) // 2 - MAX_TAIL_SAMPLES - relative)
            if tail_start == 0 or native_pcm[:tail_start * 2] != original[:tail_start * 2]:
                return row
            row["original_pcm_check"] = "resampler_tail_replayed"
    except (OSError, EOFError, ValueError, wave.Error):
        return row

    for name, path in item["audio"].items():
        try:
            if name == "original":
                offset = row["native_offset"] if row["original_pcm_check"] == "exact" else evaluate_pcm(pipeline, crop, original)
            else:
                pcm = read_pcm(path, absolute, count)
                offset = evaluate_pcm(pipeline, crop, pcm)
            set_offset(row, name, offset)
        except (OSError, EOFError, ValueError, wave.Error):
            row["reasons"][name] = "audio_input_error"
        except Exception:
            row["reasons"][name] = "inference_error"
    return row


def measure_segment(item, pipeline, work, guard=None):
    row = {key: item[key] for key in ("label", "start", "end")}
    row.update(device=pipeline.device, reason=None, tracks=[])
    try:
        [(start, end)] = validate_segments([[item["start"], item["end"]]])
        source = Path(item["source"])
        audio_index = audio_index_of(source)
        if audio_index is None or "original" not in item["audio"]:
            raise ValueError("missing original")
        if pipeline.cfg.frame_rate != OFFSET_FPS or pipeline.cfg.vshift != VSHIFT:
            raise ValueError("unexpected upstream config")
        with tempfile.TemporaryDirectory(prefix="track-", dir=work) as tmp:
            clip = Path(tmp) / "clip.avi"
            cache = Path(tmp) / "cache"
            audio = cut_segment(source, start, end, clip, audio_index)
            if guard is not None:
                guard.start(cache)
            bounds = []
            crop_track = pipeline._crop

            def record_bounds(track, frames, speech, base):
                indices = track["frame"]
                first, stop = int(indices[0]), int(indices[-1]) + 1
                if first < 0 or list(indices) != list(range(first, stop)) or int(base.name) != len(bounds):
                    raise ValueError("unexpected upstream track")
                bounds.append((first, stop))
                return crop_track(track, frames, speech, base)

            pipeline._crop = record_bounds
            try:
                output = pipeline.inference(str(clip), audio_path=str(audio), cache_dir=str(cache))
            finally:
                pipeline._crop = crop_track
            tracks = tracks_from_output(output)
            if len(tracks) != len(bounds):
                raise ValueError("unmatched crops")
            if not tracks:
                row["reason"] = "tracking_failed"
                if guard is not None and guard.short():
                    row["reason"] = SEGMENT_TOO_SHORT
                elif guard is not None and guard.observes_tracking and guard.detected_face and not guard.tracked_scene:
                    row["reason"] = NO_LONG_SCENE
                return row
            segment_pcm = read_pcm(audio)
            for native, span in zip(tracks, bounds):
                crop = cache / "cropped" / f"crop_{native['track_index']:05d}"
                row["tracks"].append(measure_track(item, pipeline, crop, segment_pcm, span, native))
            if all(t["offsets"]["original"] is None for t in row["tracks"]):
                row["reason"] = row["tracks"][0]["reasons"]["original"]
    except Exception:
        row["reason"] = "inference_error"
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "results", "assets", "work"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text())
        args.work.mkdir(parents=True, exist_ok=True)
        device = resolve_device("mps")
        pipeline = load_pipeline(args.assets / "data/models/syncnet", device)
        guard = install_guard(pipeline)
        rows = []
        pending = args.results.with_suffix(args.results.suffix + ".part")
        for item in plan:
            rows.append(measure_segment(item, pipeline, args.work, guard))
            pending.write_text(json.dumps(rows, allow_nan=False))
            pending.replace(args.results)
        if not rows:
            args.results.write_text("[]")
        return 0
    except Exception:
        # 연구 원본 경로·미디어 정보가 담길 수 있는 예외는 출력하지 않는다.
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
