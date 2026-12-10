"""First pilot: full-frame luma tiles at five timestamps in four matched pairs."""

import argparse
import os
from pathlib import Path
from fractions import Fraction
from tempfile import TemporaryDirectory
import numpy as np
from media import compare_pts, probe, reencode, sampled_luma, save
from prepare import archive, batch_path


def tile_spectrum(path, meta, indices):
    n = 256
    win = np.outer(np.hanning(n), np.hanning(n))
    h, w = meta["height"], meta["width"]
    y, x = (h % n) // 2, (w % n) // 2
    power = np.zeros((n, n))
    for frame in sampled_luma(path, indices, h, w):
        center = frame[y : y + h // n * n, x : x + w // n * n]
        tiles = center.reshape(h // n, n, w // n, n).transpose(0, 2, 1, 3).astype(float)
        tiles -= np.sum(tiles * win, axis=(-2, -1), keepdims=True) / win.sum()
        ft = np.fft.fft2(tiles * win, axes=(-2, -1))
        power += np.mean(abs(ft) ** 2, axis=(0, 1))
    ps = np.fft.fftshift(power) / (len(indices) * np.sum(win**2))
    axis = np.fft.fftshift(np.fft.fftfreq(n))
    freq = np.hypot(axis[:, None], axis[None, :])
    high = ps[(freq >= 0.25) & (freq < 0.5)].sum()
    profile = [ps[(freq >= k / 128) & (freq < (k + 1) / 128)].mean() for k in range(64)]
    return ps, profile, high, high / ps[(freq > 0) & (freq < 0.5)].sum()


def main(root, out):
    jobs = archive(root)
    chosen = sorted(
        (j for j in jobs.values() if j["id"].endswith("-A-same")),
        key=lambda j: j["order"],
    )[:4]
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    records = []
    powers = []
    profiles = []
    for job in chosen:
        ref = probe(job["source"])
        times = (np.array(ref["pts"]) - ref["pts"][0]) * float(
            Fraction(ref["time_base"])
        )
        idx = (np.searchsorted(times, [3, 7, 12, 17, 22], side="right") - 1).tolist()
        if min(idx) < 0 or times[-1] < 22:
            raise ValueError("Input does not cover the five pilot timestamps")
        spectra = []
        curves = []
        bands = []
        fractions = []
        for src in [
            Path(job["source"]),
            batch_path(root) / "outputs" / job["id"] / "output.mp4",
        ]:
            with TemporaryDirectory(dir=out) as tmp:
                rec = Path(tmp) / "re.mp4"
                reencode(src, rec)
                for p in (src, rec):
                    meta = probe(p)
                    compare_pts(ref, meta, relative=True)
                    ps, r, e, frac = tile_spectrum(p, meta, idx)
                    spectra.append(ps)
                    curves.append(r)
                    bands.append(float(e))
                    fractions.append(float(frac))
        powers.append(spectra)
        profiles.append(curves)
        records.append(
            dict(
                pair=job["id"],
                indices=idx,
                high_power=bands,
                high_band_fraction=fractions,
            )
        )
    np.savez_compressed(out / "spectra.npz", power=powers, profiles=profiles)
    save(out / "measurements.json", records)


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("out", type=Path)
    args = ap.parse_args()
    main(args.root.resolve(), args.out.resolve())
