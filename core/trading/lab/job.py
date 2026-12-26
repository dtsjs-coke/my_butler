"""기법 시험 작업 관리: 시세 내려받기 → 자식 프로세스에서 계산 → 결과 확인 (설계 10.3장).

    jobs = JobManager()                         서버에 하나. 서버가 시작될 때 jobs.recover()
    job_id = jobs.start(설정, 시작 금액, 시작일, 마지막 날)     틀린 입력은 LabError, 이미 도는 것이 있으면 Busy
    jobs.status(job_id)                         {"job_id", "state", "pct", "message"} + 끝났으면 "result", "input"
    jobs.cancel(job_id)

- state: "downloading" | "running" | "done" | "failed" | "canceled". 작업 폴더는 data/trade_cache/jobs/<job_id>/ 이고 최근 5개만 둡니다.
- 자식에게는 환경변수를 허용 목록만 넘깁니다. 자식이 낸 결과는 크기와 모양을 확인한 뒤에만 넘깁니다.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from core.trading import engine, storage
from core.trading import market_time as mt
from core.trading.config_schema import validate_config
from core.trading.lab import worker
from core.trading.lab.method_test import (CURVE_POINTS, MAX_BARS, TRADE_ROWS, count_bars, index_symbol, uses_daily)
from core.trading.lab.metrics import Checker, LabError, check_bars, day_text, fail
from core.trading.market_data import DEFAULT_CACHE_DIR, HistoryError, get_market_data
from core.trading.models import BAR_SECONDS, AccountConfig, MarketDay, day_number
from core.trading.toss_client import DOWNLOAD

logger = logging.getLogger("vwap_bot")

WORKER = os.path.abspath(worker.__file__)
DEFAULT_FOLDER = os.path.join(DEFAULT_CACHE_DIR, "jobs")
JOB_RE = re.compile(r"j_[0-9a-f]{12}")
ACTIVE = ("downloading", "running")
KEEP_JOBS = 5
DOWNLOAD_SEC = 600
COMPUTE_SEC = 300
MAX_OUT_BYTES = 2 * 1024 * 1024
MAX_YEARS = 20
CASH = {"US": (100, 1_000_000), "KR": (100_000, 1_000_000_000)}
# 자식에게 넘기는 환경변수. 여기 없는 것(비밀값 포함)은 넘어가지 않습니다
ENV_KEYS = ("PATH", "HOME", "TMPDIR", "LANG", "LD_LIBRARY_PATH", "LD_PRELOAD", "SYSTEMROOT", "PYTHONUTF8")
_SESSION_SEC = {"US": 390 * 60, "KR": 380 * 60}         # 하루의 연속 거래 시간
_DOWNLOAD_PCT = 40                                      # 진행률에서 내려받기가 차지하는 몫
BROKEN_TEXT = "계산하다 문제가 생겼습니다"


class Busy(Exception):
    """이미 도는 작업이 있음. str(e) 는 사용자에게 보여 줄 문장."""

    def __init__(self, job_id: str):
        super().__init__("다른 기법 시험을 계산하는 중입니다. 끝나거나 취소한 뒤 다시 눌러 주세요.")
        self.job_id = job_id


class _Stop(Exception):
    """작업을 끝냄. state 는 "failed" 또는 "canceled"."""

    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state


@dataclass
class _Job:
    id: str
    folder: str
    cfg: AccountConfig
    input: dict                         # {config, cash, start, end}
    created_at: float
    state: str = "downloading"
    pct: int = 0
    message: str = "시세를 받는 중입니다."
    result: dict | None = None
    cancel: threading.Event = field(default_factory=threading.Event)


# ---------------------------------------------------------------- 크기 상한
def _bars_per_day(cfg: AccountConfig) -> int:
    return 1 if uses_daily(cfg) else math.ceil(_SESSION_SEC[cfg.market] / BAR_SECONDS[cfg.bar])


def _weekdays(start: str, end: str) -> int:
    first, count = day_number(start), day_number(end) - day_number(start) + 1
    return sum(1 for d in range(count % 7) if (first + d - 1) % 7 < 5) + count // 7 * 5


def _check_size(cfg: AccountConfig, bars: float, trading_days: int) -> None:
    """종목 수 × 봉 수가 상한을 넘으면 며칠로 줄이면 되는지 알립니다."""
    if bars <= MAX_BARS:
        return
    allowed = int(MAX_BARS / (bars / trading_days))
    days = allowed // 5 * 7 + allowed % 5               # 어떤 요일에 시작해도 거래일이 allowed 를 넘지 않는 달력 날수
    if days < 1:
        fail("start", "종목이 너무 많아 하루도 계산할 수 없습니다. 종목을 줄여 주세요.")
    fail("start", f"종목 {len(cfg.symbols)}개로 이 기간을 계산하기에는 양이 너무 많습니다. 시작일부터 마지막 날까지를 {days}일 이하로 "
                  "줄이거나, 종목을 줄이거나, 판단 봉을 길게 해 주세요.")


# ---------------------------------------------------------------- 자식의 결과 확인
def _plain(value: object, depth: int = 0) -> bool:
    """유한한 숫자, 길지 않은 글자, 얕은 묶음만."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= 2_000
    if depth >= 8:
        return False
    if isinstance(value, list):
        return all(_plain(item, depth + 1) for item in value)
    return isinstance(value, dict) and all(_plain(key) and _plain(item, depth + 1) for key, item in value.items())


def _numbers(row: object, *keys: str) -> bool:
    return isinstance(row, dict) and all(
        isinstance(row.get(key), (int, float)) and not isinstance(row.get(key), bool) for key in keys)


def _looks_right(result: object) -> bool:
    shapes = {"kind": str, "headline": str, "summary": dict, "curve": list, "by_method": dict, "by_symbol": dict,
              "trades": list, "trades_total": int, "skipped": list, "days_halted": int, "data": dict, "notes": list}
    return (_plain(result) and isinstance(result, dict) and set(result) == {*shapes, "halves"}
            and all(isinstance(result[key], kind) for key, kind in shapes.items())
            and (result["halves"] is None or isinstance(result["halves"], dict))
            and result["kind"] == "method"
            and _numbers(result["summary"], "start_cash", "final", "return_pct", "hold_return_pct", "max_drawdown_pct", "closes")
            and 0 < len(result["curve"]) <= CURVE_POINTS and all(_numbers(p, "t", "equity", "hold") for p in result["curve"])
            and len(result["trades"]) <= TRADE_ROWS
            and all(_numbers(t, "buy_ts", "buy_price", "qty", "pnl") for t in result["trades"])
            and all(_numbers(s, "count") for s in result["skipped"])
            and all(isinstance(note, str) for note in result["notes"]))


def _read_small(path: str, limit: int) -> object:
    """limit 바이트 이하의 JSON. 없거나 크거나 깨졌으면 None."""
    try:
        with open(path, "rb") as f:
            text = f.read(limit + 1)
        return json.loads(text) if len(text) <= limit else None
    except (OSError, ValueError, RecursionError):
        return None


def _read_result(folder: str) -> dict:
    """확인을 마친 결과. 쓸 수 없으면 _Stop."""
    out = _read_small(os.path.join(folder, "out.json"), MAX_OUT_BYTES)
    if isinstance(out, dict) and out.get("ok") is True and _looks_right(out.get("result")):
        return out["result"]
    name = out.get("error") if isinstance(out, dict) else None
    known = isinstance(name, str) and re.fullmatch(r"[A-Za-z_]{1,40}", name)
    raise _Stop("failed", f"{BROKEN_TEXT}({name if known else '결과를 읽을 수 없음'}).")


def child_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ENV_KEYS if key in os.environ}


# ---------------------------------------------------------------- 작업 관리
class JobManager:
    def __init__(self, data=None, folder: str = DEFAULT_FOLDER, now=time.time, download_sec: float = DOWNLOAD_SEC,
                 compute_sec: float = COMPUTE_SEC):
        self._data, self._folder, self._now = data, folder, now
        self._download_sec, self._compute_sec = download_sec, compute_sec
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}
        self._active: _Job | None = None

    # ---- 밖에서 부르는 것
    def start(self, cfg_raw: object, cash: object, start: object, end: object) -> str:
        cfg = self._check(cfg_raw, cash, start, end)
        with self._lock:
            if self._active is not None:
                raise Busy(self._active.id)
            self._prune()
            job_id = "j_" + secrets.token_hex(6)
            job = _Job(job_id, os.path.join(self._folder, job_id), cfg,
                       {"config": cfg.to_dict(), "cash": cash, "start": start, "end": end}, self._now())
            os.makedirs(os.path.join(job.folder, "bars"))
            self._write_state(job)
            self._jobs[job_id] = self._active = job
        threading.Thread(target=self._work, args=(job,), name="method-test", daemon=True).start()
        return job_id

    def status(self, job_id: object) -> dict | None:
        """모르는 번호면 None."""
        if not isinstance(job_id, str) or not JOB_RE.fullmatch(job_id):
            return None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                out = {"job_id": job.id, "state": job.state, "pct": job.pct, "message": job.message}
                return {**out, "result": job.result, "input": job.input} if job.state == "done" else out
        return self._stored(job_id)

    def cancel(self, job_id: object) -> bool:
        """멈추라고 알립니다. 이미 끝났거나 모르는 번호면 False. 멈추면 state 가 "canceled" 가 됩니다."""
        with self._lock:
            job = self._active
            if job is None or job.id != job_id:
                return False
            job.message = "멈추는 중입니다."
            job.cancel.set()
            return True

    def recover(self) -> int:
        """서버가 시작될 때: 끝나지 않은 채 남은 작업을 실패로 적습니다. 적은 개수를 돌려줍니다."""
        count = 0
        for job_id in self._ids():
            path = os.path.join(self._folder, job_id, "job.json")
            saved = _read_small(path, MAX_OUT_BYTES)
            with self._lock:
                if job_id in self._jobs or not isinstance(saved, dict) or saved.get("state") not in ACTIVE:
                    continue
            saved.update(state="failed", message="서버가 다시 켜져 계산이 멈췄습니다. 다시 눌러 주세요.")
            try:
                storage.write_json(path, saved)
            except OSError as e:
                logger.warning(f"[기법 시험] 작업 상태를 저장하지 못했습니다({type(e).__name__})")
            self._drop_bars(os.path.join(self._folder, job_id))
            count += 1
        return count

    # ---- 입력
    def _check(self, cfg_raw: object, cash: object, start: object, end: object) -> AccountConfig:
        cfg, errors = validate_config(cfg_raw)
        check = Checker()
        check.errors += errors
        if cfg is not None:
            low, high = CASH[cfg.market]
            check.number(cash, "cash", "시작 금액", low, high)
        first, last = check.day(start, "start", "시작일"), check.day(end, "end", "마지막 날")
        if cfg is not None and first and last:
            yesterday = mt.shift(mt.local_date(cfg.market, self._now()), -1)
            if last < first:
                check.add("end", "마지막 날이 시작일보다 앞에 있습니다.")
            elif end > yesterday:
                check.add("end", f"마지막 날은 이미 끝난 날({yesterday})까지만 고를 수 있습니다.")
            elif (last - first).days > MAX_YEARS * 366:
                check.add("start", f"기간은 {MAX_YEARS}년까지만 계산합니다. 시작일을 늦춰 주세요.")
        check.done()
        days = _weekdays(start, end)
        if days == 0:
            fail("start", "주말만 골랐습니다. 거래일이 들어가게 골라 주세요.")
        _check_size(cfg, days * _bars_per_day(cfg) * len(cfg.symbols), days)      # 내려받기 전의 어림
        return cfg

    # ---- 작업 스레드
    def _work(self, job: _Job) -> None:
        result = None
        try:
            self._download(job)
            with self._lock:
                job.state, job.pct, job.message = "running", _DOWNLOAD_PCT, "계산하는 중입니다."
            self._write_state(job)
            self._compute(job)
            result = _read_result(job.folder)
            state, message = "done", "계산이 끝났습니다."
        except _Stop as e:
            state, message = e.state, str(e)
        except (HistoryError, LabError) as e:
            state, message = "failed", str(e)
        except Exception as e:
            logger.exception(f"[기법 시험] {job.id} 실패")
            state, message = "failed", f"{BROKEN_TEXT}({type(e).__name__})."
        self._drop_bars(job.folder)
        with self._lock:                                # 끝난 상태와 '다음 작업을 받을 수 있음'을 함께 바꿉니다
            job.state, job.message, job.result = state, message, result
            job.pct = 100 if state == "done" else job.pct
            self._active = None
            self._write_state(job)                      # 화면이 '끝남'을 본 뒤에 서버가 다시 켜져도 남아 있게, 보여 주기 전에 적습니다

    def _write_state(self, job: _Job) -> None:
        try:
            storage.write_json(os.path.join(job.folder, "job.json"), {
                "job_id": job.id, "state": job.state, "pct": job.pct, "message": job.message,
                "created_at": job.created_at, "input": job.input})
        except OSError as e:
            logger.warning(f"[기법 시험] 작업 상태를 저장하지 못했습니다({type(e).__name__})")

    # ---- 1. 시세 받기
    def _download(self, job: _Job) -> None:
        """시세를 작업 폴더에 모으고 input.json 을 씁니다. 하나라도 받지 못하면 시작하지 않습니다."""
        cfg, start, end = job.cfg, job.input["start"], job.input["end"]
        market = self._data or get_market_data()
        ready_bars, ready_days = engine.needed_bars(cfg)
        # 휴장일이 끼어도 준비 봉이 모자라지 않게 달력으로 넉넉히 잡습니다. 남는 봉은 계산할 때 버립니다
        daily_start = mt.shift(start, -(ready_days * 7 // 5 + 30))
        bars_start = mt.shift(start, -(math.ceil(ready_bars / _bars_per_day(cfg)) * 7 // 5 + 7))
        daily_mode, watched = uses_daily(cfg), index_symbol(cfg)

        wanted = [(item.symbol, "1d", daily_start) for item in cfg.symbols]
        if not daily_mode:
            wanted += [(item.symbol, cfg.bar, bars_start) for item in cfg.symbols]
        if watched is not None:
            wanted.append((watched, "1d", daily_start))
        deadline = time.monotonic() + self._download_sec
        entries, notes = [], []

        for n, (symbol, bar, since) in enumerate(wanted):
            def progress(done: float, n=n) -> None:
                if job.cancel.is_set():
                    raise _Stop("canceled", "취소했습니다.")
                if time.monotonic() > deadline:
                    raise _Stop("failed", f"시세를 받는 데 {self._download_sec / 60:.0f}분이 넘게 걸려 멈췄습니다. "
                                          "기간이나 종목을 줄여 주세요.")
                with self._lock:
                    job.pct = max(job.pct, int((n + min(max(done, 0.0), 1.0)) / len(wanted) * _DOWNLOAD_PCT))

            progress(0.0)
            try:
                ref = self._copy_history(market, cfg.market, symbol, bar, since, end, progress,
                                         os.path.join(job.folder, "bars", f"{n}.npz"))
            except HistoryError as e:
                if n == len(wanted) - 1 and watched is not None:
                    raise _Stop("failed", f"{e} 시장 방향 거르개가 보는 상품입니다.") from None
                raise
            entries.append({"n": n, "source": ref.source})
            notes += [(symbol, bar, note) for note in ref.notes]

        count = len(cfg.symbols)
        raw = {
            "config": job.input["config"], "cash": job.input["cash"], "start": start, "end": end,
            "limit_sec": self._compute_sec + 5, "days": [], "notes": _merge_notes(notes),
            "symbols": [{"symbol": item.symbol, "daily": entries[k], "bars": None if daily_mode else entries[count + k]}
                        for k, item in enumerate(cfg.symbols)],
            "index": None if watched is None else {"symbol": watched, "daily": entries[-1]}}

        # 받은 자료를 자식과 같은 방법으로 읽어 확인합니다
        data = worker.load_data(job.folder, raw)
        for item in data.symbols:
            check_bars(item.daily, "symbols", item.symbol)
            if item.bars is not None:
                check_bars(item.bars, "symbols", item.symbol)
        counts = count_bars(cfg, data)
        empty = [symbol for symbol, number in counts.items() if not number]
        if empty:
            fail("symbols", f"{', '.join(empty)}: 그 기간의 시세가 없습니다. 종목이나 기간을 바꿔 주세요.")
        days = self._trading_days(market, cfg.market, daily_mode, data)
        if not days:
            fail("start", "그 기간에 거래일이 없습니다. 기간을 바꿔 주세요.")
        _check_size(cfg, sum(counts.values()), len(days))
        raw["days"] = [[d.market, d.date, d.open_ts, d.close_ts, d.trade_end_ts, d.source] for d in days]
        progress(1.0)
        storage.write_json(os.path.join(job.folder, "input.json"), raw)

    @staticmethod
    def _copy_history(market, name: str, symbol: str, bar: str, start: str, end: str, progress, target: str):
        """받은 파일은 저장 공간 상한 때문에 언제든 지워질 수 있어 바로 작업 폴더로 복사합니다."""
        for last_try in (False, True):
            ref = market.history(name, symbol, bar, start, end, progress)
            try:
                shutil.copyfile(ref.path, target)
                return ref
            except FileNotFoundError:
                if last_try:
                    raise HistoryError(symbol, "받은 시세 파일을 읽지 못했습니다. 잠시 뒤 다시 해 주세요.") from None

    @staticmethod
    def _trading_days(market, name: str, daily_mode: bool, data) -> list[MarketDay]:
        """시험 기간 가운데 어느 종목이든 봉이 있는 날."""
        first, last = day_number(data.start), day_number(data.end)
        numbers = sorted({int(n) for item in data.symbols for n in (item.daily if daily_mode else item.bars).day
                          if first <= n <= last})
        out, ask = [], not daily_mode               # 일봉은 장 시작 시각만 쓰므로 묻지 않습니다
        for number in numbers:
            date = day_text(number)
            day = market.market_day(name, date, DOWNLOAD, fetch=ask) or mt.rule_day(name, date)
            if day is not None:
                ask = ask and day.source != "rule"  # 한 번 받지 못하면 더 묻지 않습니다
                out.append(day)
        return out

    # ---- 2. 자식 프로세스
    def _compute(self, job: _Job) -> None:
        errors = os.path.join(job.folder, "stderr.txt")
        flags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with open(errors, "wb") as err:
            child = subprocess.Popen([sys.executable, "-I", "-X", "utf8", WORKER, job.folder], shell=False, cwd=job.folder,
                                     env=child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                     creationflags=flags)
        deadline = time.monotonic() + self._compute_sec
        try:
            while True:
                try:
                    child.wait(0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if job.cancel.is_set():
                    raise _Stop("canceled", "취소했습니다.")
                if time.monotonic() > deadline:
                    raise _Stop("failed", f"계산이 {self._compute_sec:.0f}초 안에 끝나지 않아 멈췄습니다. "
                                          "기간이나 종목을 줄여 주세요.")
                seen = _read_small(os.path.join(job.folder, "progress.json"), 1_000)
                if _numbers(seen, "pct"):
                    with self._lock:
                        part = min(max(seen["pct"], 0), 100) / 100
                        job.pct = max(job.pct, int(_DOWNLOAD_PCT + part * (99 - _DOWNLOAD_PCT)))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(10)
        if child.returncode != 0:
            with open(errors, encoding="utf-8", errors="replace") as f:
                logger.warning(f"[기법 시험] {job.id} 자식 종료 코드 {child.returncode}: {f.read(2_000)}")
            if not os.path.exists(os.path.join(job.folder, "out.json")):
                raise _Stop("failed", f"{BROKEN_TEXT}(종료 코드 {child.returncode}).")

    # ---- 작업 폴더
    def _ids(self) -> list[str]:
        try:
            return [name for name in os.listdir(self._folder) if JOB_RE.fullmatch(name)]
        except FileNotFoundError:
            return []

    def _stored(self, job_id: str) -> dict | None:
        """서버가 다시 켜지기 전에 끝난 작업."""
        folder = os.path.join(self._folder, job_id)
        saved = _read_small(os.path.join(folder, "job.json"), MAX_OUT_BYTES)
        if not isinstance(saved, dict) or saved.get("job_id") != job_id:
            return None
        out = {key: saved.get(key) for key in ("job_id", "state", "pct", "message")}
        if out["state"] == "done":
            try:
                out.update(result=_read_result(folder), input=saved.get("input"))
            except _Stop as e:
                out.update(state=e.state, message=str(e))
        return out

    def _prune(self) -> None:
        """새 작업의 자리를 하나 남기고 오래된 작업 폴더를 지웁니다."""
        def created(job_id: str) -> float:
            saved = _read_small(os.path.join(self._folder, job_id, "job.json"), MAX_OUT_BYTES)
            return saved["created_at"] if _numbers(saved, "created_at") else 0.0

        for job_id in sorted(self._ids(), key=created, reverse=True)[KEEP_JOBS - 1:]:
            shutil.rmtree(os.path.join(self._folder, job_id), ignore_errors=True)
            self._jobs.pop(job_id, None)

    @staticmethod
    def _drop_bars(folder: str) -> None:
        shutil.rmtree(os.path.join(folder, "bars"), ignore_errors=True)


def _merge_notes(rows: list[tuple[str, str, str]]) -> list[str]:
    """[(종목, 봉, 안내)] → 같은 안내는 한 줄로 모으고 어느 종목인지 붙입니다."""
    same: dict[tuple[bool, str], list[str]] = {}
    for symbol, bar, note in rows:
        symbols = same.setdefault((bar == "1d", note), [])
        if symbol not in symbols:
            symbols.append(symbol)
    return [f"{'일봉' if daily else '판단 봉'} {note}" + ("" if note.startswith(symbols[0]) else f" ({', '.join(symbols)})")
            for (daily, note), symbols in same.items()]


_manager: JobManager | None = None
_manager_lock = threading.Lock()


def get_job_manager() -> JobManager:
    """프로세스에 하나."""
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = JobManager()
        return _manager
