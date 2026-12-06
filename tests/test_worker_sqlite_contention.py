"""실제 계정 DB의 쓰기 경합을 Worker main 루프의 지정한 지점에 건다."""
import os
import signal
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace

import pytest

from server import accounts
from server.config import Settings
from server.jobs import worker
from server.jobs.queue import JobQueue
from tests.conftest import REGISTERED_ID, REGISTERED_NO_MEDIA_ID


@pytest.fixture
def busy_worker(account_queue, settings, monkeypatch):
    config = replace(settings, dev_manual_segments=((0., 2.),))
    monkeypatch.setattr(Settings, "from_env", lambda: config)
    calls = []

    def infer(ctx):
        calls.append(os.getpid())
        if ctx.heartbeat():
            return {"status": "completed", "raw_score": None}
        return {"status": "error", "raw_score": None, "reason_code": "inference_error"}

    monkeypatch.setattr(worker.signal_axis, "run", infer)
    monkeypatch.setattr(worker.physics, "run", lambda ctx: {"status": "completed", "raw_score": None})
    monkeypatch.setattr(worker.alignment, "run", lambda ctx: {
        "status": "completed", "lse_c": None, "lse_d": None, "included_in_fusion": False,
    })
    # main()은 프로세스 신호 처리기를 교체한다. 테스트가 끝나면 pytest의 처리기를 복원한다.
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield calls
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@contextmanager
def contend_at(queue, monkeypatch, operation, *, on_busy=None):
    # busy_timeout이 실제로 두 번 만료된 뒤 잠금을 푼다. 스케줄링 지연에 의존하지 않는다.
    with closing(sqlite3.connect(queue.db_path, isolation_level=None)) as holder:
        expired = []
        active = operation if operation == "startup" else None
        with monkeypatch.context() as patch:
            original = accounts.connection

            @contextmanager
            def connection(*args, **kwargs):
                kwargs["timeout"] = .025
                try:
                    with original(*args, **kwargs) as conn:
                        yield conn
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                        raise
                    expired.append(active)
                    assert len(expired) <= 3, "Worker가 잠금 대기 종료 조건을 무시했다"
                    if on_busy is not None:
                        on_busy(holder)
                    elif len(expired) == 2:
                        holder.execute("COMMIT")
                    raise

            patch.setattr(accounts, "connection", connection)
            if operation == "startup":
                holder.execute("BEGIN IMMEDIATE")
            else:
                original_op = getattr(JobQueue, operation)
                started = False

                def contended(self, *args, **kwargs):
                    nonlocal started, active
                    if not started:
                        started = True
                        holder.execute("BEGIN IMMEDIATE")
                    active = operation
                    try:
                        return original_op(self, *args, **kwargs)
                    finally:
                        active = None

                patch.setattr(JobQueue, operation, contended)
            yield expired


@pytest.mark.parametrize("operation", ["startup", "clean_inactive", "claim", "advance_stage", "heartbeat", "finish"])
def test_same_worker_drains_queue_after_repeated_busy(account_queue, busy_worker, monkeypatch, operation):
    first = account_queue.enqueue(REGISTERED_ID, "test-user", 3)
    second = account_queue.enqueue(REGISTERED_NO_MEDIA_ID, "test-user", 3)
    if operation == "claim":
        # 복구가 필요한 작업이 앞에 있다. 만료 처리 뒤 새 시도만 모델을 실행한다.
        assert account_queue.claim("dead", -1, 2).analysis_id == first
    with contend_at(account_queue, monkeypatch, operation) as expired:
        assert worker.main(["--drain"]) == 0
    job = account_queue.get(first, "test-user")
    assert job.job_status == "finished" and job.result["axes"]["signal"]["status"] == "completed"
    assert job.attempts == (2 if operation == "claim" else 1)
    assert account_queue.get(second, "test-user").job_status == "finished"
    assert busy_worker == [os.getpid()]
    assert expired == [operation, operation]


def test_cancel_while_contended_finish_wins(account_queue, busy_worker, monkeypatch):
    aid = account_queue.enqueue(REGISTERED_ID, "test-user", 3)

    def cancel(holder):
        holder.execute("UPDATE jobs SET cancel_requested=1 WHERE analysis_id=?", (aid,))
        holder.execute("COMMIT")

    with contend_at(account_queue, monkeypatch, "finish", on_busy=cancel):
        assert worker.main(["--drain"]) == 0
    job = account_queue.get(aid, "test-user")
    assert (job.job_status, job.result, job.attempts) == ("cancelled", None, 1)
    assert busy_worker == [os.getpid()]


def test_lost_owner_cannot_finish_after_lock_release(account_queue, busy_worker, monkeypatch):
    aid = account_queue.enqueue(REGISTERED_ID, "test-user", 3)

    def replace_owner(holder):
        holder.execute("UPDATE jobs SET lease_owner='replacement' WHERE analysis_id=?", (aid,))
        holder.execute("COMMIT")

    with contend_at(account_queue, monkeypatch, "finish", on_busy=replace_owner):
        assert worker.main(["--drain"]) == 0
    job = account_queue.get(aid, "test-user")
    assert (job.job_status, job.result, job.attempts) == ("processing", None, 1)
    assert account_queue.heartbeat(aid, "replacement", 30) == "ok"
    assert busy_worker == [os.getpid()]


def test_sigterm_while_waiting_for_terminal_write(account_queue, busy_worker, monkeypatch):
    aid = account_queue.enqueue(REGISTERED_ID, "test-user", 3)
    with contend_at(account_queue, monkeypatch, "finish", on_busy=lambda _: signal.raise_signal(signal.SIGTERM)):
        assert worker.main([]) == 0
    assert account_queue.get(aid, "test-user").job_status == "processing"
    assert busy_worker == [os.getpid()]


@pytest.mark.parametrize("operation", ["claim", "advance_stage", "heartbeat", "save_run_info", "finish"])
def test_unrelated_database_error_propagates(account_queue, busy_worker, monkeypatch, operation):
    account_queue.enqueue(REGISTERED_ID, "test-user", 3)

    def broken(self, *args):
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("SELECT * FROM missing_queue_table")

    monkeypatch.setattr(JobQueue, operation, broken)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        worker.main(["--drain"])


def test_corrupt_run_info_db_error_propagates(account_queue, busy_worker, monkeypatch, tmp_path):
    account_queue.enqueue(REGISTERED_ID, "test-user", 3)
    broken_db = tmp_path / "unreadable.sqlite3"
    broken_db.write_bytes(b"not a SQLite database")

    def broken(self, *args):
        with closing(sqlite3.connect(broken_db)) as conn:
            conn.execute("SELECT * FROM sqlite_schema")

    monkeypatch.setattr(JobQueue, "save_run_info", broken)
    with pytest.raises(sqlite3.DatabaseError) as error:
        worker.main(["--drain"])
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB


def test_busy_run_info_is_skipped(account_queue, busy_worker, monkeypatch, caplog):
    aid = account_queue.enqueue(REGISTERED_ID, "test-user", 3)
    with contend_at(account_queue, monkeypatch, "save_run_info", on_busy=lambda holder: holder.commit()) as expired:
        assert worker.main(["--drain"]) == 0
    assert expired == ["save_run_info"]
    assert "run info not saved" in caplog.text
    assert account_queue.get(aid, "test-user").job_status == "finished"
    assert busy_worker == [os.getpid()]
