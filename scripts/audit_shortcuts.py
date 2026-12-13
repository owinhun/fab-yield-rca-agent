"""수율과 센서 값을 보지 않고도 정답을 짚을 수 있는 지름길이 사례에 있는지 확인한다.

    python scripts/audit_shortcuts.py --split dev

합성 사례는 생성기의 버릇이 정답을 드러낼 수 있다. 예를 들어 원인인 정비만 정비 주기와 어긋나게 들어가 있으면,
수율을 조사하지 않고 정비 일정만 봐도 답이 나온다. 그러면 결과표는 원인 조사 능력이 아닌 다른 것을 재게 된다.

여기 있는 규칙들은 정비 일정, recipe 변경 시각, 건수, 장비 사용량만 본다 (수율, 센서, 알람은 보지 않는다).
규칙마다 답을 낸 사례 수와 그중 맞은 수를 센다. 답을 낸 사례의 절반 이상에서 맞는 규칙이 있으면 지름길로 보고
종료 코드 1로 끝난다. 생성기를 고친 뒤에 한 번 돌린다 (scripts/smoke_test.sh에도 들어 있다).

"조사 기간 무렵에 바뀐 것"을 짚는 규칙은 우연보다는 잘 맞는다. 원인이 그 무렵에 생기도록 사례를 만들기 때문에
당연한 단서다. 다만 수율로 확인하지 않으면 틀리는 경우가 더 많아야 한다 (원인이 아닌 변경도 그 무렵에 있으므로).

끝에는 참고로 "확인 없이 추측하는 규칙"의 적중률을 보여준다. 도구 없는 방식이 받는 표만 보고, 가장 의심스러운 장비에
최근 정비가 있으면 전후를 비교해 보지도 않고 그 정비를 답하는 규칙이다. 이 값이 높으면 조사(시점 확인)를 하지 않아도
풀리는 문제라는 뜻이다. 판정에는 쓰지 않는다 (수율을 보는 규칙이라 지름길은 아니다).
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent import world as W  # noqa: E402
from fabagent.analysis import CaseData, commonality, overall_drop, rank_t  # noqa: E402
from fabagent.baseline import CONFIG  # noqa: E402
from fabagent.cases import db_path, load_cases  # noqa: E402
from fabagent.db import connect_ro  # noqa: E402
from fabagent.generate import KINDS, PARAMS  # noqa: E402
from fabagent.scoring import equip_lookup, equip_lookup_db, score_case  # noqa: E402

EPS = 2 / (24 * 60)   # 시각을 분 단위로 맞추면서 생기는 차이
UNKNOWN = {"cause_type": "unknown", "target_id": None}


def read(path) -> dict:
    """사례 DB에서 정비 일정, recipe 변경, 조사 기간의 장비 사용량만 읽는다."""
    conn = connect_ro(path)
    try:
        used = {(step, eq): n for step, eq, n in conn.execute(
            "SELECT step_id, equipment_id, COUNT(*) FROM wafer_history WHERE start_time >= ? GROUP BY step_id, equipment_id",
            (W.fmt(W.N_DAYS - W.WINDOW_DAYS),))}
        by_eq = {eq: [] for (eq,) in conn.execute("SELECT equipment_id FROM equipment ORDER BY equipment_id")}
        for event_id, eq, start, end in conn.execute(
                "SELECT event_id, equipment_id, start_time, end_time FROM maintenance ORDER BY start_time"):
            by_eq[eq].append((W.to_day(start), W.to_day(end), event_id))
        changes = [(rid, W.to_day(t)) for rid, t in conn.execute(
            "SELECT recipe_id, effective_from FROM recipes WHERE version > 1 ORDER BY effective_from")]
    finally:
        conn.close()
    return {"by_eq": by_eq, "changes": changes, "used": used}


def idle_days(events: list) -> float:
    """마지막 정비를 시작한 뒤로 지난 날 수 (정비가 없으면 전체 기간)."""
    return W.N_DAYS - events[-1][0] if events else float(W.N_DAYS)


# ---- 규칙: 사례 하나 → 후보 하나 (답을 내지 못하면 None) -------------------------------------
def short_gap(d):
    """같은 장비의 직전 정비와의 간격이 정비 주기의 최솟값보다 짧은 정비 (여럿이면 가장 짧은 것)."""
    gaps = [(b[0] - a[0], b[2]) for events in d["by_eq"].values() for a, b in zip(events, events[1:])]
    short = sorted(g for g in gaps if g[0] < PARAMS["maint_interval_days"][0] - EPS)
    return {"cause_type": "maintenance", "target_id": short[0][1]} if short else None


def overdue(d):
    """마지막 정비 뒤로 정비 주기의 최댓값보다 오래 지난 장비가 하나뿐이면 그 장비."""
    late = [eq for eq, events in d["by_eq"].items() if idle_days(events) > PARAMS["maint_interval_days"][1] + 0.5 + EPS]
    return {"cause_type": "equipment", "target_id": late[0]} if len(late) == 1 else None


def longest_idle(d):
    """가장 오래 정비하지 않은 장비."""
    return {"cause_type": "equipment", "target_id": max(d["by_eq"], key=lambda eq: idle_days(d["by_eq"][eq]))}


def only_recipe_change_near_window(d):
    """이상이 시작될 수 있는 기간에 적용된 recipe 변경이 하나뿐이면 그 recipe."""
    low, high = PARAMS["onset_day"]
    near = [rid for rid, day in d["changes"] if low <= day <= high]
    return {"cause_type": "recipe", "target_id": near[0]} if len(near) == 1 else None


def only_maintenance_near_window(d):
    """이상이 시작될 수 있는 기간에 끝난 정비가 하나뿐이면 그 정비."""
    low, high = PARAMS["onset_day"]
    near = [ev[2] for events in d["by_eq"].values() for ev in events if low <= ev[1] <= high]
    return {"cause_type": "maintenance", "target_id": near[0]} if len(near) == 1 else None


def busiest_equipment(d):
    """조사 기간에 웨이퍼를 가장 많이 처리한 장비."""
    return {"cause_type": "equipment", "target_id": max(sorted(d["used"]), key=lambda k: d["used"][k])[1]}


RULES = [
    ("항상 unknown", lambda d: None),
    ("간격이 주기보다 짧은 정비", short_gap),
    ("정비 주기를 넘긴 장비가 하나", overdue),
    ("가장 오래 정비하지 않은 장비", longest_idle),
    ("조사 기간 무렵의 recipe 변경이 하나", only_recipe_change_near_window),
    ("조사 기간 무렵의 정비가 하나", only_maintenance_near_window),
    ("조사 기간에 가장 많이 쓰인 장비", busiest_equipment),
]


def unchecked_guess(args: tuple[str, dict]) -> tuple[str, bool, str]:
    """확인 없이 추측하는 규칙. 돌려주는 값은 (사례의 유형, 맞았는지, 답한 유형).

    도구 없는 방식이 받는 표(전체와 제품별 수율 비교, 전체 제품의 장비별·chamber별 commonality, 최근 28일의 정비와
    recipe 변경 목록)에 보이는 값만 쓴다. 정비나 recipe 변경의 전후는 비교하지 않는다.
    """
    split, case = args
    d = CaseData(db_path(split, case["case_id"]))
    start, end = W.to_day(case["window_start"]), W.to_day(case["window_end"])
    drop = overall_drop(d, start, end)["t"]
    if drop is None or drop > CONFIG["t_overall"]:
        answer = {"cause_type": "none", "target_id": None}
    else:
        top_e, top_c = commonality(d, "equipment", start, end)[0], commonality(d, "chamber", start, end)[0]
        te, tc = rank_t(top_e), rank_t(top_c)
        if te is not None and te <= CONFIG["t_factor"]:
            # 가장 의심스러운 장비에 조사 기간 직전 1주부터 지금까지 끝난 정비가 있으면 (전후 비교 없이) 그 정비
            recent = [m for m in d.maintenance if m[1] == top_e["id"] and W.to_day(m[4]) >= start - 6]
            if recent:
                answer = {"cause_type": "maintenance", "target_id": recent[-1][0]}
            elif tc is not None and tc <= CONFIG["t_factor"] and d.chamber_equip[top_c["id"]] == top_e["id"] and tc <= te - 1.0:
                answer = {"cause_type": "chamber", "target_id": top_c["id"]}
            else:
                answer = {"cause_type": "equipment", "target_id": top_e["id"]}
        elif tc is not None and tc <= CONFIG["t_factor"]:
            answer = {"cause_type": "chamber", "target_id": top_c["id"]}
        else:   # 장비가 뚜렷하지 않다: 한 제품만 떨어졌으면 그 제품의 가장 최근 recipe 변경
            low = [p for p in sorted(d.spec_low) if (overall_drop(d, start, end, p)["t"] or 0.0) <= CONFIG["t_factor"]]
            changed = [r for r in d.recipes if r[3] > 1 and W.to_day(r[4]) >= end - 28 and r[2] in low]
            answer = ({"cause_type": "recipe", "target_id": changed[-1][0]} if len(low) == 1 and changed
                      else {"cause_type": "unknown", "target_id": None})
    hit = score_case(case["truth"], [answer], equip_lookup(d.chamber_equip, d.maintenance))["top1"]
    return case["kind"], bool(hit), answer["cause_type"]


def kind_from_counts(rows: list[tuple[str, tuple]]) -> int:
    """건수만으로 유형을 맞힌 사례 수. 건수가 같은 다른 사례들에서 가장 흔한 유형을 답한다 (자기 자신은 빼고)."""
    hits = 0
    for i, (kind, key) in enumerate(rows):
        others = Counter(k for j, (k, other) in enumerate(rows) if j != i and other == key)
        hits += bool(others) and others.most_common(1)[0][0] == kind
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--min-fired", type=int, default=6, help="답을 낸 사례가 이보다 적은 규칙은 판정하지 않는다")
    args = ap.parse_args()

    cases = load_cases(args.split)
    data = [read(db_path(args.split, c["case_id"])) for c in cases]
    lookups = [equip_lookup_db(db_path(args.split, c["case_id"])) for c in cases]
    bad = []
    print(f"{args.split} {len(cases)}건. 수율, 센서, 알람을 보지 않는 규칙으로 답했을 때:")
    print("  답을 낸 사례   그중 맞음   장비 수준으로 맞음   1순위 적중률*   규칙 (장비 수준으로 맞은 사례의 유형)")
    for name, rule in RULES:
        fired = right = right_equip = total = 0
        by_kind = Counter()
        for case, d, lookup in zip(cases, data, lookups):
            answer = rule(d)
            score = score_case(case["truth"], [answer or UNKNOWN], lookup)
            total += score["top1"]
            if answer:
                fired += 1
                right += score["top1"]
                right_equip += score["top1_equip"]
                by_kind[case["kind"]] += score["top1_equip"]
        flag = fired >= args.min_fired and right_equip >= fired / 2
        bad += [name] if flag else []
        detail = ", ".join(f"{k} {by_kind[k]}" for k in KINDS if by_kind[k])
        print(f"  {fired:>10d} {right:>10d} {right_equip:>14d} {100 * total / len(cases):>15.1f}    {name}"
              f"{f' ({detail})' if detail else ''}{'   ← 지름길' if flag else ''}")
    print("  * 답을 내지 못한 사례는 '원인을 특정할 수 없음'이라고 답한 것으로 친다. 항상 그렇게 답하면 "
          f"{100 * sum(c['truth']['cause_type'] == 'unknown' for c in cases) / len(cases):.1f}%다")

    counts = [(c["kind"], (sum(len(e) for e in d["by_eq"].values()), len(d["changes"]))) for c, d in zip(cases, data)]
    hits = kind_from_counts(counts)
    rate, chance = 100 * hits / len(cases), 100 / len(KINDS)
    flag = rate > 2 * chance
    bad += ["건수로 유형 맞히기"] if flag else []
    print(f"  정비 건수와 recipe 변경 건수로 유형 맞히기: {hits}건 ({rate:.1f}%, 우연이면 {chance:.1f}%){'   ← 지름길' if flag else ''}")

    # 참고: 영향을 받은 웨이퍼가 충분해야 한다는 조건(generate.py의 유효성 조건) 때문에 많이 쓰이는 장비가 원인으로
    # 조금 더 자주 뽑힌다. 단계가 8개라서 이것만으로는 원인을 짚을 수 없다 (위의 "가장 많이 쓰인 장비" 규칙).
    top = Counter()
    for case, d in zip(cases, data):
        eq = case["truth"].get("equipment_id")
        step = next((s for s, e in d["used"] if e == eq), None)
        if step is not None:
            top[case["kind"]] += d["used"][(step, eq)] == max(n for (s, _), n in d["used"].items() if s == step)
            top[case["kind"] + "/n"] += 1
    print("  참고: 원인 장비가 그 단계의 장비 3대 중 조사 기간에 가장 많이 쓰인 장비인 사례 (치우침이 없으면 1/3): "
          + ", ".join(f"{k} {top[k]}/{top[k + '/n']}" for k in KINDS if top[k + "/n"]))

    with ProcessPoolExecutor(12) as pool:
        guesses = list(pool.map(unchecked_guess, [(args.split, c) for c in cases]))
    right = sum(hit for _, hit, _ in guesses)
    print(f"  참고: 확인 없이 추측하는 규칙 (가장 의심스러운 장비에 최근 정비가 있으면 전후 비교 없이 그 정비): "
          f"{right}/{len(cases)} = {100 * right / len(cases):.1f}%")
    for kind in KINDS:
        rows = [g for g in guesses if g[0] == kind]
        said = ", ".join(f"{k} {v}" for k, v in Counter(g[2] for g in rows).most_common())
        print(f"        {kind:20s} {sum(g[1] for g in rows):2d}/{len(rows)}   (답한 유형: {said})")
    print("지름길 없음" if not bad else f"지름길이 있습니다: {bad}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
