"""봉인된 25초 기준의 오프라인 통계. 실행은 python -m scripts.evidence_range_stats."""
from __future__ import annotations

import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import NormalDist, median
from typing import NamedTuple

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import evidence_range_run as run

from server.axes.alignment.report import OFFSET_FPS, VSHIFT, finite_number

SEED = 20261127
REPLICATES = 2000
BOUNDARY = 97.5
MIN_FIT, MIN_CHECK = 50, 30
MAX_FPR = 0.05
SIGNALS = ("waverep", "syncnet")
# 봉인된 측정 조합. 현재 설치 환경에서 옛 버전을 추정하지 않는다.
SYNC_VERSION_BY_GATE = {
    "gate-v2": "syncnet-python-0.2.3-ab819ba-frame-alignment-v2",
    "gate-v3": "syncnet-python-0.2.3-ab819ba-frame-alignment-v3",
}
WAVE_VERSION_BY_GATE = {"gate-v2": "waverep-dinov2-G4", "gate-v3": "waverep-dinov2-G4-pts-v1"}


class SyncTrack(NamedTuple):
    session: int
    condition: str
    segment: tuple[str, float, float]
    device: str
    offset: int
    confidence: float


def gate_bounds(result):
    return {(s["start_sec"], s["end_sec"]) for s in
            (result.get("gate") or {}).get("eligible_segments", [])}


def sync_tracks(result, gate, model_version):
    """측정 때 저장한 모델·실행 장치를 대조하고 유효한 트랙만 반환한다."""
    sync = (result.get("axis_raw") or {}).get("syncnet") or {}
    axis = (result.get("axes") or {}).get("alignment") or {}
    device = sync.get("device_used")
    if (axis.get("model_version") != model_version or device not in ("cpu", "mps")
            or axis.get("device_used") != device or sync.get("offset_fps") != OFFSET_FPS
            or sync.get("status") not in ("completed", "partial")):
        return
    for row in sync.get("segments") or []:
        bounds = row["start_sec"], row["end_sec"]
        if bounds not in gate or row.get("status") != "completed":
            continue
        for track in row.get("tracks") or []:
            offset, confidence = track.get("offset_frames"), track.get("lse_c")
            if type(offset) is int and abs(offset) < VSHIFT and finite_number(confidence):
                yield bounds, device, offset, confidence


def wave_measurements(result, gate):
    wave = (result.get("axis_raw") or {}).get("waverep") or {}
    frames = wave.get("frames") or []
    wave_values = {}
    if wave.get("status") == "completed" and frames and all(
        type(frame.get(key)) in (int, float) and math.isfinite(frame[key])
        for frame in frames for key in ("clip_pts_sec", "logit")
    ):
        for start, end in gate:
            logits = [f["logit"] for f in frames if start <= f["clip_pts_sec"] < end]
            if logits:
                wave_values[start, end] = median(logits)
    return wave_values


class WaveMeasurement(NamedTuple):
    session: int
    condition: str
    person: str
    version: tuple[str, str] | None
    segments: dict


def recorded_wave_version(result, gate_version):
    axis = (result.get("axes") or {}).get("signal") or {}
    wave = result["axis_raw"]["waverep"]
    device = wave.get("device_used")
    if (axis.get("model_version") == WAVE_VERSION_BY_GATE[gate_version] and axis.get("status") == "completed"
            and device in ("cpu", "mps") and axis.get("device_used") == device):
        return axis["model_version"], device
    return None


def apply_wave_reference(samples, waves, stops):
    versions = {wave.version for wave in waves["range_fit"]
                if wave.condition == "original" and wave.version is not None}
    reference = next(iter(versions)) if len(versions) == 1 else None
    for role, measurements in waves.items():
        excluded = Counter()
        for wave in measurements:
            if reference is None or wave.version != reference:
                excluded[wave.condition] += 1
                continue
            values = samples[role][wave.session][1]
            values[wave.condition, "waverep"].update({
                (wave.person, *bounds): value for bounds, value in wave.segments.items()})
        stops[role]["waverep_version_excluded_people"] = {c: excluded[c] for c in run.CONDITIONS}
    return dict(model_version=reference[0], device=reference[1]) if reference else None


def read_sessions(root, role, rows, gate_version):
    sessions = []
    waves = []
    tracks = []
    passed = 0
    stopped = False
    warnings = []
    institutions = {}
    excluded_versions = Counter()
    mapping = {"mapped": 0, "unverified": 0}
    gate_by_condition = {c: {"observed": 0, "passed": 0} for c in run.CONDITIONS}
    for row in rows:
        order = int(row["order"])
        directory = run.session_dir(root, role, order)
        state = run.read_json(directory / "state.json").get("analyze") or {}
        if state.get("status") not in (run.DONE, run.SKIPPED):
            stopped = True
            continue
        if stopped or passed >= run.TARGETS[role]:
            warnings.append(order)
            continue
        values = defaultdict(dict)
        gate_flags = defaultdict(list)
        if state["status"] == run.DONE:
            if type(state.get("session_passed")) is not bool:
                raise ValueError(f"{role}/{order}: session_passed 확인 필요")
            passed += state["session_passed"]
            for who, person in state["people"].items():
                if who not in run.WHO or person.get("status") != "measured":
                    continue
                for condition in run.CONDITIONS:
                    result = run.read_json(directory / "results" / f"{who}.{condition}.json")
                    if not result:
                        continue
                    # v2는 개별 측정 파일에 Gate 도장을 추가하기 전의 유일한 버전이다.
                    measured_gate = result.get("measurement_gate_version", "gate-v2")
                    if measured_gate != gate_version:
                        excluded_versions[condition] += 1
                        continue
                    if isinstance(result.get("gate"), dict):
                        gate_flags[condition].append(run.gate_passed(result))
                    gate = gate_bounds(result)
                    wave_values = wave_measurements(result, gate)
                    wave = (result.get("axis_raw") or {}).get("waverep") or {}
                    if wave.get("status") == "completed":
                        mapping["mapped" if wave_values else "unverified"] += 1
                    if wave_values:
                        waves.append(WaveMeasurement(len(sessions), condition, who,
                                                     recorded_wave_version(result, gate_version), wave_values))
                    for bounds, device, offset, confidence in sync_tracks(result, gate, SYNC_VERSION_BY_GATE[gate_version]):
                        tracks.append(SyncTrack(len(sessions), condition, (who, *bounds), device, offset, confidence))
        for condition, flags in gate_flags.items():
            gate_by_condition[condition]["observed"] += 1
            gate_by_condition[condition]["passed"] += any(flags)
        counts = institutions.setdefault(row["vendor"], dict(processed=0, passed=0))
        counts["processed"] += 1
        counts["passed"] += bool(state.get("session_passed"))
        sessions.append((row["vendor"], values))
    return sessions, tracks, waves, dict(reserved=len(rows), processed=len(sessions), passed=passed,
                          target=run.TARGETS[role], waverep_mapping_counts=mapping, institutions=institutions, gate_by_condition=gate_by_condition,
                          gate_version_excluded_people={c: excluded_versions[c] for c in run.CONDITIONS},
                          excluded_after_stop_orders=warnings)


def prefix_complete(stop):
    return stop["passed"] >= stop["target"] or stop["processed"] == stop["reserved"]


def fit_sync_confidence(tracks, stop, model_version):
    by_device = defaultdict(list)
    for track in tracks:
        if track.condition == "original":
            by_device[track.device].append(track.confidence)
    device = next(iter(by_device)) if len(by_device) == 1 else None
    values = by_device.get(device, [])
    lower = float(np.percentile(values, 2.5, method="linear")) if values and prefix_complete(stop) else None
    return dict(model_version=model_version, device=device, source_role="range_fit",
                source_condition="original", percentile=2.5, interpolation="linear",
                successful_tracks=sum(map(len, by_device.values())), min_lse_c=lower)


def apply_sync_confidence(sessions, tracks, reference):
    offsets = defaultdict(list)
    excluded = Counter()
    lower = reference["min_lse_c"]
    for track in tracks:
        if lower is None or track.device != reference["device"]:
            continue
        if track.confidence < lower:
            excluded[track.condition] += 1
        else:
            offsets[track.session, track.condition, track.segment].append(abs(track.offset))
    for (session, condition, segment), frames in offsets.items():
        sessions[session][1][condition, "syncnet"][segment] = median(frames) / OFFSET_FPS
    return {condition: excluded[condition] for condition in run.CONDITIONS}


def bootstrap_weights(vendors):
    """하나의 가중치 행은 한 복제 표본. 모든 조건과 신호에 같은 행을 적용한다."""
    rng = np.random.default_rng(SEED)
    weights = np.zeros((REPLICATES, len(vendors)), dtype=int)
    for vendor in sorted(set(vendors)):
        indices = np.flatnonzero(np.array(vendors) == vendor)
        weights[:, indices] = rng.multinomial(len(indices), np.full(len(indices), 1 / len(indices)),
                                              size=REPLICATES)
    return weights


def classify(x, threshold, low, high):
    if x > threshold and low >= BOUNDARY:
        return "rare"
    if high < BOUNDARY:
        return "within_range"
    return "abstained"


class Reference:
    def __init__(self, maxima, weights):
        valid = np.flatnonzero(np.isfinite(maxima))
        indices = valid[np.argsort(np.asarray(maxima)[valid])]
        self.values = np.asarray(maxima)[indices]
        rank = (975 * (len(valid) + 1) + 999) // 1000
        self.threshold = float(self.values[rank - 1]) if rank <= len(valid) else None
        self.counts = np.pad(weights[:, indices].cumsum(axis=1), ((0, 0), (1, 0)))

    def compare(self, x):
        left, right = self.values.searchsorted(x), self.values.searchsorted(x, side="right")
        if not len(self.values):
            return dict(percentile=None, percentile_ci95=None, status="abstained")
        p = 50 * (left + right) / len(self.values)
        total = self.counts[:, -1]
        if self.threshold is None or not np.all(total):
            return dict(percentile=p, percentile_ci95=None, status="abstained")
        samples = 50 * (self.counts[:, left] + self.counts[:, right]) / total
        low, high = np.percentile(samples, [2.5, 97.5])
        return dict(percentile=p, percentile_ci95=[low, high],
                    status=classify(x, self.threshold, low, high))


def rate(ratios, n_sessions):
    n = len(ratios)
    numerator = math.fsum(ratios)
    p = numerator / n if n else None
    ci = None
    if n:
        z = NormalDist().inv_cdf(0.975)
        center = p + z*z/(2*n)
        width = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n))
        scale = 1 + z*z/n
        ci = [max(0, (center-width)/scale), min(1, (center+width)/scale)]
    return dict(numerator=numerator, denominator=n, estimate=p, wilson95=ci, missing=n_sessions-n)


def union_session_rate(events_by_signal, signals, total):
    """조건 내 신호들의 짝비교 세션을 합치며, 같은 세션은 한 번만 센다."""
    sessions = {}
    for signal in signals:
        for session, rare in events_by_signal[signal].items():
            sessions[session] = sessions.get(session, False) or rare
    return dict(signals=signals, **rate(list(sessions.values()), total))


def compute(fit, check, *, prefix_is_complete=True):
    weights = bootstrap_weights([v for v, _ in fit])
    output = {}
    labels = {}
    for condition in run.CONDITIONS:
        signals = {}
        for signal in SIGNALS:
            key = condition, signal
            maxima = [max(values.get(key, {}).values(), default=np.nan) for _, values in fit]
            ref = Reference(maxima, weights)
            n = len(ref.values)
            ncheck = sum(bool(values.get(key)) for _, values in check)
            publish = n >= MIN_FIT and ncheck >= MIN_CHECK and ref.threshold is not None
            by_vendor = {}
            for role, samples in (("range_fit", fit), ("range_check", check)):
                for vendor, values in samples:
                    counts = by_vendor.setdefault(vendor, {}).setdefault(role, {"total": 0, "measured": 0})
                    counts["total"] += 1
                    counts["measured"] += bool(values.get(key))
            signals[signal] = dict(by_vendor=by_vendor, n_fit=n, n_check=ncheck, missing_fit=len(fit)-n,
                                   missing_check=len(check)-ncheck, upper_reference_value=ref.threshold,
                                   session_maxima=ref.values.tolist(),
                                   status="eligible" if publish else "not_published")
            cache = {}
            observations = []
            if n >= MIN_FIT and ref.threshold is not None:
                for i, (_, values) in enumerate(check):
                    for segment, value in values.get(key, {}).items():
                        if value not in cache:
                            cache[value] = ref.compare(value)
                        comparison = cache[value]

                        observation = dict(session=i, person=segment[0], start_sec=segment[1],
                                           end_sec=segment[2], value=value, **comparison)
                        observations.append(observation)
                        labels[i, condition, segment, signal] = observation
            signals[signal]["comparisons"] = observations
        output[condition] = dict(signals=signals)

    # 같은 사람의 두 조건 중 공통 Gate 시간에서만 표시 판정을 검증한다.
    # 종전 합산 오탐 통계의 대상은 두 조건 모두 개별 측정 최소치를 채운 신호다.
    rate_signals = {signal for signal in SIGNALS
                    if all(output[c]["signals"][signal]["status"] == "eligible" for c in run.CONDITIONS)}
    marginal = {}
    for condition, other in (run.CONDITIONS, run.CONDITIONS[::-1]):
        marginal[condition] = {}
        fractions, events = [], []
        events_by_signal = {signal: {} for signal in SIGNALS}
        paired_counts = Counter()
        abstained_counts = Counter()
        for i, (_, values) in enumerate(check):
            flags = {}
            condition_labels = []
            for signal in SIGNALS:
                displays = []
                paired = False
                eligible = output[condition]["signals"][signal]["status"] != "not_published"
                for segment in values.get((condition, signal), {}):
                    who, start, end = segment
                    peers = [peer for peer in values.get((other, signal), {})
                             if peer[0] == who and max(start, peer[1]) < min(end, peer[2])]
                    paired |= bool(peers)
                    label = labels.get((i, condition, segment, signal))
                    if label is None:
                        continue
                    if eligible:
                        condition_labels.append(label["status"])
                    peer_status = {labels[i, other, peer, signal]["status"] for peer in peers
                                   if (i, other, peer, signal) in labels}
                    display = label["status"] if peer_status == {label["status"]} else "abstained"
                    label["display_status"] = display
                    if peer_status:
                        displays.append(display)
                        if signal in rate_signals:
                            flags[segment] = flags.get(segment, False) or display == "rare"
                if displays:
                    events_by_signal[signal][i] = "rare" in displays
                paired_counts[signal] += paired
                abstained_counts[signal] += bool(displays) and all(d == "abstained" for d in displays)
            if condition_labels:
                marginal[condition][i] = "rare" in condition_labels
            if flags:
                fractions.append(sum(flags.values()) / len(flags))
                events.append(any(flags.values()))
        candidates = [signal for signal in SIGNALS if prefix_is_complete
                      and signal in rate_signals and paired_counts[signal] >= MIN_CHECK]
        compared = [signal for signal in SIGNALS if events_by_signal[signal]]
        diagnostic = union_session_rate(events_by_signal, compared, len(check))
        blocking = union_session_rate(events_by_signal, candidates, len(check))
        output[condition].update(mean_session_segment_rate=rate(fractions, len(check)),
                                 any_rare_session_rate=rate(events, len(check)),
                                 diagnostic_session_rate=diagnostic,
                                 publication_session_rate=blocking)
        for signal, row in output[condition]["signals"].items():
            row["n_check_paired"] = paired_counts[signal]
            row["n_check_all_abstained"] = abstained_counts[signal]
            if signal not in candidates:
                row["status"] = "not_published"
            elif blocking["estimate"] > MAX_FPR:
                row["status"] = "release_blocked"
            else:
                row["status"] = "published"
    original, compressed = run.CONDITIONS
    paired = sorted(marginal[original].keys() & marginal[compressed].keys())
    changes = [int(marginal[compressed][i]) - int(marginal[original][i]) for i in paired]
    for condition in run.CONDITIONS:
        output[condition]["condition_only_session_rate"] = rate(list(marginal[condition].values()), len(check))
    output[compressed]["paired_session_rate_difference_from_original"] = {
        "n_sessions": len(paired), "difference": sum(changes) / len(changes) if changes else None}
    for signal in SIGNALS:
        a, b = (output[c]["signals"][signal]["upper_reference_value"] for c in run.CONDITIONS)
        output[compressed]["signals"][signal]["boundary_difference_from_original"] = (
            b - a if a is not None and b is not None else None)
    return output


def generate(root, rows):
    seal = run.read_json(root / "reference_version.json")
    hashes = {role: run.RANGE_LISTS[role][1] for role in run.ROLES}
    gate_version = seal.get("gate_version")
    if gate_version not in WAVE_VERSION_BY_GATE or seal.get("reservation_sha256") != hashes or seal.get("targets") != run.TARGETS:
        raise ValueError("Gate 봉인·예약 해시·정지 규칙 확인 필요")
    samples, tracks, waves, stops = {}, {}, {}, {}
    for role in run.ROLES:
        samples[role], tracks[role], waves[role], stops[role] = read_sessions(root, role, rows[role], gate_version)
    confidence = fit_sync_confidence(tracks["range_fit"], stops["range_fit"], SYNC_VERSION_BY_GATE[gate_version])
    for role in run.ROLES:
        stops[role]["sync_low_confidence"] = apply_sync_confidence(samples[role], tracks[role], confidence)
    wave_reference = apply_wave_reference(samples, waves, stops)
    version = {k: seal.get(k) for k in ("gate_version", "reservation_sha256", "runner_sha256", "preprocess_rule")}
    version.update(seed=SEED, replicates=REPLICATES, conditions=run.CONDITIONS, rules="range-v2.4",
                   waverep=wave_reference,
                   sync_confidence=confidence,
                   targets=run.TARGETS, window_sec=25, upper_percentile=BOUNDARY,
                   min_fit=MIN_FIT, min_check=MIN_CHECK, max_session_fpr=MAX_FPR,
                   signals=SIGNALS, stats_sha256=run.sha256_file(Path(__file__)))
    mapped = sum(s["waverep_mapping_counts"]["mapped"] for s in stops.values())
    unverified = sum(s["waverep_mapping_counts"]["unverified"] for s in stops.values())
    mapping_status = "대응 미검증(보류)"
    if mapped:
        mapping_status = "일부 대응 미검증(보류)" if unverified else "프레임 PTS 대응"
    complete = all(prefix_complete(stop) for stop in stops.values())
    report = dict(reference_version=version, stopping=stops, waverep_mapping=mapping_status,
                  analysis_prefix_complete=complete,
                  conditions=compute(samples["range_fit"], samples["range_check"], prefix_is_complete=complete))
    dest = root / "stats"
    run.write_json(dest / "stats.json", report)
    lines = ["# 25초 구간 기준 검증", "", f"Gate {version['gate_version']} · 시드 {SEED}",
             "", f"WaveRep 시간 대응 · {mapping_status}", ""]
    for role, stop in stops.items():
        lines.append(f"- {role} 예약 {stop['reserved']}, 처리 {stop['processed']}, 원본 통과 {stop['passed']}")
        if stop["excluded_after_stop_orders"]:
            warning = f"경고 · {role} 정지 이후 처리되어 제외한 순번 {stop['excluded_after_stop_orders']}"
            lines.append(f"- {warning}")
            print(warning, file=sys.stderr)
    for cond, result in report["conditions"].items():
        lines.extend(["", f"## {cond}", ""])
        for sig, row in result["signals"].items():
            lines.append(f"- {sig} 기준 측정 {row['n_fit']}, 검증 측정 {row['n_check']}, "
                         f"검증 짝비교 가능 {row['n_check_paired']}, 짝비교 후 전부 보류 "
                         f"{row['n_check_all_abstained']}세션 · {row['status']}")
        for k, title in (("mean_session_segment_rate", "세션별 구간 오탐 비율의 평균"),
                         ("any_rare_session_rate", "기존 조건별 측정 최소치 기준 세션 비율"),
                         ("diagnostic_session_rate", "진단용 합산 세션 오탐률"),
                         ("publication_session_rate", "공개 차단용 후보 합산 세션 오탐률")):
            r = result[k]
            if "signals" in r:
                title += " (포함 신호 " + (", ".join(r["signals"]) or "없음") + ")"
            interval = r["wilson95"]
            ci = f"{interval[0]:.1%}–{interval[1]:.1%}" if interval else "계산 불가"
            estimate = f"{r['estimate']:.1%}" if r["estimate"] is not None else "계산 불가"
            lines.append(f"- {title} {r['numerator']:g}/{r['denominator']} ({estimate}) · "
                         f"Wilson 95% {ci} · 결측 {r['missing']}")
    lines.extend(["", "구간 오탐 비율의 분자는 세션별 비율의 합이다. 이 지표의 Wilson 구간은",
                  "세션 수를 유효 표본 수로 대입한 근사치다. 한 구간 이상 드문 세션 비율은 이항 Wilson 구간이다."])
    (dest / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    generate(run.RANGE_DIR, {role: run.load_role(role) for role in run.ROLES})
