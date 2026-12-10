"""Measure direct face coverage for both resolutions; only enc decides feature availability."""

import argparse
import os
import time
from pathlib import Path
import cv2
import numpy as np
from media import compare_pts, digest, load, probe, reencode, save
from faces import detectors, direct_boxes


def frame_indices(count):
    if count < 120:
        raise ValueError("Insufficient distinct frames")
    return np.rint(np.linspace(0, count - 1, 120)).astype(int).tolist()


def source_path(row, run):
    return (
        Path(row["source"])
        if row["kind"] == "fake"
        else run / "enc" / (row["id"] + ".mp4")
    )


def run_detection(root, run, rows, wait_sources=False):
    cv2.setNumThreads(1)
    pending = list(rows)
    excluded = {"real": 0, "fake": 0}
    with detectors(root / "data/models") as (land, aux):
        while pending:
            ready = [r for r in pending if source_path(r, run).exists()]
            if not ready:
                if not wait_sources:
                    raise FileNotFoundError("Prepare real_enc controls first")
                time.sleep(3)
                continue
            row = ready[0]
            pending.remove(row)
            key = row["id"]
            src = source_path(row, run)
            record = run / "faces" / (key + ".json")
            smallfile = run / "re480" / (key + ".mp4")
            smallfile.parent.mkdir(parents=True, exist_ok=True)
            if not record.exists():
                t = time.monotonic()
                base = probe(src)
                if base["crf"] != 20 or base["pix_fmt"] != "yuv420p":
                    raise ValueError("Unexpected enc format")
                indices = frame_indices(len(base["pts"]))
                if not smallfile.exists():
                    reencode(src, smallfile, True)
                small = probe(smallfile)
                compare_pts(base, small, relative=True)
                if (
                    small["height"] != 480
                    or small["crf"] != 28
                    or small["codec_name"] != "h264"
                ):
                    raise ValueError("Unexpected re480 format")
                boxes, primary = direct_boxes(src, indices, land, aux)
                boxes480, primary480 = direct_boxes(smallfile, indices, land, aux)
                save(
                    record,
                    dict(
                        id=key,
                        kind=row["kind"],
                        indices=indices,
                        boxes=boxes,
                        boxes480=boxes480,
                        primary=primary,
                        primary480=primary480,
                        enc_sha256=digest(src),
                        small_sha256=digest(smallfile),
                        enc_size=[base["width"], base["height"]],
                        small_size=[small["width"], small["height"]],
                        seconds=time.monotonic() - t,
                    ),
                )
            rec = load(record)
            if (
                rec["enc_sha256"] != digest(src)
                or rec["small_sha256"] != digest(smallfile)
                or len(rec["indices"]) != 120
            ):
                raise ValueError(
                    "Resume requires the same encoded streams and sampling grid"
                )
            nmiss = rec["boxes"].count(None)
            if nmiss > 24:
                excluded[row["kind"]] += 1
            if (
                excluded["real"] > 0.30 * sum(r["kind"] == "real" for r in rows)
                or excluded["fake"] > 5
            ):
                save(run / "stop.json", dict(id=key, excluded=excluded))
                raise SystemExit("Exceeded the prespecified enc exclusion limit")
            print(key, nmiss, rec["boxes480"].count(None), flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("run", type=Path)
    ap.add_argument("windows", type=Path)
    ap.add_argument("--wait-sources", action="store_true")
    args = ap.parse_args()
    run_detection(args.root, args.run, load(args.windows), args.wait_sources)
