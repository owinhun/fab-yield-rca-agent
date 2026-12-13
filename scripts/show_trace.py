"""실행 기록을 읽기 좋은 문서로 바꾼다 (에이전트가 어떻게 조사했는지 직접 읽어 보기 위한 것).

    python scripts/show_trace.py results/qwen3_8b/dev/agent.jsonl --split dev --n 20     # 고정된 방식으로 20건
    python scripts/show_trace.py results/qwen3_8b/dev/agent.jsonl --split dev --wrong --n 20
    python scripts/show_trace.py results/qwen3_8b/dev/agent.jsonl --split dev --case dev-003 dev-010

결과: reports/trace_<모델>_<split>_<방식>.md. 사례마다 맨 아래 "관찰" 칸은 직접 읽고 채운다.
evaluate.py를 먼저 돌렸으면 채점 결과와 근거 대조 결과도 같이 적힌다.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.agent import read_records  # noqa: E402
from fabagent.cases import PROJECT_ROOT, load_cases  # noqa: E402
from fabagent.llm import strip_think  # noqa: E402

HEADER = """# 실행 기록 {n}건 ({name})

- 전체 {total}건 중 {n}건을 뽑았다 ({how}).
- 사례마다 맨 아래 **관찰** 칸을 직접 채운다. 볼 만한 점: 첫 도구를 무엇으로 골랐나, 결과를 보고 다음 행동을 바꿨나,
  결과에 없는 말을 지어냈나, 언제 멈췄나, 틀렸다면 어느 단계에서 어긋났나.
- 다 읽은 뒤에 비슷한 것끼리 묶어 실패 유형 몇 가지로 정리한다.
"""


def clip(text: str, max_lines: int) -> str:
    lines = (text or "").splitlines()
    if len(lines) <= max_lines:
        return "\n".join(lines)
    return "\n".join(lines[:max_lines] + [f"... ({len(lines) - max_lines}줄 생략)"])


def fence(text: str) -> str:
    return "```\n" + text.replace("```", "'''") + "\n```"


def render(rec: dict, case: dict, item: dict | None, max_lines: int) -> str:
    t = case["truth"]
    truth = t["cause_type"] + (f" {t['target_id']}" if t["target_id"] else "")
    extra = [f"장비 {t['equipment_id']}" if t.get("equipment_id") and t["equipment_id"] != t["target_id"] else "",
             f"제품 {t['product_id']}" if t.get("product_id") else "", f"시작 {t['onset_time']}" if t["cause_type"] != "none" else ""]
    verdict = "" if item is None else (" · **1순위 맞음**" if item["top1"] else " · **1순위 틀림**")
    out = [f"\n---\n\n## {rec['case_id']} · {rec['kind']}{verdict}\n",
           f"- 정답: {truth}" + "".join(f" · {x}" for x in extra if x),
           f"- 종료 사유 {rec['stop']} · LLM 요청 {rec['llm_calls']}회 · 도구 호출 {rec['tool_calls']}회 (오류 {rec['tool_errors']}회)"
           f" · 해석 못 한 호출 {rec['malformed_calls']}회 · 형식 재요청 {rec['format_retries']}회 · {rec['latency']:.0f}초",
           "\n### 조사 과정\n"]
    if rec.get("error"):
        out.append(f"서버 오류: {rec['error']}\n")
    step = 0
    for m in rec["messages"][1:]:   # 시스템 프롬프트는 뺀다
        role, content = m["role"], m.get("content") or ""
        if role == "user":
            out.append(("**요청**\n\n" if step == 0 else "**(실행기의 안내)**\n\n") + fence(clip(content, max_lines)) + "\n")
        elif role == "assistant":
            step += 1
            said, thought = strip_think(content), len(content) - len(strip_think(content))
            note = f" (생각 {thought}자 생략)" if thought > 20 else ""
            out.append(f"**{step}. 모델**{note}" + (f"\n\n{fence(clip(said, max_lines))}" if said.strip() else "") + "\n")
            for c in m.get("tool_calls") or []:
                out.append(f"- 도구 호출: `{c['function']['name']}` 인자 `{c['function']['arguments']}`")
        elif role == "tool":
            out.append("\n" + fence(clip(content, max_lines)) + "\n")
    out.append("### 최종 답\n")
    if rec["answer"] is None:
        out.append("형식에 맞는 답을 내지 못했다.\n")
    else:
        for k, c in enumerate(rec["answer"]["candidates"], 1):
            product = f" (제품 {c['product_id']})" if c.get("product_id") else ""
            out.append(f"{k}. `{c['cause_type']}` {c['target_id'] or ''}{product} · 근거 {', '.join(c['evidence']) or '없음'}\n"
                       f"   - {c['explanation']}")
        out.append(f"\n보고서: {rec['answer']['report']}\n")
    if item and "evidence_check" in item:
        e = item["evidence_check"]
        out.append(f"근거 대조: 인용한 근거 {'모두 실제 결과' if e['citations_ok'] else '문제 있음 (없는 번호: ' + (', '.join(e['missing_refs']) or '근거 없는 후보') + ')'}"
                   f" · 1순위 대상이 근거에 {'나옴' if e['top1_target_ok'] else '해당 없음' if e['top1_target_ok'] is None else '안 나옴'}"
                   f" · 수치 {e['numbers_supported']}/{e['numbers']}개가 근거에 있음"
                   + (f" (없는 수치: {', '.join(e['unsupported_numbers'])})" if e["unsupported_numbers"] else "") + "\n")
    out.append("**관찰:** \n")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pred")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--case", nargs="*", default=None, help="사례 ID를 직접 고른다")
    ap.add_argument("--wrong", action="store_true", help="1순위가 틀린 사례에서만 뽑는다 (evaluate.py를 먼저 실행)")
    ap.add_argument("--max-lines", type=int, default=30, help="도구 결과 하나에서 보여줄 줄 수")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    pred = Path(args.pred)
    recs = {}
    for r in read_records(pred)[0]:
        recs[r["case_id"]] = r
    cases = {c["case_id"]: c for c in load_cases(args.split)}
    items_path = pred.with_suffix(".eval_items.jsonl")
    items = {i["case_id"]: i for i in map(json.loads, items_path.read_text().splitlines())} if items_path.exists() else {}
    if args.case:
        missing = [c for c in args.case if c not in recs]
        if missing:
            sys.exit(f"[trace] 실행 기록에 없는 사례: {missing}")
        picked, how = args.case, "직접 고름"
    else:
        pool = sorted(recs)
        if args.wrong:
            if not items:
                sys.exit(f"[trace] {items_path} 가 없습니다. scripts/evaluate.py 를 먼저 실행하세요.")
            pool = [c for c in pool if c in items and not items[c]["top1"]]
        picked = sorted(random.Random(args.seed).sample(pool, min(args.n, len(pool))))
        how = f"{'1순위가 틀린 사례에서 ' if args.wrong else ''}seed {args.seed}"
    if not picked:
        sys.exit("[trace] 뽑을 사례가 없습니다.")
    name = f"{pred.parent.parent.name}_{pred.parent.name}_{pred.stem}"
    text = HEADER.format(n=len(picked), name=name, total=len(recs), how=how) + "".join(
        render(recs[c], cases[c], items.get(c), args.max_lines) for c in picked)
    out = Path(args.out) if args.out else PROJECT_ROOT / "reports" / f"trace_{name}{'_wrong' if args.wrong else ''}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(f"[trace] {len(picked)}건을 {out} 에 썼습니다")


if __name__ == "__main__":
    main()
