"""근거 대조: 최종 답이 인용한 근거 번호가 실제 도구 결과와 맞는지 확인한다.

모델이 그럴듯한 ID나 수치를 지어내는지를 사람이 일일이 읽지 않고 가려내기 위한 것이다. 세 가지를 본다.
  1. 인용한 근거 번호([E3] 등)가 실제로 있는가. 후보마다 근거가 하나 이상 있는가
  2. 원인으로 지목한 대상(ID)이 인용한 결과 안에 나오는가
  3. 설명과 보고서에 적은 수치가 인용한 결과 안에 있는가

정답 여부와는 별개의 지표다. 틀린 답도 근거는 충실할 수 있고, 맞은 답도 근거가 엉터리일 수 있다.

수치 대조의 한계 (README에도 적는다)
  - 소수점이 있는 수와 퍼센트만 본다. "14일", "3대" 같은 정수는 근거 없이도 쓸 수 있는 말이라 뺀다.
  - 모델이 결과의 수치로 직접 계산한 값(두 수의 차이 등)도 "결과에 없는 수치"로 센다.
    그래서 이 지표는 지어낸 수치의 상한이다. 프롬프트는 결과에 있는 수치만 옮겨 쓰라고 요구한다.
  - 수치가 있는지만 본다. 그 수치를 맞는 뜻으로 썼는지는 보지 않는다. 부호도 보지 않는다 (+3.2를 -3.2로 써도 통과한다).
  - 도구 결과의 설명문에 적힌 기준값(-3.5 등)도 "결과에 있는 수"로 친다.
"""
from __future__ import annotations

import re

# ID, 날짜, 시각 안의 숫자는 수치로 세지 않는다 (EQ-EA-01-C1, MT-0031, RCP-EA-P1-v2, P1, E3, 2026-04-12, 05:00)
_SKIP_RE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}|\b[A-Za-z]+\w*(?:-\w+)+|\b[A-Za-z]+\d+\b")
_CLAIM_RE = re.compile(r"\d+\.\d+|\d+(?=\s?%)")     # 답에서 확인할 수치: 소수점이 있는 수, 퍼센트
_ANY_NUM_RE = re.compile(r"\d+(?:\.\d+)?")          # 근거 쪽에서는 모든 수를 모은다
_REF_RE = re.compile(r"\bE\d+\b", re.I)


def claimed_numbers(text: str) -> list[str]:
    """글에 적힌 수치 (부호는 뗀다)."""
    return _CLAIM_RE.findall(_SKIP_RE.sub(" ", text or ""))


def _supported(claim: str, pool: list[str]) -> bool:
    """claim과 같은 수가 pool에 있는지. 근거의 수를 claim의 자릿수로 반올림해 쓴 것도 같은 수로 본다.

    파이썬의 round로 비교하면 안 된다. round(2.5)는 2이고 round(2.675, 2)는 2.67이라서, 모델이 사람처럼
    반올림해 쓴 3이나 2.68이 "결과에 없는 수치"가 된다. 그래서 마지막 자리의 절반까지의 차이를 허용한다.
    """
    digits = len(claim.split(".")[1]) if "." in claim else 0
    value, tolerance = float(claim), 0.5 * 10 ** -digits + 1e-9
    return any(abs(float(p) - value) <= tolerance for p in pool)


def check_evidence(answer: dict | None, evidence: list[dict]) -> dict:
    """answer: agent.parse_answer의 결과. evidence: Toolbox.evidence ({"id", "text", ...}의 목록)."""
    out = {"has_answer": answer is not None, "citations_ok": False, "missing_refs": [], "top1_target_ok": None,
           "numbers": 0, "numbers_supported": 0, "unsupported_numbers": []}
    if answer is None:
        return out
    texts = {e["id"].upper(): e["text"] for e in evidence}
    cands = answer.get("candidates") or []
    cited_all: list[str] = []
    ok = bool(cands)
    for i, c in enumerate(cands):
        refs = [r.upper() for r in c.get("evidence") or []]
        missing = [r for r in refs if r not in texts]
        out["missing_refs"] += missing
        ok = ok and bool(refs) and not missing
        cited = "\n".join(texts[r] for r in refs if r in texts)
        cited_all += [r for r in refs if r in texts and r not in cited_all]
        target = c.get("target_id")
        if i == 0 and target:
            # ID 전체가 나와야 한다 (MT-003 이 MT-0031 에 걸리지 않게). chamber ID 안의 장비 ID는 나온 것으로 본다
            out["top1_target_ok"] = re.search(rf"(?<![A-Z0-9]){re.escape(target.upper())}(?![A-Z0-9])",
                                              cited.upper()) is not None
        pool = _ANY_NUM_RE.findall(_SKIP_RE.sub(" ", cited))
        for claim in claimed_numbers(c.get("explanation", "")):
            out["numbers"] += 1
            if _supported(claim, pool):
                out["numbers_supported"] += 1
            else:
                out["unsupported_numbers"].append(claim)
    # 보고서는 후보들이 인용한 근거와, 보고서 안에서 직접 언급한 근거 번호 전체와 대조한다
    report = answer.get("report", "")
    for r in _REF_RE.findall(report):
        r = r.upper()
        if r in texts and r not in cited_all:
            cited_all.append(r)
        elif r not in texts and r not in out["missing_refs"]:
            out["missing_refs"].append(r)
            ok = False
    pool = _ANY_NUM_RE.findall(_SKIP_RE.sub(" ", "\n".join(texts[r] for r in cited_all)))
    for claim in claimed_numbers(_REF_RE.sub(" ", report)):
        out["numbers"] += 1
        if _supported(claim, pool):
            out["numbers_supported"] += 1
        else:
            out["unsupported_numbers"].append(claim)
    out["citations_ok"] = ok
    return out


def summarize_evidence(checks: list[dict]) -> dict:
    """사례별 결과를 모아 비율로 만든다."""
    answered = [c for c in checks if c["has_answer"]]
    with_target = [c for c in answered if c["top1_target_ok"] is not None]
    numbers = sum(c["numbers"] for c in answered)
    return {
        "n": len(checks),
        "answered": len(answered),
        "citations_ok": sum(c["citations_ok"] for c in answered) / len(answered) if answered else None,
        "top1_target_ok": sum(c["top1_target_ok"] for c in with_target) / len(with_target) if with_target else None,
        "numbers": numbers,
        "numbers_supported": sum(c["numbers_supported"] for c in answered) / numbers if numbers else None,
        "cases_with_unsupported_number": sum(bool(c["unsupported_numbers"]) for c in answered) / len(answered) if answered else None,
    }
