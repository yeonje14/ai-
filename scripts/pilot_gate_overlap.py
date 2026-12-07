"""같은 대상·압축 조건의 Gate 적합 구간 세 목록을 집계한다. 모델이나 미디어는 열지 않는다."""

import argparse
import json
import math
from pathlib import Path

from scripts.pilot_pair_comparison import common_intervals


def _stats(windows):
    total = longest = 0.0
    previous_end = block_start = None
    candidates = 0
    for start, end in windows:
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            raise ValueError("유효한 반열린 시간 구간이 필요하다")
        if previous_end is not None and start < previous_end:
            raise ValueError("Gate 구간은 시간순이며 중복되지 않아야 한다")
        if start != previous_end:
            block_start = start
        duration = end - start
        total += duration
        longest = max(longest, end - block_start)
        # #59 cut_segment의 25fps 절단 프레임 수. upstream 트랙은 50장을 초과해야 한다.
        candidates += round(duration * 25) > 50
        previous_end = end
    return dict(count=len(windows), total_sec=round(total, 3), longest_sec=round(longest, 3),
                length_candidates=candidates)


def _intersect(first, second):
    return [(start, end) for _, _, start, end in common_intervals(first, second)]


def summarize_gate_overlap(real, same, partner):
    summary = {key: _stats(windows) for key, windows in
               (("real", real), ("same", same), ("partner", partner))}
    both = _intersect(real, same)
    summary["real_same"] = _stats(both)
    summary["real_partner"] = _stats(_intersect(real, partner))
    summary["all_three"] = _stats(_intersect(both, partner))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="real, same, partner별 [시작초, 끝초] 목록 JSON")
    data = json.loads(parser.parse_args().input.read_text(encoding="utf-8"))
    print(json.dumps(summarize_gate_overlap(**data), allow_nan=False, indent=2))
