import pytest

from research.seamless import night_inputs as ni


def test_own_and_partner_are_symmetric():
    people = {}
    for letter, own, face in [('A', 5.0, 40.0), ('B', 9.0, 80.0)]:
        people[letter] = dict(source=letter + '.mp4', source_sha256='v', donor=letter + '.wav',
                              donor_sha256='w', same=own, face=face, expected={}, lineage={})
    jobs = ni.pair_jobs(0, people, {'same': 's', 'partner': 'p'})
    assert [j['id'] for j in jobs] == ['p00-A-same', 'p00-A-partner', 'p00-B-same', 'p00-B-partner']
    assert [j['donor_start'] for j in jobs] == [5, 80, 9, 40]
    assert [j['source_start'] for j in jobs] == [40, 40, 80, 80]
    assert [j['history'] for j in jobs] == [True, True, False, False]
    assert [j['history_output_sha256'] for j in jobs] == ['s', 'p', None, None]
    people['A']['same_speech'] = 0
    silent = ni.pair_jobs(0, people, {})[0]
    assert not silent['ready'] and silent['donor_start'] == 5 and silent['donor_vad_seconds'] == 0
    people['A']['same'] = None
    assert [j['ready'] for j in ni.pair_jobs(0, people, {})] == [False, True, True, True]


def test_missing_people_preserve_denominator():
    jobs = [job for i in range(10) for job in ni.pair_jobs(i, {}, {})]
    assert len({j['id'] for j in jobs}) == 40
    assert not any(j['ready'] for j in jobs)
    assert sum(j['history'] for j in jobs) == 2
    assert all(j['reason'] for j in jobs)


def test_seal_preserves_first_complete_snapshot(tmp_path):
    dest = tmp_path / 'manifest.json'
    ni.seal(dest, {'jobs': [1]})
    ni.seal(dest, {'jobs': [1]})
    with pytest.raises(ValueError, match='manifest_mismatch'):
        ni.seal(dest, {'jobs': [2]})
    assert ni.verify_manifest_file(dest) == {'jobs': [1]}
    dest.write_text('{"jobs": [3]}')
    with pytest.raises(ValueError, match='manifest_checksum_mismatch'):
        ni.verify_manifest_file(dest)


def test_untrusted_path_cannot_select_unreserved_media(tmp_path):
    approved = tmp_path / 'pilot' / 'ok.wav'
    approved.parent.mkdir()
    approved.write_bytes(b'test data')
    other = tmp_path / 'other'
    with pytest.raises(ValueError):
        ni.checked_path(tmp_path, approved, str(other))
    approved.unlink()
    approved.symlink_to(other)
    with pytest.raises(ValueError):
        ni.checked_path(tmp_path, approved, str(approved))
