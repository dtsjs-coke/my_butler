"""기법 시험을 계산하는 자식 프로세스 (설계 10.3장). job.py 가 `python -I -X utf8 worker.py <작업 폴더>` 로 띄웁니다.

- 작업 폴더의 input.json 과 bars/<번호>.npz 만 읽고 progress.json 과 out.json 만 씁니다.
- 네트워크, 설정 파일(.env), 다른 서비스 코드를 import 하지 않습니다.
- out.json: {"ok": true, "result": …} 또는 {"ok": false, "error": "오류 이름"}. 자세한 내용은 표준 오류로만 냅니다.
- 정한 시간이 지나거나 부모가 사라지면 스스로 끝납니다.
"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":      # -I 로 실행하면 저장소가 import 경로에 없으므로 이 파일의 위치로 찾아 넣습니다
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

import threading
import time
import traceback

import numpy as np

from core.trading import storage
from core.trading.config_schema import validate_config
from core.trading.lab.method_test import SymbolData, TestData, run_method_test
from core.trading.models import Bars, MarketDay

PROGRESS_SEC = 0.5              # 진행률은 초당 2번까지만 씁니다
NICE = 10


def _read_bars(folder: str, item: dict | None) -> Bars | None:
    if item is None:
        return None
    with np.load(os.path.join(folder, "bars", f"{int(item['n'])}.npz"), allow_pickle=False) as z:
        return Bars(*(z[key] for key in ("t", "o", "h", "l", "c", "v", "day")), source=item["source"])


def load_data(folder: str, raw: dict) -> TestData:
    """input.json 의 내용과 봉 파일 → 계산에 넣을 시세. 부모도 같은 함수로 읽어 봉 수를 확인합니다."""
    symbols = [SymbolData(item["symbol"], _read_bars(folder, item["daily"]), _read_bars(folder, item["bars"]))
               for item in raw["symbols"]]
    index = raw["index"]
    return TestData(raw["start"], raw["end"], tuple(MarketDay(*day) for day in raw["days"]), tuple(symbols),
                    None if index is None else SymbolData(index["symbol"], _read_bars(folder, index["daily"])),
                    tuple(raw["notes"]))


class _Progress:
    def __init__(self, folder: str):
        self.path = os.path.join(folder, "progress.json")
        self.at = 0.0

    def __call__(self, done: float) -> None:
        now = time.monotonic()
        if now - self.at < PROGRESS_SEC:
            return
        self.at = now
        try:
            storage.write_json(self.path, {"pct": round(done * 100)})
        except OSError:
            pass                # 부모가 읽는 중이면(Windows) 이번에는 건너뜁니다


def _watch(limit_sec: float) -> None:
    """시간이 지나거나 부모가 사라지면(서버가 꺼짐) 바로 끝냅니다."""
    parent, deadline = os.getppid(), time.monotonic() + limit_sec

    def work():
        while time.monotonic() < deadline and os.getppid() == parent:
            time.sleep(1.0)
        os._exit(3)

    threading.Thread(target=work, daemon=True).start()


def main(folder: str) -> int:
    try:
        raw = storage.read_json(os.path.join(folder, "input.json"))
        _watch(float(raw["limit_sec"]))
        if hasattr(os, "nice"):
            os.nice(NICE)
        cfg, errors = validate_config(raw["config"])
        if errors:
            raise ValueError("설정이 올바르지 않습니다: " + ", ".join(e.path for e in errors))
        out, code = {"ok": True, "result": run_method_test(cfg, raw["cash"], load_data(folder, raw), _Progress(folder))}, 0
    except Exception as e:
        traceback.print_exc()
        out, code = {"ok": False, "error": type(e).__name__}, 1
    storage.write_json(os.path.join(folder, "out.json"), out)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
