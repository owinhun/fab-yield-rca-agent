"""사례를 만든다: 사례 DB는 data4에, 사례 목록(정답 포함)은 cases/<split>.json 에.

    python scripts/make_cases.py --split dev      # 개발용 120건 (유형마다 20건)
    python scripts/make_cases.py --split dev2     # 확인용 120건. 프롬프트를 고칠 때 보지 않는 사례
    python scripts/make_cases.py --split test     # 결과표용 120건. 한 번 만든 뒤에는 바꾸지 않는다
    python scripts/make_cases.py --split dev --check   # 목록에 적힌 해시대로 다시 만들어지는지 확인
    python scripts/make_cases.py --split test --restore  # 목록은 그대로 두고 DB만 다시 만든다 (저장소를 새로 받았을 때)

사례는 유형이 번갈아 나오도록 번호를 매긴다. 앞에서 몇 건만 잘라 써도 유형이 고르게 들어간다.
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.cases import PROJECT_ROOT, SPLITS, case_root  # noqa: E402
from fabagent.generate import KINDS, PARAMS, generate_case  # noqa: E402


def specs(split: str) -> list[tuple[str, int, str]]:
    seed0, per_kind = SPLITS[split]
    return [(f"{split}-{i + 1:03d}", seed0 + i, KINDS[i % len(KINDS)]) for i in range(per_kind * len(KINDS))]


def _make(args):
    case_id, seed, kind, path = args
    return generate_case(case_id, seed, kind, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", required=True, choices=sorted(SPLITS))
    ap.add_argument("--check", action="store_true", help="DB를 쓰지 않고, 목록의 해시와 같은 사례가 만들어지는지만 본다")
    ap.add_argument("--force", action="store_true", help="이미 있는 목록을 덮어쓴다")
    ap.add_argument("--restore", action="store_true",
                    help="목록(cases/<split>.json)은 그대로 두고 DB만 다시 만든 뒤, 목록의 해시와 같은지 확인한다")
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    manifest = PROJECT_ROOT / "cases" / f"{args.split}.json"
    out_dir = case_root() / args.split
    jobs = [(cid, seed, kind, None if args.check else str(out_dir / f"{cid}.sqlite"))
            for cid, seed, kind in specs(args.split)]
    if args.check or args.restore:
        old = {c["case_id"]: c["db_hash"] for c in json.loads(manifest.read_text())["cases"]}
    elif manifest.exists() and not args.force:
        sys.exit(f"[cases] {manifest} 가 이미 있습니다. 결과표용 사례는 한 번 만든 뒤 바꾸지 않습니다. "
                 "정말 다시 만들려면 --force 를 붙이세요.")
    with ProcessPoolExecutor(args.workers) as pool:
        cases = list(pool.map(_make, jobs))
    if args.check or args.restore:
        bad = [c["case_id"] for c in cases if old.get(c["case_id"]) != c["db_hash"]]
        if args.restore:
            print(f"[cases] {args.split}: DB {len(cases)}건 → {out_dir}")
        print(f"[cases] {args.split}: {len(cases)}건 중 해시가 다른 사례 {len(bad)}건 {bad[:5]}")
        sys.exit(1 if bad else 0)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"split": args.split, "params": PARAMS, "cases": cases}, indent=1, ensure_ascii=False))
    print(f"[cases] {args.split}: {len(cases)}건 → {out_dir} (목록: {manifest})")


if __name__ == "__main__":
    main()
