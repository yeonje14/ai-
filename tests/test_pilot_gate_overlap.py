from scripts.pilot_gate_overlap import summarize_gate_overlap


def test_disconnected_short_windows_stay_separate():
    result = summarize_gate_overlap([(0, 1.5), (2, 3.5)], [(0, 3.5)], [(1.5, 2)])
    same = result["real_same"]
    assert (same["count"], same["total_sec"], same["longest_sec"], same["length_candidates"]) == (2, 3, 1.5, 0)
    assert result["real_partner"]["count"] == result["all_three"]["count"] == 0


def test_cut_duration_matches_existing_25fps_rounding_and_strict_track_minimum():
    result = summarize_gate_overlap([(0, 2.01), (3, 5.03)], [(0, 8)], [(3.5, 5.03)])
    assert result["real_same"]["length_candidates"] == 1
    assert result["all_three"]["total_sec"] == 1.53
    assert result["all_three"]["length_candidates"] == 0


def test_touching_intervals_preserve_gate_cuts_and_continuous_duration():
    result = summarize_gate_overlap([(0, 1.5), (1.5, 3)], [(0, 3)], [])
    stats = result["real_same"]
    assert (stats["count"], stats["longest_sec"], stats["length_candidates"]) == (2, 3, 0)
    assert result["all_three"]["total_sec"] == 0


def test_two_positive_pairs_do_not_imply_a_three_way_window():
    result = summarize_gate_overlap([(0, 5)], [(0, 2.5)], [(2.5, 5)])
    assert result["real_same"]["length_candidates"] == 1
    assert result["real_partner"]["length_candidates"] == 1
    assert result["all_three"]["count"] == 0
