"""사례 DB(SQLite)의 스키마와 읽기/쓰기."""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

# 표 이름 → CREATE TABLE 문. 순서는 생성기가 표를 채우는 순서와 같다.
TABLES = {
    "products": """CREATE TABLE products (
  product_id TEXT PRIMARY KEY,
  name TEXT,
  typical_yield REAL,      -- usual mean wafer yield (%) of this product
  yield_spec_low REAL      -- a wafer below this yield (%) counts as a low-yield wafer
)""",
    "process_steps": """CREATE TABLE process_steps (
  step_id TEXT PRIMARY KEY,
  seq INTEGER,             -- order in the route (1 = first)
  name TEXT
)""",
    "equipment": """CREATE TABLE equipment (
  equipment_id TEXT PRIMARY KEY,
  step_id TEXT REFERENCES process_steps(step_id)   -- each tool serves exactly one step
)""",
    "chambers": """CREATE TABLE chambers (
  chamber_id TEXT PRIMARY KEY,
  equipment_id TEXT REFERENCES equipment(equipment_id)
)""",
    "sensor_specs": """CREATE TABLE sensor_specs (
  step_id TEXT REFERENCES process_steps(step_id),
  sensor TEXT,
  unit TEXT,
  target REAL              -- nominal value
)""",
    "recipes": """CREATE TABLE recipes (
  recipe_id TEXT PRIMARY KEY,
  step_id TEXT REFERENCES process_steps(step_id),
  product_id TEXT REFERENCES products(product_id),
  version INTEGER,
  effective_from TEXT,     -- wafers processed at this step from this time on use this version
  note TEXT
)""",
    "maintenance": """CREATE TABLE maintenance (
  event_id TEXT PRIMARY KEY,
  equipment_id TEXT REFERENCES equipment(equipment_id),
  type TEXT,               -- PM | CLEAN | PART_REPLACE | CALIBRATION
  start_time TEXT,
  end_time TEXT,           -- the tool is down between start_time and end_time
  note TEXT
)""",
    "lots": """CREATE TABLE lots (
  lot_id TEXT PRIMARY KEY,
  product_id TEXT REFERENCES products(product_id),
  start_time TEXT
)""",
    "wafers": """CREATE TABLE wafers (
  wafer_id TEXT PRIMARY KEY,
  lot_id TEXT REFERENCES lots(lot_id),
  slot INTEGER
)""",
    "wafer_history": """CREATE TABLE wafer_history (
  wafer_id TEXT REFERENCES wafers(wafer_id),
  step_id TEXT REFERENCES process_steps(step_id),
  equipment_id TEXT REFERENCES equipment(equipment_id),
  chamber_id TEXT REFERENCES chambers(chamber_id),
  recipe_id TEXT REFERENCES recipes(recipe_id),
  start_time TEXT,
  end_time TEXT
)""",
    "sensor_summary": """CREATE TABLE sensor_summary (
  wafer_id TEXT REFERENCES wafers(wafer_id),
  step_id TEXT REFERENCES process_steps(step_id),
  chamber_id TEXT REFERENCES chambers(chamber_id),
  sensor TEXT,
  mean_value REAL,         -- mean of the sensor trace while this wafer was processed
  std_value REAL
)""",
    "alarms": """CREATE TABLE alarms (
  alarm_id TEXT PRIMARY KEY,
  equipment_id TEXT REFERENCES equipment(equipment_id),
  chamber_id TEXT REFERENCES chambers(chamber_id),
  time TEXT,
  code TEXT,
  severity TEXT,           -- INFO | WARN
  message TEXT
)""",
    "wafer_yield": """CREATE TABLE wafer_yield (
  wafer_id TEXT PRIMARY KEY REFERENCES wafers(wafer_id),
  test_time TEXT,          -- final electrical test, after the last process step
  yield_pct REAL
)""",
}

INDEXES = [
    "CREATE INDEX idx_history_wafer ON wafer_history(wafer_id)",
    "CREATE INDEX idx_history_equipment ON wafer_history(equipment_id)",
    "CREATE INDEX idx_sensor_chamber ON sensor_summary(chamber_id, sensor)",
    "CREATE INDEX idx_wafers_lot ON wafers(lot_id)",
]


def schema_text() -> str:
    """프롬프트에 넣는 스키마 설명."""
    return "\n\n".join(TABLES.values())


def write_db(path: str | Path, tables: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        for name, ddl in TABLES.items():
            conn.execute(ddl)
            rows = tables[name]
            if rows:
                conn.executemany(f"INSERT INTO {name} VALUES ({','.join('?' * len(rows[0]))})", rows)
        for ddl in INDEXES:
            conn.execute(ddl)
        conn.commit()
    finally:
        conn.close()


def connect_ro(path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


_LEAD_RE = re.compile(r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.S)
_READ_RE = re.compile(r"(?:SELECT|WITH)\b", re.I)


_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


def _authorize(action, *_details) -> int:
    """표를 읽는 일만 허락한다. PRAGMA (pragma_database_list 같은 함수 꼴 포함)는 DB 파일의 경로를 보여주는데,
    경로에 사례 번호가 들어 있어서 막는다."""
    return sqlite3.SQLITE_OK if action in _ALLOWED else sqlite3.SQLITE_DENY


def run_select(path: str | Path, sql: str, max_rows: int = 50, timeout: float = 10.0) -> dict:
    """조회 문장 하나를 읽기 전용으로 실행한다. 결과는 {"columns", "rows", "truncated"} 또는 {"error"}.

    mode=ro는 ATTACH처럼 다른 파일을 만드는 문장까지는 막지 못하므로, SELECT(또는 WITH)로 시작하는 문장만 받고
    표를 읽는 것 말고는 허락하지 않는다.
    """
    if not _READ_RE.match(sql, _LEAD_RE.match(sql).end()):
        return {"error": "only a single SELECT statement is allowed"}
    deadline = time.time() + timeout
    conn = connect_ro(path)
    try:
        conn.set_authorizer(_authorize)
        conn.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 100_000)
        cur = conn.execute(sql)
        rows = cur.fetchmany(max_rows + 1)
        return {"columns": [d[0] for d in cur.description] if cur.description else [],
                "rows": rows[:max_rows], "truncated": len(rows) > max_rows}
    except sqlite3.OperationalError as e:
        return {"error": "query timed out" if "interrupted" in str(e) else str(e)}
    except (sqlite3.Error, sqlite3.Warning) as e:   # 문장을 두 개 주면 Python 3.11까지는 Warning이 난다
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()
