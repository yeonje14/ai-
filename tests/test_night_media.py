"""합성 모델 없이 실제 MP4·WAV로 야간 작업의 출력 검사를 확인한다."""

import hashlib
import json
import shutil
import subprocess

import pytest

from research.seamless import night_media as media


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True)


@pytest.fixture
def clip(tmp_path):
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("FFmpeg 필요")
    donor = tmp_path / "donor.wav"
    # 시간에 따라 주파수가 달라져 잘못된 공여 창도 구별된다.
    ffmpeg("-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*(330*t+180*t*t)):s=48000:d=3", donor)
    src = tmp_path / "source.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=80x48:r=12:d=1",
        "-ss",
        "0.5",
        "-i",
        donor,
        "-t",
        "1",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "libx264",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        src,
    )
    job = {
        "source": str(src),
        "donor": str(donor),
        "duration": 1,
        "donor_start": 0.5,
        "id": "test",
        "source_sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
        "donor_sha256": hashlib.sha256(donor.read_bytes()).hexdigest(),
        "expected": {
            "width": 80,
            "height": 48,
            "fps": "12/1",
            "frames": 12,
            "start_pts": 0,
            "time_base": "1/12288",
            "video_duration": 1,
            "audio_duration": 1,
        },
    }
    return src, donor, job


def test_exact_timeline_and_donor_window(clip):
    src, donor, job = clip
    metrics = media.verify_streams(job, src)
    assert metrics["frames"] == 12
    assert metrics["pts_match"] is True
    assert metrics["audio"]["lag_sec"] == 0
    assert metrics["audio"]["peak_ncc"] >= 0.98
    job["donor_start"] = 1.5
    with pytest.raises(media.MediaError, match="donor_pcm"):
        media.verify_streams(job, src)


def test_rejects_video_only(clip, tmp_path):
    src, _, job = clip
    output = tmp_path / "video-only.mp4"
    ffmpeg("-i", src, "-map", "0:v", "-c", "copy", output)
    with pytest.raises(media.MediaError, match="stream"):
        media.verify_streams(job, output)


def test_rejects_nonidentical_interior_pts(clip, tmp_path):
    src, _, job = clip
    output = tmp_path / "shifted-pts.mp4"
    ffmpeg(
        "-i",
        src,
        "-vf",
        r"settb=1/1200,setpts=PTS+if(eq(N\,4)\,7\,0)",
        "-enc_time_base",
        "1/1200",
        "-fps_mode",
        "passthrough",
        "-c:v",
        "libx264",
        "-c:a",
        "copy",
        output,
    )
    with pytest.raises(media.MediaError, match="pts"):
        media.verify_streams(job, output)


def test_mouth_requires_detected_motion():
    assert media.mouth_metrics([None, 0.0, 0.2, 0.01])["detected"] == 3
    for values in [[None] * 10, [0.08] * 10]:
        with pytest.raises(media.MediaError, match="mouth"):
            media.mouth_metrics(values)


def test_mismatched_input_exits_without_output(clip, tmp_path, capsys):
    src, _, job = clip
    before = src.read_bytes()
    job["source_sha256"] = "0" * 64
    path = tmp_path / "job.json"
    path.write_text(json.dumps(job))
    out = tmp_path / "scratch"
    out.mkdir()
    assert media.main([str(path), str(out)]) == 1
    assert [p.name for p in out.iterdir()] == ["failure.json"]
    assert json.loads((out / "failure.json").read_text()) == {"reason": "input_hash"}
    assert src.read_bytes() == before
    assert str(src) not in capsys.readouterr().err


def test_subprocess_retains_batch_lock(tmp_path, monkeypatch):
    import sys

    with (tmp_path / "lock").open("wb") as lock:
        monkeypatch.setenv("TRINITY_BATCH_LOCK_FD", str(lock.fileno()))
        cmd = [sys.executable, "-c", "import os,sys; os.fstat(int(sys.argv[1]))", str(lock.fileno())]
        assert media.run(cmd) == b""


def test_frame_writer_uses_input_geometry_and_count(clip, tmp_path):
    """모델 대신 고정 패치를 넣어 실제 BGR 파이프, 인코더, donor mux를 끝까지 검사한다."""
    import numpy as np

    src, donor, job = clip
    work = tmp_path / "encode"
    work.mkdir()
    ffmpeg("-ss", "0.5", "-i", donor, "-t", "1", work / "donor.wav")
    (work / "boxes.json").write_text(json.dumps([[20, 8, 45, 32]] * 12))

    class FixedPatch:
        def get_latents_for_unet(self, crop):
            return crop

        def generate_faces(self, latents, chunks):
            return [np.zeros((256, 256, 3), dtype=np.uint8)]

    media.encode_frames(job, work, FixedPatch(), np, np.zeros((12, 1)))
    result = media.verify_streams(job, work / "candidate.mp4")
    assert (result["width"], result["height"], result["frames"]) == (80, 48, 12)
    assert hashlib.sha256(src.read_bytes()).hexdigest() == job["source_sha256"]


def test_corrupt_middle_packet_fails_full_decode(clip, tmp_path):
    src, _, job = clip
    output = tmp_path / "corrupted.mp4"
    entries = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_packets",
            "-show_entries",
            "packet=pos,size",
            "-of",
            "json",
            str(src),
        ]
    )
    packet = json.loads(entries)["packets"][4]
    data = bytearray(src.read_bytes())
    start, size = int(packet["pos"]), int(packet["size"])
    data[start : start + size] = bytes(size)
    output.write_bytes(data)
    with pytest.raises(media.MediaError, match="media_decode"):
        media.verify_streams(job, output)


@pytest.mark.parametrize(("fps", "scale", "offset"), [("30/1", 15360, 507), ("30000/1001", 30000, 990)])
def test_writer_preserves_delayed_frame_times_and_prompt_origin(clip, tmp_path, fps, scale, offset):
    import wave
    from fractions import Fraction
    import numpy as np

    _, donor, job = clip
    work = tmp_path / "delayed"
    work.mkdir()
    video = work / "zero.mp4"
    src = work / "delayed.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s=80x48:r={fps}",
        "-frames:v",
        "30",
        "-c:v",
        "libx264",
        "-video_track_timescale",
        scale,
        video,
    )
    ffmpeg("-ss", "0.5", "-i", donor, "-t", "1", work / "donor.wav")
    ffmpeg(
        "-itsoffset",
        "0.033",
        "-i",
        video,
        "-i",
        work / "donor.wav",
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        src,
    )
    job["source"] = str(src)
    job["expected"].update(
        fps=fps,
        frames=30,
        video_duration=float(30 / Fraction(fps)),
        time_base=f"1/{scale}",
        start_pts=offset,
        video_start=offset / scale,
    )
    (work / "boxes.json").write_text(json.dumps([[10, 8, 39, 31]] * 30))

    class BlankPatch:
        def get_latents_for_unet(self, crop):
            return crop

        def generate_faces(self, latents, chunks):
            return [np.zeros((256, 256, 3), dtype=np.uint8)]

    media.encode_frames(job, work, BlankPatch(), np, np.zeros((30, 1)))
    output = work / "candidate.mp4"
    assert media.verify_streams(job, output)["frames"] == 30
    v = media.stream_info(output)["video"]
    assert (int(v["start_pts"]), v["time_base"]) == (offset, f"1/{scale}")
    media.prepare_prompt(job, work)
    reference = work / "reference.wav"
    ffmpeg("-i", work / "donor.wav", "-ar", "16000", reference)
    with wave.open(str(reference)) as f:
        f.setpos(round(Fraction(offset, scale) * 16000))
        first = f.readframes(32)
    with wave.open(str(work / "prompt.wav")) as f:
        assert f.readframes(32) == first
        assert int(f.getnframes() / 16000 * float(Fraction(fps))) == 30


def test_cli_reports_shared_missing_model_without_private_paths(clip, tmp_path):
    import os
    import sys

    _, _, job = clip
    request = tmp_path / "request.json"
    request.write_text(json.dumps(job))
    process = subprocess.run(
        [sys.executable, media.__file__, str(request), str(tmp_path)],
        env={**os.environ, "TRINITY_ASSETS": str(tmp_path / "missing")},
        capture_output=True,
        text=True,
    )
    assert process.returncode == 20
    assert process.stderr.strip() == "model_environment_missing"
    assert json.loads((tmp_path / "failure.json").read_text()) == {
        "reason": "model_environment_missing"
    }
    assert not (tmp_path / "output.mp4").exists()


def test_disk_full_return_code_and_sanitized_reason(tmp_path, monkeypatch):
    import errno

    def no_space(*args):
        raise OSError(errno.ENOSPC, "private source path")

    monkeypatch.setattr(media, "process", no_space)
    request = tmp_path / "job.json"
    request.write_text("{}")
    assert media.main([str(request), str(tmp_path)]) == 21
    assert json.loads((tmp_path / "failure.json").read_text()) == {"reason": "disk_full"}
