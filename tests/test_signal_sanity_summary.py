import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.signal_sanity_summary import summarize


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "signal_sanity_summary.py"


def plan_row(label, conditions):
    return {"label": label, "start": 1, "end": 6,
            "audio": {c: "/private/source.wav" for c in conditions}}


def result_row(label, tracks):
    return {"label": label, "start": 1, "end": 6, "reason": "diagnostic detail",
            "device": "cpu", "tracks": [
                {"track_index": index, "offsets": offsets, "reasons": {}}
                for index, offsets in enumerate(tracks)
            ]}


def test_signed_paired_response_and_raw_counts_use_separate_denominators():
    plan = [plan_row("A", ["original", "+80", "-320", "swap"]),
            plan_row("A", ["original", "+80"]),
            plan_row("B", ["original", "+80", "swap"])]
    a = result_row("A", [
        {"original": 1, "+80": -1, "-320": 9, "swap": -15},
        {"original": -2, "+80": -1, "-320": 15, "swap": 0},
        {"original": 15, "+80": 0, "-320": 8, "swap": None},
        {"original": None, "+80": -15, "-320": None, "swap": 15},
        {"original": 2, "+80": None, "-320": 2, "swap": None},
    ])
    s = summarize(plan, [a, a, result_row("B", [])])
    shift = s["shifts"]["+80"]
    assert shift["paired_tracks"] == 2
    assert shift["expected_delta_frames"] == -2
    assert shift["median_delta_frames"] == -0.5
    assert shift["delta_range_frames"] == [-2, 1]
    assert shift["median_error_frames"] == 1.5
    assert shift["mean_absolute_error_frames"] == 1.5
    assert shift["exact_tracks"] == 1
    assert shift["condition_counts"] == {
        "planned_segments": 2, "no_track_segments": 1, "missing_result_segments": 0,
        "failed_tracks": 1, "boundary_tracks": 1, "returned_tracks": 4,
    }
    assert s["shifts"]["-320"]["expected_delta_frames"] == 8
    assert s["shifts"]["-320"]["median_error_frames"] == -4
    assert s["shifts"]["-320"]["mean_absolute_error_frames"] == 4
    assert s["swap"]["condition_counts"]["boundary_tracks"] == 2
    assert s["swap"]["condition_counts"]["returned_tracks"] == 3
    assert s["swap"]["baseline_counts"]["boundary_tracks"] == 1
    assert s["swap"]["baseline_counts"]["returned_tracks"] == 4
    assert s["original"]["returned_tracks"] == 4


def test_original_only_and_missing_windows_are_visible_without_raw_labels_or_paths(tmp_path):
    plan = [plan_row("private-baseline", ["original"]), plan_row("unrun", ["original", "-480"])]
    results = [result_row("private-baseline", [{"original": 0}])]
    plan_path, results_path, output = [tmp_path / name for name in ["plan", "results", "summary"]]
    plan_path.write_text(json.dumps(plan))
    results_path.write_text(json.dumps(results))
    proc = subprocess.run([sys.executable, str(SCRIPT), "--plan", str(plan_path),
                           "--results", str(results_path), "--output", str(output)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    raw = output.read_text()
    assert all(secret not in raw for secret in ("private-baseline", "/private/", "diagnostic detail"))
    s = json.loads(raw)
    assert s["confidence_cutoff"] is None and s["low_confidence_rate"] is None
    assert s["original_only"]["planned_segments"] == 1
    assert s["original_only"]["returned_tracks"] == 1
    assert s["shifts"]["-480"]["condition_counts"]["missing_result_segments"] == 1
    assert s["shifts"]["-480"]["condition_counts"]["no_track_segments"] == 0
    assert len(s["shifts"]) == 8
    for key, shift in s["shifts"].items():
        assert shift["expected_delta_frames"] == -int(key) / 40
        assert shift["paired_tracks"] == shift["exact_tracks"] == 0
        for metric in ["median_delta_frames", "delta_range_frames", "median_error_frames",
                       "mean_absolute_error_frames"]:
            assert shift[metric] is None


def test_offsets_cannot_be_paired_across_windows_or_tracks():
    first = plan_row("A", ["original", "+160"])
    second = {**first, "start": 10, "end": 15}
    early = result_row("A", [{"original": 0, "+160": None}, {"original": None, "+160": -4}])
    late = {**result_row("A", [{"original": None, "+160": -4}]), "start": 10, "end": 15}
    response = summarize([first, second], [early, late])["shifts"]["+160"]
    assert response["paired_tracks"] == 0
    assert response["condition_counts"]["returned_tracks"] == 2
    assert response["baseline_counts"]["returned_tracks"] == 1


def test_inconsistent_offsets_for_same_track_stop_summary():
    with pytest.raises(ValueError):
        summarize([plan_row("A", ["original"])],
                  [result_row("A", [{"original": 0}]), result_row("A", [{"original": 2}])])
