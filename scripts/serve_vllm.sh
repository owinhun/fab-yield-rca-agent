#!/usr/bin/env bash
# vLLM OpenAI 호환 서버 실행, 도구 호출 켬 (GPU 필요)
#
# 사용법:
#   bash scripts/serve_vllm.sh                      # qwen3_8b, GPU 2번, 포트 8473
#   GPUS=3 bash scripts/serve_vllm.sh qwen3_8b
#   DRY_RUN=1 bash scripts/serve_vllm.sh qwen3_8b   # 실행하지 않고 계산된 설정만 출력 (GPU를 쓰지 않음)
#
# 기본 GPU는 2, 3번 (다른 GPU는 비어 있는지 확인하고 허락받은 뒤 사용)
#
# 도구 호출:
#   --enable-auto-tool-choice --tool-call-parser hermes 로 띄운다. Qwen3는 도구 호출을 <tool_call> 태그 안의
#   JSON으로 내고, hermes 파서가 그것을 OpenAI 형식의 tool_calls로 바꿔 준다.
#   (scripts/check_toolcall_offline.py 가 이 부분을 GPU 없이 확인한다)
#
# GPU 메모리 (MEM_GB):
#   이 서버가 GPU 한 장에서 쓸 메모리(GiB). 다른 작업이 돌고 있는 GPU에서는 "그 작업이 지금 쓰는 양 + MEM_GB"까지만 쓴다.
#   vLLM 0.8.5의 --gpu-memory-utilization 은 이 서버만의 몫이 아니라 GPU 전체 사용량의 상한이라서,
#   0.9 같은 고정값을 주면 같이 도는 작업이 죽을 수 있다. 그래서 지금 사용량을 보고 상한을 계산한다.
#   GPU_UTIL 을 직접 주면 계산하지 않고 그 값을 쓴다.
#   가중치가 15.3GiB이고, 나머지가 대화 내용을 담는 KV cache다 (토큰당 약 144KiB).
#   기본 26GiB면 약 6만 토큰 분량이라 사례 8건을 동시에 돌릴 수 있다. MEM_GB를 줄이면 run_llm.py의 --workers도 줄인다.
set -euo pipefail

MODEL_KEY=${1:-qwen3_8b}
GPUS=${GPUS:-2}
PORT=${PORT:-8473}
MAX_LEN=${MAX_LEN:-24576}        # 모델이 원래 지원하는 길이는 32768. configs/models/*.yaml 의 context_budget 은 이 값 기준이다
HEADROOM_GB=${HEADROOM_GB:-4}    # 계산한 상한 위로 이만큼은 비어 있어야 시작한다

# 필요한 패키지는 pyproject.toml 참고 (vLLM 0.8.5, torch 2.6.0+cu118에서 확인)
cd "$(dirname "$0")/.."
# 이 서버에만 해당하는 설정(가상환경, 모델 캐시 위치 등)은 configs/local.env 에 둔다. git에 올리지 않는다
# (configs/local.env.example 참고). 없으면 지금 셸의 python과 환경 변수를 그대로 쓴다.
[ -f configs/local.env ] && source configs/local.env
[ -n "${VENV:-}" ] && source "$VENV/bin/activate"

TP=$(echo "$GPUS" | tr ',' '\n' | wc -l)

case "$MODEL_KEY" in
  qwen3_8b) MODEL=Qwen/Qwen3-8B; NAME=qwen3_8b; DEFAULT_MEM=26 ;;                  # 가중치 15.3GiB
  *) echo "unknown model key: $MODEL_KEY (지원: qwen3_8b)"; exit 1 ;;
esac

# 포트가 이미 쓰이고 있으면 모델을 올리기 전에 멈춘다
if python - "$PORT" <<'PY'
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError:
    sys.exit(0)   # 사용 중
sys.exit(1)
PY
then
  echo "[serve] 포트 $PORT 가 이미 사용 중입니다. PORT=다른번호 로 실행하고, run_llm.py에는 --base-url http://localhost:다른번호/v1 을 주세요."
  exit 1
fi

export CUDA_DEVICE_ORDER=PCI_BUS_ID   # nvidia-smi의 GPU 번호와 같은 순서를 쓰게 한다
export CUDA_VISIBLE_DEVICES=$GPUS

if [ -z "${GPU_UTIL:-}" ]; then
  MEM_GB=${MEM_GB:-$DEFAULT_MEM}
  # 선택한 GPU마다 (지금 사용량 + MEM_GB) / 전체 를 구하고 그중 큰 값을 상한으로 쓴다
  GPU_UTIL=$(nvidia-smi --query-gpu=index,memory.used,memory.total --format=csv,noheader,nounits \
    | awk -F', *' -v gpus="$GPUS" -v mem="$MEM_GB" -v head="$HEADROOM_GB" '
        BEGIN { n = split(gpus, g, ","); for (i = 1; i <= n; i++) want[g[i]] = 1; u = 0; found = 0 }
        ($1 in want) {
          found++
          printf "[serve] GPU %s: 지금 %.1fGiB 사용 중 / 전체 %.1fGiB, 이 서버 몫 %sGiB\n", $1, $2/1024, $3/1024, mem > "/dev/stderr"
          if ($2 + (mem + head) * 1024 > $3) { printf "[serve] GPU %s 에 여유가 부족합니다 (필요 %sGiB + 여유 %sGiB)\n", $1, mem, head > "/dev/stderr"; bad = 1 }
          x = ($2 + mem * 1024) / $3; if (x > u) u = x
        }
        END { if (found != n || bad) print "FAIL"; else printf "%.3f", u }')
  if [ "$GPU_UTIL" = "FAIL" ]; then
    echo "[serve] 시작하지 않습니다. 다른 GPU를 고르거나 MEM_GB 를 줄이세요 (줄이면 run_llm.py의 --workers 도 낮춰야 합니다)."
    exit 1
  fi
fi

CMD=(vllm serve "$MODEL"
  --served-model-name "$NAME"
  --tensor-parallel-size "$TP"
  --max-model-len "$MAX_LEN"
  --gpu-memory-utilization "$GPU_UTIL"
  --generation-config vllm
  --enable-prefix-caching
  --enable-auto-tool-choice
  --tool-call-parser hermes
  --port "$PORT")
# --generation-config vllm: 요청에 없는 샘플링 값을 모델 폴더의 generation_config.json(temperature 0.6 등)에서
# 가져오지 않게 한다. 클라이언트도 값을 명시해서 보내지만 이중으로 막아 둔다.
# 추론 파서(--enable-reasoning)는 켜지 않는다. vLLM 0.8.5에는 Qwen3용이 없고, thinking은 요청에서 끄는 것이 기본이다.

echo "[serve] $NAME on GPU $GPUS (tp=$TP) port $PORT gpu-memory-utilization $GPU_UTIL max-model-len $MAX_LEN"
if [ -n "${DRY_RUN:-}" ]; then
  echo "[serve] DRY_RUN: ${CMD[*]}"
  exit 0
fi
mkdir -p "$XDG_CACHE_HOME"
exec "${CMD[@]}"
