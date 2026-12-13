"""규칙 기반 기준선: commonality analysis와 변경 시점 전후 비교.

LLM을 쓰지 않는다. 수율과 공정 경로, 변경 이력만 보고 센서는 보지 않는다. 절차는 세 단계다.
  1. 후보마다 수율 차이가 얼마나 뚜렷한지 구한다.
     - 장비, chamber: 그것을 거친 웨이퍼와 나머지의 격차가 이전 기간보다 얼마나 벌어졌는지
       (원래부터 조금 낮던 장비를 최근 저하의 원인으로 짚지 않기 위해서다).
       전체 제품으로 한 번, 제품마다 한 번씩 본다. 한 제품에서만 생기는 문제는 전체로 보면 다른 제품에 묻힌다.
       제품 하나만 봤을 때가 가장 뚜렷하면 "그 제품에서만"이라는 조건을 붙여 답한다.
     - 최근에 바뀐 recipe: 그 제품의 변경 전후 수율 차이에서 같은 시기 다른 제품의 전후 차이를 뺀 값
  2. 가장 뚜렷한 것이 장비나 chamber면, 그 장비의 정비마다 "정비 전후로 수율이 갈리는 정도"를 구한다.
     그 값이 "가장 잘 갈리는 시점"의 값에 가까우면(maint_ratio) 그 정비를 원인으로 답한다.
     최근에 정비한 장비라는 것만으로는 정비를 답하지 않는다. 수율이 갈리는 시점이 정비와 맞아야 한다.
     전후 비교는 같은 단계의 나머지 웨이퍼와의 격차로 한다 (라인 전체의 변화를 그 장비의 변화로 보지 않기 위해서다).
  3. 뚜렷한 것이 없으면, 전체 수율이 떨어졌는지에 따라 "특정할 수 없음" 또는 "수율 저하 없음"으로 답한다.

알려진 약점: 비교를 하나씩 따로 하고, 가장 뚜렷한 것을 그대로 답한다. 기준에 조금 못 미치는 후보를 다른 각도에서
다시 확인하지 않는다. 개발용 사례에서 틀린 3건이 모두 이 경우다. 한 제품이 특정 장비에서만 나빠졌는데 제품별
commonality의 t가 기준(t_product)에 조금 못 미쳐 "특정할 수 없음"으로 답했다. 세 건 모두 그 장비의 추이를 그 제품으로
좁혀 변화 시점을 보면 뚜렷하게 갈린다 (README의 "기준선" 참고). 센서도 보지 않는다.
"""
from __future__ import annotations

from . import world as W
from .analysis import (CaseData, changepoint, commonality, gap_series, gap_split, overall_drop, rank_t,
                       recipe_impact)

# 개발용 사례로 정한 값 (scripts/tune_baseline.py, README의 "기준선" 참고)
CONFIG = {
    "t_factor": -3.5,         # 이보다 뚜렷하게 낮아야 원인 후보로 본다
    "t_product": -4.5,        # 제품 하나만 볼 때의 기준. 비교 횟수가 세 배가 되고 묶음이 작아져서 더 엄격하게 둔다.
                              # None이면 제품별로는 보지 않는다 (한 번에 한 요인만 보는 원래의 commonality analysis)
    "t_overall": -3.0,        # 전체 수율이 이보다 뚜렷하게 낮으면 수율이 떨어졌다고 본다
    "lookback": 28.0,         # 조사 기간이 끝나기 전 이 기간 안의 recipe 변경과 정비만 본다 (일)
    "maint_ratio": 0.85,      # 정비 전후의 차이가 가장 잘 갈리는 시점의 차이의 이 비율 이상이면 정비를 원인으로 본다
}


def diagnose(data: CaseData, start: float, end: float, cfg: dict | None = None) -> list[dict]:
    """원인 후보를 순위대로 돌려준다 (최대 3개). 각 후보는 {"cause_type", "target_id", "product_id", "reason"}."""
    cfg = {**CONFIG, **(cfg or {})}
    views = [(None, cfg["t_factor"])]                      # (제품, 후보로 보는 기준)
    if cfg["t_product"] is not None:
        views += [(product, cfg["t_product"]) for product in sorted(data.spec_low)]
    best = {}   # (유형, 대상) → 후보. 같은 대상이 여러 번 걸리면 가장 뚜렷한 것을 남긴다
    for level in ("equipment", "chamber"):
        for product, limit in views:
            for row in commonality(data, level, start, end, product=product):
                t = rank_t(row)
                if t is None or t > limit or (level, row["id"]) in best and best[(level, row["id"])]["t"] <= t:
                    continue
                scope = f" for product {product}" if product else ""
                if row["t_change"] is not None:
                    why = (f"the yield gap of wafers through {row['id']}{scope} widened by {-row['change']:.1f} points "
                           f"versus the earlier period (t={row['t_change']:.1f})")
                else:
                    why = f"wafers through {row['id']}{scope} are {-(row['diff'] or 0):.1f} points lower than the rest"
                best[(level, row["id"])] = {"cause_type": level, "target_id": row["id"], "product_id": product,
                                            "t": t, "reason": why}
    found = list(best.values())
    for rid, _step, _product, version, effective, _note in data.recipes:
        if version > 1 and W.to_day(effective) >= end - cfg["lookback"]:
            imp = recipe_impact(data, rid, start)
            if imp and imp["t"] is not None and imp["t"] <= cfg["t_factor"]:
                found.append({"cause_type": "recipe", "target_id": rid, "product_id": None, "t": imp["t"],
                              "reason": f"after the change to {rid}, yield of that product fell {-imp['diff']:.1f} "
                                        f"points more than other products over the same time (t={imp['t']:.1f})"})
    found.sort(key=lambda f: (f["t"], f["target_id"]))

    if not found:
        drop = overall_drop(data, start, end)
        if drop["t"] is not None and drop["t"] <= cfg["t_overall"]:
            return [{"cause_type": "unknown", "target_id": None, "product_id": None,
                     "reason": f"yield got worse in the window (t={drop['t']:.1f}) but no equipment, chamber or "
                               "recipe change stands out"}]
        return [{"cause_type": "none", "target_id": None, "product_id": None,
                 "reason": "no significant yield drop in the window"}]

    out = []
    top = found[0]
    if top["cause_type"] in ("equipment", "chamber"):
        equip = top["target_id"] if top["cause_type"] == "equipment" else data.chamber_equip[top["target_id"]]
        series = gap_series(data, top["cause_type"], top["target_id"], start, top["product_id"])
        sharpest = changepoint(series) if series else None
        splits = []
        for m in data.maintenance:
            if series and m[1] == equip and W.to_day(m[4]) >= end - cfg["lookback"]:
                s = gap_split(series, W.to_day(m[4]))
                if s:
                    splits.append((s["t"], m))
        if sharpest and splits:
            t, event = min(splits, key=lambda x: (x[0], x[1][0]))
            if t <= cfg["t_factor"] and t <= cfg["maint_ratio"] * sharpest["t"]:
                out.append({"cause_type": "maintenance", "target_id": event[0], "product_id": None,
                            "reason": f"yield through {top['target_id']} is lower after maintenance {event[0]} "
                                      f"ended at {event[4]} than before it (t={t:.1f})"})
    out += [{k: f[k] for k in ("cause_type", "target_id", "product_id", "reason")} for f in found]
    return out[:3]
