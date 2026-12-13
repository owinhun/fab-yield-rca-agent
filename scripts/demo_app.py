"""데모: 사례를 고르면 에이전트가 조사하는 과정과 근거가 달린 보고를 보여주는 웹 화면.

    bash scripts/serve_vllm.sh qwen3_8b            # 터미널 1: 모델 서버
    python scripts/demo_app.py --model qwen3_8b    # 터미널 2: 데모 (기본 포트 8474)

서버 밖의 내 컴퓨터에서 보려면 SSH 포트 전달을 쓴다.
    ssh -L 8474:localhost:8474 <서버 주소>     → 브라우저에서 http://localhost:8474

사례를 고르고 조사를 시작하면 에이전트를 한 번 돌린 뒤, 최종 보고와 원인 후보, 근거 대조 결과, 도구를 부른
과정을 차례로 보여준다. 심어 둔 정답은 접어 두었다가 펼쳐 볼 수 있다.

모델 서버 없이 보려면 저장된 실행 기록을 다시 보여주는 방식으로 띄운다 (GPU 불필요).
    python scripts/demo_app.py --replay                                    # results/<모델>/<split>/ 의 기록
    python scripts/demo_app.py --replay results/qwen3_8b/dev/prompt_v8     # 다른 폴더의 기록
이때는 모델을 새로 돌리지 않고, 그 사례를 예전에 조사한 기록을 같은 화면으로 보여준다. 화면에도 그렇게 적힌다.
화면은 서버에서 HTML로 만들어 보낸다 (자바스크립트 없음). 조사가 끝날 때까지 페이지가 기다린다.
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
import yaml
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from jinja2 import Environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent.agent import RunConfig, read_records, run_case  # noqa: E402
from fabagent.cases import PROJECT_ROOT, db_path, load_cases  # noqa: E402
from fabagent.evidence import check_evidence  # noqa: E402
from fabagent.llm import make_client, strip_think  # noqa: E402
from fabagent.scoring import equip_lookup_db, score_case  # noqa: E402

MODES = {"agent": "에이전트 (절차 안내 + 도구 사용)", "no_tools": "도구 없음 (미리 뽑은 요약만 보고 답함)"}
LANGUAGES = {"English": "영어", "Korean": "한국어"}
CAUSE_LABELS = {"chamber": "chamber", "equipment": "장비", "recipe": "recipe 버전", "maintenance": "정비",
                "none": "수율 저하 없음", "unknown": "특정할 수 없음"}
STOP_LABELS = {"answered": "스스로 답함", "forced": "한도에 걸려 답함", "no_answer": "형식에 맞는 답을 내지 못함",
               "llm_call_limit": "LLM 요청 한도", "error": "서버 오류"}
_ID_RE = re.compile(r"^\[(E\d+)\]")

PAGE = Environment(autoescape=True).from_string("""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>공정 이상 원인 조사 에이전트 데모</title>
<style>
  body { font-family: system-ui, -apple-system, "Segoe UI", "Noto Sans KR", sans-serif; margin: 0;
         background: #f6f7f9; color: #1c2330; }
  main { max-width: 1000px; margin: 0 auto; padding: 24px 20px 60px; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  h2 { font-size: 16px; margin: 0 0 10px; }
  .sub { color: #5b6677; margin: 0 0 18px; font-size: 14px; }
  .card { background: #fff; border: 1px solid #dfe3ea; border-radius: 10px; padding: 16px 18px; margin: 14px 0; }
  label { display: block; font-size: 13px; color: #5b6677; margin: 10px 0 4px; }
  select { width: 100%; box-sizing: border-box; font: inherit; padding: 8px 10px; border: 1px solid #cfd6e0;
           border-radius: 8px; background: #fff; }
  .row { display: flex; gap: 12px; flex-wrap: wrap; }
  .row > div { flex: 1; min-width: 180px; }
  button { margin-top: 12px; font: inherit; font-weight: 600; padding: 9px 22px; border: 0;
           border-radius: 8px; background: #1f4fd8; color: #fff; cursor: pointer; }
  pre { background: #0f172a; color: #e2e8f0; padding: 12px 14px; border-radius: 8px; overflow-x: auto;
        font-size: 12.5px; line-height: 1.5; margin: 8px 0; white-space: pre; }
  pre.wrap { white-space: pre-wrap; word-break: break-word; }
  table { border-collapse: collapse; font-size: 13px; width: 100%; }
  th, td { border: 1px solid #dfe3ea; padding: 6px 9px; text-align: left; vertical-align: top; }
  th { background: #eef1f6; white-space: nowrap; }
  .quote { background: #f1f4f9; border-radius: 8px; padding: 10px 14px; font-size: 14px; line-height: 1.6; margin: 0 0 12px; }
  .step { border-left: 3px solid #cfd6e0; padding: 2px 0 2px 12px; margin: 12px 0; }
  .step.note { border-left-color: #e0a800; }
  .step h3 { font-size: 14px; margin: 0 0 4px; }
  .muted { color: #5b6677; font-size: 13px; }
  .err { color: #b42318; }
  .ok { color: #1a7f37; }
  .banner { background: #fff7e0; border: 1px solid #e0a800; border-radius: 8px; padding: 8px 12px; font-size: 13px; margin: 0 0 14px; }
  .stats span { display: inline-block; margin-right: 16px; font-size: 13px; color: #5b6677; }
  a.ref { color: #1f4fd8; text-decoration: none; font-weight: 600; margin-right: 6px; }
  code { background: #eef1f6; padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }
  details { margin: 6px 0; }
  summary { cursor: pointer; font-size: 13px; color: #2b3a55; }
</style>
</head>
<body>
<main>
  <h1>공정 이상 원인 조사 에이전트 데모</h1>
  <p class="sub">가상 공정 DB에서 수율 저하의 원인을 조사합니다. 모델: {{ model }} (로컬 서버) · 사례: {{ split }} {{ cases|length }}건</p>
  {% if replay %}<p class="banner">저장된 실행 기록을 다시 보여주는 화면입니다. 모델을 지금 돌리는 것이 아닙니다. 기록: <code>{{ replay.dir }}</code> ({{ replay.detail }})</p>{% endif %}

  <div class="card">
    <h2>조사 요청</h2>
    <p class="quote">{{ request }}</p>
    <form method="get" action="/run">
      <div class="row">
        <div>
          <label for="case">사례 (사례마다 DB가 다르고, 심어 둔 원인도 다릅니다)</label>
          <select id="case" name="case">
            {% for c in cases %}<option value="{{ c }}" {{ 'selected' if c == case else '' }}>{{ c }}</option>{% endfor %}
          </select>
        </div>
        <div>
          <label for="mode">방식</label>
          <select id="mode" name="mode">
            {% for key, label in modes.items() %}<option value="{{ key }}" {{ 'selected' if key == mode else '' }}>{{ label }}</option>{% endfor %}
          </select>
        </div>
        {% if not replay %}
        <div>
          <label for="lang">보고서 언어</label>
          <select id="lang" name="lang">
            {% for key, label in languages.items() %}<option value="{{ key }}" {{ 'selected' if key == lang else '' }}>{{ label }}</option>{% endfor %}
          </select>
        </div>
        {% endif %}
      </div>
      <button type="submit">{{ '조사 기록 보기' if replay else '조사 시작' }}</button>
      {% if not replay %}<span class="muted">&nbsp; 끝날 때까지 수십 초가 걸릴 수 있습니다.</span>{% endif %}
    </form>
    {% if notice %}<p class="err" style="margin-bottom:0">{{ notice }}</p>{% endif %}
  </div>

  {% if r %}
  <div class="card">
    <h2>보고 ({{ case }})</h2>
    {% if r.error %}<p class="err">처리 중 오류: {{ r.error }}</p>{% endif %}
    {% if r.answer %}
      <p class="quote">{{ r.answer.report or '(보고서 문장 없음)' }}</p>
      <p class="muted">수율이 떨어졌는가: {{ {True: '예', False: '아니오'}.get(r.answer.yield_dropped, '답하지 않음') }}</p>
      <table>
        <tr><th>순위</th><th>원인 유형</th><th>대상</th><th>제품 조건</th><th>근거</th><th>설명</th></tr>
        {% for c in r.answer.candidates %}
        <tr>
          <td>{{ loop.index }}</td><td>{{ cause_labels.get(c.cause_type, c.cause_type) }}</td>
          <td>{% if c.target_id %}<code>{{ c.target_id }}</code>{% else %}-{% endif %}</td><td>{{ c.product_id or '-' }}</td>
          <td>{% for e in c.evidence %}{% if e in r.known %}<a class="ref" href="#{{ e }}">{{ e }}</a>{% else %}<span class="err">{{ e }} (없는 번호)</span> {% endif %}{% else %}<span class="err">없음</span>{% endfor %}</td>
          <td>{{ c.explanation }}</td>
        </tr>
        {% endfor %}
      </table>
    {% elif not r.error %}
      <p class="err">형식에 맞는 최종 답을 받지 못했습니다. 아래 "조사 과정"의 마지막 응답을 확인하세요.</p>
    {% endif %}
    <div class="stats" style="margin-top:12px">
      <span>종료: {{ stop_labels.get(r.stop, r.stop) }}</span>
      <span>걸린 시간 {{ '%.1f'|format(r.latency) }}초</span>
      <span>LLM 요청 {{ r.llm_calls }}회</span>
      <span>도구 호출 {{ r.tool_calls }}회 (오류 {{ r.tool_errors }}회)</span>
      <span>토큰 입력 {{ '{:,}'.format(r.prompt_tokens) }} / 출력 {{ '{:,}'.format(r.completion_tokens) }}</span>
    </div>
  </div>

  {% if r.answer %}
  <div class="card">
    <h2>근거 대조</h2>
    <p class="muted">보고가 실제 도구 결과에 근거하는지를 기계적으로 확인한 것입니다. 정답 여부와는 별개입니다.</p>
    <table>
      <tr><th>인용한 근거 번호가 모두 실제 결과인가</th>
          <td class="{{ 'ok' if r.check.citations_ok else 'err' }}">{{ '예' if r.check.citations_ok else '아니오' }}{% if r.check.missing_refs %} (없는 번호: {{ r.check.missing_refs|join(', ') }}){% endif %}</td></tr>
      <tr><th>1순위로 지목한 대상이 인용한 결과에 나오는가</th>
          <td class="{{ 'muted' if r.check.top1_target_ok is none else ('ok' if r.check.top1_target_ok else 'err') }}">{{ '해당 없음 (대상이 없는 답)' if r.check.top1_target_ok is none else ('예' if r.check.top1_target_ok else '아니오') }}</td></tr>
      <tr><th>적은 수치가 인용한 결과에 있는가</th>
          <td class="{{ 'ok' if r.check.numbers == r.check.numbers_supported else 'err' }}">{{ r.check.numbers }}개 중 {{ r.check.numbers_supported }}개{% if r.check.unsupported_numbers %} (결과에 없는 수치: {{ r.check.unsupported_numbers|join(', ') }}){% endif %}</td></tr>
    </table>
  </div>
  {% endif %}

  <div class="card">
    <h2>조사 과정</h2>
    {% if mode == 'no_tools' %}<p class="muted">이 방식은 도구를 부르지 않습니다. 아래 결과 {{ r.known|length }}개를 미리 뽑아 한 번에 주고 답을 받았습니다.</p>{% endif %}
    {% for s in r.steps %}
      {% if s.kind == 'call' %}
        <div class="step">
          <h3>도구 호출</h3>
          {% if s.text %}<p class="muted">{{ s.text }}</p>{% endif %}
          {% for c in s.calls %}<div><code>{{ c.name }}({{ c.args }})</code></div>{% endfor %}
        </div>
      {% elif s.kind == 'result' %}
        <div class="step" {% if s.id %}id="{{ s.id }}"{% endif %}>
          <h3 class="{{ 'err' if s.error else '' }}">{{ ('결과 ' ~ s.id) if s.id else '오류로 돌려준 결과 (근거 번호 없음)' }}</h3>
          <pre>{{ s.text }}</pre>
        </div>
      {% elif s.kind == 'note' %}
        <div class="step note"><h3>루프가 모델에게 보낸 안내</h3><p class="muted">{{ s.text }}</p></div>
      {% else %}
        <div class="step"><h3>모델의 응답</h3><pre class="wrap">{{ s.text or '(빈 응답)' }}</pre></div>
      {% endif %}
    {% endfor %}
  </div>

  <div class="card">
    <h2>정답</h2>
    <details>
      <summary>이 사례에 심어 둔 원인 보기</summary>
      <table style="margin-top:8px">
        <tr><th>유형</th><td>{{ truth.kind }}</td></tr>
        <tr><th>정답</th><td>{{ cause_labels.get(truth.cause_type, truth.cause_type) }}{% if truth.target_id %} <code>{{ truth.target_id }}</code>{% endif %}{% if truth.kind == 'product_equipment' %} (제품 {{ truth.product_id }}에서만){% endif %}</td></tr>
        <tr><th>이상이 시작된 시각</th><td>{{ truth.onset_time }}</td></tr>
        <tr><th>채점</th><td class="{{ 'ok' if r.score.top1 else 'err' }}">1순위 {{ '맞음' if r.score.top1 else '틀림' }}{% if not r.score.top1 %} · 3순위 안 {{ '있음' if r.score.top3 else '없음' }} · 장비 수준 {{ '맞음' if r.score.top1_equip else '틀림' }}{% endif %}</td></tr>
      </table>
    </details>
  </div>
  {% endif %}
</main>
</body>
</html>
""")


def build_view(case: dict, path, rec: dict) -> dict:
    """실행 기록 하나를 화면에 보여줄 값들로 바꾼다."""
    steps = []
    if rec["mode"] == "no_tools":   # 미리 뽑아 준 결과를 먼저 보여준다
        steps += [{"kind": "result", "id": e["id"], "text": e["text"], "error": False} for e in rec["evidence"]]
    for m in rec["messages"][2:]:
        if m["role"] == "tool":
            found = _ID_RE.match(m["content"])
            steps.append({"kind": "result", "id": found.group(1) if found else None, "text": m["content"],
                          "error": not found})
        elif m["role"] == "user":
            steps.append({"kind": "note", "text": m["content"]})
        elif m.get("tool_calls"):
            steps.append({"kind": "call", "text": strip_think(m.get("content")),
                          "calls": [{"name": c["function"]["name"], "args": c["function"]["arguments"]}
                                    for c in m["tool_calls"]]})
        else:
            steps.append({"kind": "reply", "text": strip_think(m.get("content"))})
    return {**rec, "steps": steps, "known": [e["id"] for e in rec["evidence"]],
            "check": check_evidence(rec["answer"], rec["evidence"]),
            "score": score_case(case["truth"], rec["candidates"], equip_lookup_db(path))}


def load_replay(folder: Path) -> tuple[dict, dict]:
    """저장된 실행 기록을 읽는다: {방식: {사례 ID: 기록}} 과 화면에 적을 설명."""
    saved, notes = {}, []
    for mode in MODES:
        path = folder / f"{mode}.jsonl"
        if not path.exists():
            continue
        saved[mode] = {r["case_id"]: r for r in read_records(path)[0]}
        cfg_path = path.with_suffix(".config.yaml")
        sig = ((yaml.safe_load(cfg_path.read_text()) or {}).get("signature") or {}) if cfg_path.exists() else {}
        day = datetime.fromtimestamp(path.stat().st_mtime, timezone(timedelta(hours=9))).strftime("%Y-%m-%d")   # 한국 시간
        notes.append(f"{MODES[mode].split(' (')[0]} {len(saved[mode])}건, 프롬프트 {sig.get('prompt', '?')}, {day} 실행")
    if not saved:
        sys.exit(f"[demo] {folder} 에 실행 기록(agent.jsonl, no_tools.jsonl)이 없습니다.")
    try:
        shown = folder.resolve().relative_to(PROJECT_ROOT)
    except ValueError:
        shown = folder
    return saved, {"dir": str(shown), "detail": " / ".join(notes)}


def create_app(model_key: str, split: str = "dev", base_url: str | None = None,
               replay_dir: str | Path | None = None) -> FastAPI:
    model_cfg = yaml.safe_load((PROJECT_ROOT / "configs" / "models" / f"{model_key}.yaml").read_text())
    saved, replay = load_replay(Path(replay_dir)) if replay_dir else ({}, None)
    client = None if replay else make_client(model_cfg, base_url)   # 기록을 다시 보여줄 때는 모델 서버를 쓰지 않는다
    cases = {c["case_id"]: c for c in load_cases(split)}
    first = next(iter(cases))
    if not db_path(split, first).exists():
        sys.exit(f"[demo] 사례 DB가 없습니다 ({db_path(split, first)}). 먼저 python scripts/make_cases.py --split {split}")

    def render(case_id: str, mode: str, lang: str, result: dict | None, notice: str = "") -> str:
        case_id = case_id if case_id in cases else first
        return PAGE.render(model=model_cfg["model"], split=split, cases=list(cases), case=case_id,
                           request=cases[case_id]["request"], mode=mode if mode in MODES else "agent",
                           lang=lang if lang in LANGUAGES else "English", modes=MODES, languages=LANGUAGES,
                           cause_labels=CAUSE_LABELS, stop_labels=STOP_LABELS, r=result, truth=cases[case_id]["truth"],
                           replay=replay, notice=notice)

    app = FastAPI(title="공정 이상 원인 조사 에이전트 데모")

    @app.get("/", response_class=HTMLResponse)
    def home(case: str = "", mode: str = "agent", lang: str = "English"):
        return render(case, mode, lang, None)

    @app.get("/run", response_class=HTMLResponse)
    def run(case: str = "", mode: str = "agent", lang: str = "English"):
        if case not in cases or mode not in MODES or lang not in LANGUAGES:
            return render(case, mode, lang, None)
        path = db_path(split, case)
        if replay:
            rec = saved.get(mode, {}).get(case)
            if rec is None:
                return render(case, mode, lang, None, f"{case}을(를) {MODES[mode].split(' (')[0]} 방식으로 조사한 기록이 "
                                                      f"{replay['dir']} 에 없습니다.")
        else:
            rec = run_case(mode, cases[case], path, client, RunConfig.from_model(model_cfg, report_language=lang))
        return render(case, mode, lang, build_view(cases[case], path, rec))

    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3_8b", help="configs/models/<이름>.yaml")
    ap.add_argument("--split", default="dev", help="사례를 가져올 split")
    ap.add_argument("--base-url", default=None, help="모델 서버 주소 (설정 파일의 base_url 대신)")
    ap.add_argument("--replay", nargs="?", const="", default=None, metavar="폴더",
                    help="모델을 돌리지 않고 저장된 실행 기록을 보여준다 (GPU 불필요). 폴더를 생략하면 results/<모델>/<split>")
    ap.add_argument("--host", default="127.0.0.1", help="기본은 이 서버 안에서만 접속 가능 (SSH 포트 전달로 본다)")
    ap.add_argument("--port", type=int, default=8474)
    args = ap.parse_args()
    replay_dir = None
    if args.replay is not None:
        replay_dir = Path(args.replay) if args.replay else PROJECT_ROOT / "results" / args.model / args.split
    how = f"저장된 실행 기록을 보여줍니다: {replay_dir}" if replay_dir else "모델 서버가 떠 있어야 조사할 수 있습니다"
    print(f"[demo] http://{args.host}:{args.port}  ({how})", flush=True)
    uvicorn.run(create_app(args.model, args.split, args.base_url, replay_dir), host=args.host, port=args.port,
                log_level="warning")


if __name__ == "__main__":
    main()
