"""Private local media handling shared by the pilots."""

import hashlib
import json
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory


def read(path):
    return Path(path).read_text(encoding="utf-8")


def load(path):
    return json.loads(read(path))


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(
        json.dumps(value, allow_nan=False, ensure_ascii=False), encoding="utf-8"
    )
    tmp.replace(path)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def call(*cmd):
    return subprocess.check_output([str(s) for s in cmd], stderr=subprocess.PIPE)


def probe(path):
    args = ("ffprobe", "-v", "error", "-select_streams", "v:0")
    doc = json.loads(
        call(
            *args,
            "-show_entries",
            "packet=pts:stream=codec_name,width,height,pix_fmt,avg_frame_rate,time_base,nb_frames",
            "-of",
            "json",
            path,
        )
    )
    (stream,) = doc["streams"]
    pts = sorted(int(r["pts"]) for r in doc["packets"])
    if len(set(pts)) != len(pts) or len(pts) != int(stream["nb_frames"]):
        raise ValueError("Invalid frame timestamps")
    first = json.loads(
        call(
            *args,
            "-read_intervals",
            "%+#1",
            "-show_packets",
            "-show_data",
            "-show_entries",
            "packet=data",
            "-of",
            "json",
            path,
        )
    )
    dump = first["packets"][0]["data"]
    packet = bytes.fromhex(
        "".join(line.split(": ", 1)[1][:39] for line in dump.splitlines() if line)
    )
    sei = re.search(rb"x264 - core [ -~]+?options: [ -~]+", packet)
    if not sei:
        raise ValueError("Missing x264 SEI")
    options = sei.group().decode()
    crf = re.search(r"\brc=crf\b.*?\bcrf=(\d+\.\d+)", options)
    if not crf:
        raise ValueError("Missing CRF setting")
    return dict(**stream, pts=pts, x264=options, crf=float(crf[1]))


def compare_pts(reference, other, relative=False):
    def convert(stream):
        first = stream["pts"][0] if relative else 0
        tick = Fraction(stream["time_base"])
        return [(value - first) * tick for value in stream["pts"]]

    if convert(reference) != convert(other):
        raise ValueError("Video timelines differ")


def reencode(source, destination, small=False):
    filters = (
        ["-filter_threads", "1", "-vf", "scale=-2:480:flags=lanczos"] if small else []
    )
    with TemporaryDirectory(dir=destination.parent) as tmp:
        output = Path(tmp) / "encoded.mp4"
        call(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "2",
            "-i",
            source,
            "-map",
            "0:v:0",
            "-an",
            "-map_metadata",
            "-1",
            *filters,
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-crf",
            "28",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "demux",
            output,
        )
        output.replace(destination)


def sampled_luma(path, indices, height, width):
    import numpy as np

    select = "+".join(f"eq(n\\,{i})" for i in indices)
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "2",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-filter_threads",
        "1",
        "-vf",
        "select=" + select + ",extractplanes=y",
        "-fps_mode",
        "passthrough",
        "-pix_fmt",
        "gray",
        "-threads",
        "1",
        "-f",
        "rawvideo",
        "-",
    ]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        try:
            for _ in indices:
                raw = proc.stdout.read(height * width)
                if len(raw) != height * width:
                    raise ValueError("Truncated sampled luma")
                yield np.frombuffer(raw, np.uint8).reshape(height, width)
            if proc.stdout.read(1) or proc.wait():
                raise ValueError("Unexpected number of decoded frames")
        finally:
            proc.stdout.close()
