"""사례 목록(cases/*.json)과 사례 DB 위치."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# split 이름 → (seed 시작값, 유형별 사례 수). seed 범위가 겹치지 않아야 한다.
#   dev   개발용: 난이도, 기준선의 기준값, 프롬프트와 도구 문구를 이 사례를 보며 정한다
#   dev2  확인용: dev로 정한 것이 처음 보는 사례에서도 통하는지 볼 때만 쓴다. 이 사례를 보고는 아무것도 고치지 않는다
#   test  결과표용: 모든 것을 확정한 뒤에 만들고, 한 번만 돌린다
SPLITS = {"dev": (1000, 20), "dev2": (3000, 20), "test": (5000, 20)}


def case_root() -> Path:
    """사례 DB를 두는 곳. configs/paths.local.yaml(git에 올리지 않는 이 서버 전용 설정)이 있으면 그것을 쓴다.
    상대 경로는 프로젝트 폴더 기준이다."""
    cfg_dir = PROJECT_ROOT / "configs"
    cfg_path = cfg_dir / "paths.local.yaml"
    if not cfg_path.exists():
        cfg_path = cfg_dir / "paths.yaml"
    root = Path(yaml.safe_load(cfg_path.read_text())["case_root"])
    return root if root.is_absolute() else PROJECT_ROOT / root


def load_cases(split: str, limit: int | None = None) -> list[dict]:
    path = PROJECT_ROOT / "cases" / f"{split}.json"
    cases = json.loads(path.read_text())["cases"]
    return cases[:limit] if limit else cases


def db_path(split: str, case_id: str) -> Path:
    return case_root() / split / f"{case_id}.sqlite"
