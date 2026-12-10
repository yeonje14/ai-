"""Replay paired original/residual spectra from the private round-two direct-detection grids."""

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from functools import lru_cache
import cv2
import numpy as np
from media import compare_pts, load, probe, reencode, sampled_luma, save
from prepare import archive, batch_path, prepare_one


@lru_cache(maxsize=48)
def window(h, w):
    win = np.outer(np.hanning(h), np.hanning(w)).astype(np.float32)
    return win, win.sum(dtype=float), np.square(win).sum(dtype=float)


def periodogram(crop, shape):
    if any(a > b for a, b in zip(crop.shape, shape)):
        raise ValueError("Crop exceeds Fourier canvas")
    win, wsum, energy = window(*crop.shape)
    field = crop.astype(np.float32, copy=False)
    mean = np.einsum("ij,ij->", field, win, dtype=np.float64) / wsum
    ft = np.fft.rfft2((field - np.float32(mean)) * win, s=shape, axes=(0, 1))
    return (ft.real**2 + ft.imag**2) * np.float32(1 / energy)


def radial(half, shape):
    h, w = shape
    freq = np.hypot(np.fft.fftfreq(h)[:, None], np.fft.rfftfreq(w)[None, :])
    sym = np.full(w // 2 + 1, 2.0)
    sym[0] = 1
    if w % 2 == 0:
        sym[-1] = 1
    mask = (freq > 0) & (freq < 0.5)
    weights = half * sym / (h * w)
    bands = np.bincount(
        np.floor(freq[mask] * 128).astype(int), weights=weights[mask], minlength=64
    )
    return bands, weights[(freq >= 0.25) & (freq < 0.5)].sum()


def spectrum(path, sample, shapes, out):
    sums = [[np.zeros((h, w // 2 + 1)) for h, w in shapes] for _ in range(2)]
    h, w = shapes[0]
    idx = sample["indices"]
    boxes = sample["boxes"]
    if (
        len(set(idx)) != 120
        or len(boxes) != 120
        or not all(boxes)
        or list(sorted(idx)) != idx
    ):
        raise ValueError(
            "Round two requires 120 direct boxes on a fixed increasing grid"
        )
    for y, (x, t, r, b) in zip(sampled_luma(path, idx, h, w), boxes, strict=True):
        if not (0 <= x < r <= w and 0 <= t < b <= h):
            raise ValueError("Invalid face box")
        residual = np.subtract(y, cv2.medianBlur(y, 3), dtype=np.int16)
        for m, field in enumerate((residual, y)):
            for a, crop in enumerate(
                (field, field[t:b, x:r], field[(t + b) // 2 : b, x:r])
            ):
                sums[m][a] += periodogram(crop, shapes[a])
    bands = np.empty((2, 3, 64))
    high = np.empty((2, 3))
    for m in range(2):
        for a in range(3):
            sums[m][a] /= len(idx)
            bands[m, a], high[m, a] = radial(sums[m][a], shapes[a])
    np.savez(
        out,
        bands=bands,
        high=high,
        mouth_half=np.array([s[2] for s in sums], dtype=np.float32),
        shapes=shapes,
    )


def main(root, selections, out):
    jobs = archive(root)
    sources = sorted({k.rsplit("-", 1)[0] for k in jobs})
    samples = {n: load(selections / (n + ".analysis.json")) for n in sources}
    if any(s.get("track_audit") for s in samples.values()):
        raise ValueError("Round two used directly detected, frozen real_enc boxes")
    size = max(max(r - x, b - y) for s in samples.values() for x, y, r, b in s["boxes"])
    size = 2 * cv2.getOptimalDFTSize((size + 1) // 2)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = []
    for name, sample in samples.items():
        group = [j for k, j in jobs.items() if k.rsplit("-", 1)[0] == name]
        with TemporaryDirectory(dir=out) as tmp:
            tmp = Path(tmp)
            control = tmp / "control.mp4"
            prepare_one(root, {"window": 0}, group[0], control)
            ref = probe(control)
            shapes = ((ref["height"], ref["width"]), (size, size), (size, size))
            videos = [(name, "real_enc", control)] + [
                (j["id"], "fake", batch_path(root) / "outputs" / j["id"] / "output.mp4")
                for j in group
            ]
            for key, start, path in videos:
                compare_pts(ref, probe(path))
                rec = tmp / (key + ".re.mp4")
                reencode(path, rec)
                compare_pts(ref, probe(rec), relative=True)
                for suffix, p in ((start, path), (start + "_re", rec)):
                    spectrum(p, sample, shapes, out / (key + "." + suffix + ".npz"))
            for j in group:
                powers = []
                for key, cond in [
                    (name, "real_enc"),
                    (j["id"], "fake"),
                    (name, "real_enc_re"),
                    (j["id"], "fake_re"),
                ]:
                    with np.load(out / (key + "." + cond + ".npz")) as data:
                        powers.append(data["high"])
                difference = 10 * np.log10(
                    np.stack([powers[1] / powers[0], powers[3] / powers[2]])
                )
                rows.append(
                    dict(pair=j["id"], source=name, delta_db=difference.tolist())
                )
    save(out / "paired-high.json", rows)


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    ap.add_argument("selections", type=Path)
    ap.add_argument("out", type=Path)
    a = ap.parse_args()
    main(a.root.resolve(), a.selections, a.out.resolve())
