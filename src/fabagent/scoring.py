"""채점: 답한 원인 후보를 심어 둔 정답과 비교한다.

답의 형식은 {"cause_type", "target_id"} 후보의 순위 목록이다 (원하면 "product_id"로 "이 제품에서만"이라는 조건을 붙인다).
  cause_type: chamber | equipment | recipe | maintenance | none | unknown
  none은 "수율 저하 없음", unknown은 "수율은 떨어졌지만 데이터로는 원인을 특정할 수 없음".

엄격한 기준(top1, top3): 유형과 대상 ID가 정답과 같아야 한다 (none, unknown은 유형만).
장비 수준 기준(top1_equip): 정답이 chamber나 정비일 때, 그 장비(또는 그 장비의 다른 표현)를 답했으면 맞은 것으로 본다.
제품 조건(top1_product): 정답이 "특정 제품이 특정 장비를 거칠 때"인 사례에서, 장비와 함께 그 제품까지 짚었는지.
  이 조건은 top1에는 넣지 않고 따로 본다. top1은 모든 유형에서 "원인으로 짚은 대상이 맞는가"만 본다.
"""
from __future__ import annotations

from collections import defaultdict

import numpy as np

from .db import connect_ro

CAUSE_TYPES = ("chamber", "equipment", "recipe", "maintenance", "none", "unknown")


def norm(candidate: dict) -> tuple[str, str]:
    ctype = str(candidate.get("cause_type") or "").strip().lower()
    target = "" if ctype in ("none", "unknown") else str(candidate.get("target_id") or "").strip().upper()
    return ctype, target


def strict_hit(truth: dict, candidate: dict) -> bool:
    return norm(candidate) == norm(truth)


def lenient_hit(truth: dict, candidate: dict, equip_of: dict[str, str]) -> bool:
    """equip_of: chamber ID나 정비 ID → 장비 ID."""
    if strict_hit(truth, candidate):
        return True
    ctype, target = norm(candidate)
    if truth.get("equipment_id") and ctype in ("chamber", "equipment", "maintenance"):
        return equip_of.get(target, target) == truth["equipment_id"].upper()
    return False


def score_case(truth: dict, candidates: list[dict], equip_of: dict[str, str]) -> dict:
    cands = [c for c in candidates if isinstance(c, dict)][:3]
    top1 = bool(cands) and strict_hit(truth, cands[0])
    out = {
        "top1": top1,
        "top3": any(strict_hit(truth, c) for c in cands),
        "top1_equip": bool(cands) and lenient_hit(truth, cands[0], equip_of),
    }
    if truth.get("cause_type") == "unknown":   # 정답이 "특정할 수 없음"인데 구체적인 원인을 지목했는가
        named_type = str(cands[0].get("cause_type") or "").strip().lower() if cands else ""
        out["false_attribution"] = named_type not in ("", "unknown", "none")
    if truth.get("kind") == "product_equipment":   # 이 유형에만 있는 보조 지표
        named = str(cands[0].get("product_id") or "").strip().upper() if cands else ""
        out["top1_product"] = top1 and named == str(truth.get("product_id") or "").upper()
    return out


def equip_lookup(chamber_equip: dict, maintenance: list) -> dict[str, str]:
    out = {c.upper(): e.upper() for c, e in chamber_equip.items()}
    out.update({m[0].upper(): m[1].upper() for m in maintenance})
    return out


def equip_lookup_db(db_path) -> dict[str, str]:
    """사례 DB에서 바로 읽은 equip_lookup."""
    conn = connect_ro(db_path)
    try:
        return equip_lookup(dict(conn.execute("SELECT chamber_id, equipment_id FROM chambers")),
                            conn.execute("SELECT event_id, equipment_id FROM maintenance").fetchall())
    finally:
        conn.close()


def bootstrap_ci(values, n_boot: int = 2000, seed: int = 0) -> tuple[float, float]:
    arr = np.asarray(values, dtype=float)
    if len(arr) == 0:
        return (float("nan"), float("nan"))
    means = np.random.default_rng(seed).choice(arr, size=(n_boot, len(arr)), replace=True).mean(axis=1)
    return float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))


def summarize(rows: list[dict]) -> dict:
    """rows: 사례별 {"kind", "top1", "top3", "top1_equip", ...}."""
    def stat(rs):
        out = {"n": len(rs)}
        for key in ("top1", "top3", "top1_equip"):
            vals = [float(r[key]) for r in rs]
            lo, hi = bootstrap_ci(vals)
            out[key] = float(np.mean(vals)) if vals else float("nan")
            out[f"{key}_ci95"] = [lo, hi]
        named = [float(r["top1_product"]) for r in rs if "top1_product" in r]
        if named:
            out["top1_product"] = float(np.mean(named))
        out["top1_hits"] = int(sum(bool(r["top1"]) for r in rs))
        wrong = [bool(r["false_attribution"]) for r in rs if "false_attribution" in r]
        if wrong:   # [잘못 지목한 사례 수, 정답이 "특정할 수 없음"인 사례 수]
            out["false_attribution"] = [int(sum(wrong)), len(wrong)]
        return out

    by_kind = defaultdict(list)
    for r in rows:
        by_kind[r["kind"]].append(r)
    return {"overall": stat(rows), "by_kind": {k: stat(v) for k, v in by_kind.items()}}


def format_summary(summary: dict) -> str:
    """summarize()의 결과를 사람이 읽는 몇 줄로."""
    def line(name, s):
        extra = f"  제품 조건까지 {s['top1_product'] * 100:5.1f}" if "top1_product" in s else ""
        if "false_attribution" in s and name != "전체":
            extra += f"  구체적 원인을 잘못 지목 {s['false_attribution'][0]}/{s['false_attribution'][1]}"
        return (f"  {name:20s} n={s['n']:3d}  1순위 {s['top1'] * 100:5.1f}  3순위 안 {s['top3'] * 100:5.1f}  "
                f"장비 수준 1순위 {s['top1_equip'] * 100:5.1f}{extra}")
    o = summary["overall"]
    lines = [f"원인 적중률 1순위 = {o['top1'] * 100:.1f}  (95% CI {o['top1_ci95'][0] * 100:.1f}~{o['top1_ci95'][1] * 100:.1f}, n={o['n']})",
             line("전체", {k: v for k, v in o.items() if k != "top1_product"})]
    return "\n".join(lines + [line(kind, s) for kind, s in summary["by_kind"].items()])
