"""사례 생성기: 정상 공정 데이터를 만들고 이상 시나리오 하나를 심는다.

사례 하나는 SQLite DB 하나다. 같은 (seed, 유형)이면 항상 같은 DB가 나온다.
정답(심어 둔 원인)은 DB에 넣지 않고 따로 돌려준다. DB만 보고는 어떤 유형인지 알 수 없어야 한다.

원칙: 원인은 평범한 사건 가운데 하나여야 한다. 원인인 정비는 정비 일정에 있는 정비 중 하나이고, 원인 장비의
정비 일정도 다른 장비와 같다. 이상이 시작될 무렵의 recipe 변경은 어느 유형에나 있다. 원인만 일정에서 튀면
수율을 조사하지 않고 일정만 봐도 답이 나온다 (scripts/audit_shortcuts.py가 이것을 확인한다).

유형 6가지
  chamber_drift      chamber 하나의 센서가 서서히 틀어지고, 그 chamber를 거친 웨이퍼의 수율이 떨어진다
  recipe_change      recipe 새 버전이 적용된 뒤 그 제품의 수율이 떨어진다
  maintenance_offset 정비 뒤에 장비의 센서 값이 계단처럼 바뀌고, 그 장비를 거친 웨이퍼의 수율이 떨어진다
  product_equipment  특정 제품이 특정 장비를 거칠 때만 수율이 떨어진다 (센서에는 흔적이 없다)
  sensor_only        (함정) 센서는 틀어지지만 수율에는 영향이 없다. 정답은 "수율 저하 없음"
  unexplained        (함정) 수율은 떨어지지만 DB에 기록된 어떤 요인과도 관련이 없다. 정답은 "특정할 수 없음"
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from . import world as W
from .analysis import drop_statistic, lot_means, welch_t
from .db import TABLES, write_db

KINDS = ["chamber_drift", "recipe_change", "maintenance_offset", "product_equipment", "sensor_only", "unexplained"]
CAUSE_TYPE = {"chamber_drift": "chamber", "recipe_change": "recipe", "maintenance_offset": "maintenance",
              "product_equipment": "equipment", "sensor_only": "none", "unexplained": "unknown"}

# 난이도를 정하는 값들. 개발용 사례로 정한 뒤 고정했다 (README의 "난이도" 참고).
# 결과표용 사례를 만든 뒤에는 바꾸지 않는다. 바꾸면 사례의 해시가 달라져 테스트가 알려 준다.
PARAMS = {
    "onset_day": (36.0, 45.0),          # 이상이 시작되는 날 (조사 기간은 42일째부터)
    "drift_ramp_days": (4.0, 8.0),      # 센서가 다 틀어지기까지 걸리는 기간
    "drift_sigma": (4.0, 7.0),          # 다 틀어졌을 때의 크기 (웨이퍼 간 표준편차의 몇 배)
    "drift_penalty": (4.0, 10.0),       # 다 틀어졌을 때의 수율 손실 (%p)
    "step_penalty": (2.0, 6.0),         # recipe 변경, 정비 뒤의 수율 손실
    "combo_penalty": (4.0, 10.0),       # 제품과 장비 조합의 수율 손실
    "offset_sigma": (3.0, 6.0),         # 정비 뒤 센서가 계단처럼 바뀌는 크기
    "unexplained_onset_day": (34.0, 42.0),
    "unexplained_fraction": (0.35, 0.6),  # 원인 불명 사례에서 수율이 떨어지는 lot의 비율
    "unexplained_penalty": (3.0, 7.0),
    "lot_sigma": 2.0,                   # lot 사이의 수율 편차
    "wafer_sigma": 2.0,                 # 같은 lot 안 웨이퍼 사이의 편차
    "tool_yield_sigma": 0.3,            # 장비마다 원래 있는 작은 수율 차이
    "benign_drift_prob": 0.4,           # 수율과 무관한 센서 drift를 다른 chamber에 하나 더 넣을 확률
    "benign_offset_prob": 0.045,        # 평범한 정비 뒤에 수율과 무관한 센서 변화가 생길 확률
    # lot은 같은 라인(같은 번호)의 장비를 계속 쓰는 경향이 있다. 그래서 한 장비에 문제가 생기면 같은 라인의
    # 다른 단계 장비들도 수율이 낮아 보인다. 수율만 봐서는 어느 단계가 원인인지 가리기 어려워진다.
    "line_affinity": 0.75,              # 단계마다 자기 라인의 장비를 쓸 확률
    "product_line_bonus": 1.0,          # 제품마다 자주 쓰는 라인이 하나 있다 (그 라인의 가중치에 더하는 값)
    # 정비 간격. 폭을 넓게 둬서 한 장비에 최근 정비가 두 건 있는 경우도 나오게 한다 (어느 정비인지 시점으로 가려야 한다)
    "maint_interval_days": (8.0, 40.0),
    # 원인 장비에는 이상이 시작된 때의 앞뒤 이 기간(일) 안에 끝난 정비가 없다. 겹치면 무엇이 원인인지 데이터로 가릴 수 없다.
    # 그 밖의 때에는 원인 장비에도 평범한 정비가 있다 ("최근에 정비한 장비이니 정비가 원인"이라는 추측은 통하지 않는다)
    "maint_clear_days": 5.0,
    # 아래 조건에 맞지 않으면 다시 만든다. 심어 둔 원인이 데이터에서 실제로 보여야 풀 수 있는 문제가 된다.
    "min_affected_wafers": 30,          # 조사 기간에 영향을 받은 웨이퍼 수
    "max_slice_t": -4.0,                # 영향을 받은 웨이퍼와 나머지의 수율 차이가 이만큼은 뚜렷해야 한다
    "min_affected_lots": 15,
    # 요청은 "수율이 떨어졌는지 확인하라"이다. 원인을 심은 사례는 그 저하가 전체 수율에서 보여야 하고,
    # 수율 영향이 없는 함정 사례는 전체 수율이 떨어지지 않은 것이 분명해야 한다.
    "drop_t_real": -3.0,
    "drop_t_none": -1.5,
}

REQUEST = ("Today is {as_of}. Check whether the yield of wafers tested in the last 14 days "
           "({start} to {end}) dropped compared with the earlier period. If it did, investigate "
           "the likely causes and report them.")


def _pick(rng, seq):
    return seq[int(rng.integers(len(seq)))]


def _simulate(rng: np.random.Generator, kind: str) -> dict:
    P = PARAMS
    window_start = W.N_DAYS - W.WINDOW_DAYS

    # ---- 1. 장비와 chamber -----------------------------------------------------
    equip = []       # {"id", "step", "k", "weight", "yield_offset"}
    for si, (_, _, code, _) in enumerate(W.STEPS):
        weights = rng.permutation([1.0, 0.8, 0.55])
        for k in range(W.TOOLS_PER_STEP):
            equip.append({"id": W.equipment_id(code, k), "step": si, "k": k, "weight": float(weights[k]),
                          "yield_offset": float(rng.normal(0, P["tool_yield_sigma"]))})
    by_step = [[e for e in equip if e["step"] == si] for si in range(len(W.STEPS))]
    line_probs = {}  # 제품 → lot이 각 라인에 배정될 확률
    for prod, *_ in W.PRODUCTS:
        w = np.ones(W.TOOLS_PER_STEP)
        w[int(rng.integers(W.TOOLS_PER_STEP))] += P["product_line_bonus"]
        line_probs[prod] = w / w.sum()

    # chamber와 센서마다: 원래의 작은 차이, 계단형 변화 목록, drift 목록 (모두 표준편차 단위)
    state = {}
    for e in equip:
        for c in range(W.CHAMBERS_PER_TOOL):
            for name, *_ in W.STEPS[e["step"]][3]:
                state[(W.chamber_id(e["id"], c), name)] = {"offset": float(rng.normal(0, 0.5)), "steps": [], "drifts": []}

    def add_step_shift(e, sensor, day, delta):
        for c in range(W.CHAMBERS_PER_TOOL):
            state[(W.chamber_id(e["id"], c), sensor)]["steps"].append((day, delta))

    # ---- 2. 정비 이력 -------------------------------------------------------------
    # 장비마다 정해진 범위의 간격으로 정비한다. 시각은 모두 분 단위로 맞춘다 (W.snap). DB에 적힌 시각으로 비교해도
    # 여기서의 비교와 결과가 같아야 한다.
    maint = []       # {"eq", "start", "end", "type", "note", "culprit"}
    for e in equip:
        t = float(rng.uniform(0, 30))
        while t < W.N_DAYS - 0.5:
            mtype = W.MAINT_TYPES[int(rng.choice(len(W.MAINT_TYPES), p=[0.4, 0.25, 0.2, 0.15]))]
            ev = {"eq": e["id"], "start": W.snap(t), "end": W.snap(t + float(rng.uniform(3, 10)) / 24), "type": mtype,
                  "note": _pick(rng, W.MAINT_NOTES[mtype]), "culprit": False}
            maint.append(ev)
            for name, *_ in W.STEPS[e["step"]][3]:               # 정비 뒤에는 센서 값이 조금씩 달라진다
                add_step_shift(e, name, ev["end"], float(rng.normal(0, 0.3)))
            if rng.random() < P["benign_offset_prob"]:           # 수율과 무관하게 크게 바뀌기도 한다
                add_step_shift(e, _pick(rng, W.STEPS[e["step"]][3])[0], ev["end"],
                               float(rng.uniform(2, 4)) * (1 if rng.random() < 0.5 else -1))
            t += float(rng.uniform(*P["maint_interval_days"]))
    ends = {e["id"]: [m["end"] for m in maint if m["eq"] == e["id"]] for e in equip}

    def no_maintenance(e, lo: float, hi: float) -> bool:
        """그 장비에 [lo, hi] 사이에 끝난 정비가 없는지."""
        return not any(lo <= end <= hi for end in ends[e["id"]])

    # ---- 3. 시나리오 --------------------------------------------------------------
    # 원인 장비와 원인 정비는 위의 일정을 건드리지 않고 고른다 (머리말의 원칙).
    clear = P["maint_clear_days"]
    sc = {"kind": kind, "onset": W.snap(float(rng.uniform(*P["onset_day"])))}
    culprit = None   # 원인 장비 (있을 때)
    if kind in ("chamber_drift", "sensor_only"):
        ramp = float(rng.uniform(*P["drift_ramp_days"]))
        # 센서가 틀어지기 직전과 틀어지는 동안에 정비가 없는 장비에서 고른다
        free = [e for e in equip if no_maintenance(e, sc["onset"] - clear, sc["onset"] + ramp + clear / 2)]
        if not free:
            return {"valid": False}
        culprit = _pick(rng, free)
        sc.update(chamber=W.chamber_id(culprit["id"], int(rng.integers(W.CHAMBERS_PER_TOOL))),
                  sensor=_pick(rng, W.STEPS[culprit["step"]][3])[0], ramp=ramp,
                  sigma=float(rng.uniform(*P["drift_sigma"])) * (1 if rng.random() < 0.5 else -1),
                  penalty=float(rng.uniform(*P["drift_penalty"])) if kind == "chamber_drift" else 0.0)
        state[(sc["chamber"], sc["sensor"])]["drifts"].append((sc["onset"], sc["ramp"], sc["sigma"]))
    elif kind == "recipe_change":
        sc.update(step=int(rng.integers(len(W.STEPS))),
                  product=W.PRODUCTS[int(rng.choice(len(W.PRODUCTS), p=[p[3] for p in W.PRODUCTS]))][0],
                  penalty=float(rng.uniform(*P["step_penalty"])))
    elif kind == "maintenance_offset":
        # 일정에 있는 정비 가운데 이상이 시작될 수 있는 기간에 끝난 것 하나가 원인이다
        events = [m for m in maint if P["onset_day"][0] <= m["end"] <= P["onset_day"][1]]
        if not events:
            return {"valid": False}
        event = _pick(rng, events)
        event["culprit"] = True
        culprit = next(e for e in equip if e["id"] == event["eq"])
        sc.update(onset=event["end"], sensor=_pick(rng, W.STEPS[culprit["step"]][3])[0],
                  sigma=float(rng.uniform(*P["offset_sigma"])) * (1 if rng.random() < 0.5 else -1),
                  penalty=float(rng.uniform(*P["step_penalty"])))
        add_step_shift(culprit, sc["sensor"], sc["onset"], sc["sigma"])
    elif kind == "product_equipment":
        free = [e for e in equip if no_maintenance(e, sc["onset"] - clear, sc["onset"] + clear)]
        if not free:
            return {"valid": False}
        culprit = _pick(rng, free)
        sc.update(product=_pick(rng, W.PRODUCTS)[0], penalty=float(rng.uniform(*P["combo_penalty"])))
    elif kind == "unexplained":
        sc.update(onset=W.snap(float(rng.uniform(*P["unexplained_onset_day"]))),
                  fraction=float(rng.uniform(*P["unexplained_fraction"])),
                  penalty=float(rng.uniform(*P["unexplained_penalty"])))
    else:
        raise ValueError(kind)
    onset = sc["onset"]
    maint.sort(key=lambda m: (m["start"], m["eq"]))
    for i, m in enumerate(maint):
        m["id"] = f"MT-{i + 1:04d}"
    down = {e["id"]: [(m["start"], m["end"]) for m in maint if m["eq"] == e["id"]] for e in equip}

    # ---- 4. recipe 버전 -----------------------------------------------------------
    changes = []     # (날, 단계 index, 제품, 원인 여부)
    if kind == "recipe_change":
        changes.append((onset, sc["step"], sc["product"], True))
    n_changes = int(rng.integers(2, 5))   # 원인인 것을 포함해 모두 2~4건. 건수로 유형을 짐작할 수 없게 한다
    for _ in range(200):
        if len(changes) >= n_changes:
            break
        # 첫 번째 변경은 이상이 시작될 수 있는 기간에 둔다 (recipe_change에서는 원인이 그 자리다). 그 무렵의 recipe 변경이
        # 어느 유형에나 있어야, 그런 변경이 있다는 것만으로 유형을 짐작할 수 없다. 나머지는 기간 전체에 흩어 둔다
        day = W.snap(float(rng.uniform(*P["onset_day"]) if not changes else rng.uniform(5, 52)))
        si, prod = int(rng.integers(len(W.STEPS))), _pick(rng, W.PRODUCTS)[0]
        # 정답이 모호해지는 변경은 넣지 않는다. lot이 첫 단계에서 마지막 단계까지 가는 데 이틀쯤 걸리므로, 다른 단계의
        # 변경이라도 며칠 안쪽이면 영향을 받는 lot이 거의 같아진다 (그래서 "같은 때"를 넉넉하게 잡는다)
        same_time = abs(day - onset) < clear + 2.5
        if kind == "recipe_change" and prod == sc["product"] and (si == sc["step"] or same_time):
            continue   # 원인 recipe와 같은 제품의 변경이 같은 때에 또 있으면 어느 쪽이 원인인지 가릴 수 없다
        if kind == "product_equipment" and prod == sc["product"] and same_time:
            continue   # 그 제품의 recipe가 같은 때에 바뀌면 "새 recipe가 그 장비와 안 맞는다"는 설명과 가릴 수 없다
        # 원인 불명 사례에는 이런 제외 조건이 없다. 모든 제품의 수율이 같이 떨어지므로, 그 무렵에 바뀐 recipe가 있어도
        # 그 제품만 더 떨어지지는 않는다 (change_impact로 가려진다). 제외하면 "그 무렵 변경이 없는 사례는 원인 불명"이 된다
        changes.append((day, si, prod, False))
    changes.sort()
    recipes = []     # {"id", "step", "product", "version", "from", "note", "shift"}
    versions = {}    # (단계 index, 제품) → [(적용 시작일, recipe id)]
    for si, (_, _, code, _) in enumerate(W.STEPS):
        for prod, *_ in W.PRODUCTS:
            rid = f"RCP-{code}-{prod}-v1"
            recipes.append({"id": rid, "step": si, "product": prod, "version": 1, "from": 0.0,
                            "note": "initial release", "shift": None, "culprit": False})
            versions[(si, prod)] = [(0.0, rid)]
    for day, si, prod, is_culprit in changes:
        v = len(versions[(si, prod)]) + 1
        rid = f"RCP-{W.STEPS[si][2]}-{prod}-v{v}"
        shift = None
        if rng.random() < 0.5:   # 새 버전은 설정값이 달라서 센서 값이 조금 옮겨 가기도 한다
            shift = (_pick(rng, W.STEPS[si][3])[0], float(rng.uniform(1.5, 3)) * (1 if rng.random() < 0.5 else -1))
        recipes.append({"id": rid, "step": si, "product": prod, "version": v, "from": day,
                        "note": _pick(rng, W.RECIPE_NOTES), "shift": shift, "culprit": is_culprit})
        versions[(si, prod)].append((day, rid))
    recipe_shift = {r["id"]: r["shift"] for r in recipes if r["shift"]}
    culprit_recipe = next((r["id"] for r in recipes if r["culprit"]), None)

    # ---- 5. 수율과 무관한 센서 drift (방해 요인) -----------------------------------
    # 유형과 무관하게 같은 확률로, 원인 drift와 같은 시기와 크기로 넣는다 (원인 장비가 아닌 장비에)
    benign_drift = None
    if rng.random() < P["benign_drift_prob"]:
        e = _pick(rng, [x for x in equip if culprit is None or x["id"] != culprit["id"]])
        benign_drift = {"chamber": W.chamber_id(e["id"], int(rng.integers(W.CHAMBERS_PER_TOOL))),
                        "sensor": _pick(rng, W.STEPS[e["step"]][3])[0], "onset": float(rng.uniform(*P["onset_day"]))}
        state[(benign_drift["chamber"], benign_drift["sensor"])]["drifts"].append(
            (benign_drift["onset"], float(rng.uniform(*P["drift_ramp_days"])),
             float(rng.uniform(*P["drift_sigma"])) * (1 if rng.random() < 0.5 else -1)))

    def deviation(chamber: str, sensor: str, t: float) -> float:
        """목표값에서 벗어난 정도 (표준편차 단위, 잡음 제외)."""
        s = state[(chamber, sensor)]
        d = s["offset"] + sum(delta for day, delta in s["steps"] if t >= day)
        return d + sum(mag * min(max((t - t0) / ramp, 0.0), 1.0) for t0, ramp, mag in s["drifts"])

    # ---- 6. lot을 흘려 보낸다 ------------------------------------------------------
    n_lots = W.LOTS_PER_DAY * W.N_DAYS
    starts = np.sort(rng.uniform(0, W.N_DAYS, n_lots))
    mix = [p[3] for p in W.PRODUCTS]
    base = {p[0]: p[2] for p in W.PRODUCTS}
    lots, wafers, history, sensors, alarms, yields = [], [], [], [], [], []
    n_affected_lots = 0
    tested = []      # 검사가 끝난 웨이퍼: (lot 번호, 제품 평균을 뺀 수율, 심어 둔 손실, 조사 기간에 검사됐는지)
    for li, start in enumerate(starts):
        lot_id = f"L{li + 1:04d}"
        prod = W.PRODUCTS[int(rng.choice(len(W.PRODUCTS), p=mix))][0]
        line = int(rng.choice(W.TOOLS_PER_STEP, p=line_probs[prod]))
        lot_effect = float(rng.normal(0, P["lot_sigma"]))
        lot_penalty = sc["penalty"] if (kind == "unexplained" and W.snap(float(start)) >= onset
                                        and rng.random() < sc["fraction"]) else 0.0
        penalty = [lot_penalty] * W.WAFERS_PER_LOT
        tool_effect = 0.0
        t = float(start)
        finished = True
        for si, (step_id, _, _, step_sensors) in enumerate(W.STEPS):
            t += float(rng.uniform(2, 8)) / 24                       # 대기
            dur = float(rng.uniform(1.0, 2.0)) / 24                  # lot 하나를 처리하는 시간
            tools = by_step[si]
            while True:   # 처리하는 동안 정비가 잡혀 있지 않은 장비만 쓴다
                blocked = {e["id"]: [b for a, b in down[e["id"]] if a < t + dur and t < b] for e in tools}
                up = [e for e in tools if not blocked[e["id"]]]
                if up:
                    break
                t = min(b for ends in blocked.values() for b in ends)   # 전부 정비 중이면 가장 먼저 끝나는 것을 기다린다
            if t >= W.N_DAYS - 0.1:                                  # 기준 시각까지 이 단계를 마치지 못하는 lot
                finished = False
                break
            home = next((e for e in up if e["k"] == line), None)
            if home is not None and rng.random() < P["line_affinity"]:
                eq = home
            else:
                w = np.array([e["weight"] for e in up])
                eq = up[int(rng.choice(len(up), p=w / w.sum()))]
            tool_effect += eq["yield_offset"]
            for wi in range(W.WAFERS_PER_LOT):
                wafer_id = f"{lot_id}-W{wi + 1}"
                ch = W.chamber_id(eq["id"], int(rng.integers(W.CHAMBERS_PER_TOOL)))
                begin = t + (wi // 2) * dur / 3                      # 웨이퍼 두 장씩 차례로 처리한다
                ts = W.snap(begin)
                recipe = [rid for day, rid in versions[(si, prod)] if ts >= day][-1]
                history.append((wafer_id, step_id, eq["id"], ch, recipe, W.fmt(begin), W.fmt(begin + dur / 3)))
                for name, _, target, sigma in step_sensors:
                    dev = deviation(ch, name, ts)
                    if recipe in recipe_shift and recipe_shift[recipe][0] == name:
                        dev += recipe_shift[recipe][1]
                    value = target + sigma * (dev + float(rng.normal()))
                    sensors.append((wafer_id, step_id, ch, name, round(value, 4),
                                    round(sigma * float(rng.uniform(0.15, 0.3)), 4)))
                    if abs(dev) > 3 and rng.random() < 0.25:
                        alarms.append((ts, eq["id"], ch, "FDC_WARN", "WARN", f"FDC warning: {name} out of control band"))
                # 심어 둔 원인에 따른 수율 손실
                hit = 0.0
                if kind == "chamber_drift" and ch == sc["chamber"]:
                    hit = sc["penalty"] * min(max((ts - onset) / sc["ramp"], 0.0), 1.0)
                elif kind == "recipe_change" and recipe == culprit_recipe:
                    hit = sc["penalty"]
                elif kind == "maintenance_offset" and eq["id"] == culprit["id"] and ts >= onset:
                    hit = sc["penalty"]
                elif kind == "product_equipment" and eq["id"] == culprit["id"] and prod == sc["product"] and ts >= onset:
                    hit = sc["penalty"]
                penalty[wi] += hit * float(rng.uniform(0.7, 1.3))
            t += dur
        test_day = W.snap(t + float(rng.uniform(0.3, 1.0)))
        lots.append((lot_id, prod, W.fmt(float(start))))
        tested_lot = finished and test_day < W.N_DAYS                # 검사까지 끝난 lot만 수율이 있다
        in_window = tested_lot and test_day >= window_start
        n_affected_lots += int(in_window and lot_penalty > 0)
        for wi in range(W.WAFERS_PER_LOT):
            wafer_id = f"{lot_id}-W{wi + 1}"
            y = base[prod] + tool_effect + lot_effect + float(rng.normal(0, P["wafer_sigma"])) - penalty[wi]
            wafers.append((wafer_id, lot_id, wi + 1))
            if tested_lot:
                yields.append((wafer_id, W.fmt(test_day), round(min(max(y, 0.0), 100.0), 2)))
                tested.append((li, y - base[prod], penalty[wi], in_window))

    # ---- 7. 알람 (평소에도 조금씩 난다) ---------------------------------------------
    for e in equip:
        for c in range(W.CHAMBERS_PER_TOOL):
            for _ in range(int(rng.poisson(0.1 * W.N_DAYS))):
                code, sev, msg = _pick(rng, W.ALARM_CODES)
                alarms.append((float(rng.uniform(0, W.N_DAYS)), e["id"], W.chamber_id(e["id"], c), code, sev, msg))
    alarms.sort(key=lambda a: (a[0], a[2], a[3]))

    # ---- 8. 표로 정리 ---------------------------------------------------------------
    tables = {
        "products": [(p[0], p[1], p[2], p[2] - W.LOW_YIELD_MARGIN) for p in W.PRODUCTS],
        "process_steps": [(s[0], i + 1, s[1]) for i, s in enumerate(W.STEPS)],
        "equipment": [(e["id"], W.STEPS[e["step"]][0]) for e in equip],
        "chambers": [(W.chamber_id(e["id"], c), e["id"]) for e in equip for c in range(W.CHAMBERS_PER_TOOL)],
        "sensor_specs": [(s[0], name, unit, target) for s in W.STEPS for name, unit, target, _ in s[3]],
        "recipes": [(r["id"], W.STEPS[r["step"]][0], r["product"], r["version"], W.fmt(r["from"]), r["note"])
                    for r in sorted(recipes, key=lambda r: (r["step"], r["product"], r["version"]))],
        "maintenance": [(m["id"], m["eq"], m["type"], W.fmt(m["start"]), W.fmt(m["end"]), m["note"]) for m in maint],
        "lots": lots,
        "wafers": wafers,
        "wafer_history": history,
        "sensor_summary": sensors,
        "alarms": [(f"AL-{i + 1:05d}", a[1], a[2], W.fmt(a[0]), a[3], a[4], a[5]) for i, a in enumerate(alarms)],
        "wafer_yield": yields,
    }
    assert list(tables) == list(TABLES)

    # ---- 9. 정답과 유효성 -----------------------------------------------------------
    truth = {"kind": kind, "cause_type": CAUSE_TYPE[kind], "target_id": None, "equipment_id": None,
             "product_id": sc.get("product"), "onset_time": W.fmt(onset)}
    if kind == "chamber_drift":
        truth.update(target_id=sc["chamber"], equipment_id=culprit["id"], sensor=sc["sensor"])
    elif kind == "recipe_change":
        truth.update(target_id=culprit_recipe)
    elif kind == "maintenance_offset":
        truth.update(target_id=next(m["id"] for m in maint if m["culprit"]), equipment_id=culprit["id"], sensor=sc["sensor"])
    elif kind == "product_equipment":
        truth.update(target_id=culprit["id"], equipment_id=culprit["id"])
    elif kind == "sensor_only":
        truth.update(trap_chamber=sc["chamber"], sensor=sc["sensor"])
    if benign_drift:
        truth["distractor_drift"] = benign_drift["chamber"]

    # 영향을 받은 웨이퍼(손실 1%p 이상)와 나머지를 lot 단위로 비교한다. 정답을 알고 딱 맞는 조각을 봤을 때의 차이다.
    lot_no = np.array([w[0] for w in tested])
    resid = np.array([w[1] for w in tested])
    loss = np.array([w[2] for w in tested])
    recent = np.array([w[3] for w in tested])
    hit = loss[recent] >= 1.0
    slice_t = welch_t(lot_means(resid[recent][hit], lot_no[recent][hit]), lot_means(resid[recent][~hit], lot_no[recent][~hit]))
    n_affected = int(hit.sum())
    drop_t = drop_statistic(resid, resid < -W.LOW_YIELD_MARGIN, lot_no, recent)["t"]
    if kind == "sensor_only":   # 기간이 끝나기 전에 센서 변화가 눈에 띌 만큼 커지고, 전체 수율은 떨어지지 않아야 한다
        valid = (abs(sc["sigma"]) * min((W.N_DAYS - 2 - onset) / sc["ramp"], 1.0) >= 3.0
                 and drop_t is not None and drop_t >= P["drop_t_none"])
    else:
        valid = drop_t is not None and drop_t <= P["drop_t_real"]
        if kind == "unexplained":
            valid = valid and n_affected_lots >= P["min_affected_lots"]
        else:
            valid = valid and n_affected >= P["min_affected_wafers"] and slice_t is not None and slice_t <= P["max_slice_t"]
    stats = {"affected_wafers_in_window": n_affected,
             "mean_penalty": round(float(loss[recent][hit].mean()), 2) if n_affected else 0.0,
             "slice_t": round(slice_t, 1) if slice_t is not None else None,
             "drop_t": round(drop_t, 1) if drop_t is not None else None,
             "affected_lots_in_window": n_affected_lots, "n_wafers": len(wafers)}
    return {"tables": tables, "truth": truth, "stats": stats, "valid": bool(valid)}


def table_hash(tables: dict) -> str:
    """표 내용의 지문. 생성기가 바뀌어 사례가 달라졌는지 확인하는 데 쓴다."""
    h = hashlib.sha256()
    for name in TABLES:
        h.update(name.encode())
        h.update(json.dumps(tables[name], ensure_ascii=False).encode())
    return h.hexdigest()[:16]


def generate_case(case_id: str, seed: int, kind: str, db_path: str | Path | None = None) -> dict:
    """사례 하나를 만든다. db_path를 주면 SQLite 파일로 쓴다. 돌려주는 값은 목록 파일(cases/*.json)의 한 항목이다."""
    for attempt in range(40):
        sim = _simulate(np.random.default_rng([seed, attempt]), kind)
        if sim["valid"]:
            break
    else:
        raise RuntimeError(f"{case_id}: 조건에 맞는 사례를 만들지 못했습니다")
    if db_path is not None:
        write_db(db_path, sim["tables"])
    end = W.N_DAYS
    return {
        "case_id": case_id, "seed": seed, "kind": kind, "attempt": attempt,
        "request": REQUEST.format(as_of=W.fmt(end)[:10], start=W.fmt(end - W.WINDOW_DAYS)[:10], end=W.fmt(end - 1)[:10]),
        "window_start": W.fmt(end - W.WINDOW_DAYS), "window_end": W.fmt(end),
        "truth": sim["truth"], "stats": sim["stats"], "db_hash": table_hash(sim["tables"]),
    }
