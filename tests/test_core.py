"""핵심 동작 테스트 (GPU 불필요, 약 30초).

    pytest -q

유형마다 사례 하나씩을 임시 폴더에 새로 만들어서 쓴다 (개발용, 결과표용 사례와 seed가 겹치지 않는다).
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fabagent import world as W  # noqa: E402
from fabagent.agent import (RunConfig, parse_answer, read_records, run_agent, run_case, run_no_tools,  # noqa: E402
                            tokens_upper_bound)
from fabagent.analysis import (CaseData, changepoint, commonality, gap_series, gap_split, maintenance_impact,  # noqa: E402
                               overall_drop, rank_t, recipe_impact, sensor_scan)
from fabagent.baseline import CONFIG, diagnose  # noqa: E402
from fabagent.cases import SPLITS, case_root  # noqa: E402
from fabagent.db import TABLES, connect_ro, run_select  # noqa: E402
from fabagent.evidence import check_evidence, claimed_numbers  # noqa: E402
from fabagent.generate import CAUSE_TYPE, KINDS, PARAMS, generate_case  # noqa: E402
from fabagent.llm import Reply, strip_think  # noqa: E402
from fabagent.prompts import FEEDBACK_FORMAT, FEEDBACK_TRUNCATED, FORCE_FINAL, system_prompt  # noqa: E402
from fabagent.scoring import CAUSE_TYPES, equip_lookup, equip_lookup_db, score_case, summarize  # noqa: E402
from fabagent.tools import (CLEAR_T, OVERALL_T, MAX_EVENT_ROWS, MAX_RESULT_BYTES, SPEC_BY_NAME, STRICT_T, TOOL_SPECS,  # noqa: E402
                            Toolbox)

TEST_SEED = 7000   # 개발용(1000~), 결과표용(5000~)과 겹치지 않는다


# ---- 사례 준비 ------------------------------------------------------------------------
@pytest.fixture(scope="session")
def cases(tmp_path_factory):
    """유형 → (사례, DB 경로). DB는 크기가 있어서(사례당 약 7MB) 여유가 있는 디스크에 만들고 끝나면 지운다."""
    try:
        root = case_root().parent / f"_pytest_{os.getpid()}"   # 두 곳에서 동시에 돌려도 서로의 DB를 지우지 않게
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        root = tmp_path_factory.mktemp("cases")
    out = {}
    for i, kind in enumerate(KINDS):
        path = root / f"t-{kind}.sqlite"
        out[kind] = (generate_case(f"t-{kind}", TEST_SEED + i, kind, path), path)
    yield out
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def boxes(cases):
    """유형 → Toolbox. 근거 기록은 테스트마다 비우고 쓴다."""
    return {kind: Toolbox(path, case["window_start"], case["window_end"]) for kind, (case, path) in cases.items()}


def fresh(box: Toolbox) -> Toolbox:
    box.evidence.clear()
    box.n_calls = box.n_errors = 0
    box.internal_errors.clear()
    return box


def window(case):
    return W.to_day(case["window_start"]), W.to_day(case["window_end"])


# ---- 생성기 ----------------------------------------------------------------------------
def test_seed_ranges_do_not_overlap():
    spans = [range(seed, seed + per_kind * len(KINDS)) for seed, per_kind in SPLITS.values()]
    spans.append(range(TEST_SEED, TEST_SEED + len(KINDS)))
    for i, a in enumerate(spans):
        for b in spans[i + 1:]:
            assert not set(a) & set(b)


def test_same_seed_gives_same_case():
    a = generate_case("x", 4242, "chamber_drift")
    b = generate_case("x", 4242, "chamber_drift")
    c = generate_case("x", 4243, "chamber_drift")
    assert a["db_hash"] == b["db_hash"] and a["truth"] == b["truth"]
    assert a["db_hash"] != c["db_hash"]


@pytest.mark.parametrize("kind", KINDS)
def test_truth_points_at_something_in_the_db(cases, kind):
    case, path = cases[kind]
    truth = case["truth"]
    assert truth["cause_type"] == CAUSE_TYPE[kind] and truth["cause_type"] in CAUSE_TYPES
    conn = connect_ro(path)
    table = {"chamber": ("chambers", "chamber_id"), "equipment": ("equipment", "equipment_id"),
             "recipe": ("recipes", "recipe_id"), "maintenance": ("maintenance", "event_id")}.get(truth["cause_type"])
    if table is None:
        assert truth["target_id"] is None
    else:
        assert conn.execute(f"SELECT COUNT(*) FROM {table[0]} WHERE {table[1]} = ?", (truth["target_id"],)).fetchone()[0] == 1
    if kind == "maintenance_offset":   # 정답 정비는 그 장비의 것이고, 끝난 시각이 이상이 시작된 시각이다
        eq, end = conn.execute("SELECT equipment_id, end_time FROM maintenance WHERE event_id = ?", (truth["target_id"],)).fetchone()
        assert eq == truth["equipment_id"] and end == truth["onset_time"]
    if kind == "recipe_change":
        assert conn.execute("SELECT effective_from, product_id FROM recipes WHERE recipe_id = ?",
                            (truth["target_id"],)).fetchone() == (truth["onset_time"], truth["product_id"])
    conn.close()
    assert case["request"].count("2026-04-13") == 1 and case["window_end"] == "2026-04-27 00:00"


@pytest.mark.parametrize("kind", KINDS)
def test_db_does_not_leak_the_answer(cases, kind):
    """DB에는 스키마에 정한 표와 열만 있고, 글로 된 칸에는 정해진 문구만 들어간다."""
    case, path = cases[kind]
    conn = connect_ro(path)
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    assert names == sorted(TABLES)
    for table, ddl in TABLES.items():
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert all(f"  {c} " in ddl for c in cols), (table, cols)
    notes = {r[0] for r in conn.execute("SELECT note FROM maintenance")}
    assert notes <= {n for pool in W.MAINT_NOTES.values() for n in pool}
    assert {r[0] for r in conn.execute("SELECT note FROM recipes")} <= set(W.RECIPE_NOTES) | {"initial release"}
    known = {m for _, _, m in W.ALARM_CODES}
    assert all(m in known or m.startswith("FDC warning: ") for (m,) in conn.execute("SELECT DISTINCT message FROM alarms"))
    # 정비 번호와 알람 번호는 시각 순서다 (정답인 정비가 번호로 드러나지 않는다)
    ids = [r[0] for r in conn.execute("SELECT event_id FROM maintenance ORDER BY start_time, equipment_id")]
    assert ids == sorted(ids)
    # recipe 변경 건수는 유형과 무관하게 2~4건이다
    assert 2 <= conn.execute("SELECT COUNT(*) FROM recipes WHERE version > 1").fetchone()[0] <= 4
    conn.close()


@pytest.mark.parametrize("kind", KINDS)
def test_db_is_internally_consistent(cases, kind):
    case, path = cases[kind]
    conn = connect_ro(path)
    one = lambda sql, *args: conn.execute(sql, args).fetchone()[0]   # noqa: E731
    # 정비 중인 장비에서는 처리하지 않는다
    assert one("SELECT COUNT(*) FROM wafer_history h JOIN maintenance m ON m.equipment_id = h.equipment_id "
               "AND h.start_time < m.end_time AND h.end_time > m.start_time") == 0
    # 기준 시각 이후의 기록은 없다
    assert one("SELECT COUNT(*) FROM wafer_history WHERE end_time > ?", case["window_end"]) == 0
    assert one("SELECT COUNT(*) FROM wafer_yield WHERE test_time >= ?", case["window_end"]) == 0
    # 웨이퍼가 쓴 recipe는 그 시각에 유효한 가장 새 버전이다
    assert one("""SELECT COUNT(*) FROM wafer_history h JOIN wafers w USING (wafer_id) JOIN lots l USING (lot_id)
                  WHERE h.recipe_id != (SELECT r.recipe_id FROM recipes r WHERE r.step_id = h.step_id
                      AND r.product_id = l.product_id AND r.effective_from <= h.start_time
                      ORDER BY r.version DESC LIMIT 1)""") == 0
    # 수율은 모든 단계를 마친 웨이퍼에만 있고, 공정 중인 웨이퍼도 있다
    assert one("SELECT COUNT(*) FROM wafer_yield y WHERE (SELECT COUNT(*) FROM wafer_history h "
               "WHERE h.wafer_id = y.wafer_id) != ?", len(W.STEPS)) == 0
    assert one("SELECT COUNT(*) FROM wafers w LEFT JOIN wafer_yield y USING (wafer_id) WHERE y.wafer_id IS NULL") > 0
    # chamber는 그 장비의 것이고, 처리 기록마다 그 단계의 센서 값이 모두 있다
    assert one("SELECT COUNT(*) FROM wafer_history h JOIN chambers c USING (chamber_id) WHERE c.equipment_id != h.equipment_id") == 0
    assert one("SELECT COUNT(*) FROM sensor_summary") == one(
        "SELECT COUNT(*) FROM wafer_history h JOIN sensor_specs s USING (step_id)")
    conn.close()


def test_planted_causes_show_up_in_the_data(cases):
    """심어 둔 원인은 정답을 알고 보면 뚜렷해야 하고, 함정 사례는 정의대로여야 한다."""
    data = {kind: CaseData(path) for kind, (_, path) in cases.items()}
    truth = {kind: case["truth"] for kind, (case, _) in cases.items()}
    span = {kind: window(case) for kind, (case, _) in cases.items()}

    rows = commonality(data["chamber_drift"], "chamber", *span["chamber_drift"])
    target = next(r for r in rows if r["id"] == truth["chamber_drift"]["target_id"])
    assert rank_t(target) < -3.5 and target["diff"] < 0
    assert recipe_impact(data["recipe_change"], truth["recipe_change"]["target_id"], span["recipe_change"][0])["t"] < -3.0
    assert maintenance_impact(data["maintenance_offset"], truth["maintenance_offset"]["target_id"],
                              span["maintenance_offset"][0])["t"] < -3.0
    t = truth["product_equipment"]
    rows = commonality(data["product_equipment"], "equipment", *span["product_equipment"], product=t["product_id"])
    assert rows[0]["id"] == t["target_id"] and rank_t(rows[0]) < -3.5
    # 함정 1: 센서는 틀어졌지만 수율은 떨어지지 않았다
    drop = overall_drop(data["sensor_only"], *span["sensor_only"])
    assert drop["t"] > -2.0
    # 함정 센서는 크게 벗어난 센서 상위에 나온다. 1등이 아닐 수도 있다 (평범한 정비 뒤의 센서 변화가 더 클 때)
    top = sensor_scan(data["sensor_only"], *span["sensor_only"], span["sensor_only"][0] - 14)[:5]
    trap = [r for r in top if (r["chamber"], r["sensor"]) == (truth["sensor_only"]["trap_chamber"], truth["sensor_only"]["sensor"])]
    assert trap and abs(trap[0]["shift"]) > 2.0
    # 함정 2: 수율은 떨어졌다
    assert overall_drop(data["unexplained"], *span["unexplained"])["t"] < -2.5
    # 원인이 있는 사례는 전체 수율에서도 저하가 보인다
    for kind in ("chamber_drift", "recipe_change", "maintenance_offset", "product_equipment"):
        assert overall_drop(data[kind], *span[kind])["t"] < -2.5, kind


@pytest.mark.parametrize("kind", KINDS)
def test_culprit_is_one_of_the_ordinary_events(cases, kind):
    """원인은 평범한 사건 가운데 하나여야 한다. 원인만 일정에서 튀면 수율을 조사하지 않고 일정만 봐도 답이 나온다.

    사례 전체에 대해서는 scripts/audit_shortcuts.py가 본다. 여기서는 생성기가 지키는 규칙을 사례 하나씩에서 확인한다.
    """
    case, path = cases[kind]
    conn = connect_ro(path)
    starts = {eq: [] for (eq,) in conn.execute("SELECT equipment_id FROM equipment")}
    for eq, start in conn.execute("SELECT equipment_id, start_time FROM maintenance ORDER BY start_time"):
        starts[eq].append(W.to_day(start))
    ends = {eid: (eq, W.to_day(end)) for eid, eq, end in conn.execute("SELECT event_id, equipment_id, end_time FROM maintenance")}
    changes = [W.to_day(t) for (t,) in conn.execute("SELECT effective_from FROM recipes WHERE version > 1")]
    conn.close()
    # 정비 간격은 모든 장비에서 같은 범위 안이다 (원인 장비도, 원인인 정비도)
    low, high = PARAMS["maint_interval_days"]
    eps = 2 / (24 * 60)   # 시각을 분 단위로 맞추면서 생기는 차이
    for eq, days in starts.items():
        assert days, eq
        assert all(low - eps <= b - a <= high + eps for a, b in zip(days, days[1:])), (eq, days)
        assert W.N_DAYS - days[-1] <= high + 0.5 + eps, (eq, days)   # 주기를 넘기도록 정비하지 않은 장비가 없다
    # 이상이 시작될 무렵의 recipe 변경은 어느 유형에나 있다
    first, last = PARAMS["onset_day"]
    assert any(first - eps <= day <= last + eps for day in changes), changes
    truth, onset = case["truth"], W.to_day(case["truth"]["onset_time"])
    if kind == "maintenance_offset":   # 원인인 정비는 일정에 있는 정비이고, 그것이 끝난 때가 이상의 시작이다
        assert ends[truth["target_id"]] == (truth["equipment_id"], onset)
    elif truth["equipment_id"]:        # 다른 유형의 원인 장비에도 정비 이력이 있다. 다만 이상이 시작될 때와 겹치지는 않는다
        near = [day for eq, day in ends.values() if eq == truth["equipment_id"] and abs(day - onset) < PARAMS["maint_clear_days"] - eps]
        assert not near and starts[truth["equipment_id"]]


def test_case_stats_respect_validity_rules(cases):
    for kind, (case, _) in cases.items():
        s = case["stats"]
        if kind == "sensor_only":
            assert s["drop_t"] >= PARAMS["drop_t_none"] and s["affected_wafers_in_window"] == 0
        else:
            assert s["drop_t"] <= PARAMS["drop_t_real"]
        if kind in ("chamber_drift", "recipe_change", "maintenance_offset", "product_equipment"):
            assert s["affected_wafers_in_window"] >= PARAMS["min_affected_wafers"] and s["slice_t"] <= PARAMS["max_slice_t"]


# ---- DB 조회 ---------------------------------------------------------------------------
def test_run_select_only_reads(cases):
    _, path = cases["chamber_drift"]
    ok = run_select(path, "-- how many\nSELECT COUNT(*) AS n FROM lots")
    assert ok["columns"] == ["n"] and ok["rows"][0][0] > 0 and not ok["truncated"]
    assert run_select(path, "WITH t AS (SELECT 1 AS x) SELECT x FROM t")["rows"] == [(1,)]
    for bad in ("DELETE FROM lots", "INSERT INTO lots VALUES ('a', 'b', 'c')", "DROP TABLE lots", "PRAGMA table_info(lots)",
                "ATTACH DATABASE '/tmp/x.db' AS x", "UPDATE lots SET product_id = 'P9'", ""):
        assert "error" in run_select(path, bad), bad
    assert "error" in run_select(path, "SELECT 1; DELETE FROM lots")          # 문장 두 개
    assert "error" in run_select(path, "WITH t AS (SELECT 1) DELETE FROM lots")  # 읽기 전용 연결이라 실패한다
    assert "error" in run_select(path, "SELECT no_such_column FROM lots")
    # 함수처럼 쓰는 PRAGMA도 막는다. DB 파일의 경로(사례 번호가 들어 있다)가 보이기 때문이다
    for leak in ("SELECT file FROM pragma_database_list", "SELECT * FROM pragma_table_info('lots')"):
        assert "error" in run_select(path, leak), leak
    assert str(path) not in str(run_select(path, "SELECT * FROM pragma_database_list"))
    assert run_select(path, "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'lots'")["rows"] == [("lots",)]
    many = run_select(path, "SELECT wafer_id FROM wafers", max_rows=10)
    assert len(many["rows"]) == 10 and many["truncated"]
    slow = run_select(path, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT MAX(x) FROM c", timeout=0.3)
    assert slow == {"error": "query timed out"}
    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM lots").fetchone()[0] == ok["rows"][0][0]   # 그대로다


# ---- 도구 ------------------------------------------------------------------------------
def test_tool_specs_are_well_formed():
    assert len(TOOL_SPECS) == 7
    for spec in TOOL_SPECS:
        fn = spec["function"]
        assert spec["type"] == "function" and fn["description"] and fn["parameters"]["type"] == "object"
        assert set(fn["parameters"]["required"]) <= set(fn["parameters"]["properties"])
        assert hasattr(Toolbox, f"_{fn['name']}")


def test_every_tool_returns_numbered_evidence(cases, boxes):
    case, _ = cases["maintenance_offset"]
    truth = case["truth"]
    box = fresh(boxes["maintenance_offset"])
    chamber = f"{truth['equipment_id']}-C1"
    calls = [
        ("yield_trend", {}), ("yield_trend", {"bucket": "day", "product_id": "P1"}),
        ("yield_trend", {"entity_id": truth["equipment_id"], "bucket": "day"}),
        ("yield_trend", {"entity_id": chamber}), ("yield_trend", {"entity_id": "RCP-EA-P1-v1", "product_id": "P1"}),
        ("commonality", {"level": "equipment"}), ("commonality", {"level": "chamber", "product_id": "P2"}),
        ("change_impact", {"change_id": truth["target_id"]}), ("change_impact", {"change_id": "RCP-EA-P1-v1"}),
        ("list_events", {}), ("list_events", {"kind": "maintenance", "equipment_id": chamber, "days": 14}),
        ("sensor_scan", {}), ("sensor_scan", {"equipment_id": truth["equipment_id"]}),
        ("sensor_trend", {"chamber_id": chamber, "sensor": truth["sensor"]}),
        ("run_sql", {"sql": "SELECT product_id, COUNT(*) FROM lots GROUP BY 1"}),
    ]
    for i, (name, args) in enumerate(calls, 1):
        text = box.call(name, args)
        assert text.startswith(f"[E{i}] {name}("), text[:200]
    assert [e["id"] for e in box.evidence] == [f"E{i}" for i in range(1, len(calls) + 1)]
    assert box.n_errors == 0 and not box.internal_errors
    by_tool = {e["tool"]: e["text"] for e in box.evidence}
    # 정답 정비의 전후 비교는 뚜렷한 저하로 나오고, 정비 목록에 그 정비가 있다
    assert truth["target_id"] in by_tool["change_impact"] or "initial version" in by_tool["change_impact"]
    impact = box.evidence[7]["text"]
    assert truth["equipment_id"] in impact and "clear drop" in impact
    assert truth["target_id"] in box.evidence[9]["text"]
    # 정비의 전후 비교는 시점을 확인하라고 안내한다 (전부와 후부를 통째로 비교한 값이라서)
    assert f"yield_trend(entity_id={truth['equipment_id']})" in impact
    # 그 장비의 추이: 같은 단계의 나머지 웨이퍼가 대조군으로 같이 나오고, 격차가 벌어진 시점이 정비 무렵이다
    trend = box.evidence[2]["text"]
    assert "others_vs_usual" in trend and "Largest change of the gap" in trend and "(clear drop)" in trend
    assert f"below about {STRICT_T} is a clear change" in trend
    # recipe 버전은 적용된 뒤의 웨이퍼만 있어서 변화 시점을 찾지 않는다
    assert "Largest change" not in box.evidence[4]["text"] and "change_impact" in box.evidence[4]["text"]


def test_tools_use_the_same_thresholds_as_the_baseline(boxes):
    """도구가 "clear"라고 적는 기준은 기준선이 쓰는 값과 같다. 에이전트만 느슨한 기준을 안내받으면, 기준선은 피하는
    우연한 차이를 에이전트는 원인으로 답하게 된다."""
    assert CLEAR_T == CONFIG["t_factor"] and STRICT_T == CONFIG["t_product"] and OVERALL_T == CONFIG["t_overall"]
    box = fresh(boxes["unexplained"])
    assert f"below about {CLEAR_T} is a clear signal" in box.call("commonality", {"level": "equipment"})
    # 제품 하나만 보면 비교 횟수가 늘고 묶음이 작아진다. 기준선과 같이 더 엄격한 기준을 안내한다
    assert f"below about {STRICT_T} is a clear signal" in box.call("commonality", {"level": "equipment", "product_id": "P1"})


def test_tool_results_have_a_hard_size_limit(boxes):
    """결과 하나의 길이에는 상한이 있다. 문맥 한도 계산(아래 테스트)이 이 값에 기댄다."""
    box = fresh(boxes["chamber_drift"])
    events = box.call("list_events", {"days": 60})
    assert f"showing the {MAX_EVENT_ROWS} most recent" in events and "recipe version changes" in events and "alarms (" in events
    assert len(events.encode("utf-8")) < MAX_RESULT_BYTES - 300 and not events.endswith("narrow the request)")   # 잘리지 않았다
    texts = [events, box.call("run_sql", {"sql": "SELECT * FROM wafer_history"}),
             # 3바이트 글자로 채운 표 (글자 수 제한에는 걸리지 않아도 바이트로는 길다)
             box.call("run_sql", {"sql": "SELECT replace(hex(zeroblob(80)), '00', '가') AS a, replace(hex(zeroblob(80)), '00', '나') AS b FROM wafers"}),
             box.call("run_sql", {"sql": "SELECT " + "x" * 9000 + " FROM lots"})]                      # 긴 오류 문구
    assert all(len(t.encode("utf-8")) <= MAX_RESULT_BYTES for t in texts)
    assert texts[2].endswith("narrow the request)") and texts[3].startswith("ERROR: ")
    assert box.evidence[-1]["text"] == texts[2]   # 근거로 남는 것도 모델이 본 그대로다
    assert not box.internal_errors


def test_context_budget_leaves_room_for_the_worst_case():
    """한도 바로 아래에서 가장 긴 결과를 받고, 답하라는 요청의 응답이 잘려 한 번 더 요청해도 서버의 길이 한도 안이다."""
    root = Path(__file__).resolve().parents[1]
    max_len = int(re.search(r"MAX_LEN=\$\{MAX_LEN:-(\d+)\}", (root / "scripts" / "serve_vllm.sh").read_text()).group(1))
    skipped = tokens_upper_bound("ERROR: the context is almost full, so this call was not run.")
    for path in sorted((root / "configs" / "models").glob("*.yaml")):
        cfg = yaml.safe_load(path.read_text())
        run = RunConfig.from_model(cfg)
        # 답하라는 첫 요청의 입력: 한도 + 가장 긴 결과 + 실행하지 않은 나머지 호출의 안내문 + 답하라는 안내문
        forced = (run.context_budget + tokens_upper_bound("x" * MAX_RESULT_BYTES) + (run.max_tool_calls - 1) * skipped
                  + tokens_upper_bound(FORCE_FINAL))
        retry = forced + run.max_tokens + max(tokens_upper_bound(FEEDBACK_TRUNCATED), tokens_upper_bound(FEEDBACK_FORMAT) + 200)
        assert retry + run.max_tokens <= max_len, (path.name, retry + run.max_tokens, max_len)
    assert tokens_upper_bound("abc") - tokens_upper_bound("") == 3 and tokens_upper_bound("가") - tokens_upper_bound("") == 3


def test_tools_accept_sloppy_but_valid_arguments(boxes):
    box = fresh(boxes["chamber_drift"])
    assert box.call("commonality", {"level": "EQUIPMENT", "product_id": None}).startswith("[E1]")      # 대문자, 빈 선택 인자
    assert box.call("yield_trend", {"entity_id": "eq-ea-01-c1", "product_id": "p1", "bucket": ""}).startswith("[E2]")
    assert box.call("list_events", {"days": "14", "kind": "Recipe"}).startswith("[E3]")                 # 문자열로 온 숫자
    assert box.call("change_impact", {"change_id": "rcp-ea-p1-v1"}).startswith("[E4]")                  # recipe ID의 소문자 v
    assert box.n_errors == 0


def test_list_events_filters_recipe_changes_by_product(boxes):
    """모델이 list_events에 product_id를 자주 준다 (v8 실행에서 도구 호출 오류 51건 중 43건). 받아 준다."""
    box = fresh(boxes["recipe_change"])
    every = box.call("list_events", {"kind": "recipe", "days": 60})
    ids = set(re.findall(r"RCP-[A-Z]+-P\d-v\d+", every))
    products = {i.split("-")[2] for i in ids}
    assert len(products) >= 2, every                                   # 여러 제품의 변경이 섞여 있어야 거르는 것이 보인다
    for product in sorted(products):
        text = box.call("list_events", {"kind": "recipe", "product_id": product.lower(), "days": 60})
        got = set(re.findall(r"RCP-[A-Z]+-P\d-v\d+", text))
        assert got == {i for i in ids if f"-{product}-" in i} and f"recipe version changes of {product}" in text
        assert "filters only the recipe changes" not in text           # recipe만 볼 때는 설명이 필요 없다
    both = box.call("list_events", {"product_id": "P1", "days": 60})   # 정비와 알람은 제품과 무관하다고 알려 준다
    assert "maintenance events (" in both and "alarms (" in both and "filters only the recipe changes" in both
    assert set(re.findall(r"RCP-[A-Z]+-P\d-v\d+", both)) == {i for i in ids if "-P1-" in i}
    assert box.call("list_events", {"product_id": "P9"}).startswith("ERROR: ") and box.n_errors == 1


def test_tool_errors_are_reported_without_evidence(boxes):
    box = fresh(boxes["chamber_drift"])
    bad = [
        ("no_such_tool", {}), ("commonality", {}), ("commonality", {"level": "tool"}), ("commonality", {"level": "equipment", "top": 3}),
        ("commonality", "not a dict"), ("commonality", None), ("yield_trend", {"entity_id": "EQ-ZZ-99"}),
        ("yield_trend", {"product_id": "P9"}), ("yield_trend", {"bucket": "month"}), ("change_impact", {"change_id": "EQ-EA-01"}),
        ("list_events", {"days": "many"}), ("list_events", {"days": 500}), ("sensor_trend", {"chamber_id": "EQ-EA-01", "sensor": "rf_power"}),
        ("sensor_trend", {"chamber_id": "EQ-EA-01-C1", "sensor": "dose"}), ("run_sql", {"sql": "DELETE FROM lots"}),
        ("run_sql", {"sql": "SELECT nope FROM lots"}),
    ]
    for name, args in bad:
        assert box.call(name, args).startswith("ERROR: "), (name, args)
    assert box.evidence == [] and box.n_errors == len(bad) == box.n_calls
    assert not box.internal_errors   # 모두 예상한 오류다. 도구 코드에서 난 예외가 아니다
    assert "rf_power" in box.call("sensor_trend", {"chamber_id": "EQ-EA-01-C1", "sensor": "dose"})   # 쓸 수 있는 센서를 알려준다


# ---- 채점 ------------------------------------------------------------------------------
def test_scoring():
    equip_of = equip_lookup({"EQ-EA-01-C1": "EQ-EA-01", "EQ-EA-01-C2": "EQ-EA-01", "EQ-CV-02-C1": "EQ-CV-02"},
                            [("MT-0007", "EQ-EA-01"), ("MT-0009", "EQ-CV-02")])
    chamber = {"kind": "chamber_drift", "cause_type": "chamber", "target_id": "EQ-EA-01-C1", "equipment_id": "EQ-EA-01"}
    c = lambda ctype, target=None, **kw: {"cause_type": ctype, "target_id": target, **kw}   # noqa: E731
    assert score_case(chamber, [c("chamber", "eq-ea-01-c1")], equip_of) == {"top1": True, "top3": True, "top1_equip": True}
    assert score_case(chamber, [c("equipment", "EQ-EA-01"), c("chamber", "EQ-EA-01-C1")], equip_of) == {"top1": False, "top3": True, "top1_equip": True}
    assert score_case(chamber, [c("chamber", "EQ-EA-01-C2")], equip_of) == {"top1": False, "top3": False, "top1_equip": True}
    assert score_case(chamber, [c("maintenance", "MT-0007")], equip_of)["top1_equip"]
    assert not score_case(chamber, [c("maintenance", "MT-0009")], equip_of)["top1_equip"]
    assert score_case(chamber, [], equip_of) == {"top1": False, "top3": False, "top1_equip": False}
    assert score_case(chamber, [c("none")] * 3 + [c("chamber", "EQ-EA-01-C1")], equip_of)["top3"] is False   # 4번째는 보지 않는다
    none = {"kind": "sensor_only", "cause_type": "none", "target_id": None, "equipment_id": None}
    assert score_case(none, [c("none", "whatever")], equip_of)["top1"]
    assert not score_case(none, [c("unknown")], equip_of)["top1"]
    assert not score_case(none, [c("chamber", "EQ-EA-01-C1")], equip_of)["top1_equip"]
    combo = {"kind": "product_equipment", "cause_type": "equipment", "target_id": "EQ-CV-02", "equipment_id": "EQ-CV-02", "product_id": "P2"}
    assert score_case(combo, [c("equipment", "EQ-CV-02")], equip_of) == {"top1": True, "top3": True, "top1_equip": True, "top1_product": False}
    assert score_case(combo, [c("equipment", "EQ-CV-02", product_id="p2")], equip_of)["top1_product"]
    assert not score_case(combo, [c("chamber", "EQ-CV-02-C1", product_id="P2")], equip_of)["top1_product"]
    rows = [{"kind": "a", "top1": True, "top3": True, "top1_equip": True}, {"kind": "a", "top1": False, "top3": True, "top1_equip": False},
            {"kind": "b", "top1": False, "top3": False, "top1_equip": False, "top1_product": False}]
    s = summarize(rows)
    assert s["overall"]["n"] == 3 and abs(s["overall"]["top1"] - 1 / 3) < 1e-9 and s["by_kind"]["a"]["top3"] == 1.0
    assert s["by_kind"]["b"]["top1_product"] == 0.0 and "top1_product" not in s["by_kind"]["a"]


def test_equip_lookup_from_db(cases):
    case, path = cases["maintenance_offset"]
    lookup = equip_lookup_db(path)
    assert lookup[case["truth"]["target_id"]] == case["truth"]["equipment_id"]
    assert lookup["EQ-EA-01-C2"] == "EQ-EA-01"


# ---- 기준선 ----------------------------------------------------------------------------
@pytest.mark.parametrize("kind", KINDS)
def test_baseline_gives_well_formed_answers(cases, boxes, kind):
    case, _ = cases[kind]
    answers = diagnose(boxes[kind].data, *window(case))
    assert 1 <= len(answers) <= 3
    for a in answers:
        assert a["cause_type"] in CAUSE_TYPES and a["reason"] and set(a) == {"cause_type", "target_id", "product_id", "reason"}
        assert (a["target_id"] is None) == (a["cause_type"] in ("none", "unknown"))
        assert a["product_id"] is None or a["cause_type"] in ("equipment", "chamber")
    assert diagnose(boxes[kind].data, *window(case)) == answers   # 같은 입력에 같은 답


def test_baseline_finds_the_planted_causes(cases, boxes):
    """이 사례들에서는 기준선이 여섯 유형을 모두 맞힌다. 함정 두 유형에서는 원인을 짚지 않는다."""
    for kind in KINDS:
        case, path = cases[kind]
        answers = diagnose(boxes[kind].data, *window(case))
        assert score_case(case["truth"], answers, equip_lookup_db(path))["top1"], (kind, answers[0])
    # 제품×장비: 제품 하나만 봤을 때 가장 뚜렷하므로 제품 조건을 붙여 답한다
    case, path = cases["product_equipment"]
    top = diagnose(boxes["product_equipment"].data, *window(case))[0]
    assert (top["target_id"], top["product_id"]) == (case["truth"]["target_id"], case["truth"]["product_id"])
    assert score_case(case["truth"], [top], equip_lookup_db(path))["top1_product"]
    # 제품별 비교를 끄면(한 번에 한 요인만 보면) 제품 조건을 답하지 못한다
    plain = diagnose(boxes["product_equipment"].data, *window(case), {"t_product": None})
    assert all(a["product_id"] is None for a in plain)


def test_change_point_is_measured_against_the_rest_of_the_step(cases):
    """변화 시점은 같은 단계의 나머지 웨이퍼와의 격차로 찾는다. 그 장비의 수율만 보면 라인 전체가 떨어진 것도
    그 장비의 변화로 보인다 (원인 불명 사례의 모든 장비가 "뚜렷한 저하"로 나온다)."""
    case, path = cases["unexplained"]
    data, (start, _) = CaseData(path), window(case)
    found = {eq: changepoint(gap_series(data, "equipment", eq, start)) for eq in data.equip_step}
    assert all(f is not None for f in found.values()) and min(f["t"] for f in found.values()) > STRICT_T
    # 정비 사례: 원인 장비의 격차는 그 정비가 끝난 무렵부터 벌어진다
    case, path = cases["maintenance_offset"]
    truth, data, (start, _) = case["truth"], CaseData(path), window(case)
    series = gap_series(data, "equipment", truth["equipment_id"], start)
    onset = W.to_day(truth["onset_time"])
    sharpest, at_event = changepoint(series), gap_split(series, onset)
    assert sharpest["t"] <= STRICT_T and abs(sharpest["day"] - onset) < 2.0
    assert at_event["t"] <= CONFIG["maint_ratio"] * sharpest["t"] < 0      # 기준선이 정비를 원인으로 보는 조건
    # 한 시점에서의 값은 change_impact(정비)가 보여주는 값과 같은 계산이다
    assert at_event["t"] == pytest.approx(maintenance_impact(data, truth["target_id"], start)["t"], abs=0.05)
    # recipe 버전은 적용되기 전의 웨이퍼가 없어서 대상이 아니다
    assert gap_series(data, "recipe", "RCP-EA-P1-v1", start) is None


def test_yield_trend_matches_an_independent_calculation(cases, boxes):
    """yield_trend(대상)가 보여주는 값(일별 표, 변화 시점 줄)을 analysis.py를 쓰지 않고 SQL과 직접 계산으로 다시 구해서
    대조한다. 도구의 수치가 틀리면 에이전트의 답도, 근거 대조도 같이 틀린다."""
    def day(text):
        return (datetime.strptime(text, "%Y-%m-%d %H:%M") - datetime(2026, 3, 2)).total_seconds() / 86400.0

    def mean(xs):
        return sum(xs) / len(xs)

    def var(xs):
        return sum((x - mean(xs)) ** 2 for x in xs) / (len(xs) - 1)

    def lot_cells(rows, match):   # lot마다 (그 단계를 처음 지난 시각, 보정 수율 평균), 시간 순
        by = {}
        for mine, t, lot, x in rows:
            if mine == match:
                by.setdefault(lot, []).append((t, x))
        return sorted((min(t for t, _ in v), mean([x for _, x in v])) for v in by.values())

    checked, wrong = 0, []
    for kind, (case, path) in cases.items():
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        usual = dict(conn.execute("SELECT l.product_id, AVG(y.yield_pct) FROM wafer_yield y JOIN wafers w USING (wafer_id) "
                                  "JOIN lots l USING (lot_id) WHERE y.test_time < ? GROUP BY l.product_id", (case["window_start"],)))
        eq = case["truth"].get("equipment_id") or "EQ-PV-02"
        for target, product in ((eq, None), (eq + "-C2", "P1")):
            col = "chamber_id" if target.count("-") == 3 else "equipment_id"
            step = conn.execute(f"SELECT step_id FROM wafer_history WHERE {col} = ? LIMIT 1", (target,)).fetchone()[0]
            rows = conn.execute(f"SELECT h.{col}, h.start_time, w.lot_id, y.yield_pct, l.product_id FROM wafer_history h "
                                "JOIN wafers w USING (wafer_id) JOIN lots l USING (lot_id) JOIN wafer_yield y USING (wafer_id) "
                                "WHERE h.step_id = ?", (step,)).fetchall()
            rows = [(where == target, day(t), lot, y - usual[p]) for where, t, lot, y, p in rows if product in (None, p)]
            text = fresh(boxes[kind]).call("yield_trend", {"entity_id": target, "bucket": "day", **({"product_id": product} if product else {})})
            # 일별 표: 그날 대상을 지난 웨이퍼 수와 lot 수, 대상과 대조군의 보정 수율
            table = [line.split(" | ") for line in text.splitlines() if re.match(r"\d{4}-\d{2}-\d{2} \|", line)]
            assert len(table) == 21, text
            for date, wafers, lots, _, vs_usual, others, _ in table:
                lo = day(date + " 00:00")
                mine = [(lot, x) for m, t, lot, x in rows if m and lo <= t < lo + 1]
                rest = [x for m, t, _, x in rows if not m and lo <= t < lo + 1]
                shown = [int(wafers), int(lots)] + [None if cell == "n/a" else float(cell) for cell in (vs_usual, others)]
                want = [len(mine), len({lot for lot, _ in mine}), mean([x for _, x in mine]) if mine else None, mean(rest) if rest else None]
                checked += 4
                if not all(a == b if None in (a, b) else abs(a - b) < 0.006 for a, b in zip(shown, want)):
                    wrong.append((kind, target, product, date, shown, want))
            # 변화 시점: 모든 분할점 가운데 격차의 차이의 차이가 가장 뚜렷한 곳
            mine, ctrl = lot_cells(rows, True), lot_cells(rows, False)
            best = None
            for k in range(4, len(mine) - 3):
                d = mine[k][0]
                groups = [[x for t, x in mine if t >= d], [x for t, x in mine if t < d],
                          [x for t, x in ctrl if t >= d], [x for t, x in ctrl if t < d]]
                if min(map(len, groups)) < 3:
                    continue
                before, after = mean(groups[1]) - mean(groups[3]), mean(groups[0]) - mean(groups[2])
                t = (after - before) / math.sqrt(sum(var(g) / len(g) for g in groups))
                if best is None or t < best[0]:
                    best = (t, before, after, len(groups[1]), len(groups[0]))
            m = re.search(r"Gap ([+-][\d.]+) before \((\d+) lots\), ([+-][\d.]+) after \((\d+) lots\), t=(-?[\d.]+)", text)
            checked += 1
            assert best is not None and m, text
            if not (abs(float(m[5]) - best[0]) < 0.051 and abs(float(m[1]) - best[1]) < 0.006 and abs(float(m[3]) - best[2]) < 0.006
                    and (int(m[2]), int(m[4])) == best[3:]):
                wrong.append((kind, target, product, m.group(0), best))
        conn.close()
    assert not wrong and checked == len(cases) * 2 * (21 * 4 + 1), wrong[:5]


# ---- 최종 답 해석 ----------------------------------------------------------------------
def answer_text(cause_type="chamber", target="EQ-EA-01-C1", evidence=("E1",), explanation="x", **extra) -> str:
    body = {"yield_dropped": True, "report": "r", "candidates": [
        {"cause_type": cause_type, "target_id": target, "product_id": None, "evidence": list(evidence),
         "explanation": explanation, **extra}]}
    return "Final answer.\n```json\n" + json.dumps(body, indent=1) + "\n```"


def test_parse_answer_accepts_reasonable_variants():
    ans, err = parse_answer(answer_text())
    assert err == "" and ans["candidates"] == [{"cause_type": "chamber", "target_id": "EQ-EA-01-C1", "product_id": None,
                                                "evidence": ["E1"], "explanation": "x"}]
    assert ans["yield_dropped"] is True and ans["report"] == "r"
    # 코드 블록 없이, 앞뒤에 글이 있고, 유형이 대문자이고, 근거가 문자열로 온 경우
    raw = 'I think {this} is it: {"candidates": [{"cause_type": "RECIPE", "target_id": "RCP-EA-P1-v2", "evidence": "[E2], E5 and e2"}]} done'
    ans, _ = parse_answer(raw)
    assert ans["candidates"][0] == {"cause_type": "recipe", "target_id": "RCP-EA-P1-v2", "product_id": None,
                                    "evidence": ["E2", "E5"], "explanation": ""}
    # <think> 안의 초안은 무시한다. 닫히지 않은 <think> 뒤도 버린다
    ans, _ = parse_answer('<think>{"candidates": [{"cause_type": "none"}]}</think>' + answer_text("unknown", None))
    assert ans["candidates"][0]["cause_type"] == "unknown" and ans["candidates"][0]["target_id"] is None
    assert parse_answer("<think>still thinking " + answer_text())[0] is None
    # 여러 개면 마지막 것, 후보는 3개까지
    ans, _ = parse_answer(answer_text("none", None) + "\nOn reflection:\n" + answer_text("unknown", None))
    assert ans["candidates"][0]["cause_type"] == "unknown"
    many = {"candidates": [{"cause_type": "none"}] * 5}
    assert len(parse_answer(json.dumps(many))[0]["candidates"]) == 3
    # none/unknown은 target_id를 적어도 버린다. 제품 조건은 대문자로 맞춘다
    ans, _ = parse_answer(json.dumps({"candidates": [{"cause_type": "none", "target_id": "EQ-EA-01", "product_id": "p2"}]}))
    assert ans["candidates"][0]["target_id"] is None and ans["candidates"][0]["product_id"] == "P2"


@pytest.mark.parametrize("text, problem", [
    ("The cause is the etcher.", "no JSON object"),
    ('{"answer": "EQ-EA-01"}', "no JSON object"),
    ('{"candidates": []}', "1 to 3 items"),
    ('{"candidates": "EQ-EA-01"}', "1 to 3 items"),
    ('{"candidates": ["EQ-EA-01"]}', "JSON object"),
    ('{"candidates": [{"cause_type": "sensor", "target_id": "EQ-EA-01-C1"}]}', "cause_type must be one of"),
    ('{"candidates": [{"cause_type": "chamber", "target_id": null}]}', "target_id is required"),
    ('{"candidates": [{"cause_type": "none"}, {"cause_type": "tool"}]}', "cause_type must be one of"),
    ('```json\n{"candidates": [{"cause_type": "chamber", "target_id": "EQ-EA-01-C1"}\n```', "no JSON object"),   # 잘린 JSON
    ("", "no JSON object"),
])
def test_parse_answer_rejects_bad_answers(text, problem):
    ans, err = parse_answer(text)
    assert ans is None and problem in err


def test_strip_think():
    assert strip_think("<think>a</think>b<think>c</think>d") == "bd"
    assert strip_think("before<think>cut off") == "before"
    assert strip_think(None) == ""


# ---- 에이전트 루프 ---------------------------------------------------------------------
class Script:
    """정해진 응답을 차례로 돌려주는 가짜 클라이언트 (마지막 응답은 계속 되풀이한다)."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def chat(self, messages, tools=None, **kwargs):
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools, **kwargs})
        reply = self.replies[min(len(self.requests) - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)


def calls(*pairs) -> Reply:
    return Reply(content="", finish_reason="tool_calls", prompt_tokens=100, completion_tokens=10, tool_calls=[
        {"id": f"call_{i}", "name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}
        for i, (name, args) in enumerate(pairs)])


def say(text: str, finish="stop") -> Reply:
    return Reply(content=text, finish_reason=finish, prompt_tokens=100, completion_tokens=10)


def test_agent_normal_flow(cases):
    case, path = cases["chamber_drift"]
    target = case["truth"]["target_id"]
    client = Script(calls(("yield_trend", {})), calls(("commonality", {"level": "chamber"})),
                    say(answer_text("chamber", target, ["E1", "E2"])))
    rec = run_agent(case, path, client, RunConfig())
    assert rec["stop"] == "answered" and rec["error"] is None
    assert (rec["llm_calls"], rec["tool_calls"], rec["tool_errors"], rec["format_retries"]) == (3, 2, 0, 0)
    assert rec["tools_used"] == ["yield_trend", "commonality"] and [e["id"] for e in rec["evidence"]] == ["E1", "E2"]
    assert rec["candidates"][0]["target_id"] == target and rec["prompt_tokens"] == 300 and rec["max_prompt_tokens"] == 100
    # 모델이 받은 대화: 시스템, 요청, (도구 호출, 결과) 두 번
    roles = [m["role"] for m in client.requests[-1]["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "tool"]
    assert client.requests[-1]["messages"][3]["tool_call_id"] == "call_0"
    assert client.requests[0]["tools"] == TOOL_SPECS and client.requests[0]["user"] == case["case_id"]
    assert rec["messages"][-1]["role"] == "assistant"   # 마지막 응답까지 기록에 남는다
    assert score_case(case["truth"], rec["candidates"], equip_lookup_db(path))["top1"]
    check = check_evidence(rec["answer"], rec["evidence"])
    assert check["citations_ok"] and check["top1_target_ok"]


def test_agent_handles_bad_tool_calls(cases):
    case, path = cases["chamber_drift"]
    client = Script(
        say('<tool_call>\n{"name": "yield_trend", "arguments": {}\n</tool_call>'),      # 서버가 해석하지 못한 호출
        calls(("no_such_tool", {})), calls(("commonality", '{"level": ')),               # 없는 도구, 깨진 인자
        calls(("yield_trend", {}), ("commonality", {"level": "equipment"})),             # 한 번에 두 개
        say('{"candidates": [{"cause_type": "tool", "target_id": "EQ-EA-01"}]}'),           # 형식이 틀린 답
        say(answer_text("none", None, ["E1"])))
    rec = run_agent(case, path, client, RunConfig())
    assert rec["stop"] == "answered"
    assert (rec["malformed_calls"], rec["tool_calls"], rec["tool_errors"], rec["format_retries"], rec["idle_turns"]) == (1, 4, 2, 1, 0)
    assert not rec["internal_errors"]
    sent = client.requests[-1]["messages"]
    assert "could not be parsed" in sent[3]["content"] and "did not contain a valid final answer" in sent[-1]["content"]
    # 깨진 인자는 대화 기록에 "{}"로 남긴다 (서버가 기록의 인자를 JSON으로 다시 읽기 때문)
    broken = next(m for m in sent if m["role"] == "assistant" and m.get("tool_calls") and m["tool_calls"][0]["function"]["name"] == "commonality")
    assert broken["tool_calls"][0]["function"]["arguments"] == "{}"
    assert all(json.loads(c["function"]["arguments"]) is not None for m in sent for c in m.get("tool_calls") or [])


def test_agent_handles_turns_without_action(cases):
    """도구 호출도 답도 없는 응답("이제 장비를 비교하겠다")은 답을 재촉하지 않고, 둘 중 하나를 하라고 알려 준다."""
    case, path = cases["chamber_drift"]
    good = say(answer_text("none", None, ["E1"]))
    # 한 번 말만 하고, 안내를 받은 뒤 조사를 이어 가는 모델
    client = Script(calls(("yield_trend", {})), say("Next I will compare the equipment."), calls(("commonality", {"level": "equipment"})), good)
    rec = run_agent(case, path, client, RunConfig())
    assert (rec["stop"], rec["tool_calls"], rec["idle_turns"], rec["format_retries"]) == ("answered", 2, 1, 0)
    nudge = client.requests[2]["messages"][-1]
    assert nudge["role"] == "user" and "neither a tool call nor a final answer" in nudge["content"]
    assert client.requests[2]["tools"] == TOOL_SPECS                      # 도구는 계속 쓸 수 있다
    # 말만 되풀이하는 모델: 두 번 연달아 그러면 답하게 한다
    client = Script(calls(("yield_trend", {})), say("Let me think."), say("I will look further."), good)
    rec = run_agent(case, path, client, RunConfig())
    assert (rec["stop"], rec["tool_calls"], rec["idle_turns"], rec["llm_calls"]) == ("forced", 1, 2, 4)
    assert client.requests[-1]["tools"] is None and client.requests[-1]["messages"][-1]["content"] == FORCE_FINAL
    # 말뿐인 응답 사이에 도구를 부르면 다시 센다
    client = Script(say("Let me start."), calls(("yield_trend", {})), say("Now the equipment."), calls(("commonality", {"level": "equipment"})), good)
    rec = run_agent(case, path, client, RunConfig())
    assert (rec["stop"], rec["tool_calls"], rec["idle_turns"]) == ("answered", 2, 2)
    # 조사 중에 형식이 한 번 틀렸더라도, 한도에 걸려 답하게 된 뒤에는 다시 한 번의 기회가 있다
    bad = say('{"candidates": "EQ-EA-01"}')
    client = Script(bad, calls(("yield_trend", {})), calls(("yield_trend", {})), bad, good)
    rec = run_agent(case, path, client, RunConfig(max_tool_calls=2))
    assert (rec["stop"], rec["format_retries"], rec["llm_calls"]) == ("forced", 2, 5)
    # 길이 제한에 잘린 답에는 짧게 다시 쓰라고 알려 준다
    client = Script(say('```json\n{"yield_dropped": true, "candidates": [{"cause_type": "chamber", "target_', finish="length"), good)
    rec = run_agent(case, path, client, RunConfig())
    assert (rec["stop"], rec["truncated"], rec["format_retries"], rec["idle_turns"]) == ("answered", 1, 1, 0)
    assert client.requests[-1]["messages"][-1]["content"] == FEEDBACK_TRUNCATED
    # 한 번에 부른 도구가 한도보다 많으면 한도까지만 받는다
    client = Script(calls(*[("sensor_scan", {})] * 9), good)
    rec = run_agent(case, path, client, RunConfig(max_tool_calls=3))
    assert rec["tool_calls"] == 3 and sum(m["role"] == "tool" for m in rec["messages"]) == 3


def test_run_case_never_raises_and_records_can_be_read_back(cases, tmp_path):
    case, path = cases["chamber_drift"]
    good = say(answer_text("none", None, ["E1"]))
    ok = run_case("agent", case, path, Script(calls(("yield_trend", {})), good), RunConfig())
    assert ok["stop"] == "answered" and ok["mode"] == "agent"
    # 사례 DB가 없으면 오류 기록 하나가 남는다 (실행 전체가 죽지 않는다)
    for mode in ("agent", "no_tools"):
        lost = run_case(mode, case, tmp_path / "missing.sqlite", Script(good), RunConfig())
        assert lost["stop"] == "error" and lost["error"] and lost["candidates"] == [] and lost["mode"] == mode
        assert set(lost) == set(ok)
    # 쓰다 만 마지막 줄(실행이 강제로 끊긴 흔적)은 건너뛰고 알려 준다
    out = tmp_path / "agent.jsonl"
    out.write_text(json.dumps(ok) + "\n" + json.dumps(lost) + "\n\n" + json.dumps(ok)[:300] + "\n[1, 2]\n")
    records, unreadable = read_records(out)
    assert [r["stop"] for r in records] == ["answered", "error"] and unreadable == 2


def test_agent_is_forced_to_answer_at_the_tool_limit(cases):
    case, path = cases["sensor_only"]
    # 도구를 계속 부르기만 하는 모델. 한도 뒤에는 도구 정의 없이 요청이 가고, 그때 답한다고 하자
    client = Script(*[calls(("sensor_scan", {}), ("list_events", {}))] * 2, say(answer_text("none", None, ["E1"])))
    rec = run_agent(case, path, client, RunConfig(max_tool_calls=3))
    assert rec["stop"] == "forced" and rec["tool_calls"] == 3 and rec["llm_calls"] == 3
    last = client.requests[-1]
    assert last["tools"] is None and last["messages"][-1] == {"role": "user", "content": FORCE_FINAL}
    assert "limit is reached" in last["messages"][-2]["content"]   # 한도를 넘은 네 번째 호출은 실행하지 않는다
    assert len(rec["evidence"]) == 3
    # 끝까지 도구만 부르는 모델: 답을 못 낸 것으로 끝난다 (무한히 돌지 않는다)
    stuck = Script(calls(("sensor_scan", {})))
    rec = run_agent(case, path, stuck, RunConfig(max_tool_calls=2))
    assert rec["stop"] == "no_answer" and rec["candidates"] == [] and rec["llm_calls"] == 4
    # 해석 못 하는 호출만 내는 모델도 마찬가지
    rec = run_agent(case, path, Script(say("<tool_call>\n{broken")), RunConfig())
    assert rec["stop"] == "no_answer" and rec["malformed_calls"] == 3 and rec["llm_calls"] <= 6


def test_agent_stops_on_context_budget_and_server_errors(cases):
    case, path = cases["unexplained"]
    # 문맥 한도: 한 번에 부른 도구 두 개 중 첫 결과로 한도를 넘으면 두 번째는 실행하지 않고, 다음 요청에서 답하게 한다
    two = calls(("list_events", {}), ("list_events", {"days": 56}))
    two.prompt_tokens = 3000
    client = Script(two, say(answer_text("unknown", None, ["E1"])))
    rec = run_agent(case, path, client, RunConfig(context_budget=4000))
    assert rec["stop"] == "forced" and rec["tool_calls"] == 1 and len(rec["evidence"]) == 1
    sent = client.requests[-1]
    assert sent["tools"] is None and "context is almost full" in sent["messages"][-2]["content"]
    # 입력이 이미 한도를 넘었으면 도구를 더 실행하지 않는다
    big = calls(("yield_trend", {}))
    big.prompt_tokens = 5000
    rec = run_agent(case, path, Script(big, say(answer_text("unknown", None, ["E1"]))), RunConfig(context_budget=4000))
    assert rec["stop"] == "forced" and rec["tool_calls"] == 0
    # 한도 안이면 그대로 진행한다
    rec = run_agent(case, path, Script(big, say(answer_text("unknown", None, ["E1"]))), RunConfig(context_budget=8000))
    assert rec["stop"] == "answered" and rec["tool_calls"] == 1
    rec = run_agent(case, path, Script(calls(("yield_trend", {})), RuntimeError("connection refused")), RunConfig())
    assert rec["stop"] == "error" and "connection refused" in rec["error"] and rec["tool_calls"] == 1 and rec["candidates"] == []
    rec = run_agent(case, path, Script(say("no json", finish="length")), RunConfig())
    assert rec["stop"] == "no_answer" and rec["truncated"] == 2 and rec["format_retries"] == 1


def test_no_tools_mode(cases):
    case, path = cases["recipe_change"]
    target = case["truth"]["target_id"]
    client = Script(say("It is the recipe."), say(answer_text("recipe", target, ["E5"])))
    rec = run_no_tools(case, path, client, RunConfig())
    assert rec["stop"] == "answered" and rec["mode"] == "no_tools"
    assert (rec["llm_calls"], rec["tool_calls"], rec["format_retries"], rec["tool_errors"]) == (2, 0, 1, 0)
    first = client.requests[0]
    assert first["tools"] is None and "Pre-computed results:" in first["messages"][1]["content"]
    assert [e["tool"] for e in rec["evidence"]] == ["yield_trend", "commonality", "commonality", "list_events", "list_events"]
    assert all(f"[{e['id']}]" in first["messages"][1]["content"] for e in rec["evidence"])
    assert "sensor" not in {e["tool"].split("_")[0] for e in rec["evidence"]}   # 센서 결과는 주지 않는다
    assert check_evidence(rec["answer"], rec["evidence"])["top1_target_ok"]     # 최근 recipe 변경 목록에 정답이 있다
    rec = run_no_tools(case, path, Script(say("no json")), RunConfig())
    assert rec["stop"] == "no_answer" and rec["llm_calls"] == 2


# ---- 근거 대조 -------------------------------------------------------------------------
EVIDENCE = [
    {"id": "E1", "text": "[E1] commonality(level=chamber) -- wafers tested 2026-04-13 to 2026-04-26\n"
                         "EQ-IM-02-C2 | IMPLANT | 95 | 31 | 85.04 | 65.3% | -6.75 | -0.10 | -6.66 | -10.5"},
    {"id": "E2", "text": "[E2] sensor_scan() -- baseline\nEQ-IM-02-C2 | tilt_angle | 7.0344 | 6.8635 | -5.7 | 85"},
]


def answer(target="EQ-IM-02-C2", evidence=("E1",), explanation="", report="") -> dict:
    return {"yield_dropped": True, "report": report, "candidates": [
        {"cause_type": "chamber", "target_id": target, "product_id": None, "evidence": list(evidence), "explanation": explanation}]}


def test_claimed_numbers_skip_ids_and_dates():
    text = "On 2026-04-12 05:00 EQ-EA-01-C1 (MT-0031, RCP-EA-P1-v2, P1, E3) lost 6.75 points, 65.3% low, t=-10.5, about 30 % of 14 lots."
    assert claimed_numbers(text) == ["6.75", "65.3", "10.5", "30"]


def test_check_evidence():
    good = check_evidence(answer(explanation="Gap of -6.75 points (t=-10.5), 65.3% low-yield, about 65% overall.",
                                 report="See E1. The gap changed by 6.7 points."), EVIDENCE)
    assert good["citations_ok"] and good["top1_target_ok"] and good["missing_refs"] == []
    assert (good["numbers"], good["numbers_supported"]) == (5, 5)          # 6.7과 65%는 반올림한 값으로 인정한다
    # 사람이 하는 반올림을 인정한다 (파이썬의 round(2.675, 2)는 2.67이고 round(0.5)는 0이다)
    half = [{"id": "E1", "text": "[E1] x\nEQ-IM-02-C2 | 2.675 | 0.5 | 12.45"}]
    rounded = check_evidence(answer(explanation="2.68 points, 1% of wafers, 12.5 in total, 12.4 before."), half)
    assert (rounded["numbers"], rounded["numbers_supported"]) == (4, 4)
    assert check_evidence(answer(explanation="2.69 points and 12.6 in total."), half)["numbers_supported"] == 0
    # 없는 근거 번호
    bad = check_evidence(answer(evidence=("E1", "E9")), EVIDENCE)
    assert not bad["citations_ok"] and bad["missing_refs"] == ["E9"] and bad["top1_target_ok"]
    # 근거를 달지 않은 후보
    assert not check_evidence(answer(evidence=()), EVIDENCE)["citations_ok"]
    # 대상이 인용한 결과에 없다 (다른 chamber를 지목)
    assert check_evidence(answer(target="EQ-EA-01-C1"), EVIDENCE)["top1_target_ok"] is False
    # ID의 일부만 맞는 것은 나온 것으로 치지 않는다. chamber ID 안의 장비 ID는 나온 것으로 본다
    ids = [{"id": "E1", "text": "[E1] x\nMT-0031 | EQ-CV-03-C1 | 1.0"}]
    assert check_evidence(answer(target="MT-003"), ids)["top1_target_ok"] is False
    assert check_evidence(answer(target="MT-0031"), ids)["top1_target_ok"] and check_evidence(answer(target="eq-cv-03"), ids)["top1_target_ok"]
    # 인용하지 않은 결과에만 있는 수치, 어디에도 없는 수치
    made_up = check_evidence(answer(explanation="tilt_angle shifted by -5.7 sigma and yield fell 12.34 points."), EVIDENCE)
    assert (made_up["numbers"], made_up["numbers_supported"]) == (2, 0) and made_up["unsupported_numbers"] == ["5.7", "12.34"]
    assert check_evidence(answer(evidence=("E1", "E2"), explanation="shifted by -5.7 sigma"), EVIDENCE)["numbers_supported"] == 1
    # 보고서에서 직접 언급한 근거 번호도 대조한다
    rep = check_evidence(answer(report="Sensor shift of 5.7 sigma [E2], see also E7."), EVIDENCE)
    assert rep["numbers_supported"] == 1 and rep["missing_refs"] == ["E7"] and not rep["citations_ok"]
    # none/unknown은 대상이 없다
    none = {"yield_dropped": False, "report": "", "candidates": [
        {"cause_type": "none", "target_id": None, "product_id": None, "evidence": ["E1"], "explanation": ""}]}
    assert check_evidence(none, EVIDENCE)["top1_target_ok"] is None and check_evidence(none, EVIDENCE)["citations_ok"]
    # 답이 없을 때
    assert check_evidence(None, EVIDENCE) == {"has_answer": False, "citations_ok": False, "missing_refs": [], "top1_target_ok": None,
                                             "numbers": 0, "numbers_supported": 0, "unsupported_numbers": []}


# ---- 프롬프트 --------------------------------------------------------------------------
def test_prompts():
    agent = system_prompt("agent", max_tool_calls=7)
    plain = system_prompt("no_tools")
    for text in (agent, plain):
        assert all(f'"{c}"' in text for c in CAUSE_TYPES)
        assert all(f"CREATE TABLE {t} (" in text for t in TABLES)
        assert "{" not in text.split("## Final answer")[0].replace("CREATE TABLE", "")   # 채워지지 않은 자리가 없다
    assert "at most 7 tool calls" in agent and "cannot call tools" in plain and "tool calls" not in plain
    assert "Korean" in system_prompt("agent", report_language="Korean") and "Korean" not in agent
    with pytest.raises(ValueError):
        system_prompt("other")
    assert set(SPEC_BY_NAME) == {"yield_trend", "commonality", "change_impact", "list_events", "sensor_scan", "sensor_trend", "run_sql"}
