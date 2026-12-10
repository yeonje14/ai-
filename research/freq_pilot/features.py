"""Native-frequency Hann-windowed residual band powers for face regions and a fixed grid."""

from functools import lru_cache
import cv2
import numpy as np

NGRID = 8
POWER_FLOOR = 1.0e-12


@lru_cache(maxsize=120)
def geometry(h, w):
    # Smooth padding changes the FFT grid, never the pixel size.
    H, W = cv2.getOptimalDFTSize(h), cv2.getOptimalDFTSize(w)
    tick = np.hypot(np.fft.fftfreq(H)[:, None], np.fft.rfftfreq(W)[None, :])
    mult = np.full(W // 2 + 1, 2.0, np.float32)
    mult[0] = 1
    if W % 2 == 0:
        mult[-1] = 1
    mask = ((tick >= 0.25) & (tick < 0.5)) * mult

    def taper(n):
        return np.hanning(n) if n > 2 else np.ones(n)

    win = np.outer(taper(h), taper(w)).astype(np.float32)
    norm = float(np.sum(win * win, dtype=np.float64) * H * W)
    return (H, W), win, win.sum(dtype=np.float64), mask.astype(np.float32) / norm


def band(crops):
    shape, win, wsum, weights = geometry(*crops.shape[-2:])
    field = np.asarray(crops, dtype=np.float32)
    mean = np.einsum("...ij,ij->...", field, win, dtype=np.float64) / wsum
    tapered = (field - mean.astype(np.float32)[..., None, None]) * win
    ft = np.fft.rfft2(tapered, s=shape, axes=(-2, -1))
    return np.einsum(
        "...ij,ij->...", ft.real**2 + ft.imag**2, weights, dtype=np.float64
    )


@lru_cache(maxsize=8)
def grid_layout(h, w):
    ys = np.arange(9) * h // 8
    xs = np.arange(9) * w // 8
    groups = {}
    for i in range(8):
        for j in range(8):
            y, t = ys[i : i + 2]
            x, r = xs[j : j + 2]
            groups.setdefault((t - y, r - x), []).append(
                (8 * i + j, slice(y, t), slice(x, r))
            )
    return groups


def grid_energy(frame):
    h, w = frame.shape
    if h % 8 == 0 and w % 8 == 0:
        tiles = frame.reshape(8, h // 8, 8, w // 8).transpose(0, 2, 1, 3)
        return band(tiles)
    out = np.empty(64)
    for group in grid_layout(h, w).values():
        ids = [i for i, _, _ in group]
        out[ids] = band(np.stack([frame[y, x] for _, y, x in group]))
    return out.reshape(8, 8)


def strip_ring(frame, box):
    x, y, r, b = box
    h, w = frame.shape
    left = max(0, x - int(np.ceil((r - x) / 4)))
    right = min(w, r + int(np.ceil((r - x) / 4)))
    top = max(0, y - int(np.ceil((b - y) / 4)))
    bottom = min(h, b + int(np.ceil((b - y) / 4)))
    parts = (
        frame[top:y, left:right],
        frame[b:bottom, left:right],
        frame[y:b, left:x],
        frame[y:b, r:right],
    )
    area = sum(a.size for a in parts)
    if area == 0:
        raise ValueError("Clipped face ring has no pixels")
    return sum(a.size * band(a) for a in parts if a.size) / area


def interpolate(indices, boxes):
    known = np.array([i for i, b in enumerate(boxes) if b is not None])
    if not len(known):
        raise ValueError("No face anchor")
    positions = np.asarray(indices)
    coords = np.array([boxes[i] for i in known])
    return np.rint(
        np.stack([np.interp(positions, positions[known], v) for v in coords.T], axis=1)
    ).astype(int)


def project(box, original, target):
    w, h = original
    W, H = target
    x, y, r, b = map(int, box)
    return (
        x * W // w,
        y * H // h,
        min(W, (r * W + w - 1) // w),
        min(H, (b * H + h - 1) // h),
    )


def mouth(box):
    x, y, r, b = box
    return x, (y + b) // 2, r, b


def overlaps(cell, box, w, h):
    row, col = cell
    x, y, r, b = mouth(box)
    return max(x, col * w // 8) < min(r, (col + 1) * w // 8) and max(
        y, row * h // 8
    ) < min(b, (row + 1) * h // 8)


def db(power):
    return 10 * np.log10(np.maximum(power, POWER_FLOOR))


def measure(frames, indices, boxes, original, target):
    missed = boxes.count(None)
    valid = missed <= len(indices) * 0.2
    use = interpolate(indices, boxes) if valid else None
    grid = np.zeros((8, 8))
    regions = np.zeros(4)
    count = 0
    for i, frame in enumerate(frames):
        residual = np.subtract(frame, cv2.medianBlur(frame, 3), dtype=np.int16)
        grid += grid_energy(residual)
        if valid:
            box = project(use[i], original, target)
            x, y, r, b = box
            split = mouth(box)[1]
            upper = y + max(1, (b - y) * 2 // 5)
            regions += np.array(
                [
                    band(residual[split:b, x:r]),
                    band(residual[y:upper, x:r]),
                    band(residual[y:b, x:r]),
                    strip_ring(residual, box),
                ]
            )
        count += 1
    if count != len(indices):
        raise ValueError("Sample count differs")
    grid /= count
    grid_db = db(grid)
    median = float(np.median(grid_db))
    cell = tuple(map(int, np.unravel_index(np.argmin(grid_db), grid_db.shape)))
    hits = sum(
        overlaps(cell, project(b, original, target), *target)
        for b in boxes
        if b is not None
    )
    levels = db(regions / count) if valid else None
    face = (
        [float(levels[0]), float(levels[0] - levels[1]), float(levels[2] - levels[3])]
        if valid
        else [None] * 3
    )
    return dict(
        features=[*face, median, float(grid_db[cell] - median), float(np.std(grid_db))],
        grid_db=grid_db.tolist(),
        grid_linear=grid.tolist(),
        floor_cells=int((grid < POWER_FLOOR).sum()),
        face_linear=(regions / count).tolist() if valid else None,
        cell=[c + 1 for c in cell],
        hits=int(hits),
        visible=count - missed,
        count=count,
    )
