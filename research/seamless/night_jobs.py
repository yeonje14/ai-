"""Serial research batch. The caller must hold the exclusive worker lock."""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SECONDS = 953.3
HEARTBEAT_SECONDS = 15
STORAGE_ERRORS = {errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES}


class EnvironmentFailure(RuntimeError):
    """The processor found an environment failure that may affect other jobs."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _fingerprint(manifest, job):
    # Paths may move. Bind the actual input hashes, treatment, timings and model settings.
    config = {k: v for k, v in job.items() if k not in {"source", "donor", "ready", "history"}}
    return hashlib.sha256(_canonical([manifest["schema_version"], manifest["settings"], config])).hexdigest()


def _validate_manifest(manifest):
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("settings"), dict):
        raise ValueError("invalid manifest schema")
    seen = set()
    for job in manifest["jobs"]:
        key = job.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", key):
            raise ValueError("invalid job id")
        if key in seen:
            raise ValueError("duplicate job id")
        seen.add(key)


def _read(path):
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, data):
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(_canonical(data) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _sync_dir(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _state(root):
    try:
        state = _read(root / "state.json")
    except FileNotFoundError:
        return {"jobs": {}}
    if not isinstance(state.get("jobs"), dict):
        raise ValueError("invalid batch state")
    return state


def _progress(root, state, stage, active=None):
    state.update(stage=stage, active=active, last_progress_at=_now())
    _write(root / "state.json", state)


def _inspect(folder, fingerprint, record):
    """Read a committed directory. A different job/configuration always stays intact."""
    if folder.is_symlink():
        return "excluded", {}
    if not folder.exists():
        return "missing", {}
    try:
        receipt_file = folder / "receipt.json"
        media = folder / "output.mp4"
        verification = folder / "verification.json"
        for path in (receipt_file, media, verification):
            if path.is_symlink():
                return "excluded", {}
        receipt = _read(receipt_file)
        if receipt["schema_version"] != 1:
            return "excluded", {}
        if receipt["fingerprint"] != fingerprint:
            return "excluded", receipt
        anchors = {record.get("receipt_sha256"), record.get("candidate_receipt_sha256")} - {None}
        if anchors and _digest(receipt_file) not in anchors:
            return "damaged", receipt
        elapsed = receipt.get("duration_seconds")
        if (receipt["job_id"] != folder.name or type(elapsed) not in (int, float)
                or not math.isfinite(elapsed) or elapsed < 0):
            return "damaged", receipt
        if (media.is_file() and media.stat().st_size > 0 and _digest(media) == receipt["output_sha256"]
                and verification.is_file() and _digest(verification) == receipt["verification_sha256"]
                and _read(verification).get("verified") is True):
            return "verified", receipt
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, ValueError, KeyError, TypeError):
        pass
    return "damaged", {}


def _validate_inputs(job):
    for role in ("source", "donor"):
        value = job.get(role)
        if not value or not Path(value).is_file():
            raise ValueError(f"{role}_missing")
        if _digest(Path(value)) != job.get(f"{role}_sha256"):
            raise ValueError(f"{role}_sha256_mismatch")


def _publish(root, job, work, fingerprint, kind, elapsed, anchor_candidate):
    media, report = work / "output.mp4", work / "verification.json"
    if media.is_symlink() or not media.is_file() or not media.stat().st_size:
        raise ValueError("missing output")
    if report.is_symlink():
        raise ValueError("verification failed")
    verified = _read(report)
    if verified.get("verified") is not True:
        raise ValueError("verification failed")
    stage = work / "publish"
    stage.mkdir()
    for path in (media, report):
        path.rename(stage / path.name)
        with (stage / path.name).open("rb") as stream:
            os.fsync(stream.fileno())
    output_digest = _digest(stage / media.name)
    if verified.get("output_sha256") != output_digest:
        raise ValueError("verified_output_hash_mismatch")
    receipt = dict(schema_version=1, job_id=job["id"], fingerprint=fingerprint,
                   source_sha256=job["source_sha256"], donor_sha256=job["donor_sha256"],
                   output_sha256=output_digest, verification_sha256=_digest(stage / report.name),
                   kind=kind, duration_seconds=elapsed, published_at=_now())
    _write(stage / "receipt.json", receipt)
    checksum = _digest(stage / "receipt.json")
    anchor_candidate(checksum)
    dest = root / "outputs" / job["id"]
    if dest.exists() or dest.is_symlink():
        # Only a previously inspected damaged bundle reaches this point. Retain it for inspection.
        archive = root / "quarantine"
        archive.mkdir(exist_ok=True)
        dest.rename(archive / f"{job['id']}-{uuid.uuid4().hex}")
        _sync_dir(archive)
    stage.rename(dest)
    _sync_dir(dest.parent)
    return checksum


@contextmanager
def _heartbeat(root, state, work):
    done = threading.Event()

    def beat():
        stage = state["stage"]
        progress_at = state["last_progress_at"]
        try:
            stage_file = work / "stage.json"
            value = _read(stage_file).get("stage")
            if isinstance(value, str) and len(value) <= 80:
                stage = value
                progress_at = datetime.fromtimestamp(stage_file.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
        except (FileNotFoundError, ValueError):
            pass
        _write(root / "heartbeat.json", dict(session=state["session"], active=state["active"],
                                             stage=stage, last_progress_at=progress_at, heartbeat_at=_now()))

    def tick():
        while not done.wait(HEARTBEAT_SECONDS):
            try:
                beat()
            except OSError:
                return

    beat()
    thread = threading.Thread(target=tick, name="batch-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def _run(root, manifest, processor, should_stop, preflight, state):
    work = root / "work"
    work.mkdir(parents=True, exist_ok=True)
    (root / "outputs").mkdir(exist_ok=True)
    for partial in work.glob("attempt-*"):
        if partial.is_dir() and not partial.is_symlink():
            shutil.rmtree(partial)
    state.update(session=uuid.uuid4().hex, manual_stop=False, last_error=None)
    _progress(root, state, "starting")
    queue = deque((job, 1) for job in manifest["jobs"] if job["ready"])
    env_failures = 0
    unresolved = set()
    while queue and not should_stop():
        job, attempt = queue.popleft()
        key = job["id"]
        record = state["jobs"].setdefault(key, {})
        fingerprint = _fingerprint(manifest, job)
        dest = root / "outputs" / key
        condition, receipt = _inspect(dest, fingerprint, record)
        if condition == "excluded" or (record.get("fingerprint", fingerprint) != fingerprint
                                       and record.get("ever_completed")):
            record.update(status="excluded", error="job/settings fingerprint mismatch")
            unresolved.add(key)
            state["last_error"] = record["error"]
            _progress(root, state, "excluded")
            continue
        _progress(root, state, "checking_inputs", key)
        try:
            _validate_inputs(job)
            if condition == "verified":
                record.update(status="completed", kind="reused", fingerprint=fingerprint, ever_completed=True,
                              duration_seconds=receipt["duration_seconds"], receipt_sha256=_digest(dest / "receipt.json"),
                              session=state["session"], candidate_receipt_sha256=None, error=None)
                _progress(root, state, "reused")
                continue
            try:
                preflight()
            except Exception as exc:
                state["last_error"] = f"preflight: {exc}"
                _progress(root, state, "environment_error")
                return 2
            kind = "regenerated" if job["history"] or condition == "damaged" or record.get("ever_completed") else "new"
            record.update(status="processing", kind=kind, fingerprint=fingerprint, session=state["session"],
                          candidate_receipt_sha256=None, error=None, attempts=record.get("attempts", 0) + 1)
            _progress(root, state, "processing", key)
            with tempfile.TemporaryDirectory(dir=work, prefix="attempt-") as directory:
                tmp = Path(directory)
                start = time.monotonic()
                with _heartbeat(root, state, tmp):
                    processor(job, tmp)
                _validate_inputs(job)
                elapsed = time.monotonic() - start
                def anchor_candidate(checksum):
                    record["candidate_receipt_sha256"] = checksum
                    _progress(root, state, "publishing", key)

                checksum = _publish(root, job, tmp, fingerprint, kind, elapsed, anchor_candidate)
            record.update(status="completed", ever_completed=True, receipt_sha256=checksum,
                          candidate_receipt_sha256=None, duration_seconds=elapsed)
            env_failures = 0
            unresolved.discard(key)
            _progress(root, state, "completed_job")
        except Exception as exc:
            record.update(status="failed", error=f"{type(exc).__name__}: {exc}", session=state["session"])
            state["last_error"] = record["error"]
            unresolved.add(key)
            storage_error = isinstance(exc, OSError) and exc.errno in STORAGE_ERRORS
            env_failures = env_failures + 1 if isinstance(exc, EnvironmentFailure) else 0
            if storage_error or env_failures >= 2:
                _progress(root, state, "environment_error")
                return 2
            _progress(root, state, "job_error")
            if attempt == 1:
                queue.append((job, 2))
    state["manual_stop"] = bool(should_stop())
    _progress(root, state, "stopped" if state["manual_stop"] else "finished")
    return 1 if unresolved else 0


def run_batch(root, manifest, processor, should_stop, preflight=lambda: None):
    """Return 0 for completion/clean stop, 1 for individual failures, 2 for an environment stop.

    preflight is checked before each generation. processor(job, tmpdir) must produce a
    verified output.mp4 and verification.json. It may update tmpdir/stage.json.
    """
    _validate_manifest(manifest)
    root = Path(root)
    state = _state(root)
    try:
        return _run(root, manifest, processor, should_stop, preflight, state)
    except OSError as exc:
        state["last_error"] = f"{type(exc).__name__}: {exc}"
        with suppress(OSError):
            _progress(root, state, "environment_error")
        return 2


def summarize(root, manifest):
    """Read-only snapshot. Only intact, hash-verified publications count as complete."""
    _validate_manifest(manifest)
    root = Path(root)
    state = _state(root)
    counts = dict.fromkeys(("completed", "reused", "new", "regenerated", "failed", "pending", "blocked", "excluded"), 0)
    durations = []
    for job in manifest["jobs"]:
        if not job["ready"]:
            counts["blocked"] += 1
            continue
        key = job["id"]
        record = state["jobs"].get(key, {})
        fingerprint = _fingerprint(manifest, job)
        condition, receipt = _inspect(root / "outputs" / key, fingerprint, record)
        if condition == "excluded" or (record.get("fingerprint", fingerprint) != fingerprint
                                       and record.get("ever_completed")):
            counts["excluded"] += 1
        elif record.get("status") == "failed":
            counts["failed"] += 1
        elif condition == "verified":
            counts["completed"] += 1
            kind = record.get("kind") if record.get("session") == state.get("session") else "reused"
            counts[kind if kind in {"new", "regenerated", "reused"} else "reused"] += 1
            if receipt.get("duration_seconds", 0) > 0:
                durations.append(receipt["duration_seconds"])
        else:
            counts["pending"] += 1
    active = state.get("active")
    stage = state.get("stage", "idle")
    heartbeat_at = None
    progress_at = state.get("last_progress_at")
    if active:
        try:
            pulse = _read(root / "heartbeat.json")
            if stage == "processing" and (pulse["session"], pulse["active"]) == (state["session"], active):
                stage, heartbeat_at = pulse["stage"], pulse["heartbeat_at"]
                progress_at = pulse.get("last_progress_at", progress_at)
        except (FileNotFoundError, ValueError, KeyError):
            pass
    mean = sum(durations) / len(durations) if durations else DEFAULT_SECONDS
    return dict(**counts, total=len(manifest["jobs"]), historical=sum(bool(j["history"]) for j in manifest["jobs"]),
                active=active, stage=stage, heartbeat_at=heartbeat_at, manual_stop=state.get("manual_stop", False),
                last_progress_at=progress_at, estimated_remaining_seconds=mean * counts["pending"],
                last_error=state.get("last_error"))
