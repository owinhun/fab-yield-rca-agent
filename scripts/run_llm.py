"""결과표 2, 3번 줄: LLM에게 사례를 조사시킨다 (모델 서버 필요).

    python scripts/run_llm.py --mode agent --model qwen3_8b --split dev --limit 12    # 유형마다 2건씩 먼저 돌려 본다
    python scripts/run_llm.py --mode agent --model qwen3_8b --split dev
    python scripts/run_llm.py --mode no_tools --model qwen3_8b --split dev

  agent     모델이 도구를 골라 부르며 조사한다
  no_tools  정해진 결과 몇 개를 미리 뽑아 주고 한 번에 답하게 한다

결과는 results/<model>/<split>/<mode>.jsonl 에 사례마다 한 줄씩 쌓인다 (대화 전체, 도구 결과, 최종 답).
중간에 끊겨도 같은 명령으로 이어서 돌린다. 설정, 프롬프트, 코드, 사례가 달라졌으면 섞이지 않도록 멈춘다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.agent import RUNNERS, RunConfig, read_records, run_case  # noqa: E402
from fabagent.cases import PROJECT_ROOT, db_path, load_cases  # noqa: E402
from fabagent.llm import make_client  # noqa: E402
from fabagent.prompts import PROMPT_VERSION  # noqa: E402

# 결과에 영향을 주는 코드. 이 파일들이 바뀌면 이전 결과에 이어서 돌리지 않는다.
# (scoring.py는 답으로 받아들이는 cause_type 목록을 정한다)
CODE_FILES = ["agent.py", "analysis.py", "db.py", "llm.py", "prompts.py", "scoring.py", "tools.py", "world.py"]


def code_hash() -> str:
    h = hashlib.sha256()
    for name in CODE_FILES:
        h.update((PROJECT_ROOT / "src" / "fabagent" / name).read_bytes())
    return h.hexdigest()[:12]


def run_signature(mode: str, split: str, model_cfg: dict, run_cfg: RunConfig, cases: list[dict]) -> dict:
    """이 값이 같아야 같은 조건의 실행이다.

    사례는 DB 해시와 모델에게 주는 요청문, 조사 기간으로 본다 (다시 만든 사례에 이어서 돌리지 않도록).
    """
    seen = "".join(f"{c['db_hash']}|{c['request']}|{c['window_start']}|{c['window_end']}\n" for c in cases)
    return {"mode": mode, "split": split, "model": model_cfg["model"], "extra_body": model_cfg.get("extra_body") or {},
            "run": asdict(run_cfg), "prompt": PROMPT_VERSION, "code": code_hash(),
            "cases": hashlib.sha256(seen.encode()).hexdigest()[:12]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=sorted(RUNNERS))
    ap.add_argument("--model", default="qwen3_8b", help="configs/models/<이름>.yaml")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--limit", type=int, default=None, help="앞에서 몇 건만 (유형이 번갈아 나오므로 6의 배수로)")
    ap.add_argument("--workers", type=int, default=8, help="동시에 조사할 사례 수")
    ap.add_argument("--out", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--max-tool-calls", type=int, default=None)
    ap.add_argument("--report-language", default="English", help="보고서 문장의 언어 (예: Korean)")
    ap.add_argument("--overwrite", action="store_true", help="이전 결과를 지우고 처음부터 돌린다")
    ap.add_argument("--resume-anyway", action="store_true", help="조건이 달라졌어도 이전 결과에 이어서 돌린다")
    args = ap.parse_args()

    model_cfg = yaml.safe_load((PROJECT_ROOT / "configs" / "models" / f"{args.model}.yaml").read_text())
    run_cfg = RunConfig.from_model(model_cfg, report_language=args.report_language)
    if args.max_tool_calls is not None:
        run_cfg.max_tool_calls = args.max_tool_calls
    cases = load_cases(args.split, args.limit)
    out = Path(args.out) if args.out else PROJECT_ROOT / "results" / args.model / args.split / f"{args.mode}.jsonl"
    cfg_path = out.with_suffix(".config.yaml")
    sig = run_signature(args.mode, args.split, model_cfg, run_cfg, load_cases(args.split))

    # 서버부터 확인한다. 서버가 꺼져 있을 때 이전 결과 파일을 건드리지 않기 위해서다
    client = make_client(model_cfg, args.base_url)
    try:
        served = client.served_models()
    except Exception as e:   # noqa: BLE001
        sys.exit(f"[run] 모델 서버에 연결할 수 없습니다 ({args.base_url or model_cfg['base_url']}): {type(e).__name__}\n"
                 f"      bash scripts/serve_vllm.sh {args.model.split('_think')[0]} 로 먼저 서버를 띄우세요.")
    if model_cfg["model"] not in served:
        sys.exit(f"[run] 서버에 모델 '{model_cfg['model']}' 이 없습니다 (서버에 있는 모델: {served}).")

    done: set[str] = set()
    if out.exists() and not args.overwrite:
        old = (yaml.safe_load(cfg_path.read_text()) or {}).get("signature") if cfg_path.exists() else None
        if old != sig and not args.resume_anyway:
            changed = sorted(k for k in sig if (old or {}).get(k) != sig[k])
            sys.exit(f"[run] {out} 에 다른 조건으로 돌린 결과가 있습니다 (달라진 항목: {', '.join(changed)}).\n"
                     "      처음부터 다시 돌리려면 --overwrite, 그래도 이어서 돌리려면 --resume-anyway 를 붙이세요.")
        # 오류로 끝난 사례는 다시 돌린다. 쓰다 만 줄(실행이 강제로 끊긴 흔적)은 버리고 그 사례도 다시 돌린다
        records, unreadable = read_records(out)
        kept = [r for r in records if r["stop"] != "error"]
        if unreadable:
            print(f"[run] {out} 에서 읽을 수 없는 줄 {unreadable}개를 버렸습니다 (그 사례는 다시 돌립니다).")
        out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
        done = {r["case_id"] for r in kept}
    todo = [c for c in cases if c["case_id"] not in done]

    out.parent.mkdir(parents=True, exist_ok=True)
    if args.overwrite and out.exists():
        out.unlink()
    cfg_path.write_text(yaml.safe_dump({"signature": sig, "limit": args.limit, "workers": args.workers,
                                        "base_url": args.base_url or model_cfg["base_url"]}, allow_unicode=True, sort_keys=False))
    print(f"[run] {args.mode} / {args.model} / {args.split}: {len(todo)}건 실행 (이미 끝난 {len(cases) - len(todo)}건은 건너뜀) → {out}", flush=True)

    stops, t0 = Counter(), time.time()
    pool = ThreadPoolExecutor(args.workers)
    # run_case는 예외를 내지 않는다 (오류도 기록 하나로 남는다). 사례 하나 때문에 다른 사례의 결과를 잃지 않는다
    futures = [pool.submit(run_case, args.mode, c, db_path(args.split, c["case_id"]), client, run_cfg) for c in todo]
    written, interrupted = set(), False
    with out.open("a") as f:
        def save(fut):
            rec = fut.result()
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            written.add(fut)
            stops[rec["stop"]] += 1
            if len(written) % 10 == 0 or len(written) == len(futures):
                print(f"[run] {len(written)}/{len(futures)}  {time.time() - t0:.0f}초  종료 사유 {dict(stops)}", flush=True)

        try:
            for fut in as_completed(futures):
                save(fut)
        except KeyboardInterrupt:
            interrupted = True
            pool.shutdown(wait=False, cancel_futures=True)   # 아직 시작하지 않은 사례는 취소
            rest = [x for x in futures if not x.cancelled() and x not in written]
            print(f"\n[run] 중단 요청을 받았습니다. 진행 중인 {sum(not x.done() for x in rest)}건만 마치고 끝냅니다 "
                  "(바로 끝내려면 Ctrl-C를 한 번 더).", flush=True)
            for fut in as_completed(rest):
                save(fut)
    pool.shutdown()
    if interrupted:
        print(f"[run] 중단됨. 저장 {len(written)}건, 남은 사례 {len(futures) - len(written)}건. 같은 명령으로 이어서 돌릴 수 있습니다.")
        sys.exit(130)
    if stops["error"]:
        print(f"[run] 오류로 끝난 사례가 {stops['error']}건 있습니다 (기록의 error 항목 참고). 같은 명령을 다시 실행하면 "
              "그 사례만 다시 돌립니다. 그대로 채점하면 틀린 것으로 셉니다.")
    print(f"[run] 끝. 채점: python scripts/evaluate.py {out} --split {args.split}" + (f" --limit {args.limit}" if args.limit else ""))


if __name__ == "__main__":
    main()
