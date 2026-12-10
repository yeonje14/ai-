# 주파수 파일럿 측정

로컬에 보관한 촬영본과 MuseTalk 1.5 MLX 배치 출력을 사용하는 재현 스크립트다. 입력은 봉인된 배치 manifest, 실행 영수증, 검증 기록, 계보와 SHA-256으로 확인한다. 각 명령의 마지막 경로는 비공개 작업 디렉터리다. 측정값, 박스, 스펙트럼과 그림은 그 디렉터리에 생성한다.

## 실행 환경

저장소 루트에서 Python 3.11의 `trinity` 환경과 소프트웨어 libx264를 포함한 ffmpeg·ffprobe를 사용한다. NumPy, OpenCV, MediaPipe Tasks, Matplotlib가 필요하다. 촬영 대조군을 인코딩할 때는 원래 배치의 `data/research/musetalk/.venv/bin/python`과 OpenCV를 사용한다. 얼굴 검출에는 기존 `data/models/`의 Face Landmarker와 BlazeFace 단거리·전범위 가중치를 사용한다. 2차 좌표를 새로 만들 때는 같은 Python 버전의 `research/syncnet/.venv`와 S3FD 가중치도 필요하다.

```sh
conda activate trinity
umask 077
export PYTHONPATH="$PWD"
pilot=research/freq_pilot
local_run="$PWD/data/runtime/freq-pilot-3"
```

## 1차 · 전체 프레임

```sh
python "$pilot/round1.py" "$PWD" "$local_run/replay-1"
```

촬영·합성 및 각 CRF 28 재압축본에서 3·7·12·17·22초의 Y 평면을 읽는다. 원 해상도에서 256×256 Hann 타일의 파워를 평균한다. `spectra.npz`와 `measurements.json`의 조건 순서는 촬영, 촬영 재압축, 합성, 합성 재압축이다.

## 2차 · 같은 좌표의 짝 비교

```sh
python "$pilot/round2_faces.py" "$PWD" "$local_run/replay-2-grids"
python "$pilot/round2.py" "$PWD" "$local_run/replay-2-grids" "$local_run/replay-2"
```

보관 중인 2차 좌표를 재사용할 때는 두 번째 명령의 첫 출력 디렉터리 인자에 원래의 `*.analysis.json` 폴더를 지정한다. 각 촬영 대조군에서만 120개 균등 시점의 얼굴을 검출한다. 초기 검출 실패가 20%를 넘으면 멈춘다. 회전 ROI, BlazeFace, S3FD 후에도 빠진 시각이 있으면 양 끝을 최대 여섯 프레임 조정해 모든 박스가 직접 검출된 균등 격자를 선택한다. 같은 원본에서 나온 합성 및 재압축 조건에도 동일한 시각·박스를 적용한다. 2차 출력에는 조건별 원래 및 잔차 스펙트럼, 대역 파워와 쌍별 dB 차이가 들어 있다. `paired-high.json`의 세 축은 비교(인코딩·재압축), 신호(잔차·원래), 영역(전체·얼굴·입)이다.

## 3차 축소판 · 창 단위 측정

```sh
run="$local_run/replay-3"
python "$pilot/prepare.py" "$PWD" "$run"
python "$pilot/detect_stage.py" "$PWD" "$run" "$run/windows.json"
python "$pilot/measure_stage.py" "$run" "$run/windows.json" --jobs 2
python "$pilot/report.py" "$run" "$run/windows.json" "$run/report"
```

동일 녹화의 원래 구간과 최대 네 개의 추가 비중첩 구간을 사용한다. 대조군은 원래 배치와 동일한 BGR→libx264 경로를 거치며 인코더 설정과 프레임 시각을 확인한다. 같은 창에서 enc의 120개 시각을 re, re480에도 적용한다. 얼굴은 enc에서 검출하며 검출이 빠진 시점은 창당 24개까지 시간축에서 보간한다. re480 직접 검출은 별도 감사 기록에 남긴다. 창별 enc 직접 실패가 20%를 넘으면 F1~F3에서 제외한다. 촬영 제외가 30%를 넘거나 합성 제외가 5건을 넘으면 중단 파일을 쓴다.

F4는 전체 화면의 8×8 모든 칸을 사용한다. 원 해상도 잔차의 선형 대역 파워를 120프레임 평균하고 dB로 변환한다. 입 겹침은 창의 최저 칸과 직접 검출된 입 박스가 유효 시점의 절반 이상에서 양의 면적으로 교차한 경우다. 표의 AUC는 합성 양성, F1·F2·F3·F4a·F4b는 작은 값, F4c는 큰 값 기준이며 동점은 0.5다. 사람 단위 교차 AUC는 합성마다 동일 인물의 촬영 창을 제외한 뒤 합성별 비교값을 평균한다.

3차 보고 디렉터리의 `summary.md`에서 조건별 표, 그림, 창별 검출 실패·제외, 최저 칸의 행·열을 확인할 수 있다. 같은 입력·옵션으로 중단된 작업은 같은 디렉터리에서 이어서 실행한다. 입력, 검출기 또는 알고리즘을 변경한 실험은 새 디렉터리를 사용한다.

```sh
python -m pytest -q research/freq_pilot/test_pilot.py
```
