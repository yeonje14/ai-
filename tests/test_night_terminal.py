"""실제 셸/분리 Worker/락/상태/중단 경로. 모델과 로컬 자산만 fixture로 대체한다."""
import hashlib
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/caffeinate").is_file() or not Path("/opt/anaconda3/envs/trinity/bin/python").is_file(),
    reason="macOS caffeinate와 TRINITY 터미널 환경 필요",
)


def until(predicate, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("fixture가 기한 안에 기대 상태에 도달하지 않았다")


def test_terminal_detach_duplicate_stop_and_resume(tmp_path):
    install = tmp_path / "checkout"
    scripts = install / "scripts"
    scripts.mkdir(parents=True)
    terminal = scripts / "musetalk-batch"
    shutil.copy2(ROOT / "scripts/musetalk-batch", terminal)
    modules = install / "research/seamless"
    modules.mkdir(parents=True)
    for name in ("night_jobs.py", "night_batch.py"):
        shutil.copy2(ROOT / "research/seamless" / name, modules / name)
    (modules / "night_inputs.py").write_text(
        "import json\ndef verify_runtime(manifest): pass\n"
        "def verify_manifest_file(path): return json.loads(path.read_text())\n"
    )
    (modules / "night_media.py").write_text(
        "import hashlib, json, sys, time\nfrom pathlib import Path\n"
        "job=json.loads(Path(sys.argv[1]).read_text()); tmp=Path(sys.argv[2]); root=Path(job['fixture'])\n"
        "with (root/'calls').open('a') as f: print(job['id'],file=f)\n"
        "for i in range(200):\n"
        "    if (root/'finish').exists(): break\n"
        "    time.sleep(0.05)\n"
        "(tmp/'output.mp4').write_bytes(b'fixture media')\n"
        "(tmp/'verification.json').write_text(json.dumps({'verified':True,'output_sha256':hashlib.sha256(b'fixture media').hexdigest()}))\n"
    )
    data = tmp_path / "data"
    data.mkdir()
    jobs = [{"id": f"p00-A-{label}", "history": False, "ready": True, "fixture": str(data)}
            for label in ("same", "partner")]
    sample = data / "source.bin"
    sample.write_bytes(b"fixture source")
    digest = hashlib.sha256(sample.read_bytes()).hexdigest()
    for job in jobs:
        job.update(source=str(sample), donor=str(sample), source_sha256=digest, donor_sha256=digest)
    manifest = {"schema_version": 1, "settings": {}, "jobs": jobs}
    (data / "manifest.json").write_text(json.dumps(manifest))

    def cmd(action):
        return subprocess.check_output([str(terminal), action, "--root", str(data)],
                                       text=True, timeout=10)

    def running():
        return "배치 정지" not in cmd("status")

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(cmd, ["start", "start"]))
        assert sum("이미 실행 중" in r for r in responses) == 1
        until(lambda: (data / "calls").exists())
        assert running() and "검증·보관 완료 0/2" in cmd("status")
        assert "안전 중단" in cmd("stop")
        # 중단 후 중복 start가 이미 요청된 stop을 취소하면 안 된다.
        assert "이미 실행 중" in cmd("start")
        (data / "finish").touch()
        until(lambda: not running())
        assert "검증·보관 완료 1/2" in cmd("status")
        cmd("start")
        until(lambda: not running())
        status = cmd("status")
        assert "검증·보관 완료 2/2" in status
        assert "Australia/Brisbane" in status
        assert (data / "calls").read_text().splitlines() == [j["id"] for j in jobs]
        assert "실행 중인 배치가 없습니다" in cmd("stop")
    finally:
        (data / "finish").touch()
        cmd("stop")


def test_installed_terminal_reopens_verified_fixture(tmp_path):
    from research.seamless.night_inputs import seal
    from research.seamless.night_jobs import run_batch

    root = tmp_path / "private"
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"anonymous fixture")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    job = {"id": "p00-A-same", "ready": True, "history": False, "source": str(source),
           "donor": str(source), "source_sha256": digest, "donor_sha256": digest}
    manifest = {"schema_version": 1, "settings": {"fixture": True}, "jobs": [job]}
    seal(root / "manifest.json", manifest)

    def publish(_, work):
        (work / "output.mp4").write_bytes(b"fixture output")
        (work / "verification.json").write_text(json.dumps({"verified": True, "output_sha256": hashlib.sha256(b"fixture output").hexdigest()}))

    assert run_batch(root, manifest, publish, lambda: False) == 0
    terminal = ROOT / "scripts/musetalk-batch"

    def invoke(command):
        return subprocess.check_output([str(terminal), command, "--root", str(root)], text=True, timeout=10)

    invoke("start")
    until(lambda: "배치 정지" in invoke("status"))
    assert "재사용 1" in invoke("status")
    assert json.loads((root / "controller.json").read_text())["code"] == 0
    assert "실행 중인 배치가 없습니다" in invoke("stop")
