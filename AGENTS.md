# TRINITY

말하는 사람이 나오는 YouTube 영상의 AI 생성·조작 여부 판단을 돕는 서비스 (졸업작품).
설계 기준은 `docs/DESIGN.md` v6.0이다. 이 파일은 매 세션 지켜야 할 규칙만 담는다.
대화와 설명은 한국어로 한다.

## 제품 절대 규칙 (2026-11-26, 사용자 결정)

1. 입력
   - 웹: YouTube 영상 링크를 붙여넣는다.
   - 앱: YouTube 앱에서 "공유 → TRINITY"로 보내거나 링크를 붙여넣는다.
   - 다른 입력 방식(파일 업로드 등)은 만들지 않는다.
2. 처리: 링크의 영상을 서버가 받아 분석한다(졸업작품 시연·연구 전용, 연구용 다운로드 어댑터에서만).
3. 결과: 점수가 아니라 증거를 보여준다.
   - "가짜 확률 ○○%", 종합 점수처럼 진위를 숫자 하나로 말하지 않는다.
   - 어느 구간에서, 어떤 신호가, 진짜 영상들의 일반 범위와 비교해 어떻게 다른지를 보여준다.
   - 근거가 부족하면 그 사실을 그대로 말한다(판단 보류).
이 규칙과 충돌하는 작업은 하지 말고 먼저 사용자에게 보고한다.

## 현재 단계

- 진행 상황과 다음 작업은 `docs/HANDOFF.md`를 따른다.
- 작업 순서는 `docs/DESIGN.md` §14.1 백로그를 따른다.
- Flutter UI나 세 모델을 한꺼번에 만들지 않는다.

## 실행 환경

- macOS ARM64 (Apple Silicon), Python 3.11.
- CUDA가 없다. `.cuda()`를 쓰지 않는다. 장치는 인자로 받고 `mps` → `cpu` 순으로 대체한다.
- MPS 미지원 연산은 `PYTORCH_ENABLE_MPS_FALLBACK=1`로 CPU에 넘긴다.
- 모델별 의존성은 `research/<model>/`의 별도 `.venv`에서 먼저 재현한다. 버전은 스모크 테스트 후 lockfile로 고정한다.
- AVH-Align·Fairseq는 기본 의존성에 넣지 않는다.

## 명령

저장소 루트에서, conda 환경 `trinity`(Python 3.11)를 켠 뒤 실행한다. 자세한 내용은 `docs/DESIGN.md` 하단 "서버 실행 방법"(요약은 `README.md` §10 "실행 방법").

- 환경: `conda activate trinity` (없으면 `conda create -n trinity python=3.11 -y && pip install -r requirements.txt`)
- Gate 의존성(선택): `pip install -r requirements-gate.txt` (torch 없음. 없으면 실제 미디어 Gate 테스트는 건너뛴다. 모델 파일은 `docs/gate.md`)
- 테스트: `pytest -q`
- API 서버: `uvicorn server.main:app --reload --no-access-log`
- Worker: `python -m server.jobs.worker` (`--drain`: 대기열이 비면 종료)
- 실행 확인: `python scripts/smoke_slice.py` (서버와 Worker가 떠 있을 때)

## 절대 규칙: 입력과 미디어

- 사용자 입력은 YouTube URL뿐이다. 파일 업로드 경로를 만들지 않는다.
- URL은 정규화, 허용 호스트 확인, video ID 추출만 한다. 내부망 IP, 임의 리디렉션, 로컬 파일 경로, 셸 인자를 입력으로 받지 않는다 (SSRF 방지).
- 분석할 미디어는 `AuthorizedMediaRegistry`(먼저 확인)나 연구용 다운로드 어댑터로만 확보한다. 둘 다 안 되면 `analysis_unavailable`로 끝내고 원인 코드를 남긴다.
- yt-dlp는 연구용 다운로드 어댑터(`server/ingest/research_download.py`) 안에서만 쓴다. Worker에서, 서버가 video ID로 다시 만든 정규 URL로만 실행한다. 그 밖의 곳에서는 여전히 금지한다. 쿠키·로그인·권한 우회는 하지 않는다. 졸업작품 시연·연구(비상업, 공개 배포 없음) 전용이며, YouTube 약관에 어긋날 수 있음을 기록해 둔다.
- 일반 사용자가 요청한 영상은 학습 데이터에 넣지 않는다. 임시 클립·오디오·얼굴 crop은 작업이 끝나면 삭제한다.

## 절대 규칙: 상태와 결과

- 세 상태를 서로 다른 필드로 둔다. 작업 종료 ≠ 분석 완료 ≠ 진위 판정.
  - `job_status`: queued, processing, finished, failed, cancelled
  - `analysis_status`: completed, partial, out_of_scope, unsupported, insufficient_quality, analysis_unavailable
  - `verdict_status`: assessed, abstained, not_applicable
  - `axes.*.status`: completed, partial (SyncNet 검사 대상 구간 중 일부 성공), insufficient_input, unsupported_input, out_of_distribution, error
- 실패했거나 실행하지 않은 점수는 `null`이다. 진짜로 읽힐 수 있는 `0`을 쓰지 않는다.
- 검증된 결합 모델이 없으면 `overall_score`는 `null`이다.
- 한 축이 실패해도 나머지 축은 계속 처리한다.
- `coverage`는 분석한 양이다. 정확도나 신뢰도로 쓰지 않는다.
- 진행률은 숫자 % 대신 단계명으로만 보낸다: validating, access_check, preprocessing, waverep, motionphys, syncnet, fusion, finalizing.

## 절대 규칙: 서버 구조와 보안

- 추론은 FastAPI 핸들러나 `BackgroundTasks`에서 하지 않는다. 별도 Worker 프로세스가 한다.
- SQLite 큐: `queued → processing`을 트랜잭션으로 원자적으로 선점하고, lease/heartbeat, 재시작 복구, 중복 실행 방지, 취소·타임아웃을 둔다.
- 처음에는 동시 분석 1건, 대기 3건으로 시작하고 실측 후 조정한다.
- 서브프로세스는 인자 리스트로 실행한다. 셸 문자열을 이어 붙이지 않는다. 모델 프로세스에는 서버가 발급한 작업 경로만 넘긴다.
- `analysis_id`만으로 권한을 주지 않는다. 조회·취소·삭제 때 작업 소유권을 확인한다.
- 로그에 인증값, 영상 내용, 얼굴 이미지, URL 쿼리를 남기지 않는다.

## 데이터와 평가 규칙

- 데이터는 Git 밖에 둔다: 연구용 `data/research`, 서비스 임시 파일 `data/runtime`.
- 분할은 인물과 원본 녹화의 계보를 묶은 그룹 단위로 한다. 누수 검사를 통과하기 전에는 평가하지 않는다.
- 임계값은 개발 검증 분할에서 오탐률 5%를 목표로 정하고 고정한다. 테스트 분할로 조정하지 않는다.
- 최종 외부 평가 자료(MAVOS-DD open-set model 분할, TalkingHeadBench 평가 분할, 승인 시 Deepfake-Eval-2024)는 최종 평가 전용이다. 학습·튜닝·임계값 결정에 쓰지 않는다.
- 압축 에뮬레이터는 소프트웨어 인코더(libx264 등)를 쓴다. 하드웨어 인코더(VideoToolbox)는 쓰지 않는다. 실제 YouTube와 같다고 주장하지 않는다.
- 3축 결합을 강제로 채택하지 않는다. WaveRep 단일 모델과 비교해서 나을 때만 쓴다.
- SyncNet은 진위 분류기가 아니라 동기화 보조 지표다.

## 커밋하지 않는 것

`.venv/`, 원본·변환 영상과 오디오, 얼굴 crop, 데이터셋 파일, 사용자 요청 데이터, 비밀 키, 사용 제한이 있는 가중치.

## 작업 방식

- 백로그 한 줄이 한 작업이다. 해당 행의 완료 조건(DoD)을 수용 기준으로 쓴다.
- 테스트를 같이 만든다. 테스트와 실행 명령이 실제로 통과한 뒤에만 완료라고 보고한다. 실행하지 못했으면 "미검증"이라고 적는다.
- 설계와 다른 결정이 필요하면 코드를 바꾸기 전에 `docs/DESIGN.md` §15.3 결정 기록 변경을 먼저 제안한다.
- 논문 수치, 라이선스, 외부 API 동작은 추측하지 않는다. 모르면 "확인 필요"로 적는다.
- 세션이 끝날 때 `docs/HANDOFF.md`를 갱신한다: 한 일, 남은 일, 실행 방법, 막힌 점.
- 코드를 줄이라는 규칙(플러그인 포함)이 있어도 docs/DESIGN.md의 API 계약, 상태 규칙, 보안, 큐 신뢰성 요구사항은 줄이지 않는다.

## 필요할 때만 읽을 곳

`docs/DESIGN.md`를 통째로 불러오지 않는다. 해당 절만 읽는다.

- §9 API 계약
- §10 상태·실패·보류
- §12 실행 환경·보안
- §13 최종 평가 프로토콜
- §14 백로그와 완료 조건
- §15 저장소 구조·위험·결정 기록
