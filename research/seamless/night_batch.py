"""승인된 로컬 파일럿의 터미널 제어. 시작 명령만 분리된 Worker를 만든다."""
import argparse
import errno
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from night_jobs import EnvironmentFailure, run_batch, summarize

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = Path.home() / "ai-" / "data/research/musetalk/night-batch"
BRISBANE = ZoneInfo("Australia/Brisbane")


def atomic_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def controller_state(root, phase, **extra):
    atomic_json(root / "controller.json", {
        "phase": phase, "updated": datetime.now(timezone.utc).isoformat(), **extra,
    })


def manifest_at(root):
    from night_inputs import verify_manifest_file
    manifest = verify_manifest_file(root / "manifest.json")
    jobs = manifest["jobs"]
    if manifest["schema_version"] != 1 or not jobs or len({j["id"] for j in jobs}) != len(jobs):
        raise ValueError("invalid_manifest")
    return manifest


def acquire_worker(root):
    fd = os.open(root / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def is_running(root):
    fd = acquire_worker(root)
    if fd is None:
        return True
    os.close(fd)
    return False


def start(root):
    manifest = manifest_at(root)
    fd = acquire_worker(root)
    if fd is None:
        print("이미 실행 중입니다. 기존 작업을 계속합니다.")
        return 0
    try:
        if not any(job["ready"] for job in manifest["jobs"]):
            print("준비된 입력이 없습니다.")
            return 1
        if not shutil.which("caffeinate"):
            print("유휴 잠자기를 방지할 caffeinate를 찾을 수 없습니다.")
            return 2
        (root / "stop.request").unlink(missing_ok=True)
        controller_state(root, "starting")
        # flock을 잡은 동일 open file description을 자식에게 넘긴다.
        # 부모가 종료돼도 자식이 갖고 있어 시작 명령 사이의 경쟁이 없다.
        child = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "_worker", "--root", str(root),
             "--lock-fd", str(fd)],
            pass_fds=(fd,), start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )
        print(f"시작 또는 재개했습니다. PID {child.pid}, 예약 {len(manifest['jobs'])}개")
    finally:
        os.close(fd)
    return 0


def stop(root):
    if not is_running(root):
        print("실행 중인 배치가 없습니다.")
        return 0
    (root / "stop.request").touch(mode=0o600)
    print("안전 중단을 요청했습니다. 현재 작업의 검증·저장을 마치고 멈춥니다.")
    return 0


def local_time(value):
    if not value:
        return "없음"
    return datetime.fromisoformat(value).astimezone(BRISBANE).strftime("%Y-%m-%d %H:%M:%S %Z")


def status(root):
    manifest = manifest_at(root)
    running = is_running(root)
    summary = summarize(root, manifest)
    info_path = root / "controller.json"
    info = json.loads(info_path.read_text()) if info_path.exists() else {}
    eta = summary.get("estimated_remaining_seconds")
    eta_text = "남은 작업 없음" if summary["completed"] == len(manifest["jobs"]) else "산출 보류"
    if eta is not None and eta > 0:
        eta_text = local_time((datetime.now(timezone.utc) + timedelta(seconds=eta)).isoformat())
        if not running:
            eta_text += " (지금 재개할 경우)"
    phase = ("중단 요청" if (root / "stop.request").exists() else "실행 중") if running else "정지"
    print(f"배치 {phase} · 검증·보관 완료 {summary['completed']}/{len(manifest['jobs'])}")
    print(f"재사용 {summary['reused']} · 신규 {summary['new']} · 재생성 {summary['regenerated']}")
    print(f"실패 {summary['failed']} · 대기 {summary['pending']} · 입력 부족 {summary['blocked']} "
          f"· 설정 불일치 등 제외 {summary['excluded']}")
    if running and summary.get("active"):
        print(f"현재 {summary['active']} · {summary.get('stage') or '처리 중'}")
    last = max(filter(None, [summary.get("last_progress_at"), info.get("updated")]), default=None)
    print(f"마지막 진행 {local_time(last)}")
    print(f"예상 종료 {eta_text} (Australia/Brisbane)")
    reason = info.get("error") or summary.get("last_error")
    if reason:
        print(f"최근 사유 {reason}")
    return 0


def process_job(job, temp, lock_fd):
    request = temp / "job.json"
    request.write_text(json.dumps(job), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(HERE / "night_media.py"), str(request), str(temp)],
        cwd=temp, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, pass_fds=(lock_fd,),
        env=dict(os.environ, TRINITY_BATCH_LOCK_FD=str(lock_fd)),
    )
    if result.returncode in (20, 126, 127):
        raise EnvironmentFailure("media_environment_error")
    if result.returncode == 21:
        raise OSError(errno.ENOSPC, "disk_full")
    if result.returncode:
        # 검증기가 허용한 짧은 사유 코드 외에는 파일명과 미디어 세부정보를 기록하지 않는다.
        reason = "media_failed"
        report = temp / "failure.json"
        if report.is_file():
            value = json.loads(report.read_text()).get("reason")
            if isinstance(value, str) and value.isascii() and value.replace("_", "").isalnum() and len(value) <= 64:
                reason = value
        raise ValueError(reason)


def worker(root, fd):
    # 수동으로 실행한 내부 명령이 락 없이 측정하지 않도록 확인한다.
    if fd is None or not os.path.samestat(os.fstat(fd), os.stat(root / "worker.lock")):
        raise ValueError("invalid_worker_lock")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    stop_path = root / "stop.request"
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop_path.touch(mode=0o600))
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", MPLBACKEND="Agg")
    awake = None
    try:
        from night_inputs import verify_runtime
        manifest = manifest_at(root)
        os.environ["TRINITY_ASSETS"] = manifest["settings"].get("assets_root", str(Path.home() / "ai-"))
        awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
        controller_state(root, "running")
        def preflight():
            if awake.poll() is not None:
                raise EnvironmentFailure("sleep_assertion_lost")
            if shutil.disk_usage(root).free < 3 * 1024**3:
                raise OSError(errno.ENOSPC, "disk_reserve_3_gib")
            verify_runtime(manifest)
        result = run_batch(root, manifest, lambda job, tmp: process_job(job, tmp, fd),
                           stop_path.exists, preflight=preflight)
        controller_state(root, "stopped" if stop_path.exists() else "finished", code=result)
        return result
    except Exception as exc:
        controller_state(root, "error", error=type(exc).__name__)
        return 2
    finally:
        if awake is not None:
            awake.terminate()
            awake.wait()
        os.close(fd)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("start", "status", "stop", "_worker"))
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    os.umask(0o077)
    root = args.root.resolve()
    if not root.is_dir() or (args.command != "stop" and not (root / "manifest.json").is_file()):
        print("준비된 manifest.json을 찾을 수 없습니다.", file=sys.stderr)
        return 2
    if args.command == "_worker":
        return worker(root, args.lock_fd)
    # 시작과 중단 요청의 순서를 직렬화한다. status는 Worker 락만 조회한다.
    if args.command == "status":
        return status(root)
    with (root / "control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return start(root) if args.command == "start" else stop(root)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as exc:
        print(f"배치 명세·상태를 확인할 수 없습니다 ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(2)
