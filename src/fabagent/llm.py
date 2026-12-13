"""LLM 클라이언트: OpenAI 호환 서버(vLLM)에 도구 정의와 함께 요청한다.

GPU 없이 점검할 때는 같은 형식으로 응답하는 가짜 서버(scripts/fake_llm_server.py)를 쓴다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# vLLM은 요청에 없는 샘플링 값을 모델 폴더의 generation_config.json에서 가져온다. 모델마다 조건이 달라지지
# 않도록 아래 값을 요청마다 명시한다 (서버도 --generation-config vllm 으로 띄운다).
FIXED_SAMPLING = {"repetition_penalty": 1.0, "top_k": -1}

_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def strip_think(text: str) -> str:
    """<think> 블록을 뺀 글. 닫히지 않은 <think>(생각하다가 잘린 출력)는 그 뒤를 모두 버린다."""
    text = _THINK_RE.sub("", text or "")
    return text.split("<think>", 1)[0].strip()


@dataclass
class Reply:
    content: str
    tool_calls: list[dict] = field(default_factory=list)   # {"id", "name", "arguments"(JSON 문자열)}
    finish_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


class ChatClient:
    def __init__(self, model: str, base_url: str, api_key: str = "EMPTY", timeout: float = 600.0,
                 extra_body: dict | None = None):
        from openai import OpenAI

        self.model = model
        self.client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=1)
        self.extra_body = extra_body or {}

    def served_models(self) -> list[str]:
        """서버가 가지고 있는 모델 이름. 서버에 연결할 수 없으면 예외가 난다."""
        return [m.id for m in self.client.models.list().data]

    def chat(self, messages: list[dict], tools: list[dict] | None = None, temperature: float = 0.0,
             top_p: float = 1.0, max_tokens: int = 1024, user: str | None = None) -> Reply:
        """tools를 주면 모델이 도구를 부를 수 있다 (tool_choice는 서버 기본값인 auto).

        user에는 사례 ID를 넣는다. 실제 서버는 이 값을 쓰지 않고, 가짜 서버가 어떤 사례인지 아는 데 쓴다.
        """
        kwargs = {"model": self.model, "messages": messages, "temperature": temperature, "top_p": top_p,
                  "max_tokens": max_tokens, "extra_body": {**FIXED_SAMPLING, **self.extra_body}}
        if tools:
            kwargs["tools"] = tools
        if user:
            kwargs["user"] = user
        r = self.client.chat.completions.create(**kwargs)
        choice, usage = r.choices[0], r.usage
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments or "{}"}
                 for c in (choice.message.tool_calls or [])]
        return Reply(content=choice.message.content or "", tool_calls=calls, finish_reason=choice.finish_reason or "",
                     prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                     completion_tokens=getattr(usage, "completion_tokens", 0) or 0)


def make_client(cfg: dict, base_url: str | None = None) -> ChatClient:
    """cfg: configs/models/*.yaml 의 내용."""
    return ChatClient(model=cfg["model"], base_url=base_url or cfg["base_url"], extra_body=cfg.get("extra_body"))
