"""실행 기록을 채점한다: 원인 적중률, 근거 대조, 조사 과정 통계 (GPU 불필요).

    python scripts/evaluate.py results/qwen3_8b/dev/agent.jsonl --split dev
    python scripts/evaluate.py results/qwen3_8b/dev/agent.jsonl --split dev --limit 12

결과: <실행 기록>.eval.json (요약), <실행 기록>.eval_items.jsonl (사례별)
실행 기록에 없는 사례와 오류로 끝난 사례는 틀린 것으로 센다 (--limit 을 주면 앞의 그만큼만 본다).
그런 사례가 있으면 [주의] 줄로 알려 준다. 서버 문제로 생긴 0점이 모델의 실력처럼 표에 들어가지 않게 하기 위해서다.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.agent import read_records  # noqa: E402
from fabagent.cases import db_path, load_cases  # noqa: E402
from fabagent.evidence import check_evidence, summarize_evidence  # noqa: E402
from fabagent.scoring import equip_lookup_db, format_summary, score_case, summarize  # noqa: E402
from fabagent.tools import SPEC_BY_NAME  # noqa: E402


def process_stats(recs: list[dict]) -> dict:
    """조사 과정 통계 (실행 기록이 있는 사례만)."""
    n = len(recs)
    if not n:
        return {"n": 0}

    def mean(key):
        return sum(r[key] for r in recs) / n

    calls = sum(r["tool_calls"] for r in recs)
    return {
        "n": n, "stop": dict(Counter(r["stop"] for r in recs)),
        "errors": sum(r["stop"] == "error" for r in recs),
        "llm_calls": mean("llm_calls"), "tool_calls": mean("tool_calls"),
        "tool_error_rate": sum(r["tool_errors"] for r in recs) / calls if calls else 0.0,
        "malformed_calls": sum(r["malformed_calls"] for r in recs),
        "format_retries": sum(r["format_retries"] for r in recs),
        "idle_turns": sum(r.get("idle_turns", 0) for r in recs),
        "truncated": sum(r["truncated"] for r in recs),
        "internal_errors": sum(len(r["internal_errors"]) for r in recs),
        "prompt_tokens": mean("prompt_tokens"), "completion_tokens": mean("completion_tokens"),
        "max_prompt_tokens": max(r["max_prompt_tokens"] for r in recs),
        "latency": mean("latency"), "llm_time": mean("llm_time"),
        # 그 도구를 한 번이라도 쓴 사례의 비율
        "tool_usage": {name: sum(name in r["tools_used"] for r in recs) / n for name in SPEC_BY_NAME},
    }


def evaluate(pred_path: Path, split: str, limit: int | None = None) -> tuple[dict, list[dict]]:
    cases = load_cases(split, limit)
    records, unreadable = read_records(pred_path)
    preds = {rec["case_id"]: rec for rec in records}   # 같은 사례가 두 번 있으면 나중 것
    items, checks, recs = [], [], []
    for case in cases:
        rec = preds.get(case["case_id"])
        cands = rec["candidates"] if rec else []
        item = {"case_id": case["case_id"], "kind": case["kind"],
                **score_case(case["truth"], cands, equip_lookup_db(db_path(split, case["case_id"]))),
                "stop": rec["stop"] if rec else "missing",
                "answered": [f"{c['cause_type']}:{c['target_id']}" for c in cands]}
        if rec:
            check = check_evidence(rec["answer"], rec["evidence"])
            checks.append(check)
            recs.append(rec)
            item["evidence_check"] = check
        items.append(item)
    summary = {"pred": str(pred_path), "split": split, "n": len(cases), "missing": len(cases) - len(recs),
               "unreadable_lines": unreadable, "mode": recs[0]["mode"] if recs else None,
               "accuracy": summarize(items), "evidence": summarize_evidence(checks), "process": process_stats(recs)}
    return summary, items


def _pct(x) -> str:
    return "없음" if x is None else f"{x * 100:.1f}%"


def format_report(summary: dict) -> str:
    e, p = summary["evidence"], summary["process"]
    lines = [f"[{summary['mode']}] {summary['pred']} ({summary['n']}건, 실행 기록이 없는 사례 {summary['missing']}건)",
             format_summary(summary["accuracy"])]
    if p["n"]:
        lines += [
            f"근거 대조 (답을 낸 {e['answered']}/{e['n']}건): 인용한 근거가 모두 실제 결과 {_pct(e['citations_ok'])} | "
            f"1순위 대상이 인용한 결과에 나옴 {_pct(e['top1_target_ok'])} | 수치 {e['numbers']}개 중 인용한 결과에 있는 것 "
            f"{_pct(e['numbers_supported'])} (결과에 없는 수치를 쓴 사례 {_pct(e['cases_with_unsupported_number'])})",
            f"조사 과정: 사례당 LLM 요청 {p['llm_calls']:.1f}회, 도구 호출 {p['tool_calls']:.1f}회 (그중 오류 {p['tool_error_rate'] * 100:.1f}%) | "
            f"해석 못 한 도구 호출 {p['malformed_calls']}건, 말뿐인 응답 {p['idle_turns']}건, 형식 재요청 {p['format_retries']}건, "
            f"잘린 응답 {p['truncated']}건",
            f"           종료 사유 {p['stop']} | 사례당 입력 토큰 합 {p['prompt_tokens']:,.0f} (한 요청 최대 {p['max_prompt_tokens']:,}), "
            f"출력 토큰 {p['completion_tokens']:,.0f} | 사례당 {p['latency']:.1f}초 (LLM 대기 {p['llm_time']:.1f}초)",
            "도구를 쓴 사례의 비율: " + "  ".join(f"{k} {v * 100:.0f}%" for k, v in p["tool_usage"].items()),
        ]
        if p["internal_errors"]:
            lines.append(f"[주의] 도구 코드 안에서 난 예외가 {p['internal_errors']}건 있습니다. 실행 기록의 internal_errors를 확인하세요.")
        if p["errors"]:
            lines.append(f"[주의] 오류로 끝난 사례 {p['errors']}건을 틀린 것으로 셌습니다 (모델의 답이 아니라 서버나 실행 환경의 문제입니다). "
                         "run_llm.py를 같은 명령으로 다시 실행하면 그 사례만 다시 돕니다.")
    if summary["missing"]:
        lines.append(f"[주의] 실행 기록이 없는 사례 {summary['missing']}건을 틀린 것으로 셌습니다.")
    if summary["unreadable_lines"]:
        lines.append(f"[주의] 실행 기록에 읽을 수 없는 줄이 {summary['unreadable_lines']}개 있어 건너뛰었습니다 (실행이 강제로 끊긴 흔적).")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pred")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()
    pred = Path(args.pred)
    summary, items = evaluate(pred, args.split, args.limit)
    pred.with_suffix(".eval.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    pred.with_suffix(".eval_items.jsonl").write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items))
    print(format_report(summary))


if __name__ == "__main__":
    main()
