"""GPU 없이 확인: 에이전트 루프가 실제 서버(vLLM + Qwen3)의 도구 호출 방식과 맞물리는지.

    python scripts/check_toolcall_offline.py

vLLM 서버가 요청마다 하는 일을 CPU에서 그대로 따라 한다.
  1. 받은 대화를 Qwen3의 chat template으로 프롬프트 한 덩어리로 만든다 (도구 정의, 도구 호출, 도구 결과 포함)
  2. 모델이 낸 글에서 hermes 파서로 도구 호출을 꺼낸다
모델 자리에는 Qwen3가 내는 형식(<tool_call> 태그 안의 JSON)으로 적어 둔 각본을 넣는다. 그래서 여기서 확인되는 것은
"모델이 형식대로 냈을 때 나머지가 전부 맞게 동작하는가"와 "프롬프트가 실제로 몇 토큰인가"이다.
모델이 도구를 잘 고르는지, 형식을 잘 지키는지는 GPU에서 돌려 봐야 안다.

필요한 것: vllm 패키지, 서버 캐시에 있는 Qwen3-8B의 토크나이저 (가중치는 읽지 않는다).
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
from pathlib import Path

os.environ["CUDA_VISIBLE_DEVICES"] = ""          # GPU를 건드리지 않는다

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import yaml  # noqa: E402

from fabagent.agent import RunConfig, run_agent, tokens_upper_bound  # noqa: E402
from fabagent.cases import PROJECT_ROOT, db_path, load_cases  # noqa: E402
from fabagent.llm import Reply  # noqa: E402
from fabagent.prompts import FORCE_FINAL  # noqa: E402
from fabagent.tools import TOOL_SPECS  # noqa: E402

MODEL_ID = "Qwen/Qwen3-8B"
MAX_LEN = 24576   # scripts/serve_vllm.sh 의 --max-model-len 기본값


def tool_call(name: str, args: dict) -> str:
    return "<tool_call>\n" + json.dumps({"name": name, "arguments": args}) + "\n</tool_call>"


class OfflineServer:
    """vLLM 서버 흉내: chat template으로 프롬프트를 만들고, 각본의 출력을 hermes 파서로 해석한다."""

    def __init__(self, tokenizer, parser_cls, request_cls, script: list[str], thinking: bool = False):
        self.tok, self.parser_cls, self.request_cls = tokenizer, parser_cls, request_cls
        self.script, self.thinking = script, thinking
        self.turn = 0
        self.prompts: list[str] = []          # 요청마다 서버가 모델에 넣었을 프롬프트
        self.prompt_tokens: list[int] = []
        self.completion_tokens: list[int] = []
        self.requests: list[list[dict]] = []  # 요청마다 받은 대화

    def chat(self, messages, tools=None, temperature=0.0, top_p=1.0, max_tokens=1024, user=None) -> Reply:
        msgs = copy.deepcopy(messages)
        for m in msgs:   # vLLM은 대화 기록의 도구 호출 인자(JSON 문자열)를 dict로 바꿔서 template에 넣는다
            for c in m.get("tool_calls") or []:
                c["function"]["arguments"] = json.loads(c["function"]["arguments"])
        self.prompts.append(self.tok.apply_chat_template(msgs, tools=tools, add_generation_prompt=True, tokenize=False,
                                                         enable_thinking=self.thinking))
        n = len(self.tok(self.prompts[-1]).input_ids)
        self.prompt_tokens.append(n)
        self.requests.append(copy.deepcopy(messages))
        raw = self.script[min(self.turn, len(self.script) - 1)]
        self.completion_tokens.append(len(self.tok(raw).input_ids) + 1)   # 서버는 끝 표시(<|im_end|>)까지 센다
        self.turn += 1
        if not tools:   # 도구 정의 없이 온 요청은 서버가 도구 호출을 해석하지 않는다
            return Reply(content=raw, finish_reason="stop", prompt_tokens=n, completion_tokens=len(self.tok(raw).input_ids))
        request = self.request_cls(model="x", messages=[{"role": "user", "content": "x"}], tools=tools)
        parsed = self.parser_cls(self.tok).extract_tool_calls(raw, request)
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments} for c in parsed.tool_calls]
        return Reply(content=parsed.content or "", tool_calls=calls, finish_reason="tool_calls" if calls else "stop",
                     prompt_tokens=n, completion_tokens=len(self.tok(raw).input_ids))


def final_answer(case: dict, evidence: list[str]) -> str:
    t = case["truth"]
    body = {"yield_dropped": t["cause_type"] != "none", "report": "See the candidates.",
            "candidates": [{"cause_type": t["cause_type"], "target_id": t["target_id"], "product_id": None,
                            "evidence": evidence, "explanation": "The results point to this cause."}]}
    return "The investigation is complete.\n```json\n" + json.dumps(body, indent=2) + "\n```"


def main():
    try:
        from transformers import AutoTokenizer
        from vllm.entrypoints.openai.protocol import ChatCompletionRequest
        from vllm.entrypoints.openai.tool_parsers import ToolParserManager
        tok = AutoTokenizer.from_pretrained(MODEL_ID)
    except Exception as e:   # noqa: BLE001
        sys.exit(f"[offline] vllm 패키지나 {MODEL_ID} 토크나이저를 읽을 수 없습니다: {type(e).__name__}: {e}")
    parser_cls = ToolParserManager.get_tool_parser("hermes")
    cfg = yaml.safe_load((PROJECT_ROOT / "configs" / "models" / "qwen3_8b.yaml").read_text())
    # 정비가 원인인 사례 하나. 도구 일곱 가지를 모두 한 번 이상 쓴다
    case = next(c for c in load_cases("dev") if c["kind"] == "maintenance_offset")
    path, t = db_path("dev", case["case_id"]), case["truth"]
    chamber, sensor = f"{t['equipment_id']}-C1", t["sensor"]
    sql = "SELECT l.product_id, COUNT(*) AS wafers, ROUND(AVG(y.yield_pct), 2) AS mean_yield FROM wafer_yield y " \
          "JOIN wafers w USING (wafer_id) JOIN lots l USING (lot_id) GROUP BY l.product_id"
    ok = True

    def check(name: str, cond: bool, detail: str = ""):
        nonlocal ok
        ok = ok and cond
        print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f"  ({detail})" if detail else ""))

    # ---- 1. 도구 호출 한도(12번)를 다 쓰는 긴 조사 ------------------------------------------
    script = [
        tool_call("yield_trend", {}),
        "I will compare equipment first.\n" + tool_call("commonality", {"level": "equipment"}),
        tool_call("commonality", {"level": "chamber"}) + "\n" + tool_call("list_events", {"equipment_id": t["equipment_id"]}),
        "<tool_call>\n{\"name\": \"change_impact\", \"arguments\": {\"change_id\": \"" + t["target_id"] + "\"}\n</tool_call>",  # JSON이 깨진 호출
        tool_call("change_impact", {"change_id": t["target_id"]}),
        tool_call("sensor_scan", {}),
        tool_call("sensor_trend", {"chamber_id": chamber, "sensor": sensor}),
        tool_call("run_sql", {"sql": sql}),
        tool_call("yield_trend", {"entity_id": t["equipment_id"], "bucket": "day"}),
        tool_call("yield_trend", {"bucket": "day"}),
        tool_call("list_events", {}),
        tool_call("commonality", {"level": "equipment", "product_id": "P1"}),   # 여기까지 12번
        final_answer(case, ["E2", "E5"]),
    ]
    server = OfflineServer(tok, parser_cls, ChatCompletionRequest, script)
    rec = run_agent(case, path, server, RunConfig(max_tokens=cfg["max_tokens"], context_budget=cfg["context_budget"]))
    first, last = server.prompts[0], server.prompts[-1]
    block = re.search(r"<tools>\n(.*?)\n</tools>", first, re.S)   # 첫 프롬프트의 도구 정의 부분
    defined = block.group(1) if block else ""
    missing = [s["function"]["name"] for s in TOOL_SPECS if f'"name": "{s["function"]["name"]}"' not in defined]
    check("첫 프롬프트에 도구 정의 7개가 모두 들어감", bool(block) and not missing, f"빠진 것: {missing}")
    shown = [i for i in range(1, 13) if f"<tool_response>\n[E{i}] " in last]
    check("도구 호출과 결과 12개가 대화 기록으로 들어감", len(shown) == 12 and last.count("<tool_call>\n{") >= 12,
          f"결과 {len(shown)}개")
    check("thinking을 끈 프롬프트", first.rstrip().endswith("<think>\n\n</think>"))
    check("한도(12번)를 다 쓰면 도구 정의를 빼고 답을 요청함", rec["stop"] == "forced" and rec["tool_calls"] == 12
          and rec["error"] is None and "<tools>" not in last and FORCE_FINAL in last,
          f"종료 {rec['stop']}, 도구 {rec['tool_calls']}회")
    check("JSON이 깨진 도구 호출을 알아채고 다시 요청함", rec["malformed_calls"] == 1)
    check("도구 오류 없음", rec["tool_errors"] == 0 and not rec["internal_errors"], str(rec["internal_errors"][:1]))
    check("최종 답을 읽음", bool(rec["candidates"]) and rec["candidates"][0]["target_id"] == t["target_id"])
    peak = max(server.prompt_tokens)
    check("가장 긴 프롬프트가 한도 안", peak < cfg["context_budget"] and peak + cfg["max_tokens"] < MAX_LEN,
          f"최대 {peak:,}토큰, context_budget {cfg['context_budget']:,}, max-model-len {MAX_LEN:,}")
    # 루프는 다음 요청의 길이를 "지난 요청의 길이 + 그 뒤에 붙인 글의 상한"으로 어림한다. 그 값이 실제보다 작으면 안 된다
    slack = []
    for i in range(1, len(server.requests)):
        added = server.requests[i][len(server.requests[i - 1]) + 1:]   # 모델의 응답 뒤에 붙은 도구 결과와 안내문
        bound = server.prompt_tokens[i - 1] + server.completion_tokens[i - 1] + sum(tokens_upper_bound(m["content"]) for m in added)
        slack.append(bound - server.prompt_tokens[i])
    check("루프가 어림한 길이가 실제 프롬프트 길이보다 항상 크거나 같음", min(slack) >= 0,
          f"요청 {len(slack)}번, 차이 최소 {min(slack):,} 최대 {max(slack):,}토큰")
    sizes = {}
    for e in rec["evidence"]:
        sizes.setdefault(e["tool"], []).append(len(tok(e["text"]).input_ids))
    print(f"     시스템 프롬프트 + 도구 정의 + 요청: {server.prompt_tokens[0]:,}토큰 | 도구 12번 뒤: {peak:,}토큰 | "
          f"사례 하나의 입력 합계: {sum(server.prompt_tokens):,}토큰 (요청 {len(server.prompt_tokens)}번)")
    print("     도구 결과 하나의 길이(토큰): " + ", ".join(f"{k} {max(v)}" for k, v in sizes.items()))

    # ---- 2. 한도 안에서 스스로 답하는 경로 ------------------------------------------------
    script = [tool_call("yield_trend", {}), tool_call("change_impact", {"change_id": t["target_id"]}),
              final_answer(case, ["E1", "E2"])]
    server = OfflineServer(tok, parser_cls, ChatCompletionRequest, script)
    rec = run_agent(case, path, server, RunConfig())
    check("도구 2번 뒤 스스로 답함", rec["stop"] == "answered" and rec["tool_calls"] == 2 and rec["llm_calls"] == 3
          and rec["candidates"][0]["evidence"] == ["E1", "E2"], f"종료 {rec['stop']}, LLM 요청 {rec['llm_calls']}회")

    # ---- 3. thinking을 켠 경우: <think> 뒤의 도구 호출과 최종 답 --------------------------
    think = "<think>\nLet me look at the trend first.\n</think>\n\n"
    script = [think + tool_call("yield_trend", {}), think + final_answer(case, ["E1"])]
    server = OfflineServer(tok, parser_cls, ChatCompletionRequest, script, thinking=True)
    rec = run_agent(case, path, server, RunConfig())
    check("<think> 블록이 있어도 도구 호출과 최종 답을 읽음", rec["stop"] == "answered" and rec["tool_calls"] == 1
          and bool(rec["candidates"]), f"종료 {rec['stop']}, 도구 {rec['tool_calls']}회")

    print("OFFLINE CHECK PASSED" if ok else "OFFLINE CHECK FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
