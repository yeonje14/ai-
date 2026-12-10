"""Compute three conditions once each, allowing preparation to run in a separate process."""

import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from tempfile import TemporaryDirectory
from media import compare_pts, digest, load, probe, reencode, sampled_luma, save
from features import measure


def measure_window(row, run):
    key = row["id"]
    enc = Path(row["source"]) if row["kind"] == "fake" else run / "enc" / (key + ".mp4")
    small = run / "re480" / (key + ".mp4")
    audit = load(run / "faces" / (key + ".json"))
    if digest(enc) != audit["enc_sha256"] or digest(small) != audit["small_sha256"]:
        raise ValueError("Face audit and input streams differ")
    before = time.monotonic()
    base = probe(enc)
    values = {}
    with TemporaryDirectory(dir=run) as temp:
        re = Path(temp) / "re.mp4"
        reencode(enc, re)
        for cond, path in (("enc", enc), ("re", re), ("re480", small)):
            p = base if cond == "enc" else probe(path)
            compare_pts(base, p, relative=True)
            dims = [p["width"], p["height"]]
            if (
                p["codec_name"] != "h264"
                or p["pix_fmt"] != "yuv420p"
                or p["crf"] != (20 if cond == "enc" else 28)
            ):
                raise ValueError("Codec/CRF mismatch")
            if dims != (audit["small_size"] if cond == "re480" else audit["enc_size"]):
                raise ValueError("Dimensions differ")
            gray = sampled_luma(path, audit["indices"], *dims[::-1])
            values[cond] = measure(
                gray, audit["indices"], audit["boxes"], audit["enc_size"], dims
            )
    out = dict(
        id=key,
        kind=row["kind"],
        person=row["person"],
        audit_sha256=digest(run / "faces" / (key + ".json")),
        conditions=values,
        seconds=time.monotonic() - before,
    )
    save(run / "records" / (key + ".json"), out)
    print(key, "three conditions", flush=True)


def run_measure(run, rows, jobs, follow):
    pending = []
    for row in rows:
        record = run / "records" / (row["id"] + ".json")
        if not record.exists():
            pending.append(row)
            continue
        rec = load(record)
        audit = run / "faces" / (row["id"] + ".json")
        if rec.get("audit_sha256") != digest(audit) or (
            row["id"],
            row["kind"],
            row["person"],
        ) != (rec["id"], rec["kind"], rec["person"]):
            raise ValueError(
                "Existing measurement has a different face audit or source identity"
            )
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        active = set()
        while pending or active:
            if (run / "stop.json").exists():
                raise SystemExit("enc exclusion threshold reached")
            ready = [
                r for r in pending if (run / "faces" / (r["id"] + ".json")).is_file()
            ]
            for r in ready[: jobs - len(active)]:
                pending.remove(r)
                active.add(pool.submit(measure_window, r, run))
            if active:
                done, active = wait(active, timeout=2, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
            elif pending:
                if not follow:
                    raise FileNotFoundError("Direct face audit is missing")
                time.sleep(3)


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run", type=Path)
    ap.add_argument("windows", type=Path)
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--follow", action="store_true")
    a = ap.parse_args()
    run_measure(a.run, load(a.windows), a.jobs, a.follow)
