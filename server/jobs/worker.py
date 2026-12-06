"""단일 Worker 프로세스. 추론은 여기서만 한다(FastAPI 핸들러에서 하지 않는다).

실행: python -m server.jobs.worker          # 계속 대기하며 처리
      python -m server.jobs.worker --drain  # 대기열이 빌 때까지만 처리하고 종료

로그에는 analysis_id와 단계명만 남긴다. URL, 인증값, 영상 내용은 남기지 않는다.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import shutil
import signal
import socket
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

from server import fusion
from server.axes import AxisContext, alignment, physics, signal as signal_axis
from server.axes.device import clean_device
from server.config import Settings
from server.gate import report as gate_report
from server.gate.runner import GATE_ERROR, GATE_TIMEOUT, run_gate_process
from server.gate.types import MEDIA_UNREADABLE, GateResult
from server.ingest import speech_window
from server.ingest.media_resolver import AuthorizedMediaRegistry
from server.ingest.youtube_url import is_valid_video_id
from server.jobs.device_state import THERMAL_NAMES, thermal_state
from server.jobs.queue import LEASE_CANCEL, LEASE_LOST, Job, JobQueue
from server.jobs.runtime import remove_job_dir, worker_lock
from server.schemas import AnalysisResult, dump

log = logging.getLogger("trinity.worker")

ACCESS_NOT_AUTHORIZED = "access_not_authorized"
VIDEO_ACCESS_UNAVAILABLE = "video_access_unavailable"
GATE_BYPASSED = "gate_bypassed"

_UNAVAILABLE_EXPLANATIONS = {
    ACCESS_NOT_AUTHORIZED: "분석이 허가된 미디어로 등록되지 않은 영상이라 분석하지 않았습니다.",
    VIDEO_ACCESS_UNAVAILABLE: "허가된 영상이지만 분석할 미디어 파일에 접근할 수 없어 분석하지 않았습니다.",
    "download_blocked": "YouTube가 영상 받기를 막아서 분석하지 못했습니다.",
    "video_removed": "삭제된 영상이라 찾을 수 없습니다.",
    "video_private": "비공개 영상이라 분석할 수 없습니다.",
    "age_restricted": "나이 제한이 있는 영상은 로그인 없이 받을 수 없어 분석하지 못했습니다.",
    "video_too_long": "영상이 길어서 분석하지 않았습니다. 30분 이하 영상만 분석합니다.",
    "live_not_supported": "실시간 방송은 분석하지 않습니다. 방송이 끝난 뒤 다시 보내 주세요.",
    "download_network_error": "인터넷 문제로 영상을 받지 못했습니다. 잠시 뒤 다시 시도해 주세요.",
    "no_suitable_format": "분석할 수 있는 소리 포함 영상을 찾지 못했습니다.",
    "download_failed": "영상을 받는 중 문제가 생겨 분석하지 못했습니다.",
}

# (진행 단계명, 결과의 축 이름, 축 실행 함수 모듈)
AXES = (
    ("waverep", "signal", signal_axis),
    ("motionphys", "physics", physics),
    ("syncnet", "alignment", alignment),
)


class _LeaseLost(Exception):
    pass


class _Cancelled(Exception):
    pass


class _Timeout(Exception):
    pass


class _StopWorker(Exception):
    pass


_T = TypeVar("_T")


def _sqlite_contention(exc: sqlite3.Error) -> bool:
    # 확장 오류 코드의 하위 8비트가 기본 코드다.
    primary_code = getattr(exc, "sqlite_errorcode", 0) & 0xff
    return primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _queue_call(
    operation: Callable[..., _T], *args: Any, check_wait: Callable[[], None] | None = None,
) -> _T:
    """롤백된 큐 트랜잭션 한 개만 다시 실행한다. 호출 사이에는 DB 연결을 보유하지 않는다."""
    while True:
        try:
            return operation(*args)
        except sqlite3.OperationalError as exc:
            if not _sqlite_contention(exc):
                raise
            time.sleep(0.1)
            if check_wait is not None:
                check_wait()


def _empty_coverage() -> dict[str, Any]:
    return {
        "video_duration_sec": None,
        "eligible_duration_sec": None,
        "analyzed_duration_sec": None,
        "full_video_coverage": None,
        "eligible_coverage": None,
        "analyzed_segments": [],
    }


def build_coverage(
    media_info: dict[str, Any],
    segments: tuple[tuple[float, float], ...],
    signal_completed: bool,
    gate: GateResult | None = None,
) -> dict[str, Any]:
    """분석한 양만 적는다(정확도·신뢰도가 아니다). 알 수 없는 값은 null이다.

    Gate는 원본/적합 길이를 제공한다. analyzed_*는 signal 축이 성공한 경우만
    채우며, 디코딩한 길이를 넘지 않도록 자르고 겹친 구간을 합친다.
    개발용 수동 구간에서는 적합 구간(eligible_*)을 알 수 없다.
    """
    coverage = _empty_coverage()
    decoded_duration = media_info.get("duration_sec")
    if type(decoded_duration) not in (int, float) or not math.isfinite(decoded_duration) or decoded_duration <= 0:
        decoded_duration = None
    if gate is not None:
        coverage.update(gate.coverage())
        coverage["analyzed_segments"] = []
        duration = gate.media.duration_sec if gate.media else None
    else:
        duration = decoded_duration
    if duration is None:
        return coverage
    coverage["video_duration_sec"] = round(duration, 3)
    if not signal_completed:
        return coverage
    merged: list[list[float]] = []
    analyzed_end = min(duration, decoded_duration) if decoded_duration is not None else duration
    for start, end in sorted((s, min(e, analyzed_end)) for s, e in segments if s < analyzed_end):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    analyzed = sum(end - start for start, end in merged)
    coverage["analyzed_segments"] = [
        {"start_sec": round(start, 3), "end_sec": round(end, 3)} for start, end in merged
    ]
    coverage["analyzed_duration_sec"] = round(analyzed, 3)
    coverage["full_video_coverage"] = round(analyzed / duration, 4)
    eligible = coverage["eligible_duration_sec"]
    if eligible is not None and eligible > 0:
        coverage["eligible_coverage"] = round(analyzed / eligible, 4)
    return coverage


def _axis_not_run(axis_name: str, reason_code: str, status: str) -> dict[str, Any]:
    if axis_name == "alignment":
        return {
            "status": status,
            "reason_code": reason_code,
            "lse_c": None,
            "lse_d": None,
            "included_in_fusion": False,
        }
    return {"status": status, "reason_code": reason_code, "raw_score": None}


def build_unavailable_result(job: Job, reason_code: str) -> dict[str, Any]:
    unsupported = reason_code in {"video_too_long", "live_not_supported"}
    return {
        "analysis_id": job.analysis_id,
        "youtube_video_id": job.youtube_video_id,
        "job_status": "finished",
        "analysis_status": "unsupported" if unsupported else "analysis_unavailable",
        "verdict_status": "abstained",
        "verdict_label": None,
        "overall_score": None,
        "abstention_reason": reason_code,
        "reason_code": reason_code,
        "media_provenance": None,
        "coverage": _empty_coverage(),
        "axes": {
            name: _axis_not_run(name, reason_code, "unsupported_input" if unsupported else "insufficient_input")
            for _, name, _ in AXES
        },
        "explanations": [
            {
                "template_id": reason_code.upper(),
                "reason_code": reason_code,
                "message": _UNAVAILABLE_EXPLANATIONS[reason_code],
            }
        ],
    }


def build_result(
    job: Job,
    provenance: str,
    axes: dict[str, dict[str, Any]],
    fused: dict[str, Any],
    coverage: dict[str, Any] | None = None,
    gate_bypassed: bool = False,
) -> dict[str, Any]:
    all_completed = all(a["status"] == "completed" for a in axes.values())
    explanations = [
        {
            "template_id": "NO_VALID_FUSION",
            "reason_code": fused["abstention_reason"],
            "message": "검증된 종합 판정 모델이 없어 판단을 보류합니다.",
        }
    ]
    if axes.get("alignment", {}).get("status") == "completed":
        explanations.append({
            "template_id": "SYNCNET_MEASURED", "reason_code": "unvalidated_condition",
            "message": "검사 대상 구간의 트랙별 동기화 지표 계산을 완료했습니다. 이 지표는 입술과 음성의 동기화를 설명합니다.",
        })
    if gate_bypassed:
        explanations.append(
            {
                "template_id": "GATE_BYPASSED_DEV",
                "reason_code": GATE_BYPASSED,
                "message": "개발용 수동 구간으로 발화 구간 확인을 건너뛴 결과라 판단에 쓸 수 없습니다.",
            }
        )
    return {
        "analysis_id": job.analysis_id,
        "youtube_video_id": job.youtube_video_id,
        "job_status": "finished",
        # Gate를 건너뛴 결과는 축이 모두 끝났어도 partial이고 판정하지 않는다.
        "analysis_status": "completed" if all_completed and not gate_bypassed else "partial",
        "verdict_status": "abstained" if gate_bypassed else fused["verdict_status"],
        # 검증된 결합 모델이 없으므로 라벨을 붙이지 않는다 (docs/DESIGN.md §9)
        "verdict_label": None,
        "overall_score": None if gate_bypassed else fused["overall_score"],
        "abstention_reason": fused["abstention_reason"],
        "reason_code": None,
        "media_provenance": provenance,
        "gate_bypassed": gate_bypassed,
        "coverage": coverage if coverage is not None else _empty_coverage(),
        "axes": axes,
        "explanations": explanations,
    }


def build_gate_rejection(job: Job, provenance: str, gate: GateResult) -> dict[str, Any]:
    reason = gate.reason_code
    analysis, verdict = gate_report.REJECTION_STATES[reason]
    error = reason in {"gate_error", "gate_timeout"}
    return {
        "analysis_id": job.analysis_id, "youtube_video_id": job.youtube_video_id,
        "job_status": "finished", "analysis_status": analysis, "verdict_status": verdict,
        "verdict_label": None, "overall_score": None,
        "abstention_reason": None if verdict == "not_applicable" else (
            "speaker_unconfirmed" if reason == "speaker_unconfirmed" else "insufficient_evidence"
        ),
        "reason_code": reason, "media_provenance": provenance, "gate_bypassed": False,
        "coverage": build_coverage({}, (), False, gate),
        "axes": {name: _axis_not_run(name, reason, "error" if error else "insufficient_input")
                 for _, name, _ in AXES},
        "explanations": gate_report.explanations(gate),
    }


# Gate가 적합 구간 길이를 정하지 못한 결과. 이때는 작업 제한을 다시 정하지 않는다.
GATE_FAILURES = frozenset({GATE_ERROR, GATE_TIMEOUT, MEDIA_UNREADABLE})


def run_axis(
    axis_name: str, fn: Callable[[AxisContext], dict[str, Any]], ctx: AxisContext
) -> dict[str, Any]:
    """한 축이 실패해도 나머지 축은 계속 처리한다. 실패한 축의 점수는 null이다."""
    try:
        return fn(ctx)
    except Exception:
        log.exception("axis failed: %s", axis_name)
        return _axis_not_run(axis_name, "inference_error", "error")


def _thermal() -> Optional[str]:
    """기기 열 상태 이름. 읽지 못하거나 모르는 값이면 None(작업에는 영향이 없다)."""
    try:
        state = thermal_state()
    except Exception:
        return None
    return state if state in THERMAL_NAMES else None


def process(
    job: Job,
    queue: JobQueue,
    registry: AuthorizedMediaRegistry,
    settings: Settings,
    worker_id: str,
    check_stop: Callable[[], None] | None = None,
) -> None:
    started = time.monotonic()
    # 적합 구간 길이를 모르는 동안의 제한. Gate가 끝나면 아래에서 다시 정한다.
    deadline = started + settings.job_timeout_seconds
    completed: list[str] = []
    terminal_status = None
    terminal_result = None
    failure_reason = None
    window = None
    # 모델에는 서버가 발급한 analysis_id로 만든 작업 경로만 넘긴다.
    job_dir = settings.runtime_dir / job.analysis_id

    def check_deadline() -> None:
        if time.monotonic() > deadline:
            raise _Timeout()

    def check_wait() -> None:
        if check_stop is not None:
            check_stop()
        check_deadline()

    def enter(stage: str) -> None:
        check_deadline()
        state = _queue_call(
            queue.advance_stage, job.analysis_id, worker_id, stage, completed,
            settings.lease_seconds, check_wait=check_wait,
        )
        if state == LEASE_LOST:
            raise _LeaseLost()
        if state == LEASE_CANCEL:
            raise _Cancelled()
        check_deadline()
        log.info("job %s stage %s", job.analysis_id, stage)
        delay_end = time.monotonic() + settings.stub_stage_delay_seconds
        while time.monotonic() < delay_end:
            time.sleep(max(0, min(settings.heartbeat_interval_seconds, delay_end - time.monotonic())))
            if not heartbeat():
                raise interrupted[0]

    interrupted: list[Exception] = []

    def heartbeat() -> bool:
        """긴 추론 중에 주기적으로 불린다. lease를 연장하고, 계속해도 되는지 돌려준다."""
        try:
            check_deadline()
            state = _queue_call(
                queue.heartbeat, job.analysis_id, worker_id, settings.lease_seconds,
                check_wait=check_wait,
            )
            check_deadline()
        except (sqlite3.Error, _StopWorker, _Timeout) as exc:
            # 자식 프로세스를 먼저 거둔 뒤 같은 오류를 Worker에서 처리한다.
            interrupted.append(exc)
            return False
        if state == LEASE_LOST:
            interrupted.append(_LeaseLost())
            return False
        if state == LEASE_CANCEL:
            interrupted.append(_Cancelled())
            return False
        return True

    def finalize(result: dict[str, Any]) -> None:
        nonlocal terminal_status, terminal_result
        enter("finalizing")
        if window is not None:
            speech_window.apply_window(result, window)
        terminal_result = dump(AnalysisResult.model_validate(result))
        completed.append("finalizing")
        terminal_status = "finished"

    try:
        enter("validating")
        if not is_valid_video_id(job.youtube_video_id):
            raise ValueError("invalid video id in queue")
        completed.append("validating")

        enter("access_check")
        media = registry.resolve(job.youtube_video_id)
        if media is None and settings.research_download_enabled:
            from server.ingest import research_download

            job_dir.mkdir(parents=True, exist_ok=True)
            try:
                media_path, window = research_download.fetch(
                    job.youtube_video_id, job_dir, settings, on_tick=heartbeat
                )
            except research_download.DownloadError as exc:
                if interrupted:
                    raise interrupted[0]
                if not heartbeat():
                    raise interrupted[0]
                completed.append("access_check")
                if exc.reason == "download_network_error" and job.attempts < settings.max_attempts:
                    terminal_status = "queued"
                else:
                    finalize(build_unavailable_result(job, exc.reason))
                return
            if interrupted:
                raise interrupted[0]
            provenance = "research_download"
        elif media is None or media.local_path is None or not media.local_path.is_file():
            completed.append("access_check")
            reason = ACCESS_NOT_AUTHORIZED if media is None else VIDEO_ACCESS_UNAVAILABLE
            finalize(build_unavailable_result(job, reason))
            return
        else:
            provenance = media.provenance
        completed.append("access_check")
        enter("preprocessing")
        segments = settings.dev_manual_segments
        gate_bypassed = bool(segments)
        gate = None
        if media is not None:
            job_dir.mkdir(parents=True, exist_ok=True)
            media_path = job_dir / f"media{media.local_path.suffix.lower()}"
            shutil.copyfile(media.local_path, media_path)
            if not gate_bypassed:
                try:
                    media_path, window = speech_window.prepare_window(
                        media_path, job_dir, settings, on_tick=heartbeat
                    )
                except speech_window.WindowError as exc:
                    if interrupted:
                        raise interrupted[0]
                    reason = exc.code if exc.code in GATE_FAILURES else GATE_ERROR
                    gate = GateResult(None, reason)
                if interrupted:
                    raise interrupted[0]
        if gate_bypassed:
            log.warning("job %s gate bypassed by dev manual segments", job.analysis_id)
        elif gate is None:
            try:
                gate = run_gate_process(
                    media_path, job_dir, settings=settings,
                    timeout_seconds=max(deadline - time.monotonic(), 0.0), on_tick=heartbeat,
                )
            except Exception:
                # Gate 내부 실패는 작업 전체를 실패시키거나 내용을 로그에 노출하지 않는다.
                gate = GateResult(None, "gate_error")
            if interrupted:
                raise interrupted[0]
            segments = tuple((s.start_sec, s.end_sec) for s in gate.eligible_segments)
            if gate.reason_code not in GATE_FAILURES:
                # 작업 전체 제한을 적합 구간 길이로 다시 정한다(시작 시각 기준, docs/DESIGN.md §15.3 2026-11-18)
                eligible_sec = sum(end - start for start, end in segments)
                limit = settings.job_timeout_after_gate(eligible_sec)
                deadline = started + limit
                log.info("job %s timeout set to %.0fs for %.1fs eligible", job.analysis_id, limit, eligible_sec)
        completed.append("preprocessing")
        if gate is not None and not segments:
            finalize(build_gate_rejection(job, provenance, gate))
            return

        ctx = AxisContext(
            job_dir=job_dir,
            settings=settings,
            media_path=media_path,
            segments=segments,
            heartbeat=heartbeat,
            # Gate를 건너뛴 결과는 판정하지 않으므로 묶음을 쓰지 않는다
            bundle=None if gate_bypassed else fusion.load_active(settings),
        )
        axes: dict[str, dict[str, Any]] = {}
        # 축별 실행기 장치와 실행 시작·끝의 열 상태(내부 기록, API 결과 아님). 이 시도의 항목만 쌓는다
        run_info: dict[str, dict[str, Optional[str]]] = {}
        for stage, axis_name, module in AXES:
            enter(stage)
            ctx.device_used = None
            thermal_start = _thermal()
            # 남은 시간은 시작 프로브 뒤에 잰다. 프로브 시간이 SyncNet 마무리 여유를 잠식하지 않게 한다
            ctx.timeout_seconds = max(deadline - time.monotonic(), 0.0)
            axes[axis_name] = run_axis(axis_name, module.run, ctx)
            entry = {"device_used": clean_device(ctx.device_used), "thermal_state_start": thermal_start,
                     "thermal_state_end": _thermal()}
            # 취소·timeout·lease 상실로 멈춘 축도 남긴다(interrupted 확인 전)
            log.info("job %s axis %s device=%s thermal_start=%s thermal_end=%s", job.analysis_id, axis_name,
                     *(entry[k] or "unknown" for k in ("device_used", "thermal_state_start", "thermal_state_end")))
            run_info[axis_name] = entry
            try:
                queue.save_run_info(job.analysis_id, worker_id, job.attempts, dict(run_info))
            except Exception as exc:
                if isinstance(exc, sqlite3.Error) and not _sqlite_contention(exc):
                    raise
                # 진단 기록은 잠금 대기가 끝나면 건너뛴다.
                log.warning("job %s run info not saved", job.analysis_id)
            if interrupted:
                # 추론 중에 lease를 잃었거나 취소·작업 타임아웃이 났다. 결과를 만들지 않는다.
                raise interrupted[0]
            completed.append(stage)

        enter("fusion")
        fused = fusion.fuse(axes, ctx.bundle, ctx.fusion_inputs)
        for axis_name, update in fused.get("axis_updates", {}).items():
            axes[axis_name].update(update)
        completed.append("fusion")

        coverage = build_coverage(
            ctx.media_info, segments, axes["signal"]["status"] == "completed", gate
        )
        result = build_result(job, provenance, axes, fused, coverage, gate_bypassed)
        # 축 설명은 종합 보류 설명 바로 뒤에 둔다. 기존 항목의 순서는 그대로다.
        result["explanations"][1:1] = ctx.explanations
        if fused["verdict_status"] == "assessed":
            # 검증된 묶음으로 판정했다(docs/DESIGN.md §15.3). 보류 설명을 판정 설명으로 바꾼다
            result["verdict_label"] = fused["verdict_label"]
            result["explanations"][0] = {
                "template_id": "FUSION_ASSESSED", "reason_code": "assessed",
                "message": f"검증된 판정 모델({fused['candidate']})의 고정 임계값으로 판단했습니다. "
                           "점수는 가짜일 확률이 아니며, 의심 신호가 낮다는 결과도 진짜 영상임을 뜻하지 않습니다.",
            }
        if gate is not None:
            result["explanations"].extend(gate_report.explanations(gate))
        finalize(result)
    except _LeaseLost:
        log.warning("job %s lease lost; abandoning", job.analysis_id)
    except _Cancelled:
        terminal_status = "cancelled"
        log.info("job %s cancelled", job.analysis_id)
    except _Timeout:
        terminal_status, failure_reason = "failed", "timeout"
        log.warning("job %s timed out", job.analysis_id)
    except (sqlite3.Error, _StopWorker):
        raise
    except Exception:
        log.error("job %s failed", job.analysis_id)
        terminal_status, failure_reason = "failed", "worker_error"
    finally:
        # 종료 상태를 공개하기 전에 정리한다. 실패하면 processing으로 남겨 복구에서 재시도한다.
        remove_job_dir(settings.runtime_dir, job.analysis_id)
        if terminal_status == "finished":
            _queue_call(queue.finish, job.analysis_id, worker_id, terminal_result, completed, check_wait=check_stop)
        elif terminal_status == "queued":
            _queue_call(queue.retry, job.analysis_id, worker_id, check_wait=check_stop)
        elif terminal_status == "cancelled":
            _queue_call(queue.mark_cancelled, job.analysis_id, worker_id, check_wait=check_stop)
        elif terminal_status == "failed":
            _queue_call(queue.fail, job.analysis_id, worker_id, failure_reason, check_wait=check_stop)


def run_once(
    queue: JobQueue,
    registry: AuthorizedMediaRegistry,
    settings: Settings,
    worker_id: str,
    check_stop: Callable[[], None] | None = None,
) -> bool:
    """작업 하나를 처리한다. 대기/다른 실행의 잠금/정리 실패로 처리하지 못하면 False."""
    with worker_lock(settings.runtime_dir) as acquired:
        if not acquired:
            return False
        cleanup = lambda aid: remove_job_dir(settings.runtime_dir, aid)
        try:
            # 서버 발급 UUID 이름만 정리 대상으로 삼는다. DB/잠금 파일은 건드리지 않는다.
            ids = []
            for path in settings.runtime_dir.iterdir():
                try:
                    if str(uuid.UUID(path.name)) == path.name:
                        ids.append(path.name)
                except ValueError:
                    continue
            _queue_call(queue.clean_inactive, ids, cleanup, check_wait=check_stop)
            job = _queue_call(queue.claim, worker_id, settings.lease_seconds, settings.max_attempts,
                              cleanup, check_wait=check_stop)
            if job is None:
                return False
            log.info("job %s claimed (attempt %d)", job.analysis_id, job.attempts)
            process(job, queue, registry, settings, worker_id, check_stop)
        except OSError:
            log.error("runtime cleanup or access failed; retry after recovery")
            return False
        return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TRINITY worker")
    parser.add_argument(
        "--drain", action="store_true", help="대기열이 비면 종료한다"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env()
    worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    stop = False

    def _stop(signum: int, frame: Any) -> None:
        nonlocal stop
        stop = True

    def check_stop() -> None:
        if stop:
            raise _StopWorker()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    if settings.dev_manual_segments:
        log.warning(
            "DEV ONLY: manual segments are on; gate is bypassed and every result is partial/abstained"
        )
    try:
        queue = _queue_call(JobQueue.open_registered, settings.db_path, check_wait=check_stop)
        registry = AuthorizedMediaRegistry.from_file(
            settings.authorized_media_path, settings.authorized_media_root
        )
        log.info("worker started")
        while not stop:
            worked = run_once(queue, registry, settings, worker_id, check_stop)
            if not worked:
                if args.drain:
                    break
                time.sleep(settings.poll_interval_seconds)
    except _StopWorker:
        pass
    log.info("worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
