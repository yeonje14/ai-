"""Per-condition counts, pairwise AUC, histograms and matched frequency maps."""

import argparse
import csv
import os
from pathlib import Path
import numpy as np
from media import digest, load, save

CONDITIONS = ("enc", "re", "re480")
FEATURES = ("F1", "F2", "F3", "F4a", "F4b", "F4c")
DIRECTIONS = (-1, -1, -1, -1, -1, 1)
LABELS = (
    "입 영역",
    "입 − 윗얼굴",
    "얼굴 − 바깥 고리",
    "64칸 중앙값",
    "최저 칸 − 중앙값",
    "64칸 표준편차",
)


def write_csv(path, data):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)


def auc(real, fake, direction):
    # Each fake window contributes one mean. Ties contribute exactly one half.
    total = []
    other = []
    for person, value in fake:
        value = direction * value
        pairs = [
            (p, float(value > v * direction) + 0.5 * float(value == v * direction))
            for p, v in real
        ]
        total.append(np.mean([v for _, v in pairs]))
        eligible = [v for p, v in pairs if p != person]
        if not eligible:
            raise ValueError("Cross-person comparison has no controls")
        other.append(np.mean(eligible))
    return float(np.mean(total)), float(np.mean(other))


def aggregate(rows, records):
    summary = []
    per_window = []
    overlap = []
    for cond in CONDITIONS:
        group = {r["id"]: records[r["id"]]["conditions"][cond] for r in rows}
        for row in rows:
            c = group[row["id"]]
            per_window.append(
                dict(
                    window=row["id"],
                    kind=row["kind"],
                    condition=cond,
                    **dict(zip(FEATURES, c["features"], strict=True)),
                    min_row=c["cell"][0],
                    min_col=c["cell"][1],
                    directly_visible_frames=c["visible"],
                    mouth_intersection_frames=c["hits"],
                    frames=c["count"],
                    grid_power_floor_cells=c["floor_cells"],
                )
            )
        fake_boxes = [group[r["id"]] for r in rows if r["kind"] == "fake"]
        overlap.append(
            dict(
                condition=cond,
                overlap=sum(
                    x["visible"] > 0 and x["hits"] * 2 >= x["visible"]
                    for x in fake_boxes
                ),
                total=len(fake_boxes),
                unobservable=sum(x["visible"] == 0 for x in fake_boxes),
            )
        )
        for i, (name, direction) in enumerate(zip(FEATURES, DIRECTIONS)):

            def values(kind):
                return [
                    (r["person"], group[r["id"]]["features"][i])
                    for r in rows
                    if r["kind"] == kind and group[r["id"]]["features"][i] is not None
                ]

            real, fake = values("real"), values("fake")
            low = min(v for _, v in real)
            high = max(v for _, v in real)
            pooled, cross = auc(real, fake, direction)
            summary.append(
                dict(
                    condition=cond,
                    feature=name,
                    real_scored=len(real),
                    fake_scored=len(fake),
                    real_min_db=low,
                    real_max_db=high,
                    below=sum(v < low for _, v in fake),
                    above=sum(v > high for _, v in fake),
                    total_fake=len(fake_boxes),
                    auc=pooled,
                    cross_auc=cross,
                )
            )
    return summary, per_window, overlap


def examples(rows):
    candidates = {}
    for row in rows:
        if row["kind"] == "fake":
            name = row["id"].rsplit("-", 1)[0]
            candidates.setdefault(name.split("-")[0], []).append((name, row["id"]))
    groups = sorted(candidates)
    picks = []
    for index in np.rint(np.linspace(0, len(groups) - 1, 3)).astype(int):
        group = candidates[groups[index]]
        name, fake = min(group, key=lambda p: (not p[1].endswith("-same"), p[0], p[1]))
        picks.append((name + "-w0", fake))
    return picks


def plots(out, rows, records, per):
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt, font_manager
    from matplotlib.ticker import MaxNLocator
    from matplotlib.colors import TwoSlopeNorm

    font = Path("/System/Library/Fonts/AppleSDGothicNeo.ttc")
    if font.exists():
        font_manager.fontManager.addfont(str(font))
        plt.rcParams["font.family"] = [
            font_manager.FontProperties(fname=str(font)).get_name(),
            "DejaVu Sans",
        ]
    plt.rcParams.update(
        {"axes.unicode_minus": False, "font.size": 10, "savefig.facecolor": "white"}
    )
    colors = ("#157084", "#b44e29")
    fig, axes = plt.subplots(6, 3, figsize=(12, 14), layout="constrained")
    fig.suptitle("촬영과 합성의 특징 분포", fontsize=20)
    for i, name in enumerate(FEATURES):
        allvals = [r[name] for r in per if r[name] is not None]
        edges = np.histogram_bin_edges(allvals, bins=18)
        for j, cond in enumerate(CONDITIONS):
            ax = axes[i, j]
            for kind, color, label in zip(("real", "fake"), colors, ("촬영", "합성")):
                vals = [
                    r[name]
                    for r in per
                    if r["kind"] == kind
                    and r["condition"] == cond
                    and r[name] is not None
                ]
                ax.hist(
                    vals,
                    bins=edges,
                    weights=np.full(len(vals), 100 / len(vals)),
                    histtype="stepfilled",
                    alpha=0.18,
                    color=color,
                )
                ax.hist(
                    vals,
                    bins=edges,
                    weights=np.full(len(vals), 100 / len(vals)),
                    histtype="step",
                    linewidth=1.5,
                    color=color,
                    label=label,
                )
            if i == 0:
                ax.set_title(cond, fontsize=15)
            if j == 0:
                ax.set_ylabel(name + " · " + LABELS[i] + "\n창 비율 (%)")
            ax.set_xlabel("dB")
            ax.xaxis.set_major_locator(MaxNLocator(5))
            ax.spines[["right", "top"]].set_visible(False)
            if i == 0 and j == 2:
                ax.legend(frameon=False)
        top = max(ax.get_ylim()[1] for ax in axes[i])
        [ax.set_ylim(0, top) for ax in axes[i]]
    fig.savefig(out / "histograms.png", dpi=150)
    plt.close(fig)
    picked = examples(rows)
    maps = {}
    for cond in ("enc", "re480"):
        data = []
        for real, fake in picked:
            a = np.array(records[real]["conditions"][cond]["grid_db"])
            b = np.array(records[fake]["conditions"][cond]["grid_db"])
            data.append((a, b, b - a))
        maps[cond] = data
    lo = min(mat.min() for group in maps.values() for r in group for mat in r[:2])
    hi = max(mat.max() for group in maps.values() for r in group for mat in r[:2])
    delta = max(abs(r[2]).max() for group in maps.values() for r in group)
    for cond, data in maps.items():
        fig, axes = plt.subplots(3, 3, figsize=(8.4, 8), layout="constrained")
        fig.suptitle("8×8 칸의 잔차 고주파 파워 · " + cond, fontsize=17)
        for i, row in enumerate(data):
            for j, arr in enumerate(row):
                ax = axes[i, j]
                if j < 2:
                    absolute = ax.imshow(arr, cmap="viridis", vmin=lo, vmax=hi)
                else:
                    difference = ax.imshow(
                        arr,
                        cmap="RdBu_r",
                        norm=TwoSlopeNorm(
                            vcenter=0, vmin=-max(delta, 1e-9), vmax=max(delta, 1e-9)
                        ),
                    )
                ax.set_xticks([0, 3, 7], ["1", "4", "8"])
                ax.set_yticks([0, 3, 7], ["1", "4", "8"])
                if i == 0:
                    ax.set_title(("촬영", "합성", "합성 − 촬영")[j])
                if j == 0:
                    ax.set_ylabel(picked[i][1] + "\n행")
                if i == 2:
                    ax.set_xlabel("열")
        fig.colorbar(absolute, ax=axes[:, :2], shrink=0.70, label="대역 파워 (dB)")
        fig.colorbar(difference, ax=axes[:, 2], shrink=0.70, label="차이 (dB)")
        fig.savefig(out / ("grid-" + cond + ".png"), dpi=155)
        plt.close(fig)
    return picked


def create(run, rows, out):
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    expected = {r["id"] for r in rows}
    if (run / "stop.json").exists() or expected != {
        p.stem for p in (run / "records").glob("*.json")
    }:
        raise ValueError("Incomplete or stopped measurement set")
    real = [r for r in rows if r["kind"] == "real"]
    fake = [r for r in rows if r["kind"] == "fake"]
    if (
        len(real),
        len(fake),
        len(expected),
        len({r["person"] for r in real}),
        sum(r["window"] == 0 for r in real),
    ) != (85, 33, 118, 17, 17):
        raise ValueError("Report requires the frozen reduced-round inventory")
    records = {k: load(run / "records" / (k + ".json")) for k in expected}
    coverage = []
    for row in rows:
        a = load(run / "faces" / (row["id"] + ".json"))
        key = row["id"]
        rec = records[key]
        if "audit_sha256" in rec and rec["audit_sha256"] != digest(
            run / "faces" / (key + ".json")
        ):
            raise ValueError("Detection and measurement records differ")
        if len(a["indices"]) != 120 or any(
            c["count"] != 120 for c in rec["conditions"].values()
        ):
            raise ValueError("Each condition requires 120 samples")
        enc = a["boxes"].count(None)
        small = a["boxes480"].count(None)
        coverage.append(
            dict(
                window=row["id"],
                kind=row["kind"],
                samples=len(a["indices"]),
                enc_misses=enc,
                re480_direct_misses=small,
                excluded=enc > 24,
                reason="enc_misses_over_20pct" if enc > 24 else "",
            )
        )
    summary, per, overlap = aggregate(rows, records)
    write_csv(out / "feature-summary.csv", summary)
    write_csv(out / "window-features.csv", per)
    write_csv(out / "face-coverage.csv", coverage)
    write_csv(out / "mouth-overlap.csv", overlap)
    coverage_by_kind = {}
    for kind in ("real", "fake", "all"):
        kindrows = [r for r in coverage if kind == "all" or r["kind"] == kind]
        coverage_by_kind[kind] = [
            sum(r["samples"] for r in kindrows),
            sum(r["enc_misses"] for r in kindrows),
            sum(r["re480_direct_misses"] for r in kindrows),
            sum(r["excluded"] for r in kindrows),
        ]
    picked = plots(out, rows, records, per)
    end = max((run / "records" / (k + ".json")).stat().st_mtime for k in expected)
    start = (
        load(run / "start.json")["start"] if (run / "start.json").is_file() else None
    )
    detection = sum(load(run / "faces" / (k + ".json"))["seconds"] for k in expected)
    measurement = sum(rec["seconds"] for rec in records.values())
    save(
        out / "run-summary.json",
        dict(
            direct_coverage=coverage_by_kind,
            examples=picked,
            wall_seconds=end - start if start else None,
            detection_window_seconds=detection,
            feature_window_seconds=measurement,
        ),
    )
    output = [
        "진짜 17명, 소표본 탐색",
        "===================",
        "",
        "촬영 17명의 원래 25초 구간 17개, 같은 녹화의 추가 비중첩 구간 68개, MuseTalk 1.5 MLX 합성 33건을 사용했다. 전체 118창이며 각 조건에 같은 120개 시각을 균등 배치했다.",
        "",
        "## 조건과 특징",
        "",
        "- enc는 OpenCV BGR24 → libx264 medium CRF 20, re는 동일 해상도의 libx264 veryfast CRF 28, re480은 Lanczos 세로 480px 후 같은 CRF 28이다. ffprobe로 설정과 상대 영상 PTS를 대조했다.",
        "- Y 평면에서 3×3 중앙값 필터를 뺀 부호 있는 잔차를 사용했다. 영역별 2차원 Hann 가중평균을 제거하고 같은 창을 곱한 뒤 FFT 면적·창 제곱합·실수 FFT 대칭을 보정했다. 대역은 0.25 이상 0.5 미만 cyc/px다. 120프레임 선형 파워 평균을 dB로 바꿨다.",
        "- F1은 얼굴 아래 절반의 파워, F2는 아래 절반과 위 40%의 dB 차이, F3은 얼굴과 1.5배 외곽 고리의 dB 차이다. 고리는 화면 안으로 자르고 얼굴을 뺀 상·하·좌·우 띠의 파워를 픽셀 면적으로 가중 평균했다.",
        "- enc에서 MediaPipe Face Landmarker로 직접 검출하고, 실패 프레임은 같은 프레임의 회전·반전 ROI와 BlazeFace로 보완했다. 직접 검출 실패가 24개 이하인 창의 빠진 좌표는 시간축 선형 보간(양끝은 가장 가까운 박스)했다. re·re480에는 상대 좌표를 옮겨 좌·상은 내림, 우·하는 올림했다. 480p 직접 검출은 별도로 기록했다.",
        "- F4는 전체 화면을 8×8로 분할해 각 칸의 평균 파워를 dB로 바꾼 뒤 중앙값(F4a), 최저값−중앙값(F4b), 모집단 표준편차(F4c)를 구했다. dB 변환 하한은 선형 파워 1e−12다. 최저 칸 좌표는 왼쪽 위부터 행·열 1~8이며 동률이면 행 우선 첫 칸이다.",
        "",
        "## 특징별 집계",
        "",
        "합성이 양성이다. AUC는 F1·F2·F3·F4a·F4b에 음의 방향, F4c에 양의 방향을 사용했고 동점에는 0.5를 부여했다. 교차 AUC는 합성마다 같은 사람의 촬영 창을 전부 제외한 순위 비교를 계산한 뒤 합성 창에 같은 가중치를 줬다. 범위 밖 개수는 원래 특징값에 대해 엄격한 <, >로 집계했다.",
        "",
        "| 조건 | 특징 | 사용 촬영 / 합성 | AUC | 자기 사람 제외 AUC | 촬영 최솟값 아래 / 33 | 촬영 최댓값 위 / 33 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in summary:
        output.append(
            f"| {r['condition']} | {r['feature']} | {r['real_scored']} / {r['fake_scored']} | {r['auc']:.4f} | {r['cross_auc']:.4f} | {r['below']} / 33 | {r['above']} / 33 |"
        )
    output += [
        "",
        "## 최저 칸과 입 위치의 겹침",
        "",
        "각 합성의 최저 칸과 직접 검출된 enc 입 박스의 교차 면적이 양수인 프레임을 셌다. 직접 검출 유효 프레임의 절반 이상에서 겹치면 해당 창을 1건으로 집계했다.",
        "",
        "| 조건 | 겹친 합성 / 33 | 위치 확인 불가 |",
        "|---|---:|---:|",
    ]
    for r in overlap:
        output.append(
            f"| {r['condition']} | {r['overlap']} / {r['total']} | {r['unobservable']} |"
        )
    output += [
        "",
        "## 얼굴 검출과 제외",
        "",
        "| 자료 | 표본 프레임 | enc 직접 실패 | re480 직접 실패 | F1~F3 제외 창 |",
        "|---|---:|---:|---:|---:|",
    ]
    for kind, label in (("real", "촬영"), ("fake", "합성"), ("all", "전체")):
        n, e, s, ex = coverage_by_kind[kind]
        output.append(
            f"| {label} | {n:,} | {e:,} ({100 * e / n:.2f}%) | {s:,} ({100 * s / n:.2f}%) | {ex} |"
        )
    excludes = [r for r in coverage if r["excluded"]]
    output += [
        "",
        "제외 기준은 enc 직접 검출 실패 20% 초과다. F4에는 118개 창 전부를 포함했다.",
        "",
    ]
    if excludes:
        for r in excludes:
            output.append(f"- {r['window']} · {r['enc_misses']}/120프레임 검출 실패")
    else:
        output.append("제외된 창은 0개다.")
    output += [
        "",
        "## 그림과 처리 시간",
        "",
        "[진짜·가짜 히스토그램 18개](histograms.png) · [enc 8×8 지도](grid-enc.png) · [re480 8×8 지도](grid-re480.png)",
        "",
        "지도는 대화 순번을 고르게 나눈 세 대화에서 첫 대상의 원래 촬영 구간과 합성 구간을 골랐다. 횡·종축은 각각 열·행이다.",
        "",
        f"창별 누계는 검출 및 480p 준비 {detection / 60:.1f}분, 3조건 스펙트럼 및 재압축 {measurement / 60:.1f}분이었다. 두 단계와 촬영 인코딩은 병행했다.",
    ]
    if start:
        output.append(
            f"촬영 준비 시작부터 마지막 스펙트럼 저장까지 시계상 경과 시간은 {(end - start) / 3600:.2f}시간이다."
        )
    output += [
        "",
        "[특징별 수치](feature-summary.csv) · [창별 특징·최저 칸 좌표](window-features.csv) · [창별 검출·제외 목록](face-coverage.csv) · [입 위치 겹침](mouth-overlap.csv)",
        "",
    ]
    (out / "summary.md").write_text("\n".join(output), encoding="utf-8")


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("run", type=Path)
    ap.add_argument("windows", type=Path)
    ap.add_argument("out", type=Path)
    a = ap.parse_args()
    create(a.run, load(a.windows), a.out)
