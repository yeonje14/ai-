import numpy as np
import pytest

from scripts import evidence_range_stats as stats

run = stats.run
LEGACY_SYNC = "syncnet-python-0.2.3-ab819ba-frame-alignment-v2"


def sessions(numbers, duplicate=False):
    return [("V00" if i % 2 else "V01",
             {(cond, "syncnet"): {("A", 0, 1): x + j*100,
                                  **({("B", 1, 2): x + j*100} if duplicate else {})}
              for j, cond in enumerate(run.CONDITIONS)})
            for i, x in enumerate(numbers)]


def test_reference_and_bootstrap():
    vendors = ["a", "a", "b"]
    weights = stats.bootstrap_weights(vendors)
    assert stats.SEED == 20261127 and weights.shape == (2000, 3)
    assert np.array_equal(weights, stats.bootstrap_weights(vendors))
    assert np.all(weights[:, :2].sum(axis=1) == 2) and np.all(weights[:, 2] == 1)
    assert weights[:, 0].max() == 2
    ref = stats.Reference([1, 1, 2], weights)
    assert ref.compare(1)["percentile"] == pytest.approx(100/3)
    assert ref.threshold is None
    assert stats.BOUNDARY == 97.5
    assert stats.classify(11, 10, 97.5, 100) == "rare"
    assert stats.classify(10, 10, 98, 100) == "abstained"
    assert stats.classify(9.999, 10, 97.5, 100) == "abstained"
    assert stats.classify(9.999, 10, 97, 97.5) == "abstained"
    assert stats.classify(11, 10, 96, 99) == "abstained"
    assert stats.classify(9, 10, 94, 97.49) == "within_range"


def test_rates_and_conditions():
    fit = sessions(range(50))
    check = sessions([90]*2 + [10]*28) + [("V00", {})]
    report = stats.compute(fit, check)
    assert stats.compute(sessions(range(50), True), check) == report
    for j, cond in enumerate(run.CONDITIONS):
        result = report[cond]
        row = result["signals"]["syncnet"]
        assert row["upper_reference_value"] == 49 + 100*j
        assert row["status"] == "release_blocked"
        assert row["missing_check"] == 1
        assert result["signals"]["waverep"]["status"] == "not_published"
        for k in ("any_rare_session_rate", "mean_session_segment_rate"):
            r = result[k]
            assert (r["numerator"], r["denominator"], r["missing"]) == (2, 30, 1)
            assert r["wilson95"] == pytest.approx([0.018477, 0.213235], abs=1e-5)


@pytest.mark.parametrize("n,m", [(49, 30), (50, 29), (1, 30)])
def test_minimum(n, m):
    row = stats.compute(sessions(range(n)), sessions(range(m)))["original"]["signals"]["syncnet"]
    assert row["status"] == "not_published"


def test_paired_display_and_session_weight():
    check = sessions([0]*40)
    for condition in run.CONDITIONS:
        check[0][1][condition, "syncnet"][("B", 0, 1)] = 200
    check[1][1]["original", "syncnet"][("A", 0, 1)] = 200
    result = stats.compute(sessions(range(50)), check)["original"]
    assert result["mean_session_segment_rate"]["numerator"] == 0.5
    assert result["any_rare_session_rate"]["numerator"] == 1
    assert result["signals"]["syncnet"]["comparisons"][2]["display_status"] == "abstained"


def test_files_and_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "TARGETS", dict(range_fit=1, range_check=1))
    rows = {role: [dict(order=i, vendor="V00") for i in range(2)] for role in run.ROLES}
    run.write_json(tmp_path / "reference_version.json", dict(gate_version="gate-v2",
                   targets=run.TARGETS, reservation_sha256={k: v[1] for k, v in run.RANGE_LISTS.items()}))
    for role in run.ROLES:
        for i in range(2):
            directory = run.session_dir(tmp_path, role, i)
            run.write_json(directory / "state.json", dict(analyze=dict(status="done", session_passed=True,
                           people={"A": {"status": "measured"}})))
            segment = dict(start_sec=1, end_sec=2)
            result = dict(gate=dict(eligible_segments=[segment]), axes={"alignment": dict(
                model_version=LEGACY_SYNC, device_used="cpu")}, axis_raw=dict(
                syncnet=dict(status="completed", device_used="cpu", offset_fps=25, segments=[dict(**segment, status="completed",
                             tracks=[dict(offset_frames=-3, lse_c=2+i), dict(offset_frames=1, lse_c=2+i)])]),
                waverep=dict(frames=[dict(index=30, logit=5)], sampling=dict(sample_fps=1))))
            run.write_json(directory / "results/A.original.json", result)
    report = stats.generate(tmp_path, rows)
    assert report["reference_version"]["sync_confidence"]["successful_tracks"] == 2
    assert report["conditions"]["original"]["signals"]["syncnet"]["session_maxima"] == [0.08]
    assert report["conditions"][run.RECOMPRESS_PROFILE]["signals"]["syncnet"]["missing_fit"] == 1
    assert report["stopping"]["range_fit"]["excluded_after_stop_orders"] == [1]
    assert report["waverep_mapping"] == "대응 미검증(보류)"
    assert run.read_json(tmp_path / "stats/stats.json")["reference_version"]["seed"] == 20261127
    assert "경고" in (tmp_path / "stats/summary.md").read_text()


def test_union_across_signals_and_exact_five_percent():
    fit = sessions(range(50))
    check = sessions([90] + [0]*39)
    for _, values in fit + check:
        for condition in run.CONDITIONS:
            values[condition, "waverep"] = dict(values[condition, "syncnet"])
    for condition in run.CONDITIONS:
        check[1][1][condition, "waverep"][("A", 0, 1)] = 300
    result = stats.compute(fit, check)["original"]
    assert result["any_rare_session_rate"]["estimate"] == 0.05
    assert result["signals"]["syncnet"]["status"] == "published"
    assert result["signals"]["waverep"]["status"] == "published"


def test_corrupt_prefix_excludes_results_beyond_gap(tmp_path):
    rows = [dict(order=i, vendor="V01") for i in range(3)]
    for i in (0, 2):
        directory = run.session_dir(tmp_path, "range_fit", i)
        run.write_json(directory / "state.json", {"analyze": {"status": run.SKIPPED}})
    samples, _, _, stop = stats.read_sessions(tmp_path, "range_fit", rows, "gate-v2")
    assert len(samples) == 1 and stop["passed"] == 0
    assert stop["excluded_after_stop_orders"] == [2]


def test_order_statistic_and_missing_fit():
    fit = sessions(range(100)) + [("V00", {})]
    report = stats.compute(fit, sessions(range(30)))["original"]["signals"]["syncnet"]
    assert report["n_fit"] == 100 and report["missing_fit"] == 1
    assert report["upper_reference_value"] == 98
    assert stats.classify(98.01, 98, 97.49, 97.499) == "within_range"

def test_wave_frame_times_and_legacy():
    gate = {"eligible_segments": [{"start_sec": 1, "end_sec": 2}, {"start_sec": 2, "end_sec": 3}]}
    wave = dict(status="completed", frames=[dict(index=i, clip_pts_sec=t, logit=x)
                for i, t, x in [(30, 1, -4), (53, 1.8, 2), (60, 2, 8), (90, 3, 99)]])
    result = {"gate": gate, "axis_raw": {"waverep": wave}}
    assert stats.wave_measurements(result, stats.gate_bounds(result)) == {(1, 2): -1, (2, 3): 8}
    del wave["frames"][0]["clip_pts_sec"]
    assert stats.wave_measurements(result, stats.gate_bounds(result)) == {}


def test_wave_summary_uses_selected_frame_pts_for_statistics():
    from scripts import seamless_first_pair as pair

    raw = dict(status="completed", video={"frame_count": 4, "first_frame_pts_sec": 3},
               model={"device_used": "mps"}, frames=[dict(index=2, time_sec=0.21, logit=-1.25)])
    summary = pair._summ_waverep(raw)
    assert summary["device_used"] == "mps"
    assert summary["first_frame_pts_sec"] == 3
    assert summary["frames"] == [dict(index=2, clip_pts_sec=0.21, logit=-1.25)]


def synthetic_result(tracks, *, device="cpu", model=LEGACY_SYNC):
    bounds = dict(start_sec=1, end_sec=3)
    def segment(start, end, status, pairs):
        return dict(start_sec=start, end_sec=end, status=status,
                    tracks=[dict(offset_frames=x, lse_c=c) for x, c in pairs])
    return dict(gate=dict(eligible_segments=[bounds, dict(start_sec=3, end_sec=5)]),
                axes=dict(alignment=dict(model_version=model, device_used=device),
                          signal=dict(model_version="waverep-dinov2-G4", device_used="cpu", status="completed")),
                axis_raw=dict(syncnet=dict(status="partial", offset_fps=25, device_used=device,
                    segments=[segment(1, 3, "completed", tracks),
                              segment(3, 5, "error", [(7, -100)]),
                              segment(6, 8, "completed", [(8, -100)])]),
                    waverep=dict(status="completed", device_used="cpu", frames=[dict(clip_pts_sec=1, logit=4)])))


def synthetic_report(tmp_path, fit_people, other, gate_version="gate-v2"):
    rows = {role: [dict(order=0, vendor="V00")] for role in run.ROLES}
    run.write_json(tmp_path / "reference_version.json", dict(gate_version=gate_version,
                   targets=run.TARGETS, reservation_sha256={k: v[1] for k, v in run.RANGE_LISTS.items()}))
    for role in run.ROLES:
        directory = run.session_dir(tmp_path, role, 0)
        people = {who: dict(status="measured") for who in fit_people}
        run.write_json(directory / "state.json", dict(analyze=dict(status="done", session_passed=True, people=people)))
        for condition in run.CONDITIONS:
            for who, original in fit_people.items():
                result = original if (role, condition) == ("range_fit", "original") else other
                run.write_json(directory / "results" / f"{who}.{condition}.json", result)
    stats.generate(tmp_path, rows)
    return run.read_json(tmp_path / "stats/stats.json")


def test_fit_only_track_percentile_then_segment_median(tmp_path):
    # 두 사람의 fit 원본에서 [0, 40, 80]의 2.5백분위는 2다.
    first = synthetic_result([(14, 0), (-15, -100), (15, -100), (7, None)])
    first["axis_raw"]["syncnet"]["segments"][0]["tracks"].append({"offset_frames": 5})
    fit = {"A": first, "B": synthetic_result([(-2, 40), (6, 80)])}
    for extreme in (10000, 1000000):
        check = synthetic_result([(14, 1), (-4, 2), (8, extreme)])
        report = synthetic_report(tmp_path, fit, check)
        reference = report["reference_version"]["sync_confidence"]
        assert reference == dict(model_version=LEGACY_SYNC, device="cpu", source_role="range_fit",
                                 source_condition="original", percentile=2.5, interpolation="linear",
                                 successful_tracks=3, min_lse_c=2)
        assert report["conditions"]["original"]["signals"]["syncnet"]["session_maxima"] == [4/25]
        assert report["conditions"][run.RECOMPRESS_PROFILE]["signals"]["syncnet"]["session_maxima"] == [6/25]
        for condition in run.CONDITIONS:
            assert report["stopping"]["range_check"]["sync_low_confidence"][condition] == 2


@pytest.mark.parametrize("case", ["empty", "model", "device", "fps", "mixed", "below"])
def test_missing_sync_preserves_wave(tmp_path, case):
    original = synthetic_result([(2, 5)])
    other = synthetic_result([(3, 5)])
    fit = {"A": original}
    if case == "empty":
        original["axis_raw"]["syncnet"]["segments"][0]["tracks"] = []
    elif case == "model":
        other["axes"]["alignment"]["model_version"] = "different"
    elif case == "device":
        other = synthetic_result([(3, 5)], device="mps")
    elif case == "fps":
        other["axis_raw"]["syncnet"]["offset_fps"] = 30
    elif case == "mixed":
        fit["B"] = synthetic_result([(3, 6)], device="mps")
    else:
        other = synthetic_result([(3, 4)])
    report = synthetic_report(tmp_path, fit, other)
    reference = report["reference_version"]["sync_confidence"]
    assert reference["min_lse_c"] == (None if case in ("empty", "mixed") else 5)
    for condition in run.CONDITIONS:
        signals = report["conditions"][condition]["signals"]
        assert signals["syncnet"]["n_check"] == 0
        assert signals["waverep"]["n_check"] == signals["waverep"]["n_fit"] == 1


def test_incomplete_fit_with_valid_track_has_no_lower_bound():
    track = stats.SyncTrack(0, "original", ("A", 1, 3), "cpu", -14, 5)
    confidence = stats.fit_sync_confidence([track], dict(passed=1, target=2, processed=1, reserved=3), LEGACY_SYNC)
    assert confidence["successful_tracks"] == 1
    assert confidence["min_lse_c"] is None


def test_recorded_metadata_and_nonfinite_tracks():
    result = synthetic_result([(14, float("nan")), (-14, float("inf")), (-14, 3)])
    gate = stats.gate_bounds(result)
    assert list(stats.sync_tracks(result, gate, LEGACY_SYNC)) == [((1, 3), "cpu", -14, 3)]
    result["axes"]["alignment"]["device_used"] = "mps"
    assert list(stats.sync_tracks(result, gate, LEGACY_SYNC)) == []
    result["axes"]["alignment"].pop("model_version")
    result["axes"]["alignment"]["device_used"] = "cpu"
    assert list(stats.sync_tracks(result, gate, LEGACY_SYNC)) == []


@pytest.mark.parametrize("unpaired", ["waverep", "syncnet"])
@pytest.mark.parametrize("n_pairs", [0, 29])
def test_publication_requires_own_pairs(tmp_path, unpaired, n_pairs):
    rows = {}
    run.write_json(tmp_path / "reference_version.json", dict(gate_version="gate-v2",
                   targets=run.TARGETS, reservation_sha256={k: v[1] for k, v in run.RANGE_LISTS.items()}))
    for role, count in [("range_fit", 50), ("range_check", 30)]:
        rows[role] = [dict(order=i, vendor="V00") for i in range(count)]
        for i in range(count):
            directory = run.session_dir(tmp_path, role, i)
            run.write_json(directory / "state.json", dict(analyze=dict(status="done", session_passed=True,
                           people={"A": {"status": "measured"}})))
            for cond in run.CONDITIONS:
                result = synthetic_result([(2, 5)])
                later = dict(start_sec=4, end_sec=6)
                result["gate"]["eligible_segments"] = [dict(start_sec=1, end_sec=3), later]
                if role == "range_check" and i < min(2, n_pairs):
                    if unpaired == "syncnet":
                        result["axis_raw"]["syncnet"]["segments"][0]["tracks"][0]["offset_frames"] = 9
                    else:
                        result["axis_raw"]["waverep"]["frames"][0]["logit"] = 9
                if cond != "original" and role == "range_check" and i >= n_pairs:
                    if unpaired == "syncnet":
                        result["axis_raw"]["syncnet"]["segments"][0].update(later)
                    else:
                        result["axis_raw"]["waverep"]["frames"][0]["clip_pts_sec"] = 4
                run.write_json(directory / "results" / f"A.{cond}.json", result)
    stats.generate(tmp_path, rows)
    report = run.read_json(tmp_path / "stats/stats.json")
    for cond in run.CONDITIONS:
        for signal, row in report["conditions"][cond]["signals"].items():
            assert (row["n_fit"], row["n_check"]) == (50, 30)
            if signal == unpaired:
                assert len(row["comparisons"]) == 30
                assert sum(c["display_status"] == "abstained" for c in row["comparisons"]) == 30 - n_pairs
                assert row["status"] == "not_published"
                assert row["n_check_paired"] == n_pairs
            else:
                assert row["status"] == "published"
                assert row["n_check_paired"] == 30
            assert row["n_check_all_abstained"] == 0

        diagnostic = report["conditions"][cond]["diagnostic_session_rate"]
        blocking = report["conditions"][cond]["publication_session_rate"]
        assert (diagnostic["numerator"], diagnostic["denominator"]) == (min(2, n_pairs), 30)
        assert (blocking["numerator"], blocking["denominator"]) == (0, 30)
        assert blocking["signals"] == [s for s in stats.SIGNALS if s != unpaired]
        assert blocking["wilson95"] == pytest.approx(stats.rate([False]*30, 30)["wilson95"])
        assert_saved_summary(tmp_path, cond, report["conditions"][cond])


@pytest.mark.parametrize("n", [0, 1, 29, 30])
def test_paired_session_minimum_includes_abstained(n):
    fit = sessions(range(50))
    check = sessions([0]*30, duplicate=True)
    for i, (_, values) in enumerate(check):
        # 측정은 30세션 모두 성공. 첫 n세션은 조건 간 판정이 달라 표시를 보류한다.
        compressed = values[run.RECOMPRESS_PROFILE, "syncnet"]
        values[run.RECOMPRESS_PROFILE, "syncnet"] = {
            (who, start + (10 if i >= n else 0), end + (10 if i >= n else 0)): 999
            for who, start, end in compressed}
    for cond in stats.compute(fit, check).values():
        blocking = cond["publication_session_rate"]
        assert blocking["estimate"] == (0 if n == 30 else None)
        assert blocking["denominator"] == (30 if n == 30 else 0)
        row = cond["signals"]["syncnet"]
        assert row["n_check"] == 30
        assert row["n_check_paired"] == row["n_check_all_abstained"] == n
        assert row["status"] == ("published" if n == 30 else "not_published")


@pytest.mark.parametrize("issue", ["model", "no_model", "device", "no_raw_device", "disagree", "mixed_fit"])
def test_incompatible_wave_keeps_sync(tmp_path, issue):
    fit = {"A": synthetic_result([(2, 5)])}
    other = synthetic_result([(2, 5)])
    axis = other["axes"]["signal"]
    raw = other["axis_raw"]["waverep"]
    if issue == "model":
        axis["model_version"] = "other"
    elif issue == "no_model":
        del axis["model_version"]
    elif issue == "no_raw_device":
        del raw["device_used"]
    elif issue == "disagree":
        axis["device_used"] = "mps"
    elif issue == "device":
        axis["device_used"] = raw["device_used"] = "mps"
    else:
        fit["B"] = synthetic_result([(2, 5)])
        fit["B"]["axes"]["signal"]["device_used"] = fit["B"]["axis_raw"]["waverep"]["device_used"] = "mps"
    report = synthetic_report(tmp_path, fit, other)
    for cond in report["conditions"].values():
        assert cond["signals"]["syncnet"]["n_check"] == 1
        assert cond["signals"]["waverep"]["n_check"] == 0


@pytest.mark.parametrize("second_event", [0, 1])
def test_candidates_share_one_union_rate(second_event):
    fit = sessions(range(50))
    check = sessions([0]*30, duplicate=True)
    for _, values in fit + check:
        for cond in run.CONDITIONS:
            values[cond, "waverep"] = values[cond, "syncnet"].copy()
    for sig, index in [("waverep", 0), ("syncnet", second_event)]:
        for cond in run.CONDITIONS:
            segments = check[index][1][cond, sig]
            segments.update(dict.fromkeys(segments, 999))
    for result in stats.compute(fit, check).values():
        rate = result["publication_session_rate"]
        assert (rate["numerator"], rate["denominator"]) == (1 + second_event, 30)
        assert {r["status"] for r in result["signals"].values()} == {
            "release_blocked" if second_event else "published"}


def test_only_subminimum_signal_in_extra_session():
    fit = sessions(range(50))
    check = sessions([0]*30)
    for _, values in fit:
        for cond in run.CONDITIONS:
            values[cond, "waverep"] = values[cond, "syncnet"].copy()
    extra = {(cond, "waverep"): {("A", 0, 1): 999} for cond in run.CONDITIONS}
    result = stats.compute(fit, check + [("V00", extra)])["original"]
    diag, block = result["diagnostic_session_rate"], result["publication_session_rate"]
    assert (diag["numerator"], diag["denominator"]) == (1, 31)
    assert (block["numerator"], block["denominator"]) == (0, 30)
    assert result["any_rare_session_rate"]["denominator"] == 30  # 기존 지표

@pytest.mark.parametrize("stamp", [None, "gate-v2", "gate-v3"])
def test_new_reference_reads_only_its_measured_gate(tmp_path, stamp):
    value = synthetic_result([(2, 5)])
    value["axes"]["signal"]["model_version"] = "waverep-dinov2-G4-pts-v1"
    value["axes"]["alignment"]["model_version"] = "syncnet-python-0.2.3-ab819ba-frame-alignment-v3"
    if stamp:
        value["measurement_gate_version"] = stamp
    report = synthetic_report(tmp_path, {"A": value}, value, gate_version="gate-v3")
    ref = report["reference_version"]
    assert ref["sync_confidence"]["min_lse_c"] == (5 if stamp == "gate-v3" else None)
    assert bool(ref["waverep"]) == (stamp == "gate-v3")
    for result in report["conditions"].values():
        assert all(row["status"] == "not_published" for row in result["signals"].values())


def test_unknown_reference_cannot_publish(tmp_path):
    value = synthetic_result([(2, 5)])
    with pytest.raises(ValueError, match="Gate"):
        synthetic_report(tmp_path, {"A": value}, value, gate_version="unknown")


def assert_saved_summary(root, condition, result):
    body = (root / "stats/summary.md").read_text().split(f"## {condition}\n")[1].split("\n## ")[0]
    for signal, row in result["signals"].items():
        assert (f"{signal} 기준 측정 {row['n_fit']}, 검증 측정 {row['n_check']}, "
                f"검증 짝비교 가능 {row['n_check_paired']}, 짝비교 후 전부 보류 "
                f"{row['n_check_all_abstained']}세션 · {row['status']}") in body
    for key, title in (("diagnostic_session_rate", "진단용 합산 세션 오탐률"),
                       ("publication_session_rate", "공개 차단용 후보 합산 세션 오탐률")):
        rate = result[key]
        n, d = int(rate["numerator"]), rate["denominator"]
        ci = rate["wilson95"]
        estimate, interval = "계산 불가", "계산 불가"
        if d:
            assert rate["estimate"] == n / d
            assert ci == pytest.approx(stats.rate([True] * n + [False] * (d - n), d)["wilson95"])
            estimate = f"{n/d:.1%}"
            interval = f"{ci[0]:.1%}–{ci[1]:.1%}"
        else:
            assert ci is None and rate["estimate"] is None
        signals = ", ".join(rate["signals"]) or "없음"
        assert (f"{title} (포함 신호 {signals}) {n}/{d} ({estimate}) · "
                f"Wilson 95% {interval} · 결측 {rate['missing']}") in body


@pytest.mark.parametrize("case,n_check,diagnostic,blocking,status", [
    ("same", 30, (1, 30), (1, 30), ("published", "published")),
    ("different", 30, (2, 30), (2, 30), ("release_blocked", "release_blocked")),
    ("different", 40, (2, 40), (2, 40), ("published", "published")),
    ("subminimum_only", 31, (1, 31), (0, 30), ("published", "not_published")),
    ("all_abstained", 30, (0, 30), (0, 30), ("published", "published")),
    ("no_candidate", 29, (0, 29), (0, 0), ("not_published", "not_published")),
])
def test_persisted_publication_union(tmp_path, case, n_check, diagnostic, blocking, status):
    rows = {}
    run.write_json(tmp_path / "reference_version.json", dict(gate_version="gate-v2",
                   targets=run.TARGETS, reservation_sha256={k: v[1] for k, v in run.RANGE_LISTS.items()}))
    for role, count in (("range_fit", 50), ("range_check", n_check)):
        rows[role] = [dict(order=i, vendor="V00") for i in range(count)]
        for i in range(count):
            directory = run.session_dir(tmp_path, role, i)
            run.write_json(directory / "state.json", dict(analyze=dict(status=run.DONE, session_passed=True,
                           people={"A": {"status": "measured"}})))
            for cond in run.CONDITIONS:
                result = synthetic_result([(2, 5)])
                if role == "range_check":
                    wave = result["axis_raw"]["waverep"]["frames"]
                    sync = result["axis_raw"]["syncnet"]["segments"]
                    if case in ("same", "different") and i == 0:
                        wave[0]["logit"] = 9
                    if ((case == "same" and i == 0) or (case == "different" and i == 1)
                            or (case == "all_abstained" and cond != "original")):
                        sync[0]["tracks"][0]["offset_frames"] = 9
                    if case == "subminimum_only":
                        if i == 30:
                            wave.clear()
                            sync[0]["tracks"][0]["offset_frames"] = 9
                        else:
                            sync.clear()
                run.write_json(directory / "results" / f"A.{cond}.json", result)
    stats.generate(tmp_path, rows)
    report = run.read_json(tmp_path / "stats/stats.json")
    for cond, result in report["conditions"].items():
        assert tuple(result["signals"][s]["status"] for s in stats.SIGNALS) == status
        for key, expected in (("diagnostic_session_rate", diagnostic), ("publication_session_rate", blocking)):
            assert (result[key]["numerator"], result[key]["denominator"]) == expected
        assert result["diagnostic_session_rate"]["signals"] == list(stats.SIGNALS)
        assert result["publication_session_rate"]["signals"] == [
            sig for sig, state in zip(stats.SIGNALS, status) if state != "not_published"]
        if case == "all_abstained":
            assert result["signals"]["syncnet"]["n_check_all_abstained"] == n_check
        assert_saved_summary(tmp_path, cond, result)

def test_current_gate_does_not_inherit_old_cut_confidence(tmp_path):
    from server.axes.alignment.report import MODEL_VERSION

    assert MODEL_VERSION == "syncnet-python-0.2.3-ab819ba-frame-alignment-v3"
    value = synthetic_result([(2, 5)], model=LEGACY_SYNC)
    value["measurement_gate_version"] = "gate-v3"
    value["axes"]["signal"]["model_version"] = "waverep-dinov2-G4-pts-v1"
    ref = synthetic_report(tmp_path, {"A": value}, value, gate_version="gate-v3")["reference_version"]
    assert ref["sync_confidence"]["min_lse_c"] is None
    assert ref["sync_confidence"]["successful_tracks"] == 0
    assert ref["waverep"]["device"] == "cpu"
