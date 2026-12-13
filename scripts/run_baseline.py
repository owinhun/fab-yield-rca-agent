"""결과표 1번 줄: 규칙 기반 기준선을 돌리고 채점한다 (GPU 불필요).

    python scripts/run_baseline.py --split dev
    python scripts/run_baseline.py --split test
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent import world as W  # noqa: E402
from fabagent.analysis import CaseData  # noqa: E402
from fabagent.baseline import diagnose  # noqa: E402
from fabagent.cases import PROJECT_ROOT, db_path, load_cases  # noqa: E402
from fabagent.scoring import equip_lookup, format_summary, score_case, summarize  # noqa: E402


def run_one(args) -> dict:
    split, case, cfg = args
    data = CaseData(db_path(split, case["case_id"]))
    cands = diagnose(data, W.to_day(case["window_start"]), W.to_day(case["window_end"]), cfg)
    return {"case_id": case["case_id"], "kind": case["kind"], "candidates": cands,
            **score_case(case["truth"], cands, equip_lookup(data.chamber_equip, data.maintenance))}


def run(split: str, limit: int | None = None, cfg: dict | None = None, workers: int = 16) -> list[dict]:
    with ProcessPoolExecutor(workers) as pool:
        return list(pool.map(run_one, [(split, c, cfg) for c in load_cases(split, limit)]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    rows = run(args.split, args.limit)
    summary = summarize(rows)
    out = Path(args.out) if args.out else PROJECT_ROOT / "results" / "baseline" / f"{args.split}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    out.with_suffix(".eval.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    print(format_summary(summary))


if __name__ == "__main__":
    main()
