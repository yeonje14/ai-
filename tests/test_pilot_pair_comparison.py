import json

import pytest

from scripts.pilot_pair_comparison import common_intervals, compare_window, main, paired_logits, paired_track


def test_common_intervals_keep_contributing_windows_and_half_open_edges():
    assert common_intervals([(0, 1), (2, 5)], [(1, 2), (2, 3), (4, 6)]) == [
        (1, 1, 2, 3), (1, 2, 4, 5)
    ]


def test_logits_use_identical_pts_and_keep_unpaired_counts():
    left = [{"time_sec": t, "logit": x} for t, x in [(1, -1), (1.5, 5), (2, 9)]]
    right = [{"time_sec": t, "logit": x} for t, x in [(1.1, 3), (1.5, 7), (2, 12)]]
    assert paired_logits(left, right, 1, 2) == (2, 2, 1, 5, 7)
    assert paired_logits(left, right, 2.1, 3) == (0, 0, 0, None, None)


def test_tracks_need_one_face_with_overlapping_frames_and_boxes():
    crop = {"first": 3, "boxes": [[0, 0, 10, 10], [1, 1, 11, 11]]}
    other = {"first": 4, "boxes": [[1, 1, 11, 11]]}
    assert paired_track([crop], [other])
    assert not paired_track([crop, crop], [other])
    assert not paired_track([crop], [dict(other, first=8)])
    assert not paired_track([crop], [dict(other, boxes=[[20, 20, 30, 30]])])


def test_measurement_pairs_keep_wave_when_sync_hits_boundary():
    crop = {"first": 0, "boxes": [[0, 0, 10, 10]]}
    a = {"start_sec": 0, "end_sec": 1, "frames": [{"time_sec": 0.1, "logit": 2}],
         "bounds": [crop], "tracks": [{"offset_frames": 1, "lse_c": 0.1}]}
    b = dict(a, tracks=[{"offset_frames": 15, "lse_c": 3}])
    assert compare_window(a, b, 0, 1)["median_variant"] == 2
    assert compare_window(a, b, 0, 1)["sync_pair"] is None
    assert compare_window(a, a, 0, 1)["sync_pair"] == [a["tracks"][0]] * 2
    with pytest.raises(ValueError):
        compare_window(a, dict(b, end_sec=2), 0, 1)


def test_numeric_report_cli_preserves_empty_measurements(tmp_path, capsys):
    measurement = {"start_sec": 1, "end_sec": 2, "frames": [], "tracks": None, "bounds": []}
    row = {"start_sec": 1, "end_sec": 2, "real": measurement, "variant": measurement}
    source = tmp_path / "measurement.json"
    source.write_text(json.dumps([row]))
    main([str(source)])
    [report] = json.loads(capsys.readouterr().out)
    assert report["frames_paired"] == 0
    assert report["median_real"] is None
    assert report["sync_pair"] is None
