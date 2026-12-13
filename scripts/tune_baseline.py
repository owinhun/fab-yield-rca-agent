"""기준선의 기준값을 개발용 사례로 정한다 (결과표용 사례로는 돌리지 않는다).

    python scripts/tune_baseline.py

여러 조합을 개발용 사례에 돌려 1순위 적중률이 가장 높은 것을 보여준다. 고른 값은 src/fabagent/baseline.py의
CONFIG에 직접 적는다.

끝에는 "변화 시점" 통계(yield_trend 도구가 보여주고 기준선이 정비를 가릴 때 쓰는 값)가 원인 장비가 없는 사례에서
우연히 얼마나 자주 뚜렷하게 나오는지 보여준다. 가능한 모든 시점 가운데 가장 뚜렷한 것을 고른 값이라, 한 시점만 본
t와 같은 기준(t_factor)으로 읽으면 오판정이 잦다. 도구는 그래서 t_product와 같은 엄격한 기준을 안내한다.
"""
from __future__ import annotations

import itertools
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import fabagent.baseline as baseline  # noqa: E402
from fabagent import world as W  # noqa: E402
from fabagent.analysis import CaseData, changepoint, commonality, gap_series  # noqa: E402
from fabagent.baseline import CONFIG, diagnose  # noqa: E402
from fabagent.cases import db_path, load_cases  # noqa: E402
from fabagent.scoring import equip_lookup, score_case  # noqa: E402

GRID = {
    "t_factor": [-3.5, -4.0, -4.5, -5.0],
    "t_product": [None, -3.5, -4.0, -4.5, -5.0, -5.5],   # None: 제품별로는 보지 않는다
    "t_overall": [-2.5, -3.0, -3.5],
    "maint_ratio": [0.8, 0.85, 0.9],
}


def run_case(case: dict) -> dict:
    """사례 하나에 모든 조합을 돌린다 (DB는 한 번만 읽는다)."""
    data = CaseData(db_path("dev", case["case_id"]))
    lookup = equip_lookup(data.chamber_equip, data.maintenance)
    start, end = W.to_day(case["window_start"]), W.to_day(case["window_end"])
    # 장비별 비교는 기준값과 무관하므로 사례마다 한 번만 계산해서 모든 조합이 같이 쓴다
    memo = {}

    def cached(data_, level, start_, end_, product=None):
        if (level, product) not in memo:
            memo[(level, product)] = commonality(data_, level, start_, end_, product=product)
        return memo[(level, product)]

    baseline.commonality = cached
    out = {}
    for combo in itertools.product(*GRID.values()):
        cfg = dict(zip(GRID, combo))
        out[combo] = score_case(case["truth"], diagnose(data, start, end, cfg), lookup)["top1"]
    quiet = []   # 장비가 원인이 아닌 사례에서 장비마다 구한 변화 시점의 t
    if case["truth"].get("equipment_id") is None:
        for eq in sorted(data.equip_step):
            series = gap_series(data, "equipment", eq, start)
            found = changepoint(series) if series else None
            if found:
                quiet.append(found["t"])
    return {"kind": case["kind"], "hits": out, "quiet": quiet}


def main():
    cases = load_cases("dev")
    with ProcessPoolExecutor(16) as pool:
        results = list(pool.map(run_case, cases))
    total, by_kind = defaultdict(int), defaultdict(lambda: defaultdict(int))
    for r in results:
        for combo, hit in r["hits"].items():
            total[combo] += hit
            by_kind[combo][r["kind"]] += hit
    kinds = sorted({r["kind"] for r in results})
    current = tuple(CONFIG[k] for k in GRID)
    ranked = sorted(total, key=lambda c: (-total[c], c))
    print(f"개발용 {len(cases)}건, 조합 {len(ranked)}개. 1순위 적중 수가 많은 순:")
    print("  " + " ".join(f"{k:>12s}" for k in GRID) + "   적중  " + " ".join(k[:10] for k in kinds))
    for combo in ranked[:12]:
        print("  " + " ".join(f"{str(v):>12s}" for v in combo) + f"   {total[combo]:4d}  "
              + " ".join(f"{by_kind[combo][k]:10d}" for k in kinds))
    # 값 하나만 바꿨을 때 (나머지는 지금 CONFIG 그대로)
    for i, key in enumerate(GRID):
        line = [f"{v}: {total[current[:i] + (v,) + current[i + 1:]]}" for v in GRID[key]
                if current[:i] + (v,) + current[i + 1:] in total]
        print(f"  {key}만 바꾸면  " + ",  ".join(line))
    print(f"지금 CONFIG {current}: {total.get(current, '(조합 목록에 없음)')}")

    print("변화 시점의 t가 기준보다 낮게 나온 장비의 비율 (장비가 원인이 아닌 유형의 모든 장비):")
    for kind in kinds:
        ts = [t for r in results if r["kind"] == kind for t in r["quiet"]]
        if ts:
            rates = "  ".join(f"t <= {limit}: {sum(t <= limit for t in ts):3d}/{len(ts)} ({100 * sum(t <= limit for t in ts) / len(ts):.1f}%)"
                              for limit in (CONFIG["t_factor"], CONFIG["t_product"]))
            print(f"  {kind:20s} {rates}")


if __name__ == "__main__":
    main()
