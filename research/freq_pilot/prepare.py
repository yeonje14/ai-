"""Verify the sealed MuseTalk archive and build local controls for the three pilots."""

import argparse
import os
import subprocess
import time
import sys
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from fractions import Fraction
import math
from media import call, compare_pts, digest, load, probe, save


@lru_cache(maxsize=None)
def file_sha(path):
    return digest(path)


def batch_path(root):
    return root / "data/research/musetalk/night-batch"


def archive(root):
    from research.seamless.night_jobs import _fingerprint

    folder = batch_path(root)
    manifest = folder / "manifest.json"
    if digest(manifest) != (folder / "manifest.sha256").read_text().strip():
        raise ValueError("Batch manifest seal differs")
    data = load(manifest)
    wanted = {
        k: v
        for k, v in load(folder / "state.json")["jobs"].items()
        if v["status"] == "completed"
    }
    if set(wanted) != {p.name for p in (folder / "outputs").iterdir()}:
        raise ValueError("Completed jobs and archived outputs differ")
    jobs = {j["id"]: j for j in data["jobs"]}
    if len(jobs) != len(data["jobs"]):
        raise ValueError("Duplicate job IDs")
    selected = {}
    for key in sorted(wanted):
        j = jobs[key]
        out = folder / "outputs" / key
        receipt = load(out / "receipt.json")
        verify = load(out / "verification.json")
        actual = file_sha(out / "output.mp4")
        if not (
            digest(out / "receipt.json") == wanted[key]["receipt_sha256"]
            and receipt["job_id"] == key
            and receipt["fingerprint"] == _fingerprint(data, j)
            and actual == receipt["output_sha256"] == verify["output_sha256"]
            and digest(out / "verification.json") == receipt["verification_sha256"]
            and verify["verified"]
            and file_sha(j["source"]) == j["source_sha256"] == receipt["source_sha256"]
            and file_sha(j["donor"]) == j["donor_sha256"] == receipt["donor_sha256"]
        ):
            raise ValueError(f"Input or archive verification failed for {key}")
        selected[key] = j
    return selected


def extra_starts(lo, hi, start, duration, limit=4):
    candidates = []
    for left, right in ((lo, start), (start + duration, hi)):
        count = math.floor(round(right - left, 6) / duration)
        if count > 0:
            gap = (right - left - count * duration) / (count + 1)
            candidates.extend(
                round(left + gap + k * (duration + gap), 6) for k in range(count)
            )
    count = min(limit, len(candidates))
    if count <= 1:
        return candidates[:count]
    return [
        candidates[round(k * (len(candidates) - 1) / (count - 1))] for k in range(count)
    ]


def make_windows(root, jobs):
    from scripts import seamless_first_pair as first, seamless_preprocess as pre

    rows = []
    sources = {}
    for key, j in jobs.items():
        name = key.rsplit("-", 1)[0]
        person = j["source_lineage"]["file_id"].rsplit("_", 1)[-1]
        if name in sources:
            other = sources[name]
            if (
                other["source_sha256"],
                other["source_start"],
                other["source_lineage"],
            ) != (j["source_sha256"], j["source_start"], j["source_lineage"]):
                raise ValueError("Inconsistent source mapping")
        else:
            sources[name] = j
        rows.append(
            dict(
                id=key,
                kind="fake",
                person=person,
                job=key,
                source=str(batch_path(root) / "outputs" / key / "output.mp4"),
                start=j["source_start"],
            )
        )
    for name, j in sorted(sources.items()):
        rec = load(Path(j["source"]).parent.parent / "fetch.json")
        fid = rec["pilot"]["file_id_" + j["target"].lower()]
        if fid != j["source_lineage"]["file_id"]:
            raise ValueError("Source lineage differs")
        files = {
            e: root / rec["downloads"][fid]["files"][e]["path"]
            for e in ("mp4", "wav", "json")
        }
        if any(
            file_sha(path) != j["source_lineage"]["original_sha256"][e]
            for e, path in files.items()
        ):
            raise ValueError("Original recording hash differs")
        times = pre.timeline_from_probe(
            first.ffprobe(files["mp4"]), first.ffprobe(files["wav"])
        )
        lo = max(0, times["video_start_sec"])
        hi = min(
            times["video_start_sec"] + times["video_duration_sec"],
            times["wav_duration_sec"],
        )
        start = j["source_start"]
        for i, t in enumerate([start, *extra_starts(lo, hi, start, j["duration"])]):
            rows.append(
                dict(
                    id=f"{name}-w{i}",
                    kind="real",
                    person=fid.rsplit("_", 1)[-1],
                    job=j["id"],
                    window=i,
                    source=str(j["source"] if i == 0 else files["mp4"]),
                    wav=str(files["wav"]),
                    start=t,
                    video_start=lo,
                    video_end=hi,
                )
            )
    return rows


def encode_control(job, destination):
    """Run in the sealed batch's OpenCV environment. Only the BGR input pixels differ."""
    import cv2

    exp = job["expected"]
    w, h = exp["width"], exp["height"]
    tick = Fraction(exp["time_base"])
    with TemporaryDirectory(dir=destination.parent) as tmp:
        work = Path(tmp)
        wav = work / "donor.wav"
        call(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            job["donor"],
            "-ss",
            job["donor_start"],
            "-t",
            job["duration"],
            "-ac",
            "1",
            "-ar",
            "48000",
            "-map",
            "0:a:0",
            "-c:a",
            "pcm_s16le",
            wav,
        )
        movie = work / "candidate.mp4"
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
            f"{w}x{h}",
            "-r",
            exp["fps"],
            "-i",
            "pipe:0",
            "-i",
            str(wav),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-vf",
            f"settb={tick},setpts=PTS+{int(exp['start_pts'])}",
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
            str(movie),
        ]
        cap = cv2.VideoCapture(job["source"])
        try:
            with subprocess.Popen(args, stdin=subprocess.PIPE) as proc:
                try:
                    for _ in range(exp["frames"]):
                        ok, frame = cap.read()
                        if not ok or frame.shape != (h, w, 3):
                            raise ValueError("Source frame missing or resized")
                        proc.stdin.write(memoryview(frame))
                    if cap.read()[0]:
                        raise ValueError("Source longer than its manifest")
                finally:
                    proc.stdin.close()
                if proc.wait():
                    raise RuntimeError("Control encoding failed")
        finally:
            cap.release()
        movie.rename(destination)


def prepare_one(root, row, job, destination):
    from research.seamless.night_inputs import probe_expected
    from scripts.seamless_preprocess import encode

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        tmp = Path(tmp)
        job = dict(job)
        if row["window"]:
            src = tmp / "window.mp4"
            encode(Path(row["source"]), Path(row["wav"]), row["start"], src)
            job.update(source=str(src), expected=probe_expected(src))
        save(tmp / "recipe.json", job)
        python = root / "data/research/musetalk/.venv/bin/python"
        subprocess.run(
            [
                str(python),
                __file__,
                "--encode",
                str(tmp / "recipe.json"),
                str(tmp / "control.mp4"),
            ],
            check=True,
        )
        an = probe(tmp / "control.mp4")
        ref = probe(batch_path(root) / "outputs" / job["id"] / "output.mp4")
        if any(
            an[k] != ref[k]
            for k in (
                "width",
                "height",
                "avg_frame_rate",
                "pix_fmt",
                "x264",
                "crf",
                "codec_name",
            )
        ):
            raise ValueError("Control and archived encoder settings differ")
        compare_pts(probe(Path(job["source"])), an)
        (tmp / "control.mp4").rename(destination)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("run", type=Path)
    a = ap.parse_args()
    root = a.root.resolve()
    run = a.run.resolve()
    if not (run / "start.json").exists():
        save(run / "start.json", {"start": time.time()})
    jobs = archive(root)
    rows = make_windows(root, jobs)
    save(run / "windows.json", rows)
    for r in rows:
        if r["kind"] == "real":
            prepare_one(root, r, jobs[r["job"]], run / "enc" / (r["id"] + ".mp4"))


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:2] == ["--encode"]:
        encode_control(load(Path(sys.argv[2])), Path(sys.argv[3]))
    else:
        main()
