#!/usr/bin/env bash
# GPU 실험을 단계별로 실행한다. 모델 서버가 먼저 떠 있어야 한다 (GPUS=2 bash scripts/serve_vllm.sh qwen3_8b).
#
#   bash scripts/run_table.sh check            # 1) 개발용 12건으로 서버와 도구 호출 확인 (약 1분 반)
#   bash scripts/run_table.sh dev              # 2) 개발용 120건을 두 방식으로 (약 7분). 프롬프트 버전별 점수를 나란히 보여준다
#   bash scripts/run_table.sh dev2             # 3) 확인용 120건을 두 방식으로 (약 7분). 처음 보는 사례에서도 통하는지 본다
#   FINAL=1 bash scripts/run_table.sh test     # 4) 결과표용 120건을 만들고 세 방식을 돌려 README의 결과표를 채운다 (약 8분)
#   SPLIT=dev2 bash scripts/run_table.sh table # 결과표만 다시 출력
#
# 순서와 판단:
#   - 2)에서 지금 프롬프트가 지난 버전보다 나쁘면 3)으로 가지 말고 지난 버전으로 되돌린다
#     (버전별 prompts.py 와 tools.py 사본을 따로 보관해 두고 되돌린다).
#   - 3)은 확인만 한다. 이 결과를 보고 프롬프트나 도구를 고치면 확인용이 아니게 된다.
#   - 4)는 한 번만 돌린다. 돌린 뒤에는 프롬프트, 도구, 난이도, 기준선을 고치지 않는다.
# 중간에 끊겨도 같은 명령을 다시 실행하면 끝난 사례는 건너뛴다.
# 프롬프트 버전(prompts.py의 PROMPT_VERSION)이 바뀌었으면 이전 결과를 prompt_<이전 버전>/ 으로 옮기고 새로 돌린다.
#
# 환경 변수: MODEL(기본 qwen3_8b), WORKERS(기본 8), BASE_URL(서버를 다른 포트로 띄웠을 때),
#            점검용으로 LIMIT, OUT_DIR 를 바꿀 수 있다 (scripts/smoke_test.sh 가 쓴다).
set -euo pipefail

cd "$(dirname "$0")/.."
# 이 서버에만 해당하는 설정(가상환경, 모델 캐시 위치 등)은 configs/local.env 에 둔다. git에 올리지 않는다
# (configs/local.env.example 참고). 없으면 지금 셸의 python과 환경 변수를 그대로 쓴다.
[ -f configs/local.env ] && source configs/local.env
[ -n "${VENV:-}" ] && source "$VENV/bin/activate"

STAGE=${1:?단계: check | dev | dev2 | test | table}
MODEL=${MODEL:-qwen3_8b}
WORKERS=${WORKERS:-8}
RES=${OUT_DIR:-results}

COMMON=(--model "$MODEL" --workers "$WORKERS")
[ -n "${BASE_URL:-}" ] && COMMON+=(--base-url "$BASE_URL")
LIMIT_ARGS=()
[ -n "${LIMIT:-}" ] && LIMIT_ARGS=(--limit "$LIMIT")

dir_of() {  # $1: split
  echo "$RES/$MODEL/$1"
}

archive_stale() {  # $1: split. 다른 프롬프트 버전으로 낸 결과가 기본 자리에 있으면 prompt_<그 버전>/ 으로 옮긴다
  python - "$(dir_of "$1")" <<'PY'
import shutil, sys
from pathlib import Path

import yaml

sys.path.insert(0, "src")
from fabagent.prompts import PROMPT_VERSION

d = Path(sys.argv[1])
for mode in ("no_tools", "agent"):
    cfg = d / f"{mode}.config.yaml"
    if not cfg.exists():
        continue
    old = ((yaml.safe_load(cfg.read_text()) or {}).get("signature") or {}).get("prompt")
    if old == PROMPT_VERSION:
        continue
    dest = d / f"prompt_{old}"
    dest.mkdir(parents=True, exist_ok=True)
    for f in sorted(d.glob(f"{mode}.*")):
        if not (dest / f.name).exists():   # 이미 사본이 있으면 그것을 남긴다
            shutil.copy2(f, dest / f.name)
        f.unlink()
    print(f"[보관] {mode}: 프롬프트 {old}의 결과를 {dest}/ 으로 옮겼습니다 (지금 버전은 {PROMPT_VERSION})")
PY
}

baseline_of() {  # $1: split. 기준선은 GPU가 필요 없고 결과가 늘 같으므로 없을 때만 돌린다
  [ -f "$RES/baseline/$1.eval.json" ] || python scripts/run_baseline.py --split "$1" "${LIMIT_ARGS[@]}" --out "$RES/baseline/$1.jsonl"
}

run_split() {  # $1: split. 두 방식을 실행하고 채점한다 (짧은 쪽부터)
  local split=$1 t0=$SECONDS
  archive_stale "$split"
  for mode in no_tools agent; do
    echo "===== $mode ($split) ====="
    python scripts/run_llm.py --mode "$mode" --split "$split" "${COMMON[@]}" "${LIMIT_ARGS[@]}" --out "$(dir_of "$split")/$mode.jsonl"
    python scripts/evaluate.py "$(dir_of "$split")/$mode.jsonl" --split "$split" "${LIMIT_ARGS[@]}"
  done
  echo "[시간] $split 두 방식: $(( (SECONDS - t0) / 60 ))분 $(( (SECONDS - t0) % 60 ))초"
}

show_table() {  # $1: split
  echo
  python scripts/make_table.py --split "$1" --model "$MODEL" --dir "$RES"
}

show_versions() {  # $1: split. 프롬프트 버전별 에이전트 점수를 한 줄로
  python - "$(dir_of "$1")" <<'PY'
import json, re, sys
from pathlib import Path

import yaml

d = Path(sys.argv[1])
rows = []
for p in sorted(d.glob("prompt_*/agent.eval.json"), key=lambda p: int(re.sub(r"\D", "", p.parent.name) or 0)):
    s = json.load(open(p))
    rows.append(f"{p.parent.name[len('prompt_'):]} {s['accuracy']['overall']['top1'] * 100:.1f} ({s['n']}건)")
if (d / "agent.eval.json").exists():
    s = json.load(open(d / "agent.eval.json"))
    now = ((yaml.safe_load((d / "agent.config.yaml").read_text()) or {}).get("signature") or {}).get("prompt")
    rows.append(f"지금({now}) {s['accuracy']['overall']['top1'] * 100:.1f} ({s['n']}건)")
print("\n[프롬프트 버전별 에이전트 1순위 적중률] " + " | ".join(rows))
print("  건수가 다른 줄끼리는 비교할 수 없다. 같은 프롬프트로 다시 돌려도 한두 건은 달라진다 (120건에서 1건이 0.8점).")
PY
}

case "$STAGE" in
  check)
    out="$(dir_of dev)/check/agent.jsonl"
    python scripts/run_llm.py --mode agent --split dev "${COMMON[@]}" --limit "${LIMIT:-12}" --out "$out" --overwrite
    python scripts/evaluate.py "$out" --split dev --limit "${LIMIT:-12}"
    echo "[확인할 것] 위 채점 결과에 [주의] 줄이 없는지, 해석 못 한 호출이 0건인지 본다. 괜찮으면 다음 단계(dev)로 넘어간다."
    ;;
  dev|dev2)
    baseline_of "$STAGE"
    run_split "$STAGE"
    show_table "$STAGE"
    show_versions "$STAGE"
    if [ "$STAGE" = dev ]; then
      echo "[다음] 지난 버전보다 나쁘지 않으면: bash scripts/run_table.sh dev2"
    else
      echo "[다음] 개발용 점수와 크게 다르지 않으면 프롬프트와 난이도를 확정하고: FINAL=1 bash scripts/run_table.sh test"
      echo "       크게 낮으면 개발용 점수가 낙관적이었다는 뜻이다. 그 사실을 README에 적고, 고치려면 개발용(dev)으로 돌아가서 고친다."
    fi
    ;;
  test)
    if [ "${FINAL:-}" != 1 ]; then
      echo "결과표용 사례는 한 번만 돌립니다. 프롬프트, 도구, 난이도, 기준선을 모두 확정했으면 FINAL=1 을 붙여 실행하세요."
      echo "  FINAL=1 bash scripts/run_table.sh test"
      exit 1
    fi
    [ -f cases/test.json ] || python scripts/make_cases.py --split test
    python scripts/audit_shortcuts.py --split test      # 지름길이 있으면 여기서 멈춘다
    python scripts/run_baseline.py --split test
    run_split test
    python scripts/make_table.py --split test --model "$MODEL" --write
    python scripts/show_trace.py "$(dir_of test)/agent.jsonl" --split test --n 20
    python scripts/show_trace.py "$(dir_of test)/agent.jsonl" --split test --n 20 --wrong
    echo "[끝] README.md의 결과표를 채웠습니다. 이 뒤로는 프롬프트, 도구, 난이도, 기준선을 고치지 않습니다."
    ;;
  table)
    show_table "${SPLIT:-dev}"
    show_versions "${SPLIT:-dev}"
    ;;
  *) echo "모르는 단계: $STAGE"; exit 1 ;;
esac
