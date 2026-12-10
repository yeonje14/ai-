import numpy as np
import pytest
from features import (
    band,
    grid_energy,
    interpolate,
    measure,
    overlaps,
    project,
    strip_ring,
)
from prepare import extra_starts
from report import auc


@pytest.mark.parametrize("shape", [(13, 17), (18, 15), (2, 7)])
def test_band_matches_two_sided_periodogram(shape):
    import cv2

    rng = np.random.default_rng(53)
    pixels = rng.integers(-80, 80, size=shape)
    shape_fft = tuple(cv2.getOptimalDFTSize(n) for n in shape)
    tap = np.outer(*(np.hanning(n) if n > 2 else np.ones(n) for n in shape))
    freq = np.hypot(np.fft.fftfreq(shape_fft[0])[:, None], np.fft.fftfreq(shape_fft[1]))
    transform = np.fft.fft2(
        (pixels - np.average(pixels, weights=tap)) * tap, s=shape_fft
    )
    expected = (abs(transform[(freq >= 0.25) & (freq < 0.5)]) ** 2).sum() / (
        np.prod(shape_fft) * (tap**2).sum()
    )
    np.testing.assert_allclose(band(pixels), expected, rtol=1e-6)


def test_nondivisible_grid_and_clipped_annulus():
    f = np.random.default_rng(21).normal(size=(75, 81))
    expected = [
        [
            band(f[y * 75 // 8 : (y + 1) * 75 // 8, x * 81 // 8 : (x + 1) * 81 // 8])
            for x in range(8)
        ]
        for y in range(8)
    ]
    np.testing.assert_allclose(grid_energy(f), expected)
    strips = [f[0:2, :25], f[18:22, :25], f[2:18, 20:25]]
    assert strip_ring(f, [0, 2, 20, 18]) == pytest.approx(
        np.average([band(i) for i in strips], weights=[i.size for i in strips])
    )


@pytest.mark.parametrize("misses,available", [(24, True), (25, False), (120, False)])
def test_missing_face_threshold_keeps_entire_grid(misses, available):
    image = np.zeros((32, 32), np.uint8)
    boxes = [None] * misses + [[8, 8, 22, 24]] * (120 - misses)
    result = measure(iter([image] * 120), list(range(120)), boxes, [32, 32], [32, 32])
    assert all((v is not None) == available for v in result["features"][:3])
    assert result["count"] == 120 and result["visible"] == 120 - misses
    assert result["features"][3:] == [-120, 0, 0]
    assert result["cell"] == [1, 1]


def test_box_projection_interpolation_and_strict_overlap():
    boxes = interpolate([0, 4, 11, 13], [None, [3, 4, 10, 12], None, [12, 13, 19, 21]])
    assert boxes.tolist() == [
        [3, 4, 10, 12],
        [3, 4, 10, 12],
        [10, 11, 17, 19],
        [12, 13, 19, 21],
    ]
    assert project([1, 5, 12, 17], (15, 20), (8, 10)) == (0, 2, 7, 9)
    assert overlaps((3, 2), [20, 20, 30, 40], 80, 80)
    assert not overlaps((2, 2), [20, 20, 30, 40], 80, 80)


def test_auc_direction_ties_and_person_exclusion():
    real = [("a", 5), ("a", 2), ("b", 0), ("c", 4)]
    fake = [("a", 2), ("b", 1)]
    assert auc(real, fake, -1) == pytest.approx(((2.5 / 4 + 3 / 4) / 2, (0.5 + 1) / 2))
    low = auc(real, fake, -1)
    high = auc(real, fake, 1)
    np.testing.assert_allclose(np.add(low, high), [1, 1])


def test_extra_windows_cannot_overlap_the_source_or_each_other():
    starts = extra_starts(0, 200, 67, 25)
    assert len(starts) == 4
    windows = sorted([*starts, 67])
    assert all(a + 25 <= b for a, b in zip(windows, windows[1:]))
    assert windows[0] >= 0 and windows[-1] + 25 <= 200
    assert extra_starts(0, 42, 8, 25) == []
