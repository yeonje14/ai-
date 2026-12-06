"""첫 예약 쌍의 기술적 비교. 동일 인물의 공통 시간에서만 수치를 짝짓는다."""
import argparse
import json
from pathlib import Path
from statistics import median


def common_intervals(real, variant):
    """양쪽 Gate 구간 번호를 유지한다. 끝점만 만나는 구간은 제외한다."""
    overlaps = []
    for i, (a, b) in enumerate(real):
        for j, (c, d) in enumerate(variant):
            start, end = max(a, c), min(b, d)
            if start < end:
                overlaps.append((i, j, start, end))
    return overlaps


def paired_logits(real, variant, start, end):
    """같은 PTS에서 측정한 프레임의 중앙값. 단독 표본 수도 보존한다."""
    def within(frames):
        return {f["time_sec"]: f["logit"] for f in frames if start <= f["time_sec"] < end}

    a, b = within(real), within(variant)
    pts = a.keys() & b.keys()
    return (len(a), len(b), len(pts),
            median(a[t] for t in pts) if pts else None,
            median(b[t] for t in pts) if pts else None)


def paired_track(real, variant):
    """같은 화면·크기·절단에서 양쪽에 단일 트랙이 있고 공통 프레임의 얼굴 위치가 겹치는가."""
    if len(real) != 1 or len(variant) != 1:
        return False
    a, b = real[0], variant[0]
    first = max(a["first"], b["first"])
    stop = min(a["first"] + len(a["boxes"]), b["first"] + len(b["boxes"]))
    if first >= stop:
        return False
    for frame in range(first, stop):
        x, y, r, s = a["boxes"][frame - a["first"]]
        u, v, w, z = b["boxes"][frame - b["first"]]
        if min(r, w) <= max(x, u) or min(s, z) <= max(y, v):
            return False
    return True


def compare_window(real, variant, start, end):
    """같은 교집합으로 측정한 두 입력에서만 표에 실을 쌍을 만든다."""
    if any((r["start_sec"], r["end_sec"]) != (start, end) for r in (real, variant)):
        raise ValueError("두 측정 구간이 일치해야 한다")
    counts = paired_logits(real["frames"], variant["frames"], start, end)
    tracks = [r.get("tracks") or [] for r in (real, variant)]
    sync = None
    inside = all(len(t) == 1 and abs(t[0]["offset_frames"]) < 15 for t in tracks)
    if inside and paired_track(real["bounds"], variant["bounds"]):
        sync = [{"offset_frames": t[0]["offset_frames"], "lse_c": t[0]["lse_c"]} for t in tracks]
    return {"frames_real": counts[0], "frames_variant": counts[1], "frames_paired": counts[2],
            "median_real": counts[3], "median_variant": counts[4], "sync_pair": sync}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="공통 구간별 real, variant 측정 기록 목록(JSON)")
    args = parser.parse_args(argv)
    rows = json.loads(args.input.read_text(encoding="utf-8"))
    pairs = []
    for row in rows:
        start, end = row["start_sec"], row["end_sec"]
        pairs.append({"start_sec": start, "end_sec": end,
                      **compare_window(row["real"], row["variant"], start, end)})
    print(json.dumps(pairs, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
