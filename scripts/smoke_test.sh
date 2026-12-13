#!/usr/bin/env bash
# GPU 없이 실행 경로 전체 점검:
#   사례 재현성, 지름길 점검 → 기준선 → 가짜 LLM 서버 → run_llm.py → evaluate.py → 결과표, 실행 기록 문서, 데모 화면
#   → 실제 서버 형식 점검
#
#   bash scripts/smoke_test.sh              # 개발용 사례 앞의 12건 (유형마다 2건)
#   LIMIT=24 bash scripts/smoke_test.sh
#   SKIP_OFFLINE=1 bash scripts/smoke_test.sh   # vllm 패키지가 없는 환경에서는 마지막 단계를 건너뛴다
#
# 가짜 서버는 정답을 알고 있으므로 응답 방식마다 나와야 하는 점수가 정해져 있다 (fake_llm_server.py 참고).
# GPU 실험을 시작하기 전에 한 번 돌려서, GPU 시간을 스크립트 오류에 쓰지 않도록 한다.
set -euo pipefail

cd "$(dirname "$0")/.."
# 이 서버에만 해당하는 설정(가상환경, 모델 캐시 위치 등)은 configs/local.env 에 둔다. git에 올리지 않는다
# (configs/local.env.example 참고). 없으면 지금 셸의 python과 환경 변수를 그대로 쓴다.
[ -f configs/local.env ] && source configs/local.env
[ -n "${VENV:-}" ] && source "$VENV/bin/activate"

PORT=${PORT:-8997}
DEMO_PORT=${DEMO_PORT:-8996}
LIMIT=${LIMIT:-12}
SPLIT=${SPLIT:-dev}
OUT=results/_smoke
URL="http://127.0.0.1:$PORT/v1"
SERVER=

wait_for() {  # $1: 주소. 응답할 때까지 기다린다
  for _ in $(seq 1 150); do
    curl -s "$1" >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  return 1
}

start_server() {  # $1: 응답 방식
  [ -n "$SERVER" ] && { kill "$SERVER" 2>/dev/null || true; wait "$SERVER" 2>/dev/null || true; }
  python scripts/fake_llm_server.py --split "$SPLIT" --port "$PORT" --style "$1" >"$OUT/server_$1.log" 2>&1 &
  SERVER=$!
  wait_for "$URL/models" || { echo "가짜 서버가 뜨지 않았습니다"; exit 1; }
}
trap '[ -n "$SERVER" ] && kill $SERVER 2>/dev/null || true' EXIT

fail=0
step() {  # $1: 이름, 나머지: 실행할 명령. 성공 여부만 한 줄로 보여주고 출력은 로그에 남긴다
  local name=$1; shift
  if "$@" >"$OUT/$name.log" 2>&1; then
    echo "ok         $name"
  else
    echo "FAIL       $name  ($(tail -1 "$OUT/$name.log"))"; fail=1
  fi
}

run_mode() {  # $1: 결과 폴더 이름, $2: 방식. 실행하고 채점한다
  python scripts/run_llm.py --mode "$2" --split "$SPLIT" --limit "$LIMIT" --base-url "$URL" \
      --out "$OUT/$1/$SPLIT/$2.jsonl" --overwrite \
    && python scripts/evaluate.py "$OUT/$1/$SPLIT/$2.jsonl" --split "$SPLIT" --limit "$LIMIT"
}

rm -rf "$OUT"; mkdir -p "$OUT"

# ---- 1. 사례 재현성과 기준선 ----------------------------------------------------
step cases_reproducible python scripts/make_cases.py --split "$SPLIT" --check
step no_shortcuts python scripts/audit_shortcuts.py --split "$SPLIT"
step baseline python scripts/run_baseline.py --split "$SPLIT" --limit "$LIMIT" --out "$OUT/baseline/$SPLIT.jsonl"

# ---- 2. 가짜 서버의 응답 방식마다 두 실행 방식 --------------------------------------
# oracle의 결과는 결과표 점검에 쓰려고 모델 이름 폴더에 둔다
for style in oracle messy loop talk nojson wrong; do
  start_server "$style"
  dir=$style; [ "$style" = oracle ] && dir=qwen3_8b
  step "${style}_agent" run_mode "$dir" agent
  step "${style}_no_tools" run_mode "$dir" no_tools
done

# ---- 3. 중단 후 재개, 조건이 바뀌었을 때의 보호 ------------------------------------
start_server oracle
# (step 안에서는 명령 하나가 실패해도 다음 줄로 넘어가므로, 확인마다 || return 1 을 붙인다)
resume() {
  local out="$OUT/resume/$SPLIT/agent.jsonl"
  python scripts/run_llm.py --mode agent --split "$SPLIT" --limit 6 --base-url "$URL" --out "$out" --overwrite || return 1
  python scripts/run_llm.py --mode agent --split "$SPLIT" --limit "$LIMIT" --base-url "$URL" --out "$out" | tee "$OUT/resume_second.txt"
  grep -q "이미 끝난 6건은 건너뜀" "$OUT/resume_second.txt" || return 1
  [ "$(wc -l < "$out")" -eq "$LIMIT" ] || return 1
  # 조건(도구 호출 한도)을 바꿔서 같은 파일에 이어 돌리려 하면 멈춰야 한다
  if python scripts/run_llm.py --mode agent --split "$SPLIT" --limit "$LIMIT" --base-url "$URL" --out "$out" --max-tool-calls 5; then
    echo "조건이 달라졌는데도 이어서 돌았습니다"; return 1
  fi
}
step resume resume

# 오류로 끝난 사례 하나와 쓰다 만 줄 하나가 있는 실행 기록: 채점할 때 알려 주고, 이어서 돌리면 그 사례만 다시 돈다
damaged() {
  local out="$OUT/damaged/$SPLIT/agent.jsonl"
  mkdir -p "$(dirname "$out")"
  cp "$OUT/resume/$SPLIT/agent.config.yaml" "$OUT/damaged/$SPLIT/agent.config.yaml"
  python - "$OUT/resume/$SPLIT/agent.jsonl" "$out" <<'PY' || return 1
import json, sys
recs = [json.loads(line) for line in open(sys.argv[1])]
recs[0].update(stop="error", error="APIConnectionError: Connection error.", candidates=[], answer=None)
with open(sys.argv[2], "w") as f:
    f.write("".join(json.dumps(r) + "\n" for r in recs) + json.dumps(recs[1])[:200] + "\n")
PY
  python scripts/evaluate.py "$out" --split "$SPLIT" --limit "$LIMIT" | tee "$OUT/damaged_eval.txt"
  grep -q "\[주의\] 오류로 끝난 사례 1건" "$OUT/damaged_eval.txt" || return 1
  grep -q "읽을 수 없는 줄이 1개" "$OUT/damaged_eval.txt" || return 1
  python scripts/run_llm.py --mode agent --split "$SPLIT" --limit "$LIMIT" --base-url "$URL" --out "$out" | tee "$OUT/damaged_resume.txt"
  grep -q "읽을 수 없는 줄 1개" "$OUT/damaged_resume.txt" || return 1
  grep -q " 1건 실행 (이미 끝난 $((LIMIT - 1))건은 건너뜀)" "$OUT/damaged_resume.txt" || return 1
  python scripts/evaluate.py "$out" --split "$SPLIT" --limit "$LIMIT" >"$OUT/damaged_eval_after.txt" || return 1
  if grep -q "\[주의\]" "$OUT/damaged_eval_after.txt"; then echo "다시 돌린 뒤에도 [주의]가 남았습니다"; return 1; fi
}
step damaged_records damaged

# ---- 3a. GPU 실험 묶음 (run_table.sh): 확인 단계, 개발용 단계, 프롬프트 버전이 바뀌었을 때의 보관 --------
run_table() {
  local dir="$OUT/run_table" res="$OUT/run_table/qwen3_8b/dev"
  OUT_DIR="$dir" BASE_URL="$URL" LIMIT=6 bash scripts/run_table.sh check || return 1
  OUT_DIR="$dir" BASE_URL="$URL" LIMIT="$LIMIT" bash scripts/run_table.sh dev >"$OUT/run_table_first.txt" || return 1
  grep -q "3. LLM 에이전트 (절차 안내 + 도구 사용) | \*\*100.0\*\*" "$OUT/run_table_first.txt" || return 1
  [ "$(wc -l < "$res/agent.jsonl")" -eq "$LIMIT" ] && [ ! -d "$res/prompt_v0" ] || return 1
  # 다른 프롬프트 버전으로 낸 결과인 것처럼 바꿔 두면, 그 결과를 prompt_v0/ 으로 옮기고 처음부터 다시 돌아야 한다
  sed -i "s/^  prompt: .*/  prompt: v0/" "$res/agent.config.yaml" "$res/no_tools.config.yaml"
  grep -q "prompt: v0" "$res/agent.config.yaml" || return 1
  OUT_DIR="$dir" BASE_URL="$URL" LIMIT="$LIMIT" bash scripts/run_table.sh dev >"$OUT/run_table_second.txt" || return 1
  grep -q "프롬프트 v0의 결과를" "$OUT/run_table_second.txt" && grep -q "v0 100.0 ($LIMIT건)" "$OUT/run_table_second.txt" || return 1
  [ "$(wc -l < "$res/prompt_v0/agent.jsonl")" -eq "$LIMIT" ] && [ "$(wc -l < "$res/agent.jsonl")" -eq "$LIMIT" ] || return 1
  # 결과표용 단계는 FINAL=1 없이는 돌지 않아야 한다
  if OUT_DIR="$dir" BASE_URL="$URL" bash scripts/run_table.sh test >"$OUT/run_table_test.txt" 2>&1; then
    echo "FINAL=1 없이 결과표용 단계가 돌았습니다"; return 1
  fi
  [ ! -f cases/test.json ] || [ -n "${TEST_CASES_EXIST:-}" ] || return 1
}
TEST_CASES_EXIST=$([ -f cases/test.json ] && echo 1 || true)
step run_table run_table

# ---- 3b. 데모 화면 (가짜 서버에 붙여서 사례 하나를 조사시킨다) ------------------------
demo() {
  python scripts/demo_app.py --split "$SPLIT" --base-url "$URL" --port "$DEMO_PORT" >"$OUT/demo_server.log" 2>&1 &
  local pid=$! ok=0
  wait_for "http://127.0.0.1:$DEMO_PORT/" \
    && curl -s "http://127.0.0.1:$DEMO_PORT/run?case=$SPLIT-001&mode=agent" >"$OUT/demo.html" || ok=1
  kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
  # 보고, 근거 번호에서 도구 결과로 가는 링크, 채점 결과가 화면에 있어야 한다
  [ "$ok" -eq 0 ] && grep -q "1순위 맞음" "$OUT/demo.html" && grep -q 'id="E3"' "$OUT/demo.html" && grep -q 'href="#E3"' "$OUT/demo.html" || return 1
}
step demo demo

# 저장된 실행 기록을 다시 보여주는 방식: 모델 서버 없이 같은 화면이 나와야 한다 (없는 주소를 줘서 서버를 쓰지 않는지 본다)
demo_replay() {
  python scripts/demo_app.py --split "$SPLIT" --replay "$OUT/qwen3_8b/$SPLIT" --base-url "http://127.0.0.1:1/v1" \
      --port "$DEMO_PORT" >"$OUT/demo_replay_server.log" 2>&1 &
  local pid=$! ok=0
  wait_for "http://127.0.0.1:$DEMO_PORT/" \
    && curl -s "http://127.0.0.1:$DEMO_PORT/run?case=$SPLIT-001&mode=agent" >"$OUT/demo_replay.html" \
    && curl -s "http://127.0.0.1:$DEMO_PORT/run?case=$SPLIT-120&mode=agent" >"$OUT/demo_replay_missing.html" || ok=1
  kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true
  [ "$ok" -eq 0 ] && grep -q "저장된 실행 기록을 다시 보여주는 화면" "$OUT/demo_replay.html" && grep -q "1순위 맞음" "$OUT/demo_replay.html" \
    && grep -q 'href="#E3"' "$OUT/demo_replay.html" && grep -q "조사한 기록이" "$OUT/demo_replay_missing.html" || return 1
}
step demo_replay demo_replay

# ---- 4. 점수 확인 ---------------------------------------------------------------
step expected_scores python - "$OUT" "$SPLIT" "$LIMIT" <<'PY'
import json, sys
out, split, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
bad = []

def load(style, mode):
    return json.load(open(f"{out}/{style}/{split}/{mode}.eval.json"))

def expect(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail else ""))
    if not cond:
        bad.append(name)

for mode in ("agent", "no_tools"):
    for style, want in (("qwen3_8b", 1.0), ("messy", 1.0), ("loop", 1.0), ("talk", 1.0), ("nojson", 0.0), ("wrong", 0.0)):
        s = load(style, mode)
        top1 = s["accuracy"]["overall"]["top1"]
        expect(f"{style}/{mode}: 1순위 적중률 {want * 100:.0f}%", top1 == want and s["n"] == limit and s["missing"] == 0, f"{top1 * 100:.1f}")
        expect(f"{style}/{mode}: 도구 코드 안의 예외 없음", s["process"]["internal_errors"] == 0)
e, p = load("qwen3_8b", "agent")["evidence"], load("qwen3_8b", "agent")["process"]
expect("oracle/agent: 근거 대조 모두 통과", e["citations_ok"] == 1.0 and e["top1_target_ok"] == 1.0 and e["numbers_supported"] == 1.0 and e["numbers"] > 0)
expect("oracle/agent: 모두 스스로 답함, 도구 오류 없음", p["stop"] == {"answered": limit} and p["tool_error_rate"] == 0.0 and p["tool_calls"] == 3.0)
expect("oracle/no_tools: 인용한 근거가 모두 실제 결과", load("qwen3_8b", "no_tools")["evidence"]["citations_ok"] == 1.0)
p = load("messy", "agent")["process"]
expect("messy/agent: 해석 못 한 호출, 도구 오류, 말뿐인 응답, 형식 재요청을 모두 거치고 답함",
       p["malformed_calls"] == limit and p["idle_turns"] == limit and p["format_retries"] == limit
       and abs(p["tool_error_rate"] - 0.4) < 1e-9 and p["stop"] == {"answered": limit},
       f"해석 못 한 호출 {p['malformed_calls']}, 말뿐인 응답 {p['idle_turns']}, 형식 재요청 {p['format_retries']}, 도구 오류 {p['tool_error_rate']:.2f}")
expect("messy/no_tools: 형식 재요청 뒤에 답함", load("messy", "no_tools")["process"]["format_retries"] == limit)
p = load("loop", "agent")["process"]
expect("loop/agent: 도구 호출 한도에서 멈추고 답하게 함", p["stop"] == {"forced": limit} and p["tool_calls"] == 12.0, str(p["stop"]))
p = load("talk", "agent")["process"]
expect("talk/agent: 말뿐인 응답이 두 번 이어지면 답하게 하고, 그 답의 형식이 틀리면 한 번 더 기회를 줌",
       p["stop"] == {"forced": limit} and p["idle_turns"] == 2 * limit and p["format_retries"] == limit and p["tool_calls"] == 0.0
       and p["llm_calls"] == 4.0, f"{p['stop']}, 말뿐인 응답 {p['idle_turns']}, 형식 재요청 {p['format_retries']}, LLM 요청 {p['llm_calls']}")
for mode in ("agent", "no_tools"):
    expect(f"nojson/{mode}: 답을 못 낸 것으로 기록", load("nojson", mode)["process"]["stop"] == {"no_answer": limit})
    e = load("wrong", mode)["evidence"]
    expect(f"wrong/{mode}: 없는 근거와 지어낸 수치를 잡아냄", e["citations_ok"] == 0.0 and e["numbers_supported"] == 0.0 and e["top1_target_ok"] == 0.0)
sys.exit(1 if bad else 0)
PY
grep -h "^FAIL" "$OUT/expected_scores.log" || true

# ---- 5. 결과표와 실행 기록 문서 ---------------------------------------------------
step table python scripts/make_table.py --split "$SPLIT" --dir "$OUT"
grep -q "2. LLM, 미리 뽑은 요약만 받음 (도구 없음) | \*\*100.0\*\*" "$OUT/table.log" && grep -q "3. LLM 에이전트 (절차 안내 + 도구 사용) | \*\*100.0\*\*" "$OUT/table.log" \
  && grep -q "1. 규칙 기반 (commonality) | \*\*" "$OUT/table.log" && ! grep -q "아직 없음" "$OUT/table.log" && ! grep -q "방식마다 채점한 사례 수가 다르다" "$OUT/table.log" \
  || { echo "FAIL       결과표 내용 ($OUT/table.log 확인)"; fail=1; }
step trace python scripts/show_trace.py "$OUT/messy/$SPLIT/agent.jsonl" --split "$SPLIT" --n 3 --out "$OUT/trace.md"
[ "$(grep -c '^## ' "$OUT/trace.md" 2>/dev/null || true)" -eq 3 ] && grep -q "1순위 맞음" "$OUT/trace.md" \
  || { echo "FAIL       실행 기록 문서에 3건이 들어 있지 않음"; fail=1; }

# ---- 6. 실제 서버의 도구 호출 형식 (Qwen3 chat template + vLLM hermes 파서) -------
if [ -z "${SKIP_OFFLINE:-}" ]; then
  step toolcall_format python scripts/check_toolcall_offline.py
else
  echo "skip       toolcall_format"
fi

[ "$fail" -eq 0 ] && echo "SMOKE TEST PASSED" || { echo "SMOKE TEST FAILED"; exit 1; }
