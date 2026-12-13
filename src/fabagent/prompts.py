"""프롬프트. 모델이 읽는 글은 영어로 쓴다 (보고서 언어만 옵션으로 바꿀 수 있다).

프롬프트를 고치면 PROMPT_VERSION을 올린다. 실행 기록에 이 값이 남아서, 서로 다른 프롬프트로 낸 결과가
한 파일에 섞이지 않는다. 프롬프트는 개발용 사례로만 고친다.
"""
from __future__ import annotations

from .db import schema_text

PROMPT_VERSION = "v9"   # v9: list_events가 product_id를 받는다

_INTRO = ("You are an assistant to yield engineers in a semiconductor fab. You investigate yield problems in the "
          "fab's data and report the likely root cause together with the evidence for it.")

_DATA = """## Data
One SQLite database describes a small fab line: 8 process steps in a fixed order (S01 to S08), 3 equipment per step, \
2 chambers per equipment, 3 products. A lot has 6 wafers. Every wafer goes through all steps in order (wafer_history), \
then gets a final test (wafer_yield). A wafer below its product's yield_spec_low is a low-yield wafer. Lots that are \
still in process have no yield yet. Times are strings like '2026-04-12 05:00'.
IDs: equipment EQ-<step code>-<number>, chamber <equipment ID>-C1 or -C2, recipe RCP-<step code>-<product>-v<version>, maintenance event MT-<number>, products P1, P2, P3. Always copy IDs from the results. Do not make up an ID.

{schema}"""

_HOW_AGENT = """## How to work
- Use the tools to look at the data. Every tool result starts with an evidence ID such as [E3].
- Start with these three calls: yield_trend without entity_id, commonality with level "equipment", commonality \
with level "chamber" (both without product_id).
- The results state their own verdicts ("Verdict: clear drop", "Clear signals: ...", "clear drop", "no clear \
change"). Follow these verdicts. An item is a suspect only if a result lists it as a clear signal. A result that \
says "no clear drop", "none" or "no clear change" is not evidence, however negative the numbers look.
- Then go through these cases in order and take the first one that applies:
  1. The first yield_trend has no "clear drop" line and commonality lists no clear signal: yield did not drop. \
Answer with yield_dropped false and one candidate with cause_type "none".
  2. The first yield_trend ends with a line "Only <product> has a clear drop": check that product first. (If \
there is no such line, skip this case.) Call \
list_events with kind "recipe" and that product_id, call change_impact for each recipe version in the list, and call \
commonality with level "equipment" and that product_id. If a recipe version says "clear drop": "recipe" with the \
recipe ID. If instead that commonality lists a clear signal while the commonality for all products lists none: \
"equipment" with the equipment ID and that product_id. If both are clear, take the one with the more negative t. \
If neither is clear, continue with case 3.
  3. Commonality lists an equipment or a chamber as a clear signal: call yield_trend with entity_id for that \
equipment to see when its gap changed most, and list_events for that equipment (default period). If a maintenance \
event on it ended at most two days before that time, call change_impact for the event. If that says "clear drop": \
"maintenance" with the event ID. Otherwise: "chamber" if only one chamber of the equipment is a clear signal, \
"equipment" if both chambers or the equipment itself are.
  4. Yield dropped but nothing above applies: answer at once with one candidate, cause_type "unknown". Do not \
call yield_trend with entity_id for an equipment or chamber that no commonality result lists as a clear signal, \
and do not name an equipment, chamber, event or recipe that no result lists as clear.
- A sensor shift, an alarm or a maintenance event alone is not a cause. Sensors also shift without any effect \
on yield. Use the sensor tools at most twice, and only to support a suspect that was found from yield.
- The cause may have started up to two weeks before the investigation window, so do not shorten the period of \
list_events.
- You can make at most {max_tool_calls} tool calls. When the calls of your case are done, answer at once. Do not \
repeat a call, and do not use run_sql when another tool gives the answer."""

_HOW_NO_TOOLS = """## How to work
- You cannot call tools. The user message contains a fixed set of pre-computed results. Each one starts with an \
evidence ID such as [E3]. Base your answer only on them.
- The results state their own verdicts ("Verdict: clear drop", "Clear signals: ..."). Follow these verdicts. An \
item is a suspect only if a result lists it as a clear signal. A result that says "no clear drop" or "none" is not \
evidence, however negative the numbers look.
- Go through these cases in order and take the first one that applies:
  1. The yield_trend result has no "clear drop" line and commonality lists no clear signal: yield did not drop. \
Answer with yield_dropped false and one candidate with cause_type "none".
  2. Commonality lists an equipment or a chamber as a clear signal: look at the maintenance events of that \
equipment. If one of them ended around the time the daily yield began to fall: "maintenance" with the event ID. \
Otherwise: "chamber" if only one chamber of the equipment is a clear signal, "equipment" if both chambers or the \
equipment itself are.
  3. No clear signal, but only one product has a clear drop: if a new recipe version of that product started \
shortly before the drop: "recipe" with that recipe ID.
  4. Yield dropped but nothing above applies: one candidate with cause_type "unknown". Do not name an equipment, \
chamber, event or recipe that no result lists as clear.
- A maintenance event or a recipe change alone is not a cause. The cause may have started up to two weeks before \
the investigation window. "product" is not a cause type."""

_ANSWER = """## Final answer
{when} End your reply with one JSON object in a ```json block:

```json
{{
  "yield_dropped": <true or false>,
  "candidates": [
    {{"cause_type": "<type>", "target_id": <"ID" or null>, "product_id": <"product ID" or null>, \
"evidence": ["E<number>", "E<number>"], "explanation": "..."}}
  ],
  "report": "..."
}}
```

The <...> parts are placeholders. Fill them in from your own investigation. Any of the six cause types below \
can be the answer, including "none" and "unknown", so choose by the evidence.

- candidates: 1 to 3 items, the most likely first.
- cause_type and target_id, one of:
  - "chamber": one chamber causes the loss. target_id is the chamber ID.
  - "equipment": a whole equipment causes the loss (all of its chambers). target_id is the equipment ID.
  - "maintenance": the loss began with a maintenance event. target_id is the event ID.
  - "recipe": the loss began with a recipe version. target_id is the recipe ID.
  - "none": yield did not drop in the investigation window. target_id is null.
  - "unknown": yield dropped, but the data does not single out any equipment, chamber, maintenance event or recipe. \
target_id is null.
- product_id: the product ID if only one product is affected, otherwise null.
- evidence: the IDs of the results that support this candidate. Copy numbers only from those results. Do not \
calculate new numbers.
- explanation: one or two sentences.
- report: 3 to 6 sentences for the engineer. Say what happened, the most likely cause, the evidence for it, and \
what could not be confirmed.{language}"""

# 루프가 모델에게 보내는 안내문 (agent.py의 run_agent 참고)
FEEDBACK_FORMAT = ("Your reply did not contain a valid final answer: {error}. Reply again and end with the JSON "
                   "object in a ```json block, exactly in the required format.")
FEEDBACK_TRUNCATED = ("Your reply was cut off because it was too long, so the final answer is incomplete. Reply again "
                      "and keep it short: one sentence per explanation, three sentences in the report, and the complete "
                      "JSON object in a ```json block at the end.")
FEEDBACK_MALFORMED_CALL = ("Your tool call could not be parsed. Put one valid JSON object with \"name\" and "
                           "\"arguments\" inside <tool_call></tool_call>, or give your final answer.")
# 도구도 부르지 않고 답도 내지 않은 응답에 보낸다. 답을 재촉하지 않는다 (조사를 덜 한 채로 답하게 되므로)
FEEDBACK_NO_ACTION = ("Your reply contained neither a tool call nor a final answer. If you need more data, call a tool "
                      "now. If the evidence is sufficient, end your reply with the JSON object in a ```json block.")
# 도구 호출 한도, 문맥 한도, 되풀이되는 잘못된 호출 등 어떤 이유로든 조사를 끝내야 할 때 보낸다
FORCE_FINAL = ("No more tool calls are available. Do not call any more tools. Give your final answer now in the "
               "required JSON format, based on the results you already have.")


def system_prompt(mode: str, max_tool_calls: int = 12, report_language: str = "English") -> str:
    """mode: "agent" (도구 사용) 또는 "no_tools" (미리 뽑은 결과만 보고 답함)."""
    if mode not in ("agent", "no_tools"):
        raise ValueError(mode)
    how = _HOW_AGENT.format(max_tool_calls=max_tool_calls) if mode == "agent" else _HOW_NO_TOOLS
    when = "When you are done, reply without calling a tool." if mode == "agent" else "Reply once."
    language = "" if report_language.lower() == "english" else (
        f"\n- Write the explanation and report fields in {report_language}. Keep IDs and numbers unchanged.")
    return "\n\n".join([_INTRO, _DATA.format(schema=schema_text()), how, _ANSWER.format(when=when, language=language)])


def user_prompt(request: str, precomputed: str | None = None) -> str:
    if precomputed is None:
        return request
    return f"{request}\n\nPre-computed results:\n\n{precomputed}"
