import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from research.seamless import night_jobs as batch


def manifest_for(tmp_path, count=3):
    jobs = []
    for i in range(count):
        source = tmp_path / f"source-{i}"
        source.write_bytes(f"source {i}".encode())
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        jobs.append(dict(id=f"job{i}", history=i == 0, ready=True, source=str(source),
                         source_sha256=digest, donor=str(source), donor_sha256=digest))
    return dict(schema_version=1, settings={"seed": 42}, jobs=jobs)


def render(job, tmp):
    (tmp / "output.mp4").write_bytes(f"fake-media-{job['id']}".encode())
    digest = hashlib.sha256((tmp / "output.mp4").read_bytes()).hexdigest()
    (tmp / "verification.json").write_text(json.dumps({"verified": True, "output_sha256": digest}))
    (tmp / "temporary-face-data").write_bytes(b"intermediate")


def run(root, manifest, fn=render, stop=lambda: False, preflight=lambda: None):
    return batch.run_batch(root, manifest, fn, stop, preflight)


def test_verified_only_publication_reuse_repair_and_exclusion(tmp_path):
    manifest = manifest_for(tmp_path)
    root = tmp_path / "run"
    manifest["jobs"][2]["ready"] = False
    assert batch.summarize(root, manifest)["estimated_remaining_seconds"] == pytest.approx(1906.6)
    assert not root.exists()
    assert run(root, manifest) == 0
    status = batch.summarize(root, manifest)
    assert [status[k] for k in ["completed", "new", "regenerated", "blocked"]] == [2, 1, 1, 1]
    published = root / "outputs/job0"
    assert {p.name for p in published.iterdir()} == {"output.mp4", "verification.json", "receipt.json"}
    inode = (published / "output.mp4").stat().st_ino
    assert run(root, manifest, lambda *_: pytest.fail("reused work rerendered")) == 0
    assert batch.summarize(root, manifest)["reused"] == 2
    assert (published / "output.mp4").stat().st_ino == inode
    (published / "output.mp4").write_bytes(b"corrupt")
    assert batch.summarize(root, manifest)["completed"] == 1
    assert run(root, manifest) == 0
    assert batch.summarize(root, manifest)["regenerated"] == 1
    manifest["settings"]["seed"] = 2
    assert run(root, manifest, lambda *_: pytest.fail("incompatible published run")) == 1
    status = batch.summarize(root, manifest)
    assert status["excluded"] == 2 and status["completed"] == 0
    assert (published / "output.mp4").read_bytes() == b"fake-media-job0"


def test_bounded_retry_continues_job_failures_and_revalidates_actual_inputs(tmp_path):
    manifest = manifest_for(tmp_path)
    root = tmp_path / "run"
    Path(manifest["jobs"][2]["donor"]).write_bytes(b"changed")
    calls = []
    def process(job, tmp):
        calls.append(job["id"])
        render(job, tmp)
        if job["id"] == "job0":
            (tmp / "verification.json").write_text('{"verified":false}')
    assert run(root, manifest, process) == 1
    status = batch.summarize(root, manifest)
    assert calls.count("job0") == 2 and calls.count("job1") == 1 and "job2" not in calls
    assert status["failed"] == 2 and status["completed"] == 1
    assert not (root / "outputs/job0").exists()
    assert not any((root / "work").iterdir())


def test_graceful_stop_preflight_called_between_jobs_and_typed_failures(tmp_path):
    root = tmp_path / "run"
    manifest = manifest_for(tmp_path)
    finished = []
    def process(job, tmp):
        render(job, tmp)
        finished.append(job["id"])
    assert run(root, manifest, process, lambda: bool(finished)) == 0
    status = batch.summarize(root, manifest)
    assert status["manual_stop"] and status["completed"] == 1 and status["pending"] == 2
    def preflight():
        if len(finished) == 2:
            raise OSError(errno.ENOSPC, "disk")
    assert run(root, manifest, process, preflight=preflight) == 2
    assert len(finished) == 2 and batch.summarize(root, manifest)["pending"] == 1
    env_calls = []
    def fail(job, tmp):
        env_calls.append(job["id"])
        raise batch.EnvironmentFailure("bad model runtime")
    assert run(root, manifest, fail) == 2
    assert len(env_calls) == 2
    assert batch.summarize(root, manifest)["last_error"]


@pytest.mark.parametrize("crash_after_publish", [False, True])
def test_process_death_recovery(tmp_path, crash_after_publish):
    manifest = manifest_for(tmp_path, 1)
    root = tmp_path / "run"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    script = """
import os, sys, json, hashlib
from pathlib import Path
from research.seamless.night_jobs import run_batch
root, manifest = map(Path, sys.argv[1:3])
after_publish = sys.argv[3] == 'True'
original = os.rename
def rename(src, dst, *args, **kwargs):
    result = original(src, dst, *args, **kwargs)
    if Path(dst) == root / 'outputs/job0':
        os._exit(43)
    return result
os.rename = rename
def fake(job, tmp):
    (tmp / 'output.mp4').write_bytes(b'output')
    (tmp / 'verification.json').write_text(json.dumps({"verified": True, "output_sha256": hashlib.sha256(b"output").hexdigest()}))
    if not after_publish:
        os._exit(43)
run_batch(root, json.loads(manifest.read_text()), fake, lambda: False)
"""
    repo = Path(__file__).resolve().parents[1]
    proc = subprocess.run([sys.executable, "-c", script, str(root), str(manifest_path),
                           str(crash_after_publish)], cwd=repo)
    assert proc.returncode == 43
    calls = []
    def process(job, tmp):
        calls.append(job["id"])
        render(job, tmp)
    assert run(root, manifest, process) == 0
    assert len(calls) == (0 if crash_after_publish else 1)
    assert batch.summarize(root, manifest)["completed"] == 1
    assert not any((root / "work").iterdir())


def test_untrusted_job_ids_and_duplicate_ids_fail_before_touching_root(tmp_path):
    manifest = manifest_for(tmp_path)
    root = tmp_path / "run"
    for bad in ["../../bad", ".", "job1"]:
        manifest["jobs"][0]["id"] = bad
        with pytest.raises(ValueError):
            run(root, manifest)
    assert not root.exists()


def test_damaged_receipt_never_becomes_reusable_during_recovery(tmp_path):
    manifest = manifest_for(tmp_path, 1)
    root = tmp_path / "run"
    assert run(root, manifest) == 0
    receipt = root / "outputs/job0/receipt.json"
    wrong = json.loads(receipt.read_text())
    wrong["duration_seconds"] = 999999
    receipt.write_text(json.dumps(wrong))
    assert batch.summarize(root, manifest)["completed"] == 0
    def interrupted(job, tmp):
        assert batch.summarize(root, manifest)["completed"] == 0
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        run(root, manifest, interrupted)
    assert batch.summarize(root, manifest)["completed"] == 0
    assert run(root, manifest) == 0
    assert batch.summarize(root, manifest)["regenerated"] == 1


def test_published_jobs_observe_input_hashes_even_when_reusing(tmp_path):
    manifest = manifest_for(tmp_path, 1)
    root = tmp_path / "run"
    assert run(root, manifest) == 0
    source = Path(manifest["jobs"][0]["source"])
    original = source.read_bytes()
    source.write_bytes(b"unexpected input")
    assert run(root, manifest, lambda *_: pytest.fail("changed source used")) == 1
    assert batch.summarize(root, manifest)["failed"] == 1
    source.write_bytes(original)
    assert run(root, manifest, lambda *_: pytest.fail("valid publication regenerated")) == 0
    assert batch.summarize(root, manifest)["reused"] == 1


def test_status_heartbeat_reports_timestamp_of_actual_processor_progress(tmp_path, monkeypatch):
    import time
    manifest = manifest_for(tmp_path, 1)
    root = tmp_path / "run"
    monkeypatch.setattr(batch, "HEARTBEAT_SECONDS", 0.02, raising=False)
    def process(job, tmp):
        started = batch.summarize(root, manifest)["last_progress_at"]
        time.sleep(1)
        (tmp / "stage.json").write_text('{"stage":"frame 3 of 10"}')
        until = time.monotonic() + 0.5
        while time.monotonic() < until:
            report = batch.summarize(root, manifest)
            if report["stage"] == "frame 3 of 10" and report["last_progress_at"] > started:
                break
            time.sleep(0.01)
        else:
            pytest.fail("live stage and its progress timestamp were not visible")
        render(job, tmp)
    assert run(root, manifest, process) == 0


def test_changed_bytes_between_validation_and_publication_are_rejected(tmp_path):
    manifest = manifest_for(tmp_path, 1)
    root = tmp_path / "run"

    def damaged(job, work):
        render(job, work)
        digest = hashlib.sha256((work / "output.mp4").read_bytes()).hexdigest()
        (work / "verification.json").write_text(json.dumps({"verified": True, "output_sha256": digest}))
        (work / "output.mp4").write_bytes(b"damaged after verification")

    assert run(root, manifest, damaged) == 1
    assert batch.summarize(root, manifest)["completed"] == 0
    assert not (root / "outputs/job0").exists()
