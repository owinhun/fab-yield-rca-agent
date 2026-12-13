"""가상 공정 라인의 구조: 제품, 공정 단계, 장비, 센서.

실제 라인을 크게 줄인 모형이다. 단계 8개, 단계마다 장비 3대, 장비마다 chamber 2개.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from functools import lru_cache

ORIGIN = datetime(2026, 3, 2)   # 데이터가 시작하는 시각
N_DAYS = 56                     # 데이터 기간 (8주)
WINDOW_DAYS = 14                # 조사 기간: 마지막 14일 (검사 시각 기준)
# lot은 기간 끝까지 계속 투입된다. 기준 시각에 아직 공정 중인 lot은 거친 단계까지만 기록이 있고 수율은 없다.
LOTS_PER_DAY = 8
WAFERS_PER_LOT = 6
TOOLS_PER_STEP = 3
CHAMBERS_PER_TOOL = 2

# (제품 ID, 이름, 평소 평균 수율, 생산 비중)
PRODUCTS = [("P1", "Logic-A", 93.0, 0.45), ("P2", "Logic-B", 91.0, 0.35), ("P3", "Memory-C", 89.0, 0.20)]
LOW_YIELD_MARGIN = 5.0          # 제품 평균보다 이만큼 낮으면 저수율 웨이퍼로 본다 (products.yield_spec_low)

# (단계 ID, 이름, 장비 ID에 쓰는 약자, 센서 목록: (이름, 단위, 목표값, 웨이퍼 간 표준편차))
STEPS = [
    ("S01", "LITHO_A", "LA", [("dose", "mJ/cm2", 30.0, 0.15), ("focus", "um", 0.0, 0.02)]),
    ("S02", "ETCH_A", "EA", [("rf_power", "W", 500.0, 2.5), ("pressure", "mTorr", 20.0, 0.2),
                             ("gas_flow", "sccm", 100.0, 0.8)]),
    ("S03", "CVD", "CV", [("temperature", "C", 400.0, 1.0), ("pressure", "Torr", 5.0, 0.05)]),
    ("S04", "IMPLANT", "IM", [("beam_current", "mA", 10.0, 0.08), ("tilt_angle", "deg", 7.0, 0.03)]),
    ("S05", "LITHO_B", "LB", [("dose", "mJ/cm2", 30.0, 0.15), ("focus", "um", 0.0, 0.02)]),
    ("S06", "ETCH_B", "EB", [("rf_power", "W", 500.0, 2.5), ("pressure", "mTorr", 20.0, 0.2),
                             ("gas_flow", "sccm", 100.0, 0.8)]),
    ("S07", "PVD", "PV", [("dc_power", "kW", 8.0, 0.05), ("pressure", "mTorr", 3.0, 0.03)]),
    ("S08", "CMP", "CM", [("down_force", "psi", 3.0, 0.03), ("slurry_flow", "ml/min", 200.0, 1.5)]),
]
MAINT_TYPES = ["PM", "CLEAN", "PART_REPLACE", "CALIBRATION"]
MAINT_NOTES = {
    "PM": ["Scheduled preventive maintenance", "Quarterly PM checklist completed"],
    "CLEAN": ["Chamber wet clean", "Polymer buildup removed, chamber cleaned"],
    "PART_REPLACE": ["Consumable part replaced", "Worn part replaced per lifetime counter"],
    "CALIBRATION": ["Sensor calibration", "Gauge recalibrated against reference"],
}
RECIPE_NOTES = ["parameter update", "process window tuning", "throughput optimization", "chemistry lot qualification"]
ALARM_CODES = [("COMM_TIMEOUT", "INFO", "Host communication timeout, recovered"),
               ("WAFER_ALIGN_RETRY", "INFO", "Wafer alignment retried"),
               ("VACUUM_SLOW", "WARN", "Pump-down slower than expected"),
               ("DOOR_INTERLOCK", "INFO", "Door interlock triggered during idle")]


def equipment_id(step_code: str, k: int) -> str:
    return f"EQ-{step_code}-{k + 1:02d}"


def chamber_id(equip: str, c: int) -> str:
    return f"{equip}-C{c + 1}"


def snap(day: float) -> float:
    """분 단위로 맞춘 날 수. DB에는 분 단위 시각이 적히므로, 생성기 안의 시각 비교도 이 값으로 한다."""
    return round(day * 24 * 60) / (24 * 60)


def to_time(day: float) -> datetime:
    """기간 시작부터 지난 날 수 → 시각 (분 단위로 맞춘다)."""
    return ORIGIN + timedelta(minutes=round(day * 24 * 60))


def fmt(day: float) -> str:
    return to_time(day).strftime("%Y-%m-%d %H:%M")


@lru_cache(maxsize=200_000)   # 같은 시각 문자열이 수만 번 나온다 (한 lot의 웨이퍼, 한 웨이퍼의 센서 여러 개)
def to_day(text: str) -> float:
    """'YYYY-MM-DD' 또는 'YYYY-MM-DD HH:MM' → 기간 시작부터 지난 날 수."""
    text = text.strip()
    t = datetime.strptime(text, "%Y-%m-%d %H:%M" if len(text) > 10 else "%Y-%m-%d")
    return (t - ORIGIN).total_seconds() / 86400.0
