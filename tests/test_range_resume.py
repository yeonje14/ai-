"""실측 폴더 대신 빈 예약 또는 한 세션으로 측정 재개 진입점을 검사한다."""
import copy
import json

import pytest

from scripts import evidence_range_run as run
from training.features import extract


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def measured(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "RANGE_DIR", tmp_path)
    monkeypatch.setattr(run, "SEAMLESS", tmp_path)
    monkeypatch.setattr(run, "load_role", lambda role: [])
    args = ["analyze", "--gate-version", extract.GATE_VERSION]
    assert run.main(args) == 0
    return tmp_path, args


@pytest.mark.parametrize("field", ["reservation_sha256", "preprocess_rule", "recompress_profile", "runner_sha256", "targets", "statistics", "gate_version"])
@pytest.mark.parametrize("missing", [False, True])
def test_resume_rejects_changed_or_missing_fields_before_writes(measured, field, missing):
    root, args = measured
    path = root / "reference_version.json"
    seal = json.loads(path.read_text())
    if missing:
        del seal[field]
    else:
        seal[field] = "different"
    run.write_json(path, seal)
    (root / ".runner.lock").unlink()
    before = files(root)
    with pytest.raises(SystemExit, match=field):
        run.main(args)
    assert files(root) == before


def test_resume_without_measurement_seal(measured):
    root, args = measured
    (root / "reference_version.json").unlink()
    before = files(root)
    with pytest.raises(SystemExit, match="reference_version"):
        run.main(args)
    assert files(root) == before


def test_resume_cleans_only_completed_media(measured, monkeypatch):
    root, args = measured
    monkeypatch.setattr(run, "load_role", lambda role: [dict(order=i) for i in range(2)])
    done, pending = (run.session_dir(root, "range_fit", i) for i in range(2))
    run.write_json(done / "state.json", {"analyze": {"status": run.DONE, "session_passed": True}})
    run.write_json(done / "results/A.original.json", {"measurement": 1})
    for directory in (done, pending):
        for name in ("pre", "work"):
            (directory / name).mkdir(parents=True)
            (directory / name / "placeholder").write_bytes(b"x")
    assert run.main(args) == 3
    assert not (done / "work").exists() and not (done / "pre").exists()
    assert (pending / "work/placeholder").is_file() and (pending / "pre/placeholder").is_file()
    assert run.read_json(done / "results/A.original.json") == {"measurement": 1}


def test_downstream_cache_separates_gate_even_for_identical_segments():
    old = extract.default_settings()
    new = copy.deepcopy(old)
    new["gate"]["version"] = old["gate"]["version"] + "-changed"
    for axis in old:
        assert extract.cache_key("sha", axis, old, [[0, 1]]) != extract.cache_key("sha", axis, new, [[0, 1]])


def test_read_old_completed_range_without_mutating_or_reusing_it(tmp_path, monkeypatch, capsys):
    historic = tmp_path / "range_v2"
    current = tmp_path / "range_v3"
    assert run.RANGE_DIR.name == current.name
    monkeypatch.setattr(run, "RANGE_DIR", current)
    monkeypatch.setattr(run, "load_role", lambda role: [dict(order=0)])
    run.write_json(historic / "reference_version.json", {"gate_version": "gate-v2"})
    run.write_json(run.session_dir(historic, "range_check", 0) / "state.json",
                   {"analyze": {"status": run.DONE, "session_passed": True}})
    before = files(historic)
    assert run.main(["status", "--role", "range_check", "--reference-dir", str(historic)]) == 0
    assert json.loads(capsys.readouterr().out)["range_check"]["analyze"]["passed_sessions"] == 1
    assert files(historic) == before and not current.exists()
