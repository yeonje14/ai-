"""3A 연구 실행기. 승인된 자체 촬영 5개와 기존 파일럿 전처리본 8개만 대상으로 한다."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server.gate import faces, probe, run_gate, vad
from server.gate.audio_track import AudioTrackError, select_audio_stream
from server.axes.alignment.report import MODEL_VERSION
from server.gate.version import GATE_VERSION

RATE = vad.SAMPLE_RATE
SHIFTS = (-480, -320, -160, -80, 80, 160, 320, 480)


def approved_inputs(assets):
    inputs, donors = {}, {}
    research = assets / "data/research"
    for i, label in enumerate("ABCDE"):
        inputs[label] = research / "samples" / f"{label}.MOV"
        donors[label] = "ABCDE"[(i + 1) % 5]
    for pair in range(4):
        for who, partner in (("A", "B"), ("B", "A")):
            label = f"P{pair}{who}"
            inputs[label] = research / "seamless/pilot" / f"pilot-{pair:02d}" / "pre" / f"{who}.mp4"
            donors[label] = f"P{pair}{partner}"
    return inputs, donors


def fit_length(data, size):
    return data[:size].ljust(size, b"\0")


def shift_pcm(data, ms):
    width = abs(ms) * RATE // 1000 * 2
    if ms < 0:
        return fit_length(data[width:], len(data))
    return fit_length(bytes(width) + data, len(data))


def save_wave(path, data):
    with wave.open(str(path), "wb") as dest:
        dest.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        dest.writeframes(data)


def check_wave(path, reference, samples, shift_ms):
    """파일을 다시 읽어 신호와 0 패딩 경계를 표본 단위로 독립 대조한다."""
    with wave.open(str(path), "rb") as stream:
        if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth(), stream.getnframes()) != (
                RATE, 1, 2, samples):
            raise ValueError("WAV length or format mismatch")
        actual = stream.readframes(samples)
    delay = shift_ms * RATE // 1000
    start = min(samples, max(0, delay))
    src = min(len(reference) // 2, max(0, -delay))
    n = min(samples - start, len(reference) // 2 - src)
    if (any(actual[:start * 2]) or any(actual[(start+n)*2:])
            or actual[start*2:(start+n)*2] != reference[src*2:(src+n)*2]):
        raise ValueError("PCM shift verification failed")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2))


def prepare(assets, work):
    sources, donors = approved_inputs(assets)
    pcm, rows, lengths = {}, [], {}
    for label, src in sources.items():
        if not src.is_file():
            lengths[label] = {"reason": "missing_input"}
            continue
        info = probe.probe(src)
        if info is None or not info.has_audio:
            lengths[label] = {"reason": "media_unreadable_or_no_audio"}
            continue
        try:
            index = select_audio_stream(src).index
            if index is None:
                lengths[label] = {"reason": "no_decodable_audio"}
                continue
            signal = vad.decode_pcm(src, 120, index, info.duration_sec)
        except (AudioTrackError, vad.AudioDecodeError):
            lengths[label] = {"reason": "audio_decode_error"}
            continue
        samples = round(info.duration_sec * RATE)
        pcm[label] = fit_length(signal, samples * 2)
        lengths[label] = dict(video_sec=info.duration_sec, audio_samples=samples,
                              decoded_audio_samples=len(signal)//2, audio_index=index)
    for label, original in pcm.items():
        row = dict(label=label, source=str(sources[label]), audio={})
        for cond in ("original", *(f"{ms:+d}" for ms in SHIFTS), "swap"):
            donor = donors[label] if cond == "swap" else label
            if donor not in pcm:
                continue
            ms = 0 if cond in ("original", "swap") else int(cond)
            data = shift_pcm(original, ms) if ms else fit_length(pcm[donor], len(original))
            file = work / f"{label}-{cond}.wav"
            save_wave(file, data)
            check_wave(file, pcm[donor], len(original)//2, ms)
            row["audio"][cond] = str(file)
        rows.append(row)
    return rows, lengths


def original_gates(media, assets):
    where = (assets / "data/models/gate", ROOT / "configs/gate_models.json")
    face = faces.resolve_face_model(*where)
    landmark = faces.resolve_landmark_model(*where)
    original = {}
    for row in media:
        gate = run_gate(Path(row["source"]), face_model_path=face, landmark_model_path=landmark)
        original[row["label"]] = {
            "eligible": [[s.start_sec, s.end_sec] for s in gate.eligible_segments],
            "reason": gate.reason_code,
        }
    return original


def paired_plan(media, gates):
    """원본 적합 구간마다 중앙 최대 3초를 사전 고정. 원본과 같은 창 전체를 통과한 조건을 짝짓는다."""
    by_label = {row["label"]: row["conditions"] for row in gates}
    plans, counts = [], {}
    for row in media:
        conditions = by_label[row["label"]]
        original = conditions["original"]["eligible"]
        info = {}
        for key, condition in conditions.items():
            info[key] = dict(gate_segments=len(condition["eligible"]), reason=condition["reason"],
                             paired_windows=0, partial_overlap=0)
        short = 0
        for lo, hi in original:
            first, last = math.ceil(round(lo * 25, 8)), math.floor(round(hi * 25, 8))
            # upstream 트랙은 50프레임을 엄격히 넘어야 생성된다.
            frames = min(75, last-first)
            if frames <= 50:
                short += 1
                continue
            begin = (first + (last-first-frames)//2)/25
            end = round(begin+frames/25, 2)
            audio = {}
            for key, result in conditions.items():
                ranges = result["eligible"]
                if any(a <= begin and end <= b for a, b in ranges):
                    audio[key] = row["audio"][key]
                    info[key]["paired_windows"] += 1
                elif any(a < end and begin < b for a, b in ranges):
                    info[key]["partial_overlap"] += 1
            plans.append(dict(label=row["label"], source=row["source"], start=begin, end=end, audio=audio))
        counts[row["label"]] = dict(short_original=short, conditions=info)
    return plans, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True, help="승인된 연구 환경이 있는 체크아웃")
    parser.add_argument("--output", type=Path, required=True, help="미디어 경로가 없는 숫자 결과 파일")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("기존 실측 결과를 보존하려면 새 출력 파일을 지정한다")
    assets = args.assets.resolve()
    temp_root = Path(tempfile.gettempdir()).resolve()
    if any(temp_root.is_relative_to(tree) for tree in (ROOT, assets)):
        parser.error("저장소 밖의 임시 폴더를 사용한다")
    with tempfile.TemporaryDirectory(prefix="trinity-3a-", dir=temp_root) as directory:
        work = Path(directory)
        media, lengths = prepare(assets, work)
        originals = original_gates(media, assets)
        save(work/"media.json", media)
        env = {**os.environ, "MPLCONFIGDIR": str(work/"mpl")}
        def launch(python, name, *params):
            subprocess.run([str(python), str(ROOT/"scripts"/f"signal_sanity_{name}.py"), *map(str, params)],
                           check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        launch(sys.executable, "gate", "--plan", work/"media.json", "--assets", assets, "--results", work/"gates.json")
        gates = json.loads((work/"gates.json").read_text())
        if originals != {g["label"]: g["conditions"]["original"] for g in gates}:
            raise ValueError("independent original Gate mismatch")
        plans, counts = paired_plan(media, gates)
        save(work/"plan.json", plans)
        launch(assets/"research/syncnet/.venv/bin/python", "tracks", "--plan", work/"plan.json",
               "--assets", assets, "--work", work, "--results", work/"tracks.json")
        from scripts.signal_sanity_summary import summarize
        tracks = json.loads((work/"tracks.json").read_text())
        save(args.output, dict(gate_version=GATE_VERSION, model_version=MODEL_VERSION, lengths=lengths, gates=counts, tracks=tracks,
                               summary=summarize(plans, tracks)))


if __name__ == "__main__":
    main()
