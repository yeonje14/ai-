"""동일 구간·트랙의 원본/변형 SyncNet 오프셋을 비교하고 집계값만 저장한다."""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.axes.alignment.report import OFFSET_FPS, VSHIFT


SHIFTS = tuple(f"{sign}{ms}" for ms in (80, 160, 320, 480) for sign in ("+", "-"))
CONDITIONS = {"original", "swap", *SHIFTS}


def window_key(row):
    return row["label"], row["start"], row["end"]


def index_tracks(results, windows):
    """같은 트랙이 재기록된 경우 오프셋 일치를 확인해 한 번만 집계한다."""
    indexed = {}
    for row in results:
        key = window_key(row)
        if key not in windows:
            raise ValueError("계획에 없는 결과 구간")
        tracks = indexed.setdefault(key, {})
        for track in row["tracks"]:
            offsets = tracks.setdefault(track["track_index"], {})
            for condition, value in track["offsets"].items():
                if condition not in windows[key]:
                    raise ValueError("계획에 없는 결과 조건")
                if value is not None and (type(value) is not int or abs(value) > VSHIFT):
                    raise ValueError("탐색 범위를 벗어나거나 정수가 아닌 오프셋")
                if condition in offsets and offsets[condition] != value:
                    raise ValueError("같은 조건·구간·트랙의 오프셋이 서로 다름")
                offsets[condition] = value
    return indexed


def count_offsets(windows, indexed, condition):
    counts = dict(planned_segments=len(windows), no_track_segments=0, missing_result_segments=0,
                  failed_tracks=0, boundary_tracks=0, returned_tracks=0)
    for key in windows:
        if key not in indexed:
            counts["missing_result_segments"] += 1
            continue
        if not indexed[key]:
            counts["no_track_segments"] += 1
        for offsets in indexed[key].values():
            value = offsets.get(condition)
            if value is None:
                counts["failed_tracks"] += 1
            else:
                counts["returned_tracks"] += 1
                counts["boundary_tracks"] += abs(value) == VSHIFT
    return counts


def shift_response(windows, indexed, condition):
    """양쪽 모두 탐색 경계 안에 있는 트랙에서 변형값에서 원본값을 뺀다."""
    expected = -int(condition) * OFFSET_FPS // 1000
    deltas = []
    for key in windows:
        for offsets in indexed.get(key, {}).values():
            original = offsets.get("original")
            shifted = offsets.get(condition)
            if (original is not None and abs(original) < VSHIFT
                    and shifted is not None and abs(shifted) < VSHIFT):
                deltas.append(shifted - original)
    errors = [delta - expected for delta in deltas]
    return dict(
        expected_delta_frames=expected, paired_tracks=len(deltas),
        median_delta_frames=median(deltas) if deltas else None,
        delta_range_frames=[min(deltas), max(deltas)] if deltas else None,
        median_error_frames=median(errors) if errors else None,
        mean_absolute_error_frames=mean(map(abs, errors)) if errors else None,
        exact_tracks=errors.count(0),
    )


def summarize(plan, results):
    """계획 배열과 측정 결과 배열에서 조건별 짝 비교와 원시 반환 수를 구한다."""
    windows = defaultdict(set)
    for row in plan:
        conditions = set(row["audio"])
        if "original" not in conditions or not conditions <= CONDITIONS:
            raise ValueError("원본 누락 또는 알 수 없는 계획 조건")
        windows[window_key(row)].update(conditions)
    indexed = index_tracks(results, windows)

    only_original = [key for key, conditions in windows.items() if conditions == {"original"}]
    report = dict(confidence_cutoff=None, low_confidence_rate=None,
                  original=count_offsets(windows, indexed, "original"),
                  original_only=count_offsets(only_original, indexed, "original"), shifts={})
    for condition in (*SHIFTS, "swap"):
        eligible = [key for key, conditions in windows.items() if condition in conditions]
        counts = dict(condition_counts=count_offsets(eligible, indexed, condition),
                      baseline_counts=count_offsets(eligible, indexed, "original"))
        if condition == "swap":
            report["swap"] = counts
        else:
            report["shifts"][condition] = {**counts, **shift_response(eligible, indexed, condition)}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("--plan", "--results", "--output"):
        parser.add_argument(flag, type=Path, required=True)
    args = parser.parse_args(argv)
    report = summarize(json.loads(args.plan.read_text()), json.loads(args.results.read_text()))
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
