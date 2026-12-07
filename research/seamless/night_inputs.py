"""고정된 pilot 10쌍을 검증하고 로컬 40건 명세를 원자적으로 봉인한다."""
from __future__ import annotations

import argparse
import hashlib
import json
from fractions import Fraction
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

CODE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CODE))
from research.seamless import fetch_pilot as fetch
from scripts import seamless_first_pair as first
from scripts import seamless_preprocess as pre

DURATION = 25
PORT = "c6eb30ebd1ed4d043983209813370153de9346bf"
WEIGHTS_REVISION = "ad54104a0129121fe2ea67471250c0656c985284"
WEIGHTS = ("config.json", "unet.safetensors", "vae.safetensors", "whisper_encoder.safetensors")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_path(assets, approved, reported):
    """파일 내부 경로나 심볼릭 링크가 예약된 다른 원본을 가리키지 않게 한다."""
    if assets / reported != approved or approved.resolve() != approved or not approved.is_relative_to(assets):
        raise ValueError("unreserved_path")
    return approved


def checked_hash(path, expected):
    actual = digest(path)
    if actual != expected:
        raise ValueError("input_hash_mismatch")
    return actual


def command_output(args):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=120).stdout.strip()


# 실제 사용하는 두 Python 환경의 버전과 설치된 포트 소스의 지문.
ENV_PROBE = """
import hashlib, importlib.metadata as md, json, platform, sys
result = {'python':platform.python_version(), 'packages':{}}
for package in sys.argv[1:]:
    dist = md.distribution(package)
    result['packages'][package] = dist.version
    if package == 'musetalk-mlx':
        sources = {}
        for path in dist.files:
            if str(path).startswith('musetalk_mlx/') and path.suffix in ('.py', '.npy'):
                sources[str(path)] = hashlib.sha256(dist.locate_file(path).read_bytes()).hexdigest()
        if not sources:
            raise RuntimeError('missing_installed_source')
        result['port_source_sha256'] = sources
print(json.dumps(result))
"""


def runtime_settings(assets, host_python):
    muse = assets / "data/research/musetalk"
    port = command_output(["git", "-C", str(muse / "port"), "rev-parse", "HEAD"])
    if port != PORT:
        raise ValueError("unexpected_port_revision")
    return {
        "assets_root": str(assets), "host_python": str(host_python),
        "device": "mlx-metal", "dtype": "float16", "port_commit": port,
        "weights_revision": WEIGHTS_REVISION,
        "weight_sha256": {name: digest(muse / "weights" / name) for name in WEIGHTS},
        "face_model_sha256": digest(assets / "data/models/gate/face_landmarker.task"),
        "media_code_sha256": digest(Path(__file__).with_name("night_media.py")),
        "shared_media_code_sha256": digest(CODE / "scripts/seamless_first_pair.py"),
        "ffmpeg": command_output(["ffmpeg", "-version"]).splitlines()[0],
        "ffprobe": command_output(["ffprobe", "-version"]).splitlines()[0],
        "host_environment": json.loads(command_output(
            [str(host_python), "-I", "-c", ENV_PROBE, "mediapipe", "opencv-contrib-python", "numpy"])),
        "model_environment": json.loads(command_output(
            [str(muse / ".venv/bin/python"), "-I", "-c", ENV_PROBE, "mlx", "mlx-metal",
             "musetalk-mlx", "opencv-python", "numpy"])),
        "preprocess_rule": "6bc3493", "reservation_sha256": fetch.EXPECTED_RESERVATION_SHA256,
        "filelist_git_blob": fetch.EXPECTED_FILELIST_BLOB, "duration": DURATION,
        "source_profile": pre.VIDEO_PROFILE_ID, "audio_args": list(pre.AUDIO_ARGS),
        "final_encode": {"video": "libx264", "preset": "medium", "crf": 20,
                         "pixel_format": "yuv420p", "threads": 4},
        "face_patch_px": 256,
    }


def verify_runtime(manifest):
    settings = manifest["settings"]
    actual = runtime_settings(Path(settings["assets_root"]), settings["host_python"])
    if actual != settings:
        raise ValueError("runtime_fingerprint_mismatch")


def probe_expected(path):
    probe = first.ffprobe(path)
    v, = [s for s in probe["streams"] if s["codec_type"] == "video"]
    a, = [s for s in probe["streams"] if s["codec_type"] == "audio"]
    timing = json.loads(command_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts:stream=time_base", "-of", "json", str(path)]))
    stamps = sorted(int(p["pts"]) for p in timing["packets"])
    ticks = Fraction(timing["streams"][0]["time_base"])
    fps = Fraction(v["avg_frame_rate"])
    if len(stamps) != int(v["nb_frames"]) or not stamps or fps <= 0:
        raise ValueError("source_timestamps_unavailable")
    if any(abs(ticks * (pts - stamps[0]) - Fraction(i, 1) / fps) > ticks / 2 for i, pts in enumerate(stamps)):
        raise ValueError("source_not_cfr")
    return {"start_pts": stamps[0], "time_base": str(ticks), "video_start": float(v["start_time"]),
            "width": int(v["width"]), "height": int(v["height"]),
            "fps": v["avg_frame_rate"], "frames": int(v["nb_frames"]),
            "video_duration": float(v["duration"]), "audio_duration": float(a["duration"])}


def person_inputs(assets, folder, pick, record, processed, letter):
    fid = pick["file_id_" + letter.lower()]
    row = record["downloads"][fid]
    if row["status"] != "ok":
        raise ValueError("pilot_source_incomplete")
    idx = pick["index"][fid]
    base = (assets / "data/research/seamless/media/naturalistic/train"
            / f"{int(idx['batch_idx']):04d}" / f"{int(idx['archive_idx']):04d}")
    files, hashes = {}, {}
    for ext in ("mp4", "wav", "json"):
        entry = row["files"][ext]
        files[ext] = checked_path(assets, base / (fid + "." + ext), entry["path"])
        hashes[ext] = checked_hash(files[ext], entry["sha256"])
    vad = pre.load_vad(files["json"])
    tl = pre.timeline_from_probe(first.ffprobe(files["mp4"]), first.ffprobe(files["wav"]))
    start = tl["video_start_sec"]
    face = pre.face_window(vad, start, start + tl["video_duration_sec"], tl["wav_duration_sec"])
    if not face:
        raise ValueError("face_window_unavailable")
    stored = processed["windows"][letter + "_face"]
    if any(stored.get(k) != face[k] for k in ("start_sec", "end_sec", "speech_sec")):
        raise ValueError("preprocess_window_mismatch")
    same = pre.same_speaker_driving_window(vad, tl["wav_duration_sec"], face)
    if letter == "A" and (same or {}).get("start_sec") != processed["windows"]["A_driving_same_speaker"].get("start_sec"):
        raise ValueError("driving_window_mismatch")
    source = folder / "pre" / (letter + ".mp4")
    checked_path(assets, source, source)
    sha = checked_hash(source, processed["encodes"][letter]["sha256"])
    expected = probe_expected(source)
    if abs(expected["audio_duration"] - DURATION) > .001 or expected["frames"] < 1:
        raise ValueError("preprocess_duration_mismatch")
    return {"source": str(source), "source_sha256": sha, "donor": str(files["wav"]),
            "donor_sha256": hashes["wav"], "face": face["start_sec"],
            "same": same["start_sec"] if same else None,
            "partner_speech": face["speech_sec"], "same_speech": same["speech_sec"] if same else None, "expected": expected,
            "lineage": {"file_id": fid, "interaction_key": pick["interaction_key"],
                        "original_sha256": hashes, "vendor": pick["vendor"],
                        "preprocess_sha256": digest(folder / "pre/preprocess.json"),
                        "preprocess_ffmpeg": processed["ffmpeg_version"]}}


def pair_jobs(order, people, historical):
    jobs = []
    for target, other in (("A", "B"), ("B", "A")):
        target_row = people.get(target, {})
        for condition in ("same", "partner"):
            letter = target if condition == "same" else other
            donor = people.get(letter, {})
            when = donor.get("same" if condition == "same" else "face")
            speech_seconds = donor.get("same_speech" if condition == "same" else "partner_speech")
            history = order == 0 and target == "A"
            reason = target_row.get("reason") or donor.get("reason")
            if not target_row.get("source") or not donor.get("donor"):
                reason = reason or "missing_pilot_input"
            elif when is None or speech_seconds == 0:
                reason = reason or "missing_donor_speech_window"
            jobs.append({
                "id": f"p{order:02d}-{target}-{condition}", "label": f"P{order:02d} {target} {condition}",
                "order": order, "role": "pilot", "target": target, "condition": condition,
                "donor_actor": letter, "ready": reason is None, "reason": reason,
                "history": history, "history_output_sha256": historical.get(condition) if history else None,
                "duration": DURATION, "source": target_row.get("source"), "source_sha256": target_row.get("source_sha256"),
                "source_start": target_row.get("face"), "donor_start": when, "donor": donor.get("donor"),
                "donor_sha256": donor.get("donor_sha256"), "expected": target_row.get("expected"),
                "donor_vad_seconds": speech_seconds,
                "source_lineage": target_row.get("lineage"), "donor_lineage": donor.get("lineage"),
            })
    return jobs


def archive_hashes(assets):
    path = assets / "data/research/musetalk/first-pair-20261206/measurement.json"
    if not path.is_file():
        return {}
    rows = read_json(path)
    result = {}
    for condition in ("same", "partner"):
        row = rows[condition + "-base"]
        video, = [s for s in row["verified"]["streams"] if s["codec_type"] == "video"]
        if int(video["nb_read_frames"]) != 750 or not re.fullmatch("[0-9a-f]{64}", row["sha256"]):
            raise ValueError("history_record_invalid")
        result[condition] = row["sha256"]
    return result


def build_manifest(assets, host_python):
    assets = Path(assets).resolve()
    seamless = assets / "data/research/seamless"
    historical = archive_hashes(assets)
    jobs = []
    for order in range(10):
        # 역할·순번·두 파일 ID는 사전 고정 목록과 공식 인덱스에서만 온다.
        pick = fetch.select_pilot(seamless / "reservation/reservation.csv",
                                  seamless / "src/seamless_interaction/assets/filelist.csv", order)
        folder = seamless / "pilot" / f"pilot-{order:02d}"
        people = {}
        try:
            record = read_json(checked_path(assets, folder / "fetch.json", folder / "fetch.json"))
            prepath = folder / "pre/preprocess.json"
            processed = read_json(checked_path(assets, prepath, prepath))
            if record["pilot"] != pick or processed.get("order", 0) != order:
                raise ValueError("pilot_identity_mismatch")
            if (processed["rule_commit"] != "6bc3493" or processed["window_sec"] != DURATION
                    or processed["video_profile"] != pre.PROFILES[pre.VIDEO_PROFILE_ID].to_dict()
                    or processed["audio_args"] != list(pre.AUDIO_ARGS)):
                raise ValueError("preprocess_rule_mismatch")
            for letter in ("A", "B"):
                try:
                    people[letter] = person_inputs(assets, folder, pick, record, processed, letter)
                except (ValueError, KeyError, TypeError, IndexError, OSError, ArithmeticError, StopIteration, subprocess.SubprocessError) as exc:
                    people[letter] = {"reason": failure_code(exc)}
        except (ValueError, KeyError, TypeError, OSError) as exc:
            people = {letter: {"reason": failure_code(exc)} for letter in ("A", "B")}
        jobs.extend(pair_jobs(order, people, historical))
    return {"schema_version": 1, "settings": runtime_settings(assets, host_python), "jobs": jobs}


def failure_code(error):
    code = str(error)
    return code if re.fullmatch("[a-z_]{3,50}", code) else "pilot_input_unavailable"


def publish_once(path, data, mismatch):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            try:
                os.link(temp, path)
            except FileExistsError:
                if path.read_bytes() != data:
                    raise ValueError(mismatch)
        finally:
            temp.unlink(missing_ok=True)


def seal(path, manifest):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    fingerprint = hashlib.sha256(data).hexdigest()
    publish_once(path, data, "manifest_mismatch")
    publish_once(path.with_suffix(".sha256"), (fingerprint + "\n").encode(), "manifest_checksum_mismatch")
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def verify_manifest_file(path):
    """봉인과 정확히 일치한 바이트에서 읽은 명세를 반환한다."""
    path = Path(path)
    data = path.read_bytes()
    expected = path.with_suffix(".sha256").read_text(encoding="ascii").strip()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("manifest_checksum_mismatch")
    return json.loads(data)


def prepare(assets, destination, host_python=sys.executable):
    manifest = build_manifest(assets, host_python)
    seal(destination, manifest)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = prepare(args.assets, args.output or args.assets / "data/research/musetalk/night-batch/manifest.json")
    print(f"준비 {sum(j['ready'] for j in result['jobs'])} / 예약 {len(result['jobs'])}")
