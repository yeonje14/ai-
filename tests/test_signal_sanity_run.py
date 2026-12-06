import struct

import pytest

from scripts import signal_sanity_run as study


@pytest.mark.parametrize("ms", study.SHIFTS)
def test_delay_exact_samples_and_duration(tmp_path, ms):
    signal = bytearray(study.RATE * 2)
    struct.pack_into("<h", signal, study.RATE, 123)
    changed = study.shift_pcm(bytes(signal), ms)
    position = (study.RATE // 2 + ms * study.RATE // 1000) * 2
    assert struct.unpack_from("<h", changed, position)[0] == 123
    dest = tmp_path/"fixture.wav"
    study.save_wave(dest, changed)
    study.check_wave(dest, bytes(signal), study.RATE, ms)
    with pytest.raises(ValueError):
        study.check_wave(dest, bytes(signal), study.RATE, -ms)


def test_fixed_window_requires_full_gate_and_enough_frames():
    def cond(spans):
        return dict(eligible=spans, reason=None)
    inputs = [dict(label="A", source="test", audio={"original":"a", "+80":"b", "swap":"c"})]
    gate = [dict(label="A", conditions={"original":cond([[0, 2], [3, 8]]), "+80":cond([[3.5,7.2]]),
                                       "swap":cond([[4.5,8]])})]
    plans, counts = study.paired_plan(inputs, gate)
    assert [(p["start"], p["end"]) for p in plans] == [(4,7)]
    assert set(plans[0]["audio"]) == {"original","+80"}
    assert counts["A"]["short_original"] == 1
    assert counts["A"]["conditions"]["swap"]["partial_overlap"] == 1


def test_short_replacement_is_padded_once_and_verified(tmp_path):
    donor = struct.pack("<3h", 1245, -52, 850)
    path = tmp_path / "replacement.wav"
    study.save_wave(path, study.fit_length(donor, 10))
    study.check_wave(path, donor, samples=5, shift_ms=0)
    study.save_wave(path, donor + donor[:4])
    with pytest.raises(ValueError):
        study.check_wave(path, donor, samples=5, shift_ms=0)
