"""Direct detections on a fixed frame grid, with same-frame recovery."""

from contextlib import ExitStack, contextmanager
import cv2
import mediapipe as mp
import numpy as np
from mediapipe.tasks.python import BaseOptions, vision
from research.seamless.night_media import detect_face


def detect_rotated(det, frame, anchor):
    h, w = frame.shape[:2]
    x, y, r, b = anchor
    side = max(r - x, b - y)
    center = np.array([(x + r) / 2, (y + b) / 2])
    for pad in (1.8, 2.5, 3.2):
        start = np.maximum(np.floor(center - side * pad / 2).astype(int), 0)
        end = np.minimum(np.ceil(center + side * pad / 2).astype(int), [w, h])
        rgb = cv2.cvtColor(
            frame[start[1] : end[1], start[0] : end[0]], cv2.COLOR_BGR2RGB
        )
        oh, ow = rgb.shape[:2]
        for angle in (0, -25, 25, -48, 48, -75, 75):
            trans = cv2.getRotationMatrix2D((ow / 2, oh / 2), angle, 1.0)
            rotated = cv2.warpAffine(
                rgb, trans, (ow, oh), borderMode=cv2.BORDER_REPLICATE
            )
            for flip in (False, True):
                img = cv2.flip(rotated, 1) if flip else rotated
                result = det.detect(
                    mp.Image(image_format=mp.ImageFormat.SRGB, data=img)
                )
                if len(result.face_landmarks) != 1:
                    continue
                pts = np.array([(p.x * ow, p.y * oh) for p in result.face_landmarks[0]])
                if flip:
                    pts[:, 0] = ow - 1 - pts[:, 0]
                pts = (
                    cv2.transform(pts[None], cv2.invertAffineTransform(trans))[0]
                    + start
                )
                left, top = pts.min(axis=0)
                right, bottom = pts.max(axis=0)
                if (
                    np.linalg.norm(
                        np.array([(left + right) / 2, (top + bottom) / 2]) - center
                    )
                    > side * 0.9
                ):
                    continue
                if not 0.45 * side <= max(right - left, bottom - top) <= 1.85 * side:
                    continue
                return [
                    max(0, int(left)),
                    max(0, int(top)),
                    min(w, int(right + 1)),
                    min(h, int(bottom + 0.055 * (bottom - top))),
                ]


def detect_bbox(detectors, frame, anchor):
    h, w = frame.shape[:2]
    x, y, r, b = anchor
    side = max(r - x, b - y)
    center = np.array([(x + r) / 2, (y + b) / 2])
    for pad in (2, 3.2, 1.5):
        start = np.maximum(np.floor(center - side * pad / 2).astype(int), 0)
        end = np.minimum(np.ceil(center + side * pad / 2).astype(int), [w, h])
        rgb = cv2.cvtColor(
            frame[start[1] : end[1], start[0] : end[0]], cv2.COLOR_BGR2RGB
        )
        oh, ow = rgb.shape[:2]
        for angle in (0, -30, 30, -60, 60):
            trans = cv2.getRotationMatrix2D((ow / 2, oh / 2), angle, 1.0)
            rot = cv2.warpAffine(rgb, trans, (ow, oh), borderMode=cv2.BORDER_REPLICATE)
            for det in detectors:
                for flip in (False, True):
                    img = cv2.flip(rot, 1) if flip else rot
                    result = det.detect(
                        mp.Image(image_format=mp.ImageFormat.SRGB, data=img)
                    )
                    if len(result.detections) != 1:
                        continue
                    a = result.detections[0].bounding_box
                    pts = np.array(
                        [
                            (px, py)
                            for px in (a.origin_x, a.origin_x + a.width)
                            for py in (a.origin_y, a.origin_y + a.height)
                        ],
                        dtype=float,
                    )
                    if flip:
                        pts[:, 0] = ow - 1 - pts[:, 0]
                    pts = (
                        cv2.transform(pts[None], cv2.invertAffineTransform(trans))[0]
                        + start
                    )
                    low, high = pts.min(0), pts.max(0)
                    if (
                        np.linalg.norm((low + high) / 2 - center) <= 0.85 * side
                        and 0.45 * side <= max(high - low) <= 1.85 * side
                    ):
                        low = np.maximum(np.floor(low).astype(int), 0)
                        high = np.minimum(np.ceil(high).astype(int), [w, h])
                        return [*low.tolist(), *high.tolist()]


@contextmanager
def detectors(models):
    with ExitStack() as stack:
        options = vision.FaceLandmarkerOptions(
            base_options=BaseOptions(
                model_asset_path=str(models / "gate/face_landmarker.task")
            ),
            running_mode=vision.RunningMode.IMAGE,
            num_faces=2,
        )
        land = stack.enter_context(vision.FaceLandmarker.create_from_options(options))
        aux = []
        for model in (
            "gate/blaze_face_short_range.tflite",
            "gate-candidates/blaze_face_full_range.tflite",
        ):
            opt = vision.FaceDetectorOptions(
                base_options=BaseOptions(model_asset_path=str(models / model)),
                min_detection_confidence=0.5,
            )
            aux.append(
                stack.enter_context(vision.FaceDetector.create_from_options(opt))
            )
        yield land, aux


def direct_boxes(path, indices, land, aux):
    cap = cv2.VideoCapture(str(path))
    wanted = set(indices)
    boxes = []
    missing = []
    previous = None
    try:
        for i in range(indices[-1] + 1):
            if not cap.grab():
                raise ValueError("Video ended before the last sampled frame")
            if i in wanted:
                ok, frame = cap.retrieve()
                if not ok:
                    raise ValueError("Sampled frame unavailable")
                box, _ = detect_face(land, frame, previous)
                if box:
                    previous = box
                else:
                    missing.append(len(boxes))
                boxes.append(box)
        for k in missing:
            cap.set(cv2.CAP_PROP_POS_FRAMES, indices[k])
            ok, frame = cap.read()
            if not ok or round(cap.get(cv2.CAP_PROP_POS_FRAMES)) != indices[k] + 1:
                raise ValueError("Recovery frame position differs from sample")
            near = sorted(
                (n for n, b in enumerate(boxes) if b), key=lambda n: abs(n - k)
            )[:2]
            for n in near:
                box = detect_rotated(land, frame, boxes[n]) or detect_bbox(
                    aux, frame, boxes[n]
                )
                if box:
                    boxes[k] = box
                    break
    finally:
        cap.release()
    return boxes, len(missing)
