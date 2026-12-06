"""3A 오프라인 대조용 Gate. 조건별 WAV는 영상 첫 표시 프레임 기준의 16 kHz 모노 PCM이다.

동일 영상의 얼굴과 입 벌림 측정만 공유한다. VAD, 입 움직임, 발화 구간 판정은 조건별로 수행한다.
"""
from __future__ import annotations

import argparse
import json
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.gate import faces, mouth, mouth_activity, probe, segments, vad
from server.gate.types import MEDIA_UNREADABLE, GateConfig
from server.media_timeline import TimelineError, read_video_timeline


def read_speech(path: Path, config: GateConfig, duration_sec: float) -> list[tuple[float, float]]:
    """원래 Gate의 분석 길이와 VAD를 준비된 무손실 PCM에 적용한다."""
    try:
        with wave.open(str(path), "rb") as audio:
            if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(),
                    audio.getcomptype()) != (vad.SAMPLE_RATE, 1, 2, "NONE"):
                raise vad.AudioDecodeError("expected mono 16 kHz s16 WAV")
            count = min(audio.getnframes(), round(duration_sec * vad.SAMPLE_RATE))
            pcm = audio.readframes(count)
            if len(pcm) != count * 2:
                raise vad.AudioDecodeError("incomplete WAV")
    except (wave.Error, OSError, EOFError) as exc:
        raise vad.AudioDecodeError("unreadable WAV") from exc
    return vad.flags_to_intervals(vad.speech_flags(pcm, config), config)


def evaluate(entry: dict, face_model: Path, landmark_model: Path, config: GateConfig) -> dict:
    path = Path(entry["source"]).resolve()
    conditions = {name: {"eligible": [], "reason": MEDIA_UNREADABLE} for name in entry["audio"]}
    output = {"label": entry["label"], "conditions": conditions}
    try:
        timeline = read_video_timeline(path, config.subprocess_timeout_sec)
        media = probe.probe(path, config.subprocess_timeout_sec, timeline=timeline)
    except TimelineError:
        return output
    if media is None:
        return output

    by_condition = {}
    for name, wav in entry["audio"].items():
        try:
            speech = read_speech(Path(wav), config, media.duration_sec)
        except vad.AudioDecodeError:
            continue
        if speech:
            by_condition[name] = speech
        else:
            conditions[name]["reason"] = segments.build_result(media, [], [], config).reason_code
    if not by_condition:
        return output

    # measure_mouth의 IMAGE 모드는 프레임마다 독립적이다. 구간을 병합하면 표본 격자의
    # 시작점이 달라지므로 원래 구간들의 목록을 그대로 주고 같은 프레임 순번만 중복 제거한다.
    intervals = sorted({interval for speech in by_condition.values() for interval in speech})
    try:
        frames = faces.detect_faces(path, media, face_model, config, timeline=timeline)
        frames = segments.assign_tracks(frames, config)
        measured = mouth.measure_mouth(path, media, landmark_model, config, within=intervals,
                                       timeline=timeline)
    except TimelineError:
        return output
    by_pts = {s.t: s for s in measured}
    margin = config.mouth_max_reversal_gap_sec
    for name, speech in by_condition.items():
        expanded = [(max(0., a - margin), b + margin) for a, b in speech]
        indices = timeline.select(expanded, config.mouth_sample_fps)
        samples = [by_pts[timeline.times[i]] for i in indices]
        result = segments.build_result(media, speech, frames, config,
                                       mouth_active=mouth_activity.active_intervals(samples, config),
                                       mouth_samples=samples)
        conditions[name] = {"eligible": [[s.start_sec, s.end_sec] for s in result.eligible_segments],
                            "reason": result.reason_code}
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--results", required=True, type=Path)
    parser.add_argument("--assets", required=True, type=Path, help="Gate 모델과 설정을 가진 저장소 루트")
    args = parser.parse_args()
    where = (args.assets / "data/models/gate", ROOT / "configs/gate_models.json")
    face_model, landmark_model = faces.resolve_face_model(*where), faces.resolve_landmark_model(*where)
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    results = []
    for entry in plan:
        results.append(evaluate(entry, face_model, landmark_model, GateConfig()))
        print(f"Gate {entry['label']} ({len(results)}/{len(plan)})", flush=True)
    args.results.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
