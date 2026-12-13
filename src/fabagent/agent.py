"""에이전트 루프와, 도구 없이 답하는 방식.

두 방식은 최종 답의 형식이 같다 (prompts.py의 "Final answer"). 그래서 채점과 근거 대조를 똑같이 적용한다.
  agent     모델이 도구를 골라 부르고, 결과를 보고 다음 행동을 정한다. 도구 호출 한도 안에서 반복한다
  no_tools  정해진 도구 호출 몇 개의 결과를 미리 뽑아 한 번에 주고, 모델은 한 번만 답한다 (센서 정보는 주지 않는다)

실행 기록 하나에는 대화 전체, 도구 결과(근거), 최종 답, 호출 횟수와 토큰 수가 들어간다.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .llm import strip_think
from .prompts import (FEEDBACK_FORMAT, FEEDBACK_MALFORMED_CALL, FEEDBACK_NO_ACTION, FEEDBACK_TRUNCATED, FORCE_FINAL,
                      system_prompt, user_prompt)
from .scoring import CAUSE_TYPES
from .tools import TOOL_SPECS, Toolbox

# 도구 없는 방식에 미리 뽑아 주는 결과. 에이전트가 처음에 흔히 볼 만한 것들이고, 센서는 넣지 않는다.
SUMMARY_CALLS = [
    ("yield_trend", {}),
    ("commonality", {"level": "equipment"}),
    ("commonality", {"level": "chamber"}),
    ("list_events", {"kind": "maintenance"}),
    ("list_events", {"kind": "recipe"}),
]


@dataclass
class RunConfig:
    max_tool_calls: int = 12      # 오류가 난 호출도 센다
    max_llm_calls: int = 20       # 형식 재요청, 해석 못 한 도구 호출까지 포함한 LLM 요청 수의 상한
    max_tokens: int = 1024        # 응답 하나의 최대 길이
    temperature: float = 0.0
    top_p: float = 1.0
    report_language: str = "English"
    context_budget: int = 0       # 입력 토큰이 이 값을 넘으면 도구 사용을 멈추고 답하게 한다 (0이면 확인하지 않음)

    @classmethod
    def from_model(cls, model_cfg: dict, **overrides) -> "RunConfig":
        """configs/models/*.yaml 의 값(응답 길이, 샘플링, 문맥 한도)을 반영한 설정."""
        keys = ("max_tokens", "temperature", "top_p", "context_budget")
        return cls(**{k: model_cfg[k] for k in keys if k in model_cfg}, **overrides)


# 다음 요청의 입력 길이는 이렇게 어림한다: 서버가 알려 준 지난 요청의 길이(정확한 값) + 그 뒤에 대화에 붙인 글의 길이.
# 붙인 글은 UTF-8 바이트 수로 센다. 토큰 하나는 적어도 1바이트이므로 실제 토큰 수가 이 값을 넘을 수 없다.
# 도구 결과는 숫자와 ID가 많은 표라서 실제로는 토큰당 1.3~2.0글자이고, 그 차이만큼 조금 일찍 멈춘다. 평균으로 어림하면
# 촘촘한 결과에서 서버의 길이 한도를 넘길 수 있어서 상한을 쓴다.
# scripts/check_toolcall_offline.py가 실제 토크나이저와 chat template으로 이 값이 상한인지 확인한다.
MESSAGE_OVERHEAD = 16   # 메시지 하나를 감싸는 표시(<|im_start|>user, <tool_response> 등)의 토큰 수를 넉넉히 잡은 값


def tokens_upper_bound(text: str) -> int:
    """대화에 메시지 하나로 붙였을 때 늘어나는 토큰 수의 상한."""
    return len(text.encode("utf-8")) + MESSAGE_OVERHEAD


# ---- 최종 답 해석 ---------------------------------------------------------------------
_REF_RE = re.compile(r"E\d+", re.I)
_EMPTY = (None, "", "null", "none", "None", "NULL", "n/a", "N/A")


def _json_objects(text: str) -> list[dict]:
    """글 안에 있는 JSON 객체들 (코드 블록 안이든 밖이든). 다른 객체 안에 든 것은 세지 않는다."""
    decoder, out, pos = json.JSONDecoder(), [], 0
    while (start := text.find("{", pos)) != -1:
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        pos = end
    return out


def parse_answer(text: str) -> tuple[dict | None, str]:
    """모델의 마지막 응답에서 최종 답을 꺼낸다. 돌려주는 값은 (답, 오류 설명). 형식이 틀리면 답은 None이다.

    후보 가운데 하나라도 형식이 틀리면 전체를 받지 않는다. 틀린 후보만 빼고 받으면 순위가 바뀌기 때문이다.
    """
    found = [o for o in _json_objects(strip_think(text)) if "candidates" in o]
    if not found:
        return None, "no JSON object with a \"candidates\" field was found"
    obj = found[-1]
    cands = obj["candidates"]
    if not isinstance(cands, list) or not cands:
        return None, "\"candidates\" must be a list with 1 to 3 items"
    out = []
    for c in cands[:3]:
        if not isinstance(c, dict):
            return None, "every candidate must be a JSON object"
        ctype = str(c.get("cause_type") or "").strip().lower()
        if ctype not in CAUSE_TYPES:
            return None, f"cause_type must be one of {list(CAUSE_TYPES)}, not {c.get('cause_type')!r}"
        target = c.get("target_id")
        target = None if ctype in ("none", "unknown") or target in _EMPTY else str(target).strip()
        if ctype not in ("none", "unknown") and not target:
            return None, f"target_id is required when cause_type is \"{ctype}\""
        refs = c.get("evidence")
        refs = [refs] if isinstance(refs, str) else refs if isinstance(refs, list) else []
        ids = []
        for r in refs:
            for m in _REF_RE.findall(str(r)):
                if m.upper() not in ids:
                    ids.append(m.upper())
        product = c.get("product_id")
        out.append({"cause_type": ctype, "target_id": target,
                    "product_id": None if product in _EMPTY else str(product).strip().upper(),
                    "evidence": ids, "explanation": str(c.get("explanation") or "")})
    dropped = obj.get("yield_dropped")
    return {"yield_dropped": dropped if isinstance(dropped, bool) else None, "candidates": out,
            "report": str(obj.get("report") or "")}, ""


# ---- 실행 -----------------------------------------------------------------------------
def _record(case: dict, mode: str) -> dict:
    return {"case_id": case["case_id"], "kind": case["kind"], "mode": mode, "candidates": [], "answer": None,
            "stop": "", "error": None, "llm_calls": 0, "tool_calls": 0, "tool_errors": 0, "malformed_calls": 0,
            "format_retries": 0, "idle_turns": 0, "truncated": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "max_prompt_tokens": 0,
            "latency": 0.0, "llm_time": 0.0, "tools_used": [], "internal_errors": [], "evidence": [], "messages": []}


def _ask(client, messages: list[dict], cfg: RunConfig, rec: dict, case_id: str, tools=None):
    t0 = time.time()
    reply = client.chat(messages, tools=tools, temperature=cfg.temperature, top_p=cfg.top_p,
                        max_tokens=cfg.max_tokens, user=case_id)
    rec["llm_time"] += time.time() - t0
    rec["llm_calls"] += 1
    rec["prompt_tokens"] += reply.prompt_tokens
    rec["completion_tokens"] += reply.completion_tokens
    rec["max_prompt_tokens"] = max(rec["max_prompt_tokens"], reply.prompt_tokens)
    rec["truncated"] += int(reply.finish_reason == "length")
    return reply


def _finish(rec: dict, box: Toolbox, messages: list[dict], answer: dict | None, stop: str, t0: float) -> dict:
    rec.update(answer=answer, candidates=answer["candidates"] if answer else [], stop=stop,
               tool_errors=box.n_errors, internal_errors=box.internal_errors, evidence=box.evidence,
               messages=messages, latency=time.time() - t0)
    return rec


def run_agent(case: dict, db_path, client, cfg: RunConfig) -> dict:
    """사례 하나를 에이전트로 조사한다.

    stop: answered(스스로 답함) | forced(더 조사할 수 없어서 답하게 함) | no_answer(형식에 맞는 답을 끝내 못 냄)
          | llm_call_limit | error(서버 오류)

    모델의 응답은 다음 가운데 하나로 처리한다.
      도구 호출                실행하고 결과를 돌려준다
      해석하지 못한 도구 호출    다시 쓰라고 알려 준다. 3번 쌓이면 답하게 한다
      형식에 맞는 최종 답        끝
      도구 호출도 답도 없는 응답  "이제 장비를 비교하겠다"처럼 말만 하고 끝난 경우. 도구를 부르든 답을 내든 하라고 알려 준다.
                              답을 재촉하지는 않는다 (조사를 덜 한 채로 답하게 되므로). 두 번 연달아 그러면 답하게 한다
      형식이 틀렸거나 잘린 답    한 번 다시 요청한다. 연달아 두 번 틀리면 no_answer로 끝난다. 조사 중에 한 번 틀렸더라도
                              답하게 한 뒤에는 다시 한 번의 기회가 있다
    """
    t0 = time.time()
    rec = _record(case, "agent")
    box = Toolbox(db_path, case["window_start"], case["window_end"])
    messages = [{"role": "system", "content": system_prompt("agent", cfg.max_tool_calls, cfg.report_language)},
                {"role": "user", "content": user_prompt(case["request"])}]
    answer, stop, forced = None, "", False
    bad_answers = idle = 0   # 연달아 틀린 답, 연달아 말뿐인 응답의 수. 도구를 부르면 0으로 돌아간다
    context = 0              # 다음 요청의 입력 길이의 상한 (토큰)

    def tell(text: str):     # 모델에게 안내문을 보낸다
        nonlocal context
        messages.append({"role": "user", "content": text})
        context += tokens_upper_bound(text)

    try:
        while True:
            if rec["llm_calls"] >= cfg.max_llm_calls:
                stop = "llm_call_limit"
                break
            out_of_room = (box.n_calls >= cfg.max_tool_calls or rec["malformed_calls"] >= 3 or idle >= 2
                           or rec["llm_calls"] >= cfg.max_llm_calls - 2
                           or (cfg.context_budget and context > cfg.context_budget))
            if out_of_room and not forced:
                forced, bad_answers = True, 0
                tell(FORCE_FINAL)
            # 답하게 할 때는 도구 정의를 빼고 보낸다. 서버는 도구 정의가 없으면 도구 호출을 해석하지 않는다.
            reply = _ask(client, messages, cfg, rec, case["case_id"], tools=None if forced else TOOL_SPECS)
            context = reply.prompt_tokens + reply.completion_tokens
            if reply.tool_calls and not forced:
                bad_answers = idle = 0
                calls = []
                # 한 번에 부른 도구가 한도보다 많으면 한도까지만 받는다 (실행하지 않을 호출의 안내문이 끝없이 쌓이지 않게)
                for c in reply.tool_calls[:cfg.max_tool_calls]:
                    try:
                        args = json.loads(c["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = None
                    # 대화 기록에 넣는 인자는 올바른 JSON 문자열이어야 한다 (vLLM이 다시 읽어서 template에 넣는다)
                    calls.append((c, args, c["arguments"] if args is not None else "{}"))
                messages.append({"role": "assistant", "content": reply.content, "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": raw}}
                    for c, _, raw in calls]})
                for c, args, _ in calls:
                    if box.n_calls >= cfg.max_tool_calls:
                        result = "ERROR: the tool-call limit is reached, so this call was not run."
                    elif cfg.context_budget and context > cfg.context_budget:
                        # 한 번에 여러 도구를 불러서 결과가 문맥에 다 들어가지 않을 때. 서버의 길이 한도를 넘기지 않는다
                        result = "ERROR: the context is almost full, so this call was not run."
                    else:
                        result = box.call(c["name"], args)
                        rec["tools_used"].append(c["name"])
                    context += tokens_upper_bound(result)
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
                rec["tool_calls"] = box.n_calls
                continue
            messages.append({"role": "assistant", "content": reply.content})
            visible = strip_think(reply.content)
            if not forced and "<tool_call>" in visible:   # 서버가 해석하지 못한 도구 호출 (JSON이 깨진 경우 등)
                rec["malformed_calls"] += 1
                tell(FEEDBACK_MALFORMED_CALL)
                continue
            answer, problem = parse_answer(visible)
            if answer is not None:
                stop = "forced" if forced else "answered"
                break
            cut = reply.finish_reason == "length"
            if not forced and not cut and '"candidates"' not in visible:   # 답을 내려던 것이 아니다: 말뿐인 응답
                rec["idle_turns"] += 1
                idle += 1
                if idle < 2:
                    tell(FEEDBACK_NO_ACTION)
                continue                                  # 두 번째면 위에서 답하게 한다
            if bad_answers >= 1:
                stop = "no_answer"
                break
            bad_answers += 1
            rec["format_retries"] += 1
            tell(FEEDBACK_TRUNCATED if cut else FEEDBACK_FORMAT.format(error=problem[:200]))
    except Exception as e:   # noqa: BLE001 - 서버 오류 하나로 전체 실행이 멈추지 않게 한다. 기록에는 남는다
        rec["error"], stop = f"{type(e).__name__}: {str(e)[:400]}", "error"
    return _finish(rec, box, messages, answer, stop, t0)


def run_no_tools(case: dict, db_path, client, cfg: RunConfig) -> dict:
    """도구 없이: 미리 뽑은 결과를 한 번에 주고 답을 받는다 (형식이 틀리면 한 번 다시 요청한다)."""
    t0 = time.time()
    rec = _record(case, "no_tools")
    box = Toolbox(db_path, case["window_start"], case["window_end"])
    for name, args in SUMMARY_CALLS:
        box.call(name, args)
    box.n_errors = 0   # 미리 뽑는 호출은 모델이 한 것이 아니다 (오류가 나면 internal_errors에 남는다)
    precomputed = "\n\n".join(e["text"] for e in box.evidence)
    messages = [{"role": "system", "content": system_prompt("no_tools", report_language=cfg.report_language)},
                {"role": "user", "content": user_prompt(case["request"], precomputed)}]
    answer, stop = None, "no_answer"
    try:
        for attempt in range(2):
            reply = _ask(client, messages, cfg, rec, case["case_id"])
            messages.append({"role": "assistant", "content": reply.content})
            answer, problem = parse_answer(reply.content)
            if answer is not None:
                stop = "answered"
                break
            if attempt == 0:
                rec["format_retries"] += 1
                messages.append({"role": "user", "content": FEEDBACK_TRUNCATED if reply.finish_reason == "length"
                                 else FEEDBACK_FORMAT.format(error=problem[:200])})
    except Exception as e:   # noqa: BLE001
        rec["error"], stop = f"{type(e).__name__}: {str(e)[:400]}", "error"
    return _finish(rec, box, messages, answer, stop, t0)


RUNNERS = {"agent": run_agent, "no_tools": run_no_tools}


def run_case(mode: str, case: dict, db_path, client, cfg: RunConfig) -> dict:
    """사례 하나를 실행해 기록 하나를 돌려준다. 어떤 예외가 나도 기록으로 남기고 예외를 밖으로 내지 않는다.

    서버 오류는 각 방식 안에서 잡아서 그때까지의 대화를 기록에 남긴다. 여기서는 그 밖의 예외(사례 DB가 없는 경우 등)를
    잡는다. 사례 하나의 문제로 실행 전체가 죽으면 동시에 돌던 다른 사례의 결과까지 잃는다.
    """
    t0 = time.time()
    try:
        return RUNNERS[mode](case, db_path, client, cfg)
    except Exception as e:   # noqa: BLE001
        rec = _record(case, mode)
        rec.update(stop="error", error=f"{type(e).__name__}: {str(e)[:400]}", latency=time.time() - t0)
        return rec


def read_records(path) -> tuple[list[dict], int]:
    """실행 기록 파일(.jsonl)을 읽는다. 돌려주는 값은 (기록 목록, 읽지 못한 줄 수).

    실행이 강제로 끊기면 마지막 줄이 쓰다 만 채로 남는다. 그런 줄은 건너뛰고 몇 줄이었는지 알려 준다.
    """
    records, bad = [], 0
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rec = None
        if isinstance(rec, dict) and "case_id" in rec and "stop" in rec:
            records.append(rec)
        else:
            bad += 1
    return records, bad
