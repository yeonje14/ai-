"""예약된 로컬 연구 영상 한 건의 MuseTalk 생성 및 출력 검사 (#59 레시피)."""

from __future__ import annotations

import errno
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import wave
from fractions import Fraction
from pathlib import Path

# MLX용 Python과 trinity Python에서 같은 스크립트를 직접 호출한다.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.seamless_first_pair import XCORR_RATE, pcm_window, sha256_file, xcorr_lag


class MediaError(Exception):
    def __init__(self, reason, code=1):
        super().__init__(reason)
        self.code = code


def require(condition, reason):
    if not condition:
        raise MediaError(reason)


def subprocess_error(reason, detail, code=1):
    detail = detail.lower()
    if b"no space left" in detail or b"disk quota" in detail:
        return MediaError("disk_full", 21)
    if any(
        token in detail for token in (b"unknown encoder", b"encoder not found", b"library not loaded")
    ):
        return MediaError("codec_environment_missing", 20)
    return MediaError(reason, code)


def lock_fds():
    fd = os.environ.get("TRINITY_BATCH_LOCK_FD")
    return (int(fd),) if fd is not None else ()


def run(args, *, reason="media_decode"):
    proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, pass_fds=lock_fds())
    if proc.returncode:
        raise subprocess_error(reason, proc.stderr)
    return proc.stdout


def stream_info(path):
    data = json.loads(
        run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    )
    streams = data["streams"]
    require("mp4" in data["format"]["format_name"].split(","), "stream_container")
    require(
        len(streams) == 2 and {s["codec_type"] for s in streams} == {"audio", "video"}, "stream_count"
    )
    return {s["codec_type"]: s for s in streams}


def frame_pts(path, video):
    data = json.loads(
        run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=pts",
                "-of",
                "json",
                str(path),
            ]
        )
    )
    tick = Fraction(video["time_base"])
    return [int(frame["pts"]) * tick for frame in data["frames"]]


def verify_streams(job, output):
    """전체 A/V 디코딩, 프레임별 유리수 시각, 독립적으로 읽은 원본 공여 창 대조."""
    expected = job["expected"]
    streams = stream_info(output)
    v, a = streams["video"], streams["audio"]
    require(
        v["codec_name"] == "h264"
        and v["pix_fmt"] == "yuv420p"
        and (v["width"], v["height"]) == (expected["width"], expected["height"]),
        "video_format",
    )
    require(
        a["codec_name"] == "aac"
        and a["profile"] == "LC"
        and a["sample_rate"] == "48000"
        and a["channels"] == 1,
        "audio_format",
    )
    run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(output),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-f",
            "null",
            "-",
        ]
    )
    source = Path(job["source"])
    timeline = frame_pts(source, stream_info(source)["video"])
    received = frame_pts(output, v)
    require(
        len(timeline) == expected["frames"]
        and timeline == received
        and all(b > a for a, b in zip(timeline, timeline[1:])),
        "video_pts",
    )
    require(Fraction(v["avg_frame_rate"]) == Fraction(expected["fps"]), "video_fps")
    vd, ad = float(v["duration"]), float(a["duration"])
    require(
        abs(vd - expected["video_duration"]) <= 0.001
        and abs(ad - expected["audio_duration"]) <= 0.001
        and abs(ad - job["duration"]) <= 0.001
        and int(a["start_pts"]) == 0,
        "stream_duration",
    )
    ref = pcm_window(Path(job["donor"]), "0:a:0", job["donor_start"], job["duration"])
    out = pcm_window(output, "0:a:0", 0, job["duration"])
    n = round(job["duration"] * XCORR_RATE)
    require(n > 2 and abs(len(ref) - n) <= 1 and abs(len(out) - n) <= 1, "donor_pcm_length")
    audio = xcorr_lag(ref, out, max_lag_sec=min(2, n / (2 * XCORR_RATE)))
    require(abs(audio["lag_sec"]) < 0.001 and audio["peak_ncc"] > 0.98, "donor_pcm")
    return {
        "frames": len(received),
        "pts_match": True,
        "full_decode": True,
        "width": v["width"],
        "height": v["height"],
        "fps": v["avg_frame_rate"],
        "video_time_base": v["time_base"],
        "first_video_pts": int(v["start_pts"]),
        "video_duration": vd,
        "audio_duration": ad,
        "audio": audio,
    }


def mouth_metrics(ratios):
    import numpy as np

    values = [r for r in ratios if r is not None and math.isfinite(r)]
    # 출력 자체에서 얻은 입술 간격/입 너비의 기술적 검사.
    require(len(values) >= max(2, len(ratios) / 2), "mouth_undetected")
    lower, upper = np.percentile(values, [10, 90]).tolist()
    require(upper - lower >= 0.02, "mouth_static")
    return {"detected": len(values), "frames": len(ratios), "p10": lower, "p90": upper}


def recover_box(prev, gray, box):
    """직전 위치에서 왕복 광류가 1픽셀 안에 일치하는 특징점 10개 이상을 요구한다."""
    import cv2
    import numpy as np

    require(prev is not None and box is not None, "input_face_missing")
    x, y, r, b = box
    mask = np.zeros_like(prev)
    mask[y:b, x:r] = 255
    src = cv2.goodFeaturesToTrack(prev, 100, 0.01, 4, mask=mask)
    require(src is not None, "input_face_missing")
    dst, ok, _ = cv2.calcOpticalFlowPyrLK(prev, gray, src, None)
    require(dst is not None, "input_face_missing")
    back, ok2, _ = cv2.calcOpticalFlowPyrLK(gray, prev, dst, None)
    require(back is not None, "input_face_missing")
    keep = (ok.ravel() == 1) & (ok2.ravel() == 1) & (np.linalg.norm((src - back)[:, 0], axis=1) < 1)
    require(keep.sum() >= 10, "input_face_missing")
    dx, dy = np.rint(np.median((dst - src)[keep, 0], axis=0)).astype(int)
    h, w = gray.shape
    return [int(max(0, x + dx)), int(max(0, y + dy)), int(min(w, r + dx)), int(min(h, b + dy))]


def detect_face(detector, frame, previous):
    import cv2
    import mediapipe as mp
    import numpy as np

    h, w = frame.shape[:2]
    side = min(w, h)
    y0 = min(h - side, h // 4)
    regions = [(0, 0, w, h), (0, 0, side, side), (0, y0, side, y0 + side)]
    if previous:
        x, y, r, b = previous
        radius = max(r - x, b - y)
        regions.insert(
            0, (max(0, x - radius), max(0, y - radius), min(w, r + radius), min(h, b + radius))
        )
    for x, y, r, b in dict.fromkeys(regions):
        rgb = cv2.cvtColor(frame[y:b, x:r], cv2.COLOR_BGR2RGB)
        result = detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
        if len(result.face_landmarks) != 1:
            continue
        pts = np.array([(p.x * (r - x) + x, p.y * (b - y) + y) for p in result.face_landmarks[0]])
        left, top = pts.min(axis=0)
        right, bottom = pts.max(axis=0)
        box = [
            max(0, int(left)),
            max(0, int(top)),
            min(w, int(right + 1)),
            min(h, int(bottom + 0.055 * (bottom - top))),
        ]
        if box[2] <= box[0] or box[3] <= box[1]:
            continue
        width = np.linalg.norm(pts[61] - pts[291])
        ratio = float(np.linalg.norm(pts[13] - pts[14]) / width) if width > 0 else None
        return box, ratio
    return None, None


def landmarks(path, model, frames, *, recover):
    import cv2
    from mediapipe.tasks.python import BaseOptions, vision

    options = vision.FaceLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=str(model)),
        running_mode=vision.RunningMode.IMAGE,
        num_faces=2,
    )
    try:
        detector = vision.FaceLandmarker.create_from_options(options)
    except RuntimeError:
        raise MediaError("landmark_model_unavailable", 20) from None
    boxes, ratios = [], []
    last = prev = None
    cap = cv2.VideoCapture(str(path))
    try:
        with detector:
            for _ in range(frames):
                ok, frame = cap.read()
                require(ok, "frame_decode")
                box, ratio = detect_face(detector, frame, last)
                if recover:
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    if box is None:
                        box = recover_box(prev, gray, last)
                    require(box[0] < box[2] and box[1] < box[3], "input_face_missing")
                    prev = gray
                if box is not None:
                    last = box
                boxes.append(box)
                ratios.append(ratio)
            require(not cap.read()[0], "frame_count")
    finally:
        cap.release()
    return boxes, ratios


def encode_frames(job, work, pipe, mx, chunks):
    import cv2
    import numpy as np

    expected = job["expected"]
    boxes = json.loads((work / "boxes.json").read_text())
    require(len(boxes) == len(chunks) == expected["frames"], "prompt_frames")
    width, height = expected["width"], expected["height"]
    tick = Fraction(expected["time_base"])
    require(tick.numerator == 1 and int(expected["start_pts"]) >= 0, "video_time_base")
    yy, xx = np.mgrid[:256, :256]
    mask = np.clip((1 - ((xx - 128) / 119) ** 2 - ((yy - 182) / 72) ** 2) * 5, 0, 1).astype(np.float32)
    args = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "bgr24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(expected["fps"]),
        "-i",
        "pipe:0",
        "-i",
        str(work / "donor.wav"),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-vf",
        f"settb={tick},setpts=PTS+{int(expected['start_pts'])}",
        "-fps_mode",
        "passthrough",
        "-enc_time_base",
        str(tick),
        "-video_track_timescale",
        str(tick.denominator),
        "-movie_timescale",
        str(math.lcm(tick.denominator, 48000)),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-threads",
        "4",
        "-c:a",
        "aac",
        "-profile:a",
        "aac_low",
        "-ar",
        "48000",
        "-ac",
        "1",
        "-b:a",
        "192k",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-flags:a",
        "+bitexact",
        "-movflags",
        "+faststart",
        str(work / "candidate.mp4"),
    ]
    cap = cv2.VideoCapture(job["source"])
    try:
        with (
            tempfile.TemporaryFile(dir=work) as log,
            subprocess.Popen(
                args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log, pass_fds=lock_fds()
            ) as enc,
        ):
            try:
                for i, (x, y, r, b) in enumerate(boxes):
                    ok, frame = cap.read()
                    require(ok and frame.shape[:2] == (height, width), "frame_decode")
                    face = frame[y:b, x:r]
                    lat = pipe.get_latents_for_unet(cv2.resize(face, (256, 256))).astype(mx.float16)
                    generated = pipe.generate_faces(lat, chunks[i : i + 1].astype(mx.float16))[0]
                    alpha = cv2.resize(mask, (r - x, b - y))[:, :, None]
                    frame[y:b, x:r] = np.round(
                        alpha * cv2.resize(generated, (r - x, b - y)) + (1 - alpha) * face
                    ).astype(np.uint8)
                    enc.stdin.write(frame.tobytes())
                    if (i + 1) % 100 == 0:
                        stage(work.parent, f"MuseTalk 생성 {i + 1}/{len(boxes)}프레임")
                require(not cap.read()[0], "frame_count")
            except BrokenPipeError:
                pass  # ffmpeg의 종료 코드와 stderr로 디스크 오류도 구별한다.
            finally:
                try:
                    enc.stdin.close()
                except BrokenPipeError:
                    pass
            if enc.wait():
                log.seek(0)
                raise subprocess_error("video_encode", log.read())
    finally:
        cap.release()


def prepare_prompt(job, work):
    """영상 첫 PTS에 맞춰 모델의 조건 WAV만 자른다. 출력에는 전체 공여 창을 쓴다."""
    fps = Fraction(job["expected"]["fps"])
    # Whisper의 floor(samples / 16000 * fps)가 모든 영상 프레임을 포함하도록 한다.
    start = job["expected"]["start_pts"] * Fraction(job["expected"]["time_base"])
    skip = round(start * 16000)
    samples = math.ceil(job["expected"]["frames"] * 16000 / fps) + 1
    run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(work / "donor.wav"),
            "-af",
            f"aresample=16000,atrim=start_sample={skip},asetpts=PTS-STARTPTS,apad,atrim=end_sample={samples}",
            "-c:a",
            "pcm_s16le",
            str(work / "prompt.wav"),
        ],
        reason="prompt_encode",
    )


def generate(job, work, weights):
    import mlx.core as mx
    from musetalk_mlx.pipeline_mlx import MuseTalkPipeline

    try:
        mx.set_default_device(mx.gpu)
        pipe = MuseTalkPipeline.from_pretrained_mlx(weights)
    except (ValueError, OSError, RuntimeError):
        raise MediaError("mlx_model_unavailable", 20) from None
    prepare_prompt(job, work)
    fps = Fraction(job["expected"]["fps"])
    chunks = pipe.encode_audio_from_wav(work / "prompt.wav", fps=float(fps))
    mx.eval(chunks)
    encode_frames(job, work, pipe, mx, chunks)


def verify_inputs(job):
    for field in ("source", "donor"):
        path = Path(job[field])
        require(
            path.is_absolute() and path.is_file() and sha256_file(path) == job[field + "_sha256"],
            "input_hash",
        )
    expected = job["expected"]
    require(
        math.isfinite(job["duration"])
        and job["duration"] > 0
        and math.isfinite(job["donor_start"])
        and job["donor_start"] >= 0
        and Fraction(expected["fps"]) > 0
        and expected["frames"] > 0,
        "job_metadata",
    )
    video = stream_info(Path(job["source"]))["video"]
    require(
        (video["width"], video["height"]) == (expected["width"], expected["height"])
        and Fraction(video["avg_frame_rate"]) == Fraction(expected["fps"])
        and int(video["nb_frames"]) == expected["frames"]
        and int(video["start_pts"]) == expected["start_pts"]
        and Fraction(video["time_base"]) == Fraction(expected["time_base"]),
        "input_stream",
    )


def stage(tmpdir, label):
    path = tmpdir / "stage.next"
    path.write_text(json.dumps({"stage": label}, ensure_ascii=False))
    path.replace(tmpdir / "stage.json")


def process(job, tmpdir, assets):
    verify_inputs(job)
    model = assets / "data/models/gate/face_landmarker.task"
    muse = assets / "data/research/musetalk"
    python = muse / ".venv/bin/python"
    weights = muse / "weights"
    if (
        not model.is_file()
        or not python.is_file()
        or not all(
            (weights / name).is_file()
            for name in (
                "config.json",
                "vae.safetensors",
                "unet.safetensors",
                "whisper_encoder.safetensors",
            )
        )
    ):
        raise MediaError("model_environment_missing", 20)
    output = tmpdir / "output.mp4"
    report = tmpdir / "verification.json"
    require(not output.exists() and not report.exists(), "output_exists")
    with tempfile.TemporaryDirectory(dir=tmpdir) as name:
        work = Path(name)
        run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-i",
                job["donor"],
                "-ss",
                str(job["donor_start"]),
                "-t",
                str(job["duration"]),
                "-ac",
                "1",
                "-ar",
                "48000",
                "-map",
                "0:a:0",
                "-c:a",
                "pcm_s16le",
                str(work / "donor.wav"),
            ],
            reason="donor_decode",
        )
        with wave.open(str(work / "donor.wav"), "rb") as wav:
            require(abs(wav.getnframes() - round(job["duration"] * 48000)) <= 1, "donor_pcm_length")
        frames = job["expected"]["frames"]
        stage(tmpdir, "입력 얼굴 추적")
        boxes, _ = landmarks(job["source"], model, frames, recover=True)
        (work / "boxes.json").write_text(json.dumps(boxes))
        (work / "job.json").write_text(json.dumps(job))
        env = {
            **os.environ,
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "NUMBA_CACHE_DIR": str(work / "numba"),
            "MPLCONFIGDIR": str(work / "mpl"),
            "TMPDIR": str(work),
        }
        stage(tmpdir, "MuseTalk 생성")
        proc = subprocess.run(
            [str(python), "-I", __file__, "--mlx", str(work), str(weights)],
            cwd=work,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            pass_fds=lock_fds(),
        )
        if proc.returncode:
            code = (
                proc.returncode if proc.returncode in (20, 21) else (20 if proc.returncode < 0 else 1)
            )
            reason = "synthesis_failed"
            failure = work / "failure.json"
            if failure.is_file():
                detail = json.loads(failure.read_text()).get("reason", "")
                if re.fullmatch(r"[a-z_]{1,64}", detail):
                    reason = detail
            raise subprocess_error(reason, proc.stderr, code)
        candidate = work / "candidate.mp4"
        stage(tmpdir, "영상 시각·공여 음성 검증")
        metrics = verify_streams(job, candidate)
        stage(tmpdir, "출력 입 움직임 검증")
        _, ratios = landmarks(candidate, model, frames, recover=False)
        metrics["mouth"] = mouth_metrics(ratios)
        metrics.update(verified=True, output_sha256=sha256_file(candidate))
        saved = work / "verification.json"
        saved.write_text(json.dumps(metrics, allow_nan=False) + "\n")
        candidate.rename(output)
        try:
            saved.rename(report)
        except OSError:
            output.unlink()
            raise


def main(args):
    work = None
    try:
        if len(args) == 3 and args[0] == "--mlx":
            work = Path(args[1])
            generate(json.loads((work / "job.json").read_text()), work, Path(args[2]))
        elif len(args) == 2:
            work = Path(args[1]).resolve()
            job = json.loads(Path(args[0]).read_text())
            assets = Path(os.environ.get("TRINITY_ASSETS", Path.home() / "ai-"))
            process(job, work, assets)
        else:
            raise MediaError("invalid_arguments")
    except MediaError as exc:
        reason, code = str(exc), exc.code
    except ImportError:
        reason, code = "dependency_missing", 20
    except FileNotFoundError as exc:
        shared = exc.filename in ("ffmpeg", "ffprobe")
        reason, code = ("dependency_missing", 20) if shared else ("local_file_missing", 1)
    except OSError as exc:
        full = exc.errno in (errno.ENOSPC, errno.EDQUOT)
        if full:
            reason, code = "disk_full", 21
        elif exc.errno in (errno.EIO, errno.EROFS, errno.EACCES):
            reason, code = "local_storage_unavailable", 20
        else:
            reason, code = "local_io_error", 1
    except Exception:
        reason, code = "media_processing_failed", 1
    else:
        return 0
    if work is not None:
        try:
            (work / "failure.json").write_text(json.dumps({"reason": reason}) + "\n")
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                code = 21
    print(reason, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
