"""사례 DB를 읽어 통계를 내는 함수들. 에이전트 도구와 규칙 기반 기준선이 같이 쓴다.

수율 비교는 lot 단위로 한다. 같은 lot의 웨이퍼들은 수율이 비슷해서, 웨이퍼를 하나씩 독립된 표본으로 세면
우연한 차이가 실제보다 훨씬 뚜렷해 보인다.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import numpy as np

from . import world as W
from .db import connect_ro

LEVELS = {"equipment": 0, "chamber": 1, "recipe": 2}   # wafer_history에서 읽어 둔 열의 위치


class CaseData:
    """사례 DB 하나를 메모리에 올린 것."""

    def __init__(self, db_path: str | Path):
        conn = connect_ro(db_path)
        try:
            self.spec_low = dict(conn.execute("SELECT product_id, yield_spec_low FROM products"))
            self.steps = conn.execute("SELECT step_id, name FROM process_steps ORDER BY seq").fetchall()
            self.step_name = dict(self.steps)
            self.equip_step = dict(conn.execute("SELECT equipment_id, step_id FROM equipment"))
            self.chamber_equip = dict(conn.execute("SELECT chamber_id, equipment_id FROM chambers"))
            self.recipes = conn.execute(
                "SELECT recipe_id, step_id, product_id, version, effective_from, note FROM recipes "
                "ORDER BY effective_from, recipe_id").fetchall()
            self.maintenance = conn.execute(
                "SELECT event_id, equipment_id, type, start_time, end_time, note FROM maintenance "
                "ORDER BY start_time, event_id").fetchall()
            self.alarms = conn.execute(
                "SELECT alarm_id, equipment_id, chamber_id, time, code, severity, message FROM alarms "
                "ORDER BY time, alarm_id").fetchall()
            # 검사가 끝난 웨이퍼만 (공정 중인 lot에는 수율이 없다)
            rows = conn.execute(
                "SELECT y.wafer_id, w.lot_id, l.product_id, y.test_time, y.yield_pct FROM wafer_yield y "
                "JOIN wafers w USING (wafer_id) JOIN lots l USING (lot_id) ORDER BY y.wafer_id").fetchall()
            self.wafer_ids = [r[0] for r in rows]
            index = {w: i for i, w in enumerate(self.wafer_ids)}
            self.lot = np.array([r[1] for r in rows], dtype=object)
            self.product = np.array([r[2] for r in rows], dtype=object)
            self.test_day = np.array([W.to_day(r[3]) for r in rows])
            self.yield_pct = np.array([r[4] for r in rows], dtype=float)
            self.low = self.yield_pct < np.array([self.spec_low[p] for p in self.product])
            # 단계별로 웨이퍼가 거친 (장비, chamber, recipe)와 처리 시각
            n = len(rows)
            self.path = {s: np.full((n, 3), None, dtype=object) for s, _ in self.steps}
            self.proc_day = {s: np.full(n, np.nan) for s, _ in self.steps}
            for wafer, step, eq, ch, rcp, start in conn.execute(
                    "SELECT wafer_id, step_id, equipment_id, chamber_id, recipe_id, start_time FROM wafer_history"):
                i = index.get(wafer)
                if i is not None:
                    self.path[step][i] = (eq, ch, rcp)
                    self.proc_day[step][i] = W.to_day(start)
            # 센서: (chamber, 센서) → 처리 시각 순서의 (날, 값). 공정 중인 lot의 기록도 포함한다
            series = defaultdict(list)
            for ch, sensor, start, value in conn.execute(
                    "SELECT s.chamber_id, s.sensor, h.start_time, s.mean_value FROM sensor_summary s "
                    "JOIN wafer_history h ON h.wafer_id = s.wafer_id AND h.step_id = s.step_id"):
                series[(ch, sensor)].append((W.to_day(start), value))
            self.sensors = {k: np.array(sorted(v)) for k, v in sorted(series.items())}
        finally:
            conn.close()

    # ---- 수율 --------------------------------------------------------------------
    def residual(self, before_day: float) -> np.ndarray:
        """제품별 평소 수율(before_day 이전 평균)을 뺀 값. 제품 구성이 달라서 생기는 차이를 없앤다."""
        res = np.zeros(len(self.yield_pct))
        for prod in self.spec_low:
            mask = self.product == prod
            base = mask & (self.test_day < before_day)
            if mask.any():
                res[mask] = self.yield_pct[mask] - (self.yield_pct[base].mean() if base.any() else self.yield_pct[mask].mean())
        return res

    def members(self, level: str, target: str) -> np.ndarray:
        """그 장비, chamber, recipe를 거친 웨이퍼인지."""
        col = LEVELS[level]
        out = np.zeros(len(self.wafer_ids), dtype=bool)
        for step, _ in self.steps:
            out |= self.path[step][:, col] == target
        return out

    def step_of(self, level: str, target: str) -> str | None:
        if level == "equipment":
            return self.equip_step.get(target)
        if level == "chamber":
            return self.equip_step.get(self.chamber_equip.get(target))
        return next((r[1] for r in self.recipes if r[0] == target), None)


def lot_means(values: np.ndarray, lots: np.ndarray) -> np.ndarray:
    """lot마다 평균 하나."""
    if len(values) == 0:
        return np.array([])
    order = np.argsort(lots, kind="stable")
    _, start = np.unique(lots[order], return_index=True)
    return np.add.reduceat(values[order], start) / np.diff(np.append(start, len(values)))


def welch_t(a: np.ndarray, b: np.ndarray) -> float | None:
    """두 집단 평균의 차이를 표준오차로 나눈 값 (a가 낮으면 음수). 표본이 너무 적으면 None."""
    if len(a) < 3 or len(b) < 3:
        return None
    se = np.sqrt(a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b))
    return float((a.mean() - b.mean()) / se) if se > 0 else None


def _gap(data: CaseData, mask_in: np.ndarray, population: np.ndarray, res: np.ndarray):
    """(격차, 격차의 분산, 안쪽 lot 수). 격차는 mask_in에 속한 웨이퍼의 평균에서 나머지의 평균을 뺀 값."""
    a, b = population & mask_in, population & ~mask_in
    ca, cb = lot_means(res[a], data.lot[a]), lot_means(res[b], data.lot[b])
    if len(ca) < 3 or len(cb) < 3:
        return None
    return float(ca.mean() - cb.mean()), float(ca.var(ddof=1) / len(ca) + cb.var(ddof=1) / len(cb)), len(ca)


def compare_groups(data: CaseData, mask_in: np.ndarray, population: np.ndarray, res: np.ndarray,
                   earlier: np.ndarray | None = None) -> dict:
    """population 안에서 mask_in에 속한 웨이퍼와 나머지의 수율을 비교한다.

    earlier(이전 기간의 웨이퍼)를 주면 그 기간의 격차도 구해서, 격차가 얼마나 벌어졌는지(change, t_change)를
    같이 돌려준다. 원래부터 수율이 조금 낮던 장비와 최근에 나빠진 장비를 구분하는 데 쓴다.
    """
    a = population & mask_in
    now = _gap(data, mask_in, population, res)
    out = {
        "wafers": int(a.sum()), "lots": now[2] if now else len(set(data.lot[a])),
        "mean_yield": float(data.yield_pct[a].mean()) if a.any() else None,
        "low_rate": float(data.low[a].mean()) if a.any() else None,
        "diff": now[0] if now else None,
        "t": now[0] / np.sqrt(now[1]) if now and now[1] > 0 else None,
        "earlier_diff": None, "change": None, "t_change": None,
    }
    before = _gap(data, mask_in, earlier, res) if earlier is not None else None
    if now and before and now[1] + before[1] > 0:
        out.update(earlier_diff=before[0], change=now[0] - before[0],
                   t_change=float((now[0] - before[0]) / np.sqrt(now[1] + before[1])))
    return out


def commonality(data: CaseData, level: str, start: float, end: float, product: str | None = None,
                step: str | None = None) -> list[dict]:
    """[start, end)에 검사된 웨이퍼에서, 각 장비(또는 chamber, recipe)를 거친 웨이퍼와 나머지를 비교한다.

    수율이 낮은 쪽으로 차이가 뚜렷한 것부터 정렬해서 돌려준다.
    """
    pop = (data.test_day >= start) & (data.test_day < end)
    earlier = data.test_day < start
    if product:
        pop &= data.product == product
        earlier &= data.product == product
    res = data.residual(start)
    out = []
    for step_id, name in data.steps:
        if step and step not in (step_id, name):
            continue
        ids = data.path[step_id][:, LEVELS[level]]
        for target in sorted({x for x in ids[pop] if x is not None}):
            out.append({"id": target, "step": name, **compare_groups(data, ids == target, pop, res, earlier)})
    return sorted(out, key=lambda r: (rank_t(r) if rank_t(r) is not None else 0.0, r["id"]))


def rank_t(row: dict) -> float | None:
    """순위를 매길 때 쓰는 값: 이전 기간 대비 격차가 벌어진 정도. 이전 기간에 없던 것이면 조사 기간의 격차."""
    return row["t_change"] if row["t_change"] is not None else row["t"]


def before_after(data: CaseData, mine: np.ndarray, after: np.ndarray, before_day: float) -> dict:
    """변경의 효과: 대상 집단(mine)의 변경 전후 수율 차이에서, 같은 시기 나머지 집단의 전후 차이를 뺀다.

    전후만 비교하면 같은 시기에 라인 전체 수율이 떨어진 것까지 그 변경 탓으로 보게 된다.
    cells에는 네 집단(대상/나머지 × 전/후)의 lot 수와 평균이 들어간다. 어느 집단이든 lot이 3개 미만이면
    diff와 t는 None이다.
    """
    res = data.residual(before_day)
    groups = {"in_after": mine & after, "in_before": mine & ~after, "out_after": ~mine & after, "out_before": ~mine & ~after}
    cells = {name: lot_means(res[mask], data.lot[mask]) for name, mask in groups.items()}
    out = {"wafers": int(groups["in_after"].sum()), "lots": len(cells["in_after"]), "diff": None, "t": None,
           "cells": {k: {"lots": len(v), "mean": float(v.mean()) if len(v) else None} for k, v in cells.items()}}
    if min(len(v) for v in cells.values()) >= 3:
        change = (cells["in_after"].mean() - cells["in_before"].mean()) - (cells["out_after"].mean() - cells["out_before"].mean())
        var = sum(c.var(ddof=1) / len(c) for c in cells.values())
        out.update(diff=float(change), t=float(change / np.sqrt(var)) if var > 0 else None)
    return out


def recipe_impact(data: CaseData, recipe_id: str, before_day: float) -> dict | None:
    """recipe 버전을 바꾼 효과: 그 단계를 지난 시각 기준으로, 그 제품의 전후 차이를 다른 제품의 전후 차이와 비교한다."""
    info = next((r for r in data.recipes if r[0] == recipe_id), None)
    if info is None:
        return None
    _, step, product, _, effective, _ = info
    return before_after(data, data.product == product, data.proc_day[step] >= W.to_day(effective), before_day)


def maintenance_impact(data: CaseData, event_id: str, before_day: float) -> dict | None:
    """정비의 효과: 그 장비에서 처리한 웨이퍼의 정비 전후 차이를, 같은 단계 다른 장비의 전후 차이와 비교한다."""
    event = next((m for m in data.maintenance if m[0] == event_id), None)
    if event is None:
        return None
    step = data.equip_step[event[1]]
    return before_after(data, data.path[step][:, LEVELS["equipment"]] == event[1],
                        data.proc_day[step] >= W.to_day(event[4]), before_day)


def drop_statistic(resid: np.ndarray, low: np.ndarray, lots: np.ndarray, recent: np.ndarray) -> dict:
    """조사 기간(recent)과 그 이전을 lot 단위로 비교한다. 평균 수율과 저수율 웨이퍼 비율을 둘 다 본다.

    t는 둘 중 더 뚜렷한 쪽이다 (음수가 클수록 나빠진 것). 일부 웨이퍼만 크게 나빠진 경우에는 평균보다
    저수율 비율이 더 민감하다. 생성기와 기준선이 "수율이 떨어졌는가"를 같은 기준으로 보도록 한 곳에 둔다.
    """
    a, b = lot_means(resid[recent], lots[recent]), lot_means(resid[~recent], lots[~recent])
    la = lot_means(low[recent].astype(float), lots[recent])
    lb = lot_means(low[~recent].astype(float), lots[~recent])
    t_mean, t_low = welch_t(a, b), welch_t(la, lb)
    both = [t for t in (t_mean, -t_low if t_low is not None else None) if t is not None]
    return {"diff": float(a.mean() - b.mean()) if len(a) and len(b) else None,
            "t_mean": t_mean, "t_low": t_low, "t": min(both) if both else None}


def overall_drop(data: CaseData, start: float, end: float, product: str | None = None) -> dict:
    """조사 기간과 그 이전의 수율 비교 (제품 구성 차이를 보정한 값)."""
    res = data.residual(start)
    sel = (data.test_day < end) if product is None else (data.test_day < end) & (data.product == product)
    recent = data.test_day[sel] >= start
    y, low = data.yield_pct[sel], data.low[sel]
    return {
        "wafers": int(recent.sum()),
        "mean_yield": float(y[recent].mean()) if recent.any() else None,
        "earlier_mean_yield": float(y[~recent].mean()) if (~recent).any() else None,
        "low_rate": float(low[recent].mean()) if recent.any() else None,
        "earlier_low_rate": float(low[~recent].mean()) if (~recent).any() else None,
        **drop_statistic(res[sel], low, data.lot[sel], recent),
    }


def yield_trend(data: CaseData, end: float, bucket_days: float, n_buckets: int, product: str | None = None,
                group: tuple[str, str] | None = None) -> list[dict]:
    """end에서 거꾸로 bucket_days씩 끊은 구간별 수율. group=(level, id)를 주면 그것을 거친 웨이퍼만 본다."""
    sel = np.ones(len(data.yield_pct), dtype=bool)
    if product:
        sel &= data.product == product
    if group:
        sel &= data.members(*group)
    out = []
    for k in range(n_buckets - 1, -1, -1):
        lo, hi = end - bucket_days * (k + 1), end - bucket_days * k
        m = sel & (data.test_day >= lo) & (data.test_day < hi)
        out.append({"start": lo, "wafers": int(m.sum()),
                    "mean_yield": float(data.yield_pct[m].mean()) if m.any() else None,
                    "low_rate": float(data.low[m].mean()) if m.any() else None})
    return out


def _lot_cells(data: CaseData, mask: np.ndarray, step: str, res: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """mask에 속한 웨이퍼를 lot 단위로 묶어 그 단계를 지난 시각 순서로 돌려준다: (날, 보정한 수율)."""
    days, lots = data.proc_day[step][mask], data.lot[mask]
    if len(days) == 0:
        return np.array([]), np.array([])
    order = np.argsort(lots, kind="stable")
    _, first = np.unique(lots[order], return_index=True)
    cell_day = np.minimum.reduceat(days[order], first)   # lot의 첫 웨이퍼가 처리된 시각
    cell_res = np.add.reduceat(res[mask][order], first) / np.diff(np.append(first, len(order)))
    by_time = np.argsort(cell_day, kind="stable")
    return cell_day[by_time], cell_res[by_time]


def gap_series(data: CaseData, level: str, target: str, before_day: float, product: str | None = None):
    """그 장비(chamber)를 거친 웨이퍼와 같은 단계를 다른 곳에서 지난 웨이퍼를, 각각 lot 단위로 묶어 처리 시각 순서로 돌려준다.

    돌려주는 값은 (대상, 대조군)이고 각각 (날, 보정한 수율)이다. 웨이퍼가 너무 적으면 None.
    대상의 수율만 시간 순서로 보면 라인 전체의 수율이 떨어진 것까지 그 장비의 변화로 보인다.
    그래서 "언제부터 나빠졌는가"는 대조군과의 격차로 본다.
    """
    step = data.step_of(level, target)
    if step is None or level == "recipe":   # recipe 버전은 적용된 뒤의 웨이퍼만 있어서 전후를 볼 수 없다 (recipe_impact를 쓴다)
        return None
    mine = data.members(level, target)
    pool = np.ones(len(mine), dtype=bool) if product is None else data.product == product
    if (mine & pool).sum() < 12:
        return None
    res = data.residual(before_day)
    return _lot_cells(data, mine & pool, step, res), _lot_cells(data, ~mine & pool, step, res)


def gap_split(series, day: float) -> dict | None:
    """day 전후로 대상과 대조군의 격차가 얼마나 달라졌는지 (뒤가 낮아졌으면 음수). before_after와 같은 계산이다."""
    (mine_day, mine_res), (ctrl_day, ctrl_res) = series
    cells = (mine_res[mine_day >= day], mine_res[mine_day < day], ctrl_res[ctrl_day >= day], ctrl_res[ctrl_day < day])
    if min(len(c) for c in cells) < 3:
        return None
    var = sum(c.var(ddof=1) / len(c) for c in cells)
    if var <= 0:
        return None
    before, after = float(cells[1].mean() - cells[3].mean()), float(cells[0].mean() - cells[2].mean())
    return {"t": float((after - before) / np.sqrt(var)), "diff": after - before, "before": before, "after": after,
            "lots_before": int(len(cells[1])), "lots_after": int(len(cells[0]))}


def changepoint(series) -> dict | None:
    """대조군과의 격차가 가장 뚜렷하게 벌어진 시점.

    여러 시점을 다 보고 가장 뚜렷한 것을 고른 값이다. 아무 변화가 없어도 꽤 큰 값이 나오므로, 한 시점만 본 t보다
    엄격한 기준으로 읽어야 한다.
    """
    mine_day = series[0][0]
    best = None
    for k in range(4, len(mine_day) - 3):
        s = gap_split(series, float(mine_day[k]))
        if s and (best is None or s["t"] < best["t"]):
            best = {**s, "day": float(mine_day[k])}
    return best


def entity_trend(data: CaseData, level: str, target: str, end: float, bucket_days: float, n_buckets: int,
                 before_day: float, product: str | None = None) -> list[dict]:
    """그 장비(chamber, recipe)에서 처리한 웨이퍼의 수율을, 거기서 처리한 날짜별로 묶는다.

    검사 날짜가 아니라 처리 날짜로 묶어야 정비나 변경 시점과 바로 견줄 수 있다.
    others_vs_usual은 같은 날 그 단계를 다른 곳에서 지난 웨이퍼의 값이다 (라인 전체의 변화와 구분하기 위한 대조군).
    """
    step = data.step_of(level, target)
    if step is None:
        return []
    sel = data.members(level, target)
    rest = ~sel
    if product:
        sel &= data.product == product
        rest &= data.product == product
    res, day = data.residual(before_day), data.proc_day[step]
    out = []
    for k in range(n_buckets - 1, -1, -1):
        lo, hi = end - bucket_days * (k + 1), end - bucket_days * k
        when = (day >= lo) & (day < hi)
        m, others = sel & when, rest & when
        out.append({"start": lo, "wafers": int(m.sum()), "lots": len(set(data.lot[m])),
                    "mean_yield": float(data.yield_pct[m].mean()) if m.any() else None,
                    "vs_usual": float(res[m].mean()) if m.any() else None,
                    "others_vs_usual": float(res[others].mean()) if others.any() else None,   # 같은 단계를 다른 곳에서 지난 웨이퍼
                    "low_rate": float(data.low[m].mean()) if m.any() else None})
    return out


# ---- 센서 ------------------------------------------------------------------------
def sensor_shift(series: np.ndarray, start: float, end: float, baseline_end: float) -> dict | None:
    """[start, end)의 센서 평균이 평소(baseline_end 이전)에서 표준편차의 몇 배만큼 옮겨 갔는지."""
    days, values = series[:, 0], series[:, 1]
    base, recent = values[days < baseline_end], values[(days >= start) & (days < end)]
    if len(base) < 20 or len(recent) < 5 or base.std(ddof=1) == 0:
        return None
    mu, sd = base.mean(), base.std(ddof=1)
    return {"baseline_mean": float(mu), "baseline_std": float(sd), "recent_mean": float(recent.mean()),
            "shift": float((recent.mean() - mu) / sd), "wafers": int(len(recent))}


def sensor_scan(data: CaseData, start: float, end: float, baseline_end: float) -> list[dict]:
    """모든 chamber와 센서에 대해 최근 값이 평소에서 얼마나 벗어났는지. 크게 벗어난 것부터."""
    out = []
    for (chamber, sensor), series in data.sensors.items():
        s = sensor_shift(series, start, end, baseline_end)
        if s:
            out.append({"chamber": chamber, "sensor": sensor, **s})
    return sorted(out, key=lambda r: (-abs(r["shift"]), r["chamber"], r["sensor"]))


def sensor_daily(data: CaseData, chamber: str, sensor: str, end: float, days: int, baseline_end: float) -> list[dict]:
    """하루 단위 센서 평균과, 평소 대비 벗어난 정도."""
    series = data.sensors.get((chamber, sensor))
    if series is None:
        return []
    d, v = series[:, 0], series[:, 1]
    base = v[d < baseline_end]
    mu, sd = (base.mean(), base.std(ddof=1)) if len(base) >= 20 else (v.mean(), v.std(ddof=1))
    out = []
    for k in range(days, 0, -1):
        m = (d >= end - k) & (d < end - k + 1)
        if m.any():
            out.append({"start": end - k, "wafers": int(m.sum()), "mean": float(v[m].mean()),
                        "shift": float((v[m].mean() - mu) / sd) if sd > 0 else 0.0})
    return out
