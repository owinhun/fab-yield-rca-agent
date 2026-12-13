"""GPU 없이 실행 경로 전체를 점검하기 위한 가짜 LLM 서버 (OpenAI 호환 API 흉내, 도구 호출 포함).

    python scripts/fake_llm_server.py --split dev --port 8998 --style oracle

요청의 user 필드에 실린 사례 ID로 정답을 찾는다. 정해진 순서로 도구를 부른 뒤 정답을 최종 답으로 돌려주므로,
이 서버로 돌리면 1순위 적중률이 100%이고 근거 대조도 통과해야 한다. 그렇지 않으면 에이전트 루프, 도구,
답 해석, 채점 중 어딘가에 문제가 있다는 뜻이다. 보통은 scripts/smoke_test.sh가 이 서버를 띄우고 끈다.

style
  oracle   도구 3개를 차례로 부르고 정답을 낸다
  messy    실제 모델이 낼 법한 지저분한 응답을 섞는다: 서버가 해석하지 못한 도구 호출, 없는 도구, 잘못된 인자,
           한 번에 도구 두 개, <think> 블록, 도구 호출도 답도 없는 말뿐인 응답, 형식이 틀린 답, 코드 블록 없는 JSON.
           그래도 끝에는 정답을 낸다
  loop     도구만 계속 부른다 (한도에 걸려 답하게 하는 경로 점검). 도구 정의 없이 요청이 오면 정답을 낸다
  talk     도구를 부르지 않고 말만 한다 (말뿐인 응답이 이어지면 답하게 하는 경로 점검). 도구 정의 없이 요청이 오면
           처음에는 형식이 틀린 답을, 다시 요청받으면 정답을 낸다
  nojson   끝까지 형식에 맞는 답을 내지 않는다 (0점이 나와야 한다)
  wrong    형식은 맞지만 없는 장비와 없는 근거 번호, 지어낸 수치를 답한다 (0점, 근거 대조도 실패해야 한다)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.cases import load_cases  # noqa: E402
from fabagent.evidence import claimed_numbers  # noqa: E402

TRUTH: dict[str, dict] = {}
OPTS = {"style": "oracle", "name": "qwen3_8b", "delay": 0.0}
_ID_RE = re.compile(r"^\[(E\d+)\]", re.M)


def call(name: str, args: dict, i: int = 0) -> dict:
    return {"id": f"call_{name}_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def reveal_call(truth: dict, with_nulls: bool = False) -> dict:
    """정답의 대상 ID가 결과에 반드시 나오는 도구 호출."""
    ctype, target = truth["cause_type"], truth["target_id"]
    if ctype in ("chamber", "equipment"):
        args = {"entity_id": target, "product_id": truth["product_id"] if ctype == "equipment" else None, "bucket": "day"}
        if not with_nulls:
            args = {k: v for k, v in args.items() if v is not None}
        return call("yield_trend", args)
    if ctype in ("recipe", "maintenance"):
        return call("change_impact", {"change_id": target})
    return call("sensor_scan", {"equipment_id": ""} if with_nulls else {})


def final_json(truth: dict, results: list[str]) -> dict:
    """정답을 최종 답 형식으로. 근거로는 지금까지 받은 결과를 모두 인용하고, 수치 하나를 마지막 결과에서 옮겨 적는다."""
    ids = [m for text in results for m in _ID_RE.findall(text)]
    numbers = claimed_numbers(results[-1]) if results else []
    quote = f" One figure from {ids[-1]}: {numbers[0]}." if numbers and ids else ""
    return {
        "yield_dropped": truth["cause_type"] != "none",
        "candidates": [{"cause_type": truth["cause_type"], "target_id": truth["target_id"],
                        "product_id": truth["product_id"] if truth["cause_type"] == "equipment" else None,
                        "evidence": ids, "explanation": f"The results point to this cause.{quote}"}],
        "report": f"Checked {', '.join(ids) or 'the data'}. The most likely cause is given above.{quote}",
    }


def fenced(obj: dict) -> str:
    return "Here is my final answer.\n```json\n" + json.dumps(obj, indent=2) + "\n```"


def messy_final(obj: dict) -> str:
    """코드 블록 없는 JSON, 대문자 cause_type, 문자열로 적은 근거 목록, 앞뒤 설명."""
    cand = dict(obj["candidates"][0])
    cand["cause_type"] = cand["cause_type"].upper()
    cand["evidence"] = ", ".join(f"[{e}]" for e in cand["evidence"])
    if cand["target_id"]:
        cand["target_id"] = cand["target_id"].lower()
    body = json.dumps({**obj, "candidates": [cand]})
    return ("<think>\nThe evidence is enough. A draft: {\"candidates\": []}\n</think>\n\n"
            f"After checking the data, my conclusion is below.\n{body}\nLet me know if you need more detail.")


BAD_ANSWER = 'My answer:\n```json\n{"yield_dropped": true, "candidates": [{"cause_type": "tool", "target_id": "EQ-EA-01"}]}\n```'


def respond(req: dict) -> dict:
    """assistant 메시지 하나를 돌려준다: {"content", "tool_calls"}."""
    truth = TRUTH.get(str(req.get("user") or ""), {"cause_type": "unknown", "target_id": None, "product_id": None})
    messages = req["messages"]
    results = [m["content"] for m in messages if m["role"] == "tool" and not str(m["content"]).startswith("ERROR")]
    turn = sum(m["role"] == "assistant" for m in messages)     # 지금까지 이 서버가 답한 횟수
    has_tools = bool(req.get("tools"))
    if not has_tools and not results and len(messages) > 1:   # 도구 없는 방식: 미리 뽑은 결과가 사용자 메시지에 있다
        results = [str(messages[1].get("content") or "").split("Pre-computed results:", 1)[-1]]
    style = OPTS["style"]
    if style == "nojson":
        return {"content": "I believe the yield dropped because of an equipment problem."}
    if style == "wrong":
        return {"content": fenced({"yield_dropped": True, "report": "Yield fell by 12.34 points [E99].", "candidates": [
            {"cause_type": "equipment", "target_id": "EQ-ZZ-99", "evidence": ["E99"], "explanation": "It fell by 12.34 points."}]})}
    if style == "loop":
        if has_tools:
            return {"content": None, "tool_calls": [call("sensor_scan", {}, turn)]}
        return {"content": fenced(final_json(truth, results))}
    if style == "talk":
        if has_tools:
            return {"content": "Next I will compare the equipment and then look at the sensors."}
        if "valid final answer" in str(messages[-1].get("content")):   # 형식을 고쳐 달라는 요청을 받은 뒤
            return {"content": fenced(final_json(truth, results))}
        return {"content": BAD_ANSWER}
    if not has_tools:                                          # 도구 없는 방식이거나, 한도에 걸려 답하라는 요청
        if style == "messy" and turn == 0:
            return {"content": "The most likely cause is clear from the results."}
        return {"content": messy_final(final_json(truth, results)) if style == "messy" else fenced(final_json(truth, results))}
    if style == "oracle":
        plan = [call("yield_trend", {}), call("commonality", {"level": "equipment"}), reveal_call(truth)]
        if len(results) < len(plan):
            return {"content": None, "tool_calls": [plan[len(results)]]}
        return {"content": fenced(final_json(truth, results))}
    # messy: 답한 횟수에 따라 정해진 순서로 응답한다
    steps = [
        {"content": "<think>\nStart with the trend.\n</think>\n\n<tool_call>\n{\"name\": \"yield_trend\", \"arguments\": {}\n</tool_call>"},
        {"content": None, "tool_calls": [call("no_such_tool", {})]},
        {"content": "Let me compare equipment.", "tool_calls": [call("commonality", {"level": "tool"})]},
        {"content": "<think>\nTwo calls at once.\n</think>\n\n",
         "tool_calls": [call("yield_trend", {}, 0), call("commonality", {"level": "equipment", "product_id": None}, 1)]},
        {"content": "", "tool_calls": [reveal_call(truth, with_nulls=True)]},
        {"content": "The most likely cause is clear from the results."},     # 도구 호출도 답도 없는 응답
        {"content": BAD_ANSWER},                                             # 답을 내려 했지만 형식이 틀린 응답
    ]
    if turn < len(steps):
        return steps[turn]
    return {"content": messy_final(final_json(truth, results))}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 요청마다 로그를 찍지 않는다
        pass

    def _send(self, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"object": "list", "data": [{"id": OPTS["name"], "object": "model"}]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if OPTS["delay"]:
            time.sleep(OPTS["delay"])
        message = {"role": "assistant", **respond(req)}
        ptok = sum(len(str(m.get("content") or "")) for m in req["messages"]) // 4
        ctok = len(json.dumps(message)) // 4
        self._send({
            "id": "fake", "object": "chat.completion", "model": req.get("model", "fake"),
            "choices": [{"index": 0, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                         "message": message}],
            "usage": {"prompt_tokens": ptok, "completion_tokens": ctok, "total_tokens": ptok + ctok},
        })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="dev")
    ap.add_argument("--port", type=int, default=8998)
    ap.add_argument("--style", default="oracle", choices=["oracle", "messy", "loop", "talk", "nojson", "wrong"])
    ap.add_argument("--name", default="qwen3_8b", help="/v1/models 에서 알려줄 모델 이름")
    ap.add_argument("--delay", type=float, default=0.0, help="요청마다 기다리는 시간(초). 중단과 재개 시험용")
    args = ap.parse_args()
    OPTS.update(style=args.style, name=args.name, delay=args.delay)
    TRUTH.update({c["case_id"]: c["truth"] for c in load_cases(args.split)})
    print(f"[fake-llm] {len(TRUTH)} cases from {args.split}, style {args.style}, port {args.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
