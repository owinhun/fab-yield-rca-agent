"""결과표를 만든다 (GPU 불필요).

    python scripts/make_table.py --split dev                 # 화면에 출력
    python scripts/make_table.py --split test --write        # README.md의 결과표 자리를 갱신

필요한 파일. 없는 줄은 "아직 없음"으로 나온다.
  results/baseline/<split>.eval.json              python scripts/run_baseline.py --split <split>
  results/<model>/<split>/no_tools.eval.json      run_llm.py --mode no_tools 다음에 evaluate.py
  results/<model>/<split>/agent.eval.json         run_llm.py --mode agent 다음에 evaluate.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.cases import PROJECT_ROOT  # noqa: E402
from fabagent.generate import KINDS  # noqa: E402

KIND_LABELS = {"chamber_drift": "chamber", "recipe_change": "recipe", "maintenance_offset": "정비",
               "product_equipment": "제품×장비", "sensor_only": "센서 함정", "unexplained": "원인 불명"}
START, END = "<!-- result-table:start -->", "<!-- result-table:end -->"


def load(path: Path) -> dict | None:
    return json.loads(path.read_text()) if path.exists() else None


def pct(x, digits: int = 1) -> str:
    return "—" if x is None else f"{x * 100:.{digits}f}"


def accuracy_row(name: str, acc: dict | None) -> str:
    if acc is None:
        return f"| {name} | 아직 없음 |" + " |" * (3 + len(KINDS))
    o = acc["overall"]
    hits = o.get("top1_hits", round(o["top1"] * o["n"]))
    cells = [f"**{pct(o['top1'])}** ({hits}/{o['n']})", pct(o["top3"]), pct(o["top1_equip"])]
    cells += [pct(acc["by_kind"][k]["top1"], 0) if k in acc["by_kind"] else "—" for k in KINDS]
    fa = o.get("false_attribution")
    cells.append(f"{fa[0]}/{fa[1]}" if fa else "—")
    return f"| {name} | " + " | ".join(cells) + " |"


def process_row(name: str, summary: dict | None) -> str:
    if summary is None or not summary["process"]["n"]:
        return f"| {name} | 아직 없음 |" + " |" * 7
    e, p = summary["evidence"], summary["process"]
    cells = [f"{e['answered']}/{summary['n']}", pct(e["citations_ok"]), pct(e["top1_target_ok"]), pct(e["numbers_supported"]),
             f"{p['tool_calls']:.1f}", pct(p["tool_error_rate"]), f"{p['prompt_tokens']:,.0f}", f"{p['latency']:.0f}초"]
    return f"| {name} | " + " | ".join(cells) + " |"


def build(root: Path, split: str, model: str) -> str:
    base = load(root / "baseline" / f"{split}.eval.json")
    no_tools = load(root / model / split / "no_tools.eval.json")
    agent = load(root / model / split / "agent.eval.json")
    sizes = {name: s["overall"]["n"] for name, s in (("규칙 기반", base), ("도구 없음", (no_tools or {}).get("accuracy")),
                                                     ("에이전트", (agent or {}).get("accuracy"))) if s}
    n = next(iter(sizes.values()), 0)
    kind_n = n // len(KINDS) if n else 0
    lines = [
        f"사례 {n}건 ({split}, 유형마다 {kind_n}건), LLM은 `{model}`. 숫자는 원인 적중률(%)이고 괄호는 맞힌 사례 수다.",
        "",
        "| 방식 | 1순위 적중률 | 3순위 안 | 장비 수준 | " + " | ".join(KIND_LABELS[k] for k in KINDS) + " | 원인 불명에서 잘못 지목 |",
        "|---|---|---|---|" + "---|" * (len(KINDS) + 1),
        accuracy_row("1. 규칙 기반 (commonality)", base),
        accuracy_row("2. LLM, 미리 뽑은 요약만 받음 (도구 없음)", no_tools["accuracy"] if no_tools else None),
        accuracy_row("3. LLM 에이전트 (절차 안내 + 도구 사용)", agent["accuracy"] if agent else None),
        "",
        "- 1순위 적중률: 첫 번째로 답한 원인이 정답과 유형, 대상 ID까지 같은 비율. 유형별 칸도 이 기준이다.",
        "- 장비 수준: 정답이 chamber나 정비일 때 그 장비를 짚었으면 맞은 것으로 본 비율.",
        "- 센서 함정의 정답은 \"수율 저하 없음\", 원인 불명의 정답은 \"특정할 수 없음\"이다.",
        "- 원인 불명에서 잘못 지목: 정답이 \"특정할 수 없음\"인 사례 가운데 장비, chamber, 정비, recipe 같은 구체적인 원인을 1순위로 답한 수.",
        "- 2번과 3번은 받는 정보가 다르다. 2번은 미리 뽑은 결과 5개만 한 번에 받고, 3번은 조사 절차를 안내받으며 제품별 비교와 "
        "센서까지 직접 조회한다. 두 줄의 차이는 \"도구를 쓴 효과\"만이 아니라 정보의 양, 여러 번의 조회, 절차 안내가 합쳐진 것이다.",
        "",
        "| 방식 | 답을 낸 사례 | 인용한 근거가 실제 결과 | 대상이 근거에 나옴 | 수치가 근거에 있음 | 도구 호출/사례 | 도구 호출 오류 | 입력 토큰/사례 | 시간/사례 |",
        "|---|---|---|---|---|---|---|---|---|",
        process_row("2. LLM, 미리 뽑은 요약만 받음 (도구 없음)", no_tools),
        process_row("3. LLM 에이전트 (절차 안내 + 도구 사용)", agent),
        "",
        "- 근거 대조 세 칸(%)은 정답 여부와는 별개로, 답이 실제 도구 결과에 근거하는지를 본다. 분모가 서로 다르다: "
        "\"인용한 근거가 실제 결과\"는 답을 낸 사례, \"대상이 근거에 나옴\"은 그중 1순위로 장비·chamber·정비·recipe를 "
        "짚은 사례, \"수치가 근거에 있음\"은 답에 적힌 수치 전체.",
        "- 시간은 여러 사례를 동시에 돌릴 때의 사례당 소요 시간이라 서버 부하에 따라 달라진다.",
    ]
    if len(set(sizes.values())) > 1:
        lines.append("- [주의] 방식마다 채점한 사례 수가 다르다 (" + ", ".join(f"{k} {v}건" for k, v in sizes.items())
                     + "). 같은 사례로 다시 채점해야 비교할 수 있다.")
    for name, s in (("도구 없음", no_tools), ("에이전트", agent)):
        if s and s["missing"]:
            lines.append(f"- [주의] {name}: 실행 기록이 없는 사례 {s['missing']}건을 틀린 것으로 셌다.")
        if s and s["process"]["n"] and s["process"].get("errors"):
            lines.append(f"- [주의] {name}: 오류로 끝난 사례 {s['process']['errors']}건을 틀린 것으로 셌다 "
                         "(모델의 답이 아니라 서버나 실행 환경의 문제다. run_llm.py를 다시 실행하면 그 사례만 다시 돈다).")
        if s and s["process"]["n"] and s["process"]["internal_errors"]:
            lines.append(f"- [주의] {name}: 도구 코드 안에서 난 예외가 {s['process']['internal_errors']}건 있다.")
    if split == "dev":
        lines.append("- [주의] 개발용 사례의 수치다. 난이도, 기준선의 기준값, 프롬프트를 이 사례로 정했으므로 최종 결과로 쓰지 않는다.")
    elif split == "dev2":
        lines.append("- [주의] 확인용 사례의 수치다. 개발용에서 정한 것이 처음 보는 사례에서도 통하는지 보는 용도이고, 최종 결과표는 test로 만든다.")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--model", default="qwen3_8b")
    ap.add_argument("--dir", default=None, help="결과 폴더 (기본: results)")
    ap.add_argument("--write", action="store_true", help="README.md의 결과표 자리를 갱신한다")
    args = ap.parse_args()
    table = build(Path(args.dir) if args.dir else PROJECT_ROOT / "results", args.split, args.model)
    print(table)
    if args.write:
        readme = PROJECT_ROOT / "README.md"
        text = readme.read_text()
        if START not in text or END not in text:
            sys.exit(f"[table] README.md에 {START} 와 {END} 가 없습니다.")
        head, rest = text.split(START, 1)
        readme.write_text(f"{head}{START}\n{table}\n{END}{rest.split(END, 1)[1]}")
        print(f"\n[table] {readme} 의 결과표를 갱신했습니다")


if __name__ == "__main__":
    main()
