"""에이전트가 쓰는 도구.

Toolbox는 사례 DB 하나에 묶여 있다. 호출 결과는 모델이 읽을 글(표)로 돌려주고, 성공한 결과마다 근거 번호
([E1], [E2] ...)를 붙여 기록해 둔다. 최종 답은 이 번호를 인용해야 하고, 인용이 실제 결과와 맞는지는
evidence.py가 대조한다. 잘못된 호출은 "ERROR: ..."로 돌려주며 근거 번호가 붙지 않는다.

숫자는 analysis.py의 함수로 낸다. 규칙 기반 기준선도 같은 함수를 쓴다.
"""
from __future__ import annotations

import threading
from collections import defaultdict
from pathlib import Path

from . import world as W
from .analysis import (CaseData, changepoint, commonality, entity_trend, gap_series, maintenance_impact,
                       overall_drop, rank_t, recipe_impact, sensor_daily, sensor_scan, yield_trend)
from .db import run_select

TOP = 8               # commonality, sensor_scan이 보여주는 줄 수
TREND_DAYS = 21       # 하루 단위 추이를 보여주는 기간
MAX_SQL_ROWS = 30
MAX_SQL_CHARS = 4000
MAX_EVENT_ROWS = 35   # list_events가 보여주는 정비 건수 (가장 최근 것부터). 기본 기간(28일)에는 보통 27건쯤이다
# 결과 하나의 길이 상한 (UTF-8 바이트). 에이전트 루프의 문맥 한도 계산이 이 값에 기댄다 (configs/models/*.yaml 의
# context_budget 설명 참고). 정상적인 결과는 이보다 짧고, 넘으면 줄 단위로 자르고 잘렸다고 적는다.
MAX_RESULT_BYTES = 6000
_CUT_NOTE = "\n(output cut because it is too long; narrow the request)"


def _fit(text: str) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= MAX_RESULT_BYTES:
        return text
    kept = raw[:MAX_RESULT_BYTES - len(_CUT_NOTE)].decode("utf-8", errors="ignore")
    return (kept[:kept.rfind("\n")] if "\n" in kept else kept) + _CUT_NOTE
# 이보다 뚜렷해야 결과에 "clear"라고 적는다. 기준선이 쓰는 값과 같아야 한다 (개발용 사례로 정함, 테스트가 확인한다).
# 에이전트만 더 느슨한 기준을 안내받으면 기준선은 피하는 우연한 차이를 원인으로 답하게 된다.
CLEAR_T = -3.5        # 기준선의 t_factor. 한 번 정한 비교 하나, 또는 장비 24대(chamber 48개)를 한 번씩 본 것
OVERALL_T = -3.0      # 기준선의 t_overall. 조사 기간의 수율이 그 전보다 떨어졌는지
PRODUCT_ONLY_T = -2.0 # "한 제품만 떨어졌다"고 알려주는 조건: 나머지 제품의 t가 이보다 커야 한다 (개발용 사례로 정함)
STRICT_T = -4.5       # 기준선의 t_product. 여러 번 고른 값: 제품 하나만 본 commonality (비교가 세 배, 묶음은 작다),
                      # 변화 시점 (가능한 모든 시점 가운데 가장 뚜렷한 것)

ID_EXAMPLES = ("ID formats: equipment EQ-<step code>-<number>, chamber <equipment ID>-C1 or -C2, "
               "recipe RCP-<step code>-<product>-v<version>, maintenance event MT-<number>. Copy IDs from earlier results.")
LEGEND_T = ("t = difference divided by its standard error, computed over lots. "
            "Values between about -3 and +3 are normal variation. The verdict at the end of each line is "
            "\"clear drop\" when mean yield has t at or below about -3 or the low-yield rate has t at or above about +3.")


def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required or []}}}


_PRODUCT = {"type": "string", "description": "Optional. Restrict to one product: P1, P2 or P3."}

# OpenAI 형식의 도구 정의. 설명은 모델이 읽는 글이라 영어로 쓴다.
TOOL_SPECS = [
    _fn("yield_trend",
        "Yield over time. Without entity_id: all tested wafers grouped by final test date, plus a comparison of "
        "the investigation window with the earlier period (overall and per product). With entity_id: only wafers "
        "processed by that equipment, chamber or recipe, grouped by the date they were processed there, next to the "
        "other wafers at the same step, plus the point in time where the gap between the two changed most.",
        {"entity_id": {"type": "string", "description": "Optional. An equipment, chamber or recipe ID."},
         "product_id": _PRODUCT,
         "bucket": {"type": "string", "enum": ["day", "week"],
                    "description": f"week (default): all 8 weeks. day: the last {TREND_DAYS} days."}}),
    _fn("commonality",
        "Commonality analysis of wafers tested in the investigation window. For every equipment (or chamber) it "
        "compares the wafers that went through it with all other wafers, and checks whether that gap is new "
        "compared with the earlier period. The most suspicious items come first.",
        {"level": {"type": "string", "enum": ["equipment", "chamber"]}, "product_id": _PRODUCT},
        ["level"]),
    _fn("change_impact",
        "Before/after comparison for one change: a maintenance event or a recipe version (IDs as shown by "
        "list_events). Shows the yield of the affected wafers before and after the change, next to a "
        "control group over the same time.",
        {"change_id": {"type": "string", "description": "A maintenance event ID or a recipe ID."}},
        ["change_id"]),
    _fn("list_events",
        "Lists recent maintenance events, recipe version changes and alarms.",
        {"kind": {"type": "string", "enum": ["all", "maintenance", "recipe", "alarm"], "description": "Default: all."},
         "equipment_id": {"type": "string", "description": "Optional. Restrict to one equipment."},
         "product_id": {"type": "string", "description": "Optional. Show only the recipe changes of one product: "
                                                          "P1, P2 or P3."},
         "days": {"type": "integer", "description": "How many days back from today. Default 28."}}),
    _fn("sensor_scan",
        "Scans every sensor of every chamber and reports which ones moved most in the investigation window "
        "compared with their earlier baseline.",
        {"equipment_id": {"type": "string", "description": "Optional. Restrict to one equipment."}}),
    _fn("sensor_trend",
        f"Daily mean of one sensor in one chamber over the last {TREND_DAYS} days.",
        {"chamber_id": {"type": "string"}, "sensor": {"type": "string", "description": "Sensor name, e.g. rf_power."}},
        ["chamber_id", "sensor"]),
    _fn("run_sql",
        f"Runs one read-only SQLite SELECT statement on the database (schema is in the system message). "
        f"At most {MAX_SQL_ROWS} rows are returned, so aggregate in SQL.",
        {"sql": {"type": "string"}},
        ["sql"]),
]
SPEC_BY_NAME = {t["function"]["name"]: t["function"] for t in TOOL_SPECS}


# 사례 DB를 메모리에 올리는 일은 한 번에 하나씩만 한다. 여러 스레드가 동시에 하면 서로 막아서 몇 배 느려진다.
_LOAD_LOCK = threading.Lock()


class ToolError(Exception):
    """모델에게 돌려줄 오류 (잘못된 인자 등)."""


def _num(x, digits: int = 2, sign: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"{x:+.{digits}f}" if sign else f"{x:.{digits}f}"


def _pct(x) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _table(header: list, rows: list[list]) -> str:
    return "\n".join(" | ".join(str(c) for c in row) for row in [header, *rows])


def _cell(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, float):
        return str(round(v, 4))
    text = str(v)
    return text if len(text) <= 80 else text[:77] + "..."


def _verdict(t: float | None, limit: float = CLEAR_T) -> str:
    if t is None:
        return "not enough data"
    return "clear drop" if t <= limit else "clear rise" if t >= -limit else "no clear change"


class Toolbox:
    def __init__(self, db_path: str | Path, window_start: str, window_end: str):
        self.db_path = str(db_path)
        with _LOAD_LOCK:
            self.data = CaseData(db_path)
        self.start, self.end = W.to_day(window_start), W.to_day(window_end)
        # 센서의 평소 값은 조사 기간이 시작되기 2주 전까지로 잡는다. 조사 기간 직전에 시작된 변화가 섞이지 않게 한다.
        self.sensor_baseline_end = self.start - 14.0
        self.window_text = f"{W.fmt(self.start)[:10]} to {W.fmt(self.end - 1)[:10]}"
        self.evidence: list[dict] = []        # {"id", "tool", "args", "text"}
        self.n_calls = 0
        self.n_errors = 0
        self.internal_errors: list[str] = []  # 도구 코드의 버그로 난 예외. 있으면 안 된다
        d = self.data
        self._ids: dict[str, tuple[str, str]] = {}   # 대문자로 바꾼 ID → (종류, 원래 ID)
        for kind, ids in (("equipment", d.equip_step), ("chamber", d.chamber_equip),
                          ("recipe", [r[0] for r in d.recipes]), ("maintenance", [m[0] for m in d.maintenance])):
            for i in ids:
                self._ids[i.upper()] = (kind, i)

    # ---- 호출 ----------------------------------------------------------------------
    def call(self, name: str, args) -> str:
        """도구를 실행하고 모델에게 줄 글을 돌려준다. 예외를 밖으로 내지 않는다."""
        self.n_calls += 1
        try:
            spec = SPEC_BY_NAME.get(name)
            if spec is None:
                raise ToolError(f"unknown tool '{name}'. Available tools: {', '.join(SPEC_BY_NAME)}")
            if not isinstance(args, dict):
                raise ToolError("the arguments must be a JSON object")
            props = spec["parameters"]["properties"]
            clean = {k: v for k, v in args.items() if v is not None and v != ""}   # 비워 둔 선택 인자는 없는 것으로 본다
            unknown = sorted(set(clean) - set(props))
            if unknown:
                raise ToolError(f"unknown argument(s) {unknown} for {name}. Allowed: {sorted(props)}")
            missing = [k for k in spec["parameters"]["required"] if k not in clean]
            if missing:
                raise ToolError(f"missing required argument(s) {missing} for {name}")
            desc, body = getattr(self, f"_{name}")(**clean)
        except ToolError as e:
            self.n_errors += 1
            return _fit(f"ERROR: {e}")
        except Exception as e:   # noqa: BLE001 - 도구의 버그가 실행 전체를 멈추지 않게 하되, 기록은 남긴다
            self.n_errors += 1
            self.internal_errors.append(f"{name}({args}): {type(e).__name__}: {e}")
            return "ERROR: the tool failed internally. Try a different call."
        eid = f"E{len(self.evidence) + 1}"
        shown = "" if name == "run_sql" else ", ".join(f"{k}={v}" for k, v in clean.items())
        text = _fit(f"[{eid}] {name}({shown}) -- {desc}\n{body}")
        self.evidence.append({"id": eid, "tool": name, "args": clean, "text": text})   # 모델이 본 그대로를 근거로 남긴다
        return text

    def _resolve(self, value, kinds: tuple[str, ...]) -> tuple[str, str]:
        hit = self._ids.get(str(value).strip().upper())
        if hit is None or hit[0] not in kinds:
            raise ToolError(f"'{value}' is not a known {' / '.join(kinds)} ID. {ID_EXAMPLES}")
        return hit

    def _product(self, value) -> str | None:
        if value is None:
            return None
        key = str(value).strip().upper()
        if key not in self.data.spec_low:
            raise ToolError(f"unknown product '{value}'. Products: {', '.join(sorted(self.data.spec_low))}")
        return key

    def _equipment(self, value) -> str | None:
        """장비 ID. chamber ID를 주면 그 chamber의 장비로 바꾼다."""
        if value is None:
            return None
        kind, found = self._resolve(value, ("equipment", "chamber"))
        return found if kind == "equipment" else self.data.chamber_equip[found]

    # ---- 수율 ----------------------------------------------------------------------
    @staticmethod
    def _drop_line(label: str, s: dict) -> str:
        if s["mean_yield"] is None or s["earlier_mean_yield"] is None:
            return f"{label}: not enough wafers"
        return (f"{label}: mean yield {s['mean_yield']:.2f} in the window vs {s['earlier_mean_yield']:.2f} earlier "
                f"(difference {_num(s['diff'], sign=True)}, t={_num(s['t_mean'], 1)}); low-yield wafers "
                f"{_pct(s['low_rate'])} vs {_pct(s['earlier_low_rate'])} (t={_num(s['t_low'], 1, sign=True)}). "
                f"Verdict: {'clear drop' if s['t'] is not None and s['t'] <= OVERALL_T else 'no clear drop'}")

    def _yield_trend(self, entity_id=None, product_id=None, bucket="week"):
        d = self.data
        product = self._product(product_id)
        bucket = str(bucket).strip().lower()
        if bucket not in ("day", "week"):
            raise ToolError("bucket must be 'day' or 'week'")
        days, n = (1.0, TREND_DAYS) if bucket == "day" else (7.0, int(self.end // 7))
        scope = f"product {product}" if product else "all products"
        if entity_id is None:
            rows = yield_trend(d, self.end, days, n, product)
            lines = [_table(["period_start", "wafers", "mean_yield", "low_yield_rate"],
                            [[W.fmt(r["start"])[:10], r["wafers"], _num(r["mean_yield"]), _pct(r["low_rate"])] for r in rows]),
                     self._drop_line(f"investigation window ({self.window_text}) vs earlier",
                                     overall_drop(d, self.start, self.end, product))]
            if product is None:
                drops = {p: overall_drop(d, self.start, self.end, p) for p in sorted(d.spec_low)}
                lines += [self._drop_line(f"  {p}", s) for p, s in drops.items()]
                hit = [p for p, s in drops.items() if s["t"] is not None and s["t"] <= OVERALL_T]
                rest_flat = all(s["t"] is None or s["t"] > PRODUCT_ONLY_T for p, s in drops.items() if p not in hit)
                # 한 제품만 떨어졌으면 그 제품에만 해당하는 것(recipe, 제품별 비교)을 보라고 알려준다. 장비 문제로 모든 제품이
                # 조금씩 떨어졌는데 한 제품만 기준을 넘은 경우에는 알려주지 않는다 (나머지 제품도 떨어지는 중이면 제외)
                if len(hit) == 1 and rest_flat:
                    lines.append(f"Only {hit[0]} has a clear drop, so look for something specific to {hit[0]}: its recipe "
                                 f"versions (list_events with kind=recipe and product_id={hit[0]}, then change_impact "
                                 f"for each version in the list) and commonality with product_id={hit[0]}.")
            lines.append("The differences are adjusted for product mix. " + LEGEND_T)
            return f"{scope}, wafers grouped by final test date, one row per {bucket}", "\n".join(lines)

        level, target = self._resolve(entity_id, ("equipment", "chamber", "recipe"))
        step = d.step_name[d.step_of(level, target)]
        rows = entity_trend(d, level, target, self.end, days, n, self.start, product)
        lines = [_table(["process_date", "wafers", "lots", "mean_yield", "vs_usual", "others_vs_usual", "low_yield_rate"],
                        [[W.fmt(r["start"])[:10], r["wafers"], r["lots"], _num(r["mean_yield"]), _num(r["vs_usual"], sign=True),
                          _num(r["others_vs_usual"], sign=True), _pct(r["low_rate"])] for r in rows])]
        if level == "recipe":
            lines.append("A recipe version has no wafers before it took effect. To see its effect, compare it with the "
                         "previous version using change_impact.")
        else:
            # 그 장비만의 수율로 변화 시점을 찾으면 라인 전체가 떨어진 것도 그 장비의 변화로 보인다. 나머지와의 격차로 찾는다
            series = gap_series(d, level, target, self.start, product)
            change = changepoint(series) if series else None
            if change is None:
                lines.append("Too few lots to look for a change point.")
            else:
                lines.append(f"Largest change of the gap (vs_usual minus others_vs_usual): at {W.fmt(change['day'])}. Gap "
                             f"{change['before']:+.2f} before ({change['lots_before']} lots), {change['after']:+.2f} after "
                             f"({change['lots_after']} lots), t={change['t']:.1f} ({_verdict(change['t'], STRICT_T)}). "
                             f"This is the sharpest of all possible split points, so only t below about {STRICT_T} is a "
                             "clear change.")
        lines.append(f"vs_usual = yield minus the product's usual yield, in points. others_vs_usual = the same for the "
                     f"wafers that went through step {step} without this {level} on that date (the control). If both "
                     "fall together, the drop is not specific to this item. Only wafers that already have a test result "
                     "are counted, so the last one or two days are thin.")
        return (f"wafers processed with {level} {target} (step {step}), {scope}, grouped by the date they were "
                f"processed there, one row per {bucket}"), "\n".join(lines)

    def _commonality(self, level, product_id=None):
        level = str(level).strip().lower()
        if level not in ("equipment", "chamber"):
            raise ToolError("level must be 'equipment' or 'chamber'")
        product = self._product(product_id)
        rows = commonality(self.data, level, self.start, self.end, product)
        shown = rows[:TOP]
        table = _table(
            ["id", "step", "wafers", "lots", "mean_yield", "low_yield_rate", "gap", "gap_earlier", "gap_change", "t"],
            [[r["id"], r["step"], r["wafers"], r["lots"], _num(r["mean_yield"]), _pct(r["low_rate"]),
              _num(r["diff"], sign=True), _num(r["earlier_diff"], sign=True), _num(r["change"], sign=True),
              _num(rank_t(r), 1)] for r in shown])
        if product:   # 제품 하나만 보면 비교 횟수가 세 배가 되고 묶음이 작아진다. 기준선과 같은 엄격한 기준을 안내한다
            limit, why = STRICT_T, "Because one product has few lots per item and many product-item pairs are compared"
        else:
            limit, why = CLEAR_T, "Because many items are compared at once"
        legend = (f"(showing {len(shown)} of {len(rows)}, most negative t first)\n"
                  f"gap = mean yield of the wafers that went through the {level} minus all other wafers, in points, "
                  "adjusted for product mix. gap_earlier = the same gap before the window. gap_change = gap - gap_earlier. "
                  f"t = gap_change / its standard error over lots. {why}, only t below about {limit} is a clear signal.")
        clear = [r["id"] for r in rows if rank_t(r) is not None and rank_t(r) <= limit]
        verdict = (f"Clear signals (t at or below {limit}): {', '.join(clear)}." if clear else
                   f"Clear signals (t at or below {limit}): none. No {level} stands out in this view.")
        scope = f"product {product} only" if product else "all products"
        return f"wafers tested {self.window_text}, {scope}", f"{table}\n{legend}\n{verdict}"

    def _change_impact(self, change_id):
        d = self.data
        kind, cid = self._resolve(change_id, ("maintenance", "recipe"))
        if kind == "maintenance":
            ev = next(m for m in d.maintenance if m[0] == cid)
            step = d.step_name[d.equip_step[ev[1]]]
            desc = f"maintenance {cid} on {ev[1]} (step {step}), type {ev[2]}, from {ev[3]} to {ev[4]}, note: {ev[5]}"
            mine, other = f"wafers processed on {ev[1]}", f"wafers processed on the other {step} equipment"
            stat = maintenance_impact(d, cid, self.start)
        else:
            rec = next(r for r in d.recipes if r[0] == cid)
            step = d.step_name[rec[1]]
            desc = (f"recipe {cid} for product {rec[2]} at step {step}, version {rec[3]}, effective from {rec[4]}, "
                    f"note: {rec[5]}")
            if rec[3] == 1:
                return desc, "This is the initial version, in use from the start of the data. There is no earlier version to compare with."
            mine, other = f"{rec[2]} wafers at step {step}", f"wafers of the other products at step {step}"
            stat = recipe_impact(d, cid, self.start)
        c = stat["cells"]

        def cell(key):
            return f"{_num(c[key]['mean'], sign=True)} ({c[key]['lots']} lots)"

        lines = [f"{mine}: {cell('in_before')} before, {cell('in_after')} after",
                 f"{other} (control, split at the same time): {cell('out_before')} before, {cell('out_after')} after"]
        if stat["diff"] is None:
            lines.append("Too few lots in one of the groups to compute the effect (at least 3 lots are needed in each).")
        else:
            lines.append(f"Effect of the change = (after - before) minus the same for the control: "
                         f"{stat['diff']:+.2f} points, t={_num(stat['t'], 1)} ({_verdict(stat['t'])}).")
        lines.append("Values are yield minus the product's usual yield, in points, averaged over lots. Only wafers "
                     "that already have a test result are counted.")
        if kind == "maintenance":   # 전부와 후부를 통째로 비교한 값이라, 저하가 이 정비보다 먼저나 나중에 시작됐어도 낮게 나온다
            lines.append(f"This compares everything before the event with everything after it. A drop that started "
                         f"earlier or later also shows up here, so check the timing with yield_trend(entity_id={ev[1]}).")
        return desc, "\n".join(lines)

    # ---- 이력 ----------------------------------------------------------------------
    def _list_events(self, kind="all", equipment_id=None, product_id=None, days=28):
        d = self.data
        product = self._product(product_id)   # recipe 변경만 제품으로 거른다. 정비와 알람에는 제품이 없다
        kind = str(kind).strip().lower()
        if kind not in ("all", "maintenance", "recipe", "alarm"):
            raise ToolError("kind must be one of: all, maintenance, recipe, alarm")
        try:
            days = int(float(days))
        except (TypeError, ValueError):
            raise ToolError("days must be an integer") from None
        if not 1 <= days <= 60:
            raise ToolError("days must be between 1 and 60")
        equip = self._equipment(equipment_id)
        since = self.end - days
        parts = []
        if kind in ("all", "maintenance"):
            rows = [m for m in d.maintenance if W.to_day(m[4]) >= since and (equip is None or m[1] == equip)]
            shown = rows[-MAX_EVENT_ROWS:]   # 시작 시각 순서로 들어 있다
            note = (f", showing the {len(shown)} most recent; narrow with equipment_id or days"
                    if len(shown) < len(rows) else "")
            parts.append(f"maintenance events ({len(rows)}{note}):" + ("\n" + _table(
                ["event_id", "equipment_id", "type", "start_time", "end_time", "note"], shown) if rows else " none"))
        if kind in ("all", "recipe"):
            rows = [[r[0], d.step_name[r[1]], r[2], r[3], r[4], r[5]] for r in d.recipes
                    if r[3] > 1 and W.to_day(r[4]) >= since and (equip is None or r[1] == d.equip_step[equip])
                    and (product is None or r[2] == product)]
            parts.append(f"recipe version changes{f' of {product}' if product else ''} ({len(rows)}):" + ("\n" + _table(
                ["recipe_id", "step", "product_id", "version", "effective_from", "note"], rows) if rows else " none"))
        if kind in ("all", "alarm"):
            groups = defaultdict(list)   # (chamber, code, message) → 시각 목록
            for _aid, eq, ch, time, code, _sev, msg in d.alarms:
                if W.to_day(time) >= since and (equip is None or eq == equip):
                    groups[(ch, code, msg)].append(time)
            total = sum(len(v) for v in groups.values())
            top = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:10]
            parts.append(f"alarms ({total} in total, grouped; showing the {len(top)} most frequent):" + ("\n" + _table(
                ["chamber_id", "code", "message", "count", "first", "last"],
                [[ch, code, msg, len(ts), min(ts), max(ts)] for (ch, code, msg), ts in top]) if top else " none"))
        if product and kind != "recipe":
            parts.append(f"Maintenance events and alarms belong to an equipment, not to a product, so product_id={product} "
                         "filters only the recipe changes.")
        where = f", equipment {equip}" if equip else ""
        return f"from {W.fmt(since)[:10]} to {W.fmt(self.end)[:10]}{where}", "\n".join(parts)

    # ---- 센서 ----------------------------------------------------------------------
    def _sensor_scan(self, equipment_id=None):
        d = self.data
        equip = self._equipment(equipment_id)
        rows = sensor_scan(d, self.start, self.end, self.sensor_baseline_end)
        if equip:
            rows = [r for r in rows if d.chamber_equip[r["chamber"]] == equip]
        shown = rows if equip else rows[:TOP]
        table = _table(["chamber_id", "sensor", "baseline_mean", "window_mean", "shift_sigma", "wafers"],
                       [[r["chamber"], r["sensor"], f"{r['baseline_mean']:.5g}", f"{r['recent_mean']:.5g}",
                         _num(r["shift"], 1, sign=True), r["wafers"]] for r in shown])
        note = (f"(showing {len(shown)} of {len(rows)} chamber sensors, largest shift first)\n"
                "shift_sigma = (window_mean - baseline_mean) / the sensor's normal wafer-to-wafer standard deviation.")
        where = f"equipment {equip}" if equip else "all chambers"
        return (f"{where}: sensor means of wafers processed {self.window_text} vs the baseline period "
                f"(before {W.fmt(self.sensor_baseline_end)[:10]})"), f"{table}\n{note}"

    def _sensor_trend(self, chamber_id, sensor):
        d = self.data
        _, chamber = self._resolve(chamber_id, ("chamber",))
        name = str(sensor).strip().lower()
        if (chamber, name) not in d.sensors:
            have = sorted(s for c, s in d.sensors if c == chamber)
            raise ToolError(f"chamber {chamber} has no sensor '{sensor}'. Its sensors: {', '.join(have)}")
        rows = sensor_daily(d, chamber, name, self.end, TREND_DAYS, self.sensor_baseline_end)
        series = d.sensors[(chamber, name)]
        base = series[series[:, 0] < self.sensor_baseline_end, 1]
        table = _table(["date", "wafers", "mean", "shift_sigma"],
                       [[W.fmt(r["start"])[:10], r["wafers"], f"{r['mean']:.5g}", _num(r["shift"], 1, sign=True)] for r in rows])
        note = "shift_sigma = (daily mean - baseline mean) / the sensor's normal wafer-to-wafer standard deviation."
        return (f"daily mean of {name} in {chamber}; baseline (before {W.fmt(self.sensor_baseline_end)[:10]}): "
                f"mean {base.mean():.5g}, std {base.std(ddof=1):.3g}"), f"{table}\n{note}"

    # ---- SQL -----------------------------------------------------------------------
    def _run_sql(self, sql):
        result = run_select(self.db_path, str(sql), max_rows=MAX_SQL_ROWS, timeout=10.0)
        if "error" in result:
            raise ToolError(f"SQL error: {result['error']}")
        rows = [[_cell(v) for v in row] for row in result["rows"]]
        body = _table(result["columns"], rows) if rows else "(no rows)"
        if result["truncated"]:
            body += f"\n(only the first {MAX_SQL_ROWS} rows are shown; aggregate or filter in SQL)"
        if len(body) > MAX_SQL_CHARS:
            body = body[:MAX_SQL_CHARS] + "\n(output cut because it is too long)"
        return f"{len(rows)} row(s)", body
