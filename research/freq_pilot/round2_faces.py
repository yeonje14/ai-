"""Rebuild round-two direct sampling grids from encoded controls (CPU)."""

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import cv2
import numpy as np
from media import probe, save
from prepare import archive, prepare_one
from faces import detect_face, detect_bbox, detect_rotated, detectors
from detect_stage import frame_indices


def seek(cap, index):
    cap.set(cv2.CAP_PROP_POS_FRAMES, index)
    ok, frame = cap.read()
    if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES)) != index + 1:
        raise ValueError("Frame position differs from the requested index")
    return frame


def sfd_models(root):
    import site
    import sys

    # The optional S3FD package lives in the project's isolated SyncNet environment.
    env = (
        root
        / "research/syncnet/.venv/lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    if env.is_dir():
        site.addsitedir(str(env))
    import torch
    from syncnet_python.detectors.s3fd import S3FD, S3FDNet

    torch.set_num_threads(2)
    net = S3FDNet(device="cpu")
    net.load_state_dict(
        torch.load(
            root / "data/models/syncnet/sfd_face.pth",
            map_location="cpu",
            weights_only=True,
        )
    )
    return S3FD(net, device="cpu")


def sfd_box(det, frame, anchor=None):
    h, w = frame.shape[:2]
    origin = np.array([0, 0])
    if anchor is not None:
        x, y, r, b = anchor
        size = max(r - x, b - y)
        center = np.array([(x + r) / 2, (y + b) / 2])
        origin = np.maximum(np.floor(center - size * 1.3).astype(int), 0)
        end = np.minimum(np.ceil(center + size * 1.3).astype(int), [w, h])
        frame = frame[origin[1] : end[1], origin[0] : end[0]]
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    for flip in (False, True):
        image = cv2.flip(rgb, 1) if flip else rgb
        matches = []
        for x, y, r, b, _ in det.detect_faces(
            image,
            conf_th=0.7,
            scales=[0.5, 1] if anchor is not None else [0.3, 0.6, 1.0],
        ):
            if flip:
                x, r = image.shape[1] - r, image.shape[1] - x
            low = np.maximum(np.floor([x, y]).astype(int) + origin, 0)
            high = np.minimum(np.ceil([r, b]).astype(int) + origin, [w, h])
            if anchor is None or (
                np.linalg.norm((low + high) / 2 - center) <= 0.85 * size
                and 0.45 * size <= max(high - low) <= 1.85 * size
            ):
                matches.append([*low.tolist(), *high.tolist()])
        if len(matches) == 1:
            return matches[0]


def alternate_grid(cap, n, original, boxes, land, blaze):
    bad = {i for i, b in zip(original, boxes) if b is None}
    known = {i: b for i, b in zip(original, boxes) if b is not None}
    plans = {}
    for left in np.arange(0, 6.01, 0.25):
        for right in np.arange(0, 6.01, 0.25):
            ids = tuple(
                np.rint(np.linspace(left, n - 1 - right, 120)).astype(int).tolist()
            )
            cost = (left + right, max(left, right), left, right)
            if bad.isdisjoint(ids) and (ids not in plans or cost < plans[ids]):
                plans[ids] = cost
    initial = bad.copy()
    while plans:
        ids, cost = min(
            plans.items(), key=lambda item: (item[1], len(set(item[0]) - known.keys()))
        )
        todo = sorted(
            (i for i in ids if i not in known),
            key=lambda i: min(abs(i - j) for j in initial),
        )
        if not todo:
            return dict(
                indices=ids,
                boxes=[known[i] for i in ids],
                edge_offsets=cost[2:],
                track_audit={},
            )
        for i in todo:
            frame = seek(cap, i)
            anchor = known[min(known, key=lambda j: abs(i - j))]
            box = (
                detect_face(land, frame, anchor)[0]
                or detect_rotated(land, frame, anchor)
                or detect_bbox(blaze, frame, anchor)
            )
            if box:
                known[i] = box
            else:
                plans = {idx: v for idx, v in plans.items() if i not in idx}
                break
    raise ValueError("No equally spaced grid of 120 directly observed boxes")


def sample(path, land, blaze, sfd):
    n = len(probe(path)["pts"])
    indices = frame_indices(n)
    boxes = []
    cap = cv2.VideoCapture(str(path))
    try:
        previous = None
        for i in indices:
            box, _ = detect_face(land, seek(cap, i), previous)
            boxes.append(box)
            previous = box or previous
        if boxes.count(None) > 24:
            raise ValueError("Initial face detection failures exceed 20%")
        for detector, model in (
            (detect_rotated, land),
            (detect_bbox, blaze),
            (sfd_box, sfd),
        ):
            for k, box in enumerate(boxes):
                if box is None:
                    frame = seek(cap, indices[k])
                    anchors = sorted(
                        (i for i, b in enumerate(boxes) if b), key=lambda i: abs(i - k)
                    )
                    for i in anchors[:2]:
                        boxes[k] = detector(model, frame, boxes[i])
                        if boxes[k]:
                            break
        for k, box in enumerate(boxes):
            if box is None:
                boxes[k] = sfd_box(sfd, seek(cap, indices[k]))
        if None in boxes:
            return alternate_grid(cap, n, indices, boxes, land, blaze)
        return dict(indices=indices, boxes=boxes, edge_offsets=[0, 0], track_audit={})
    finally:
        cap.release()


def main(root, out):
    jobs = archive(root)
    controls = {}
    for key, job in jobs.items():
        controls.setdefault(key.rsplit("-", 1)[0], job)
    out.mkdir(parents=True, exist_ok=True)
    sfd = sfd_models(root)
    with detectors(root / "data/models") as (land, blaze):
        for key, job in controls.items():
            with TemporaryDirectory(dir=out) as tmp:
                control = Path(tmp) / "control.mp4"
                prepare_one(root, {"window": 0}, job, control)
                save(out / (key + ".analysis.json"), sample(control, land, blaze, sfd))


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    main(args.root.resolve(), args.out.resolve())
