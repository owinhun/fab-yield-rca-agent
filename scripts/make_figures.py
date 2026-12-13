"""README용 그림 (figures/).

    python scripts/make_figures.py          # matplotlib 필요. 예시 그림에는 test 사례 DB가 있어야 한다

- figures/accuracy_by_type.png : 원인 유형별 1순위 정확도, 방법 세 가지 (test 120건)
- figures/example_case.png     : 사례 하나의 데이터 (챔버 드리프트): 처리 날짜별 수율과 그 챔버의 센서 값
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib
import numpy as np

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fabagent import world as W  # noqa: E402
from fabagent.analysis import CaseData  # noqa: E402
from fabagent.cases import db_path, load_cases  # noqa: E402

OUT = ROOT / "figures"
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"    # 범주 색 1~3번 (색각 이상 검증된 기본 팔레트)
INK, INK2, GRID, SHADE = "#191919", "#666666", "#e6e6e6", "#f3f3f3"
KINDS = [
    ("chamber_drift", "Chamber\ndrift"),
    ("recipe_change", "Recipe\nchange"),
    ("maintenance_offset", "Maintenance\noffset"),
    ("product_equipment", "Product ×\nequipment"),
    ("sensor_only", "Sensor-only\n(trap)"),
    ("unexplained", "Unexplained\n(trap)"),
]
EXAMPLE = "test-019"


def _style(ax) -> None:
    ax.yaxis.grid(True, color=GRID, zorder=0)
    ax.set_axisbelow(True)
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(INK2)
    ax.tick_params(axis="y", colors=INK2, length=0)
    ax.tick_params(axis="x", colors=INK, length=0)


def _per_kind(path: Path) -> dict:
    hits, n = {}, {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        n[r["kind"]] = n.get(r["kind"], 0) + 1
        hits[r["kind"]] = hits.get(r["kind"], 0) + bool(r["top1"])
    return {k: 100 * hits[k] / n[k] for k in n}


def accuracy_by_type() -> Path:
    base = json.loads((ROOT / "results/baseline/test.eval.json").read_text())["by_kind"]
    methods = [
        ("Rule-based baseline", BLUE, {k: 100 * v["top1"] for k, v in base.items()}),
        ("LLM, no tools", AQUA, _per_kind(ROOT / "results/qwen3_8b/test/no_tools.eval_items.jsonl")),
        ("LLM agent with tools", ORANGE, _per_kind(ROOT / "results/qwen3_8b/test/agent.eval_items.jsonl")),
    ]
    fig, ax = plt.subplots(figsize=(9, 4.2), dpi=200)
    w = 0.26
    for j, (name, color, acc) in enumerate(methods):
        xs = np.arange(len(KINDS)) + (j - 1) * (w + 0.02)
        vals = [acc[k] for k, _ in KINDS]
        ax.bar(xs, vals, width=w, color=color, label=name, zorder=2)
        for x, v in zip(xs, vals):
            if name.startswith("LLM agent") or v == 0:   # 에이전트 값, 그리고 막대가 보이지 않는 0
                ax.text(x, v + 1.5, f"{v:.0f}", ha="center", va="bottom", fontsize=8, color=INK)
    ax.set_xticks(np.arange(len(KINDS)), [lab for _, lab in KINDS], fontsize=9)
    ax.set_ylim(0, 110)
    ax.set_yticks(range(0, 101, 20))
    ax.set_ylabel("Top-1 accuracy (%)", color=INK2)
    _style(ax)
    ax.legend(loc="upper left", bbox_to_anchor=(0, 1.13), ncol=3, frameon=False, fontsize=9)
    ax.set_title("Accuracy by root-cause type (120 held-out cases, 20 per type)", loc="left",
                 color=INK, fontsize=11, pad=28)
    fig.text(0.01, 0.01, "Numbers: agent accuracy. The rule-based baseline encodes the six types the data "
             "was generated from, so it is an upper reference.", color=INK2, fontsize=8)
    fig.tight_layout(rect=(0, 0.04, 1, 1))
    out = OUT / "accuracy_by_type.png"
    fig.savefig(out, facecolor="white")
    plt.close(fig)
    return out


def _daily(day: np.ndarray, val: np.ndarray, lo: float, hi: float) -> tuple[np.ndarray, np.ndarray]:
    xs, ys = [], []
    for d in range(int(np.floor(lo)), int(np.ceil(hi))):
        m = (day >= d) & (day < d + 1)
        if m.sum() >= 3:
            xs.append(d + 0.5)
            ys.append(val[m].mean())
    return np.array(xs), np.array(ys)


def example_case() -> Path:
    case = next(c for c in load_cases("test") if c["case_id"] == EXAMPLE)
    truth = case["truth"]
    data = CaseData(db_path("test", EXAMPLE))
    chamber, equip, sensor = truth["target_id"], truth["equipment_id"], truth["sensor"]
    step = data.step_of("chamber", chamber)
    onset, win0, win1 = W.to_day(truth["onset_time"]), W.to_day(case["window_start"]), W.to_day(case["window_end"])
    proc = data.proc_day[step]
    ch_col = data.path[step][:, 1]
    eq_col = data.path[step][:, 0]
    res = data.residual(win0)
    groups = [
        (f"Wafers through {chamber}", ORANGE, ch_col == chamber),
        (f"Other chamber(s) of {equip}", AQUA, (eq_col == equip) & (ch_col != chamber)),
        ("All other wafers at this step", BLUE, (eq_col != equip) & ~np.isnan(proc)),
    ]
    lo, hi = np.nanmin(proc), win1
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(9, 5.6), dpi=200, sharex=True,
                                 gridspec_kw={"height_ratios": [3, 2]})
    for ax in (a1, a2):
        ax.axvspan(win0, win1, color=SHADE, zorder=0)
        ax.axvline(onset, color=INK2, linestyle="--", linewidth=1, zorder=1)
        _style(ax)
    for name, color, m in groups:
        x, y = _daily(proc[m], res[m], lo, hi)
        a1.plot(x, y, color=color, linewidth=2, label=name, zorder=3)
    a1.set_ylabel("Yield vs. product\nbaseline (%p)", color=INK2)
    a1.legend(loc="lower left", frameon=False, fontsize=8.5)
    a1.text(onset + 0.2, a1.get_ylim()[1], "drift starts\n(planted, hidden from the agent)", va="top",
            fontsize=8, color=INK2)
    a1.text(win0 + 0.2, a1.get_ylim()[0], "investigation window", va="bottom", fontsize=8, color=INK2)

    chambers = sorted(c for c, e in data.chamber_equip.items() if e == equip)
    for c in chambers:
        s = data.sensors.get((c, sensor))
        if s is None:
            continue
        x, y = _daily(s[:, 0], s[:, 1], lo, hi)
        a2.plot(x, y, color=ORANGE if c == chamber else AQUA, linewidth=2, zorder=3)
    a2.set_ylabel(f"{sensor} sensor\n(daily mean)", color=INK2)
    ticks = np.arange(np.ceil(lo), hi + 0.01, 7)
    a2.set_xticks(ticks, [W.to_time(t).strftime("%m-%d") for t in ticks])
    a2.set_xlabel("Processing date at this step", color=INK2)
    a1.set_title(f"One synthetic case: a drifting chamber ({EXAMPLE}). "
                 "The agent has to find this through tools.", loc="left", color=INK, fontsize=10.5)
    fig.tight_layout()
    out = OUT / "example_case.png"
    fig.savefig(out, facecolor="white")
    plt.close(fig)
    return out


def main() -> None:
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10})
    OUT.mkdir(exist_ok=True)
    print(accuracy_by_type())
    print(example_case())


if __name__ == "__main__":
    main()
