"""사건 기록과 알림 (설계 12.4장). 매매 판단에는 영향을 주지 않으며, 여기서 난 오류는 로그만 남기고 삼킵니다.

- 기록: data/trade_accounts/events.jsonl (2MB 를 넘으면 .1 로 돌림). 화면의 "최근 사건"이 읽습니다.
- 알림: discord.notify(key, message) 를 가진 객체(옛 DiscordNotifier). 줄에 넣기만 하고 바로 돌아옵니다. None 이면 기록만 합니다.
- 알림 문구에 계좌 번호와 잔고 전체를 넣지 않습니다. 계좌는 사용자가 붙인 이름으로 부릅니다.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque

from core.trading.fills import Fill
from core.trading.models import AccountConfig, money

logger = logging.getLogger("vwap_bot")

MAX_BYTES = 2 * 1024 * 1024
LEVELS = ("info", "warn", "critical")

_CODE_NAMES = {
    "ENTRY": "살 조건이 됨", "METHOD_EXIT": "기법의 팔 조건", "STOP_LOSS": "손절", "METHOD_STOP": "기법의 손절선",
    "TRAILING_STOP": "따라가는 손절", "TAKE_PROFIT": "익절", "MAX_HOLD": "오래 들고 있어서", "FLATTEN": "장 마감 전 정리",
    "DAILY_LOSS": "하루 손실 한도", "USER_SELL": "직접 팔기",
}


def signed_money(market: str, value: float) -> str:
    """손익 금액. 예: +$12.30, −273,650원, $0.00 (센트나 원으로 적었을 때 0이면 부호가 없습니다)"""
    value = round(value, 0 if market == "KR" else 2)
    return ("+" if value > 0 else "") + money(market, value or 0.0)


def signed_pct(value: float) -> str:
    """+1.20%, −0.54%, 0.00%"""
    value = round(value, 2)
    return ("+" if value > 0 else "−" if value < 0 else "") + f"{abs(value):.2f}%"


def called(symbol: str, name: str = "") -> str:
    """문장에서 종목을 부르는 말. 예: 예시전자(AAA). 이름을 모르면 코드만 적습니다."""
    return f"{name}({symbol})" if name and name != symbol else symbol


def _who(aid: str, name: str) -> str:
    """알림 머리말. 실제 계좌의 번호는 'real' 하나입니다."""
    return f"[{'실거래' if aid == 'real' else '가상'} · {name}]"


def fill_text(cfg: AccountConfig, fill: Fill, name: str = "") -> str:
    """체결 한 줄. 까닭 문장에는 계좌 금액이 들어갈 수 있어 짧은 이름만 씁니다. name 은 목록에서 뺀 종목의 이름입니다."""
    name = {item.symbol: item.name for item in cfg.symbols}.get(fill.symbol) or name
    verb = "샀습니다" if fill.side == "BUY" else "팔았습니다"
    why = _CODE_NAMES.get(fill.reason_code, fill.reason_code)
    return f"{called(fill.symbol, name)} {fill.qty:g}주를 {money(cfg.market, fill.price)}에 {verb}. 까닭: {why}"


class TradeEvents:
    def __init__(self, root: str, discord=None, now=time.time):
        self.path = os.path.join(root, "events.jsonl")
        self.discord = discord
        self._now = now
        self._lock = threading.Lock()
        self._later: deque = deque(maxlen=50)

    # ---------------------------------------------------------------- 기록
    def add(self, kind: str, text: str, account_id: str | None = None, level: str = "info", data: dict | None = None,
            ts: int | None = None) -> None:
        self._write([*self._drain(), self._row(kind, text, account_id, level, data, ts)])

    def flush(self) -> None:
        rows = self._drain()
        if rows:
            self._write(rows)

    def _row(self, kind, text, account_id, level, data, ts=None) -> dict:
        return {"ts": int(self._now()) if ts is None else int(ts), "account_id": account_id, "type": kind,
                "level": level if level in LEVELS else "info", "text": text, "data": data or {}}

    def _drain(self) -> list[dict]:
        rows = []
        while self._later:
            try:
                rows.append(self._later.popleft())
            except IndexError:              # 다른 스레드가 먼저 꺼냄
                break
        return rows

    def _write(self, rows: list[dict]) -> None:
        try:
            text = "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n" for row in rows)
            with self._lock:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                if os.path.exists(self.path) and os.path.getsize(self.path) >= MAX_BYTES:
                    os.replace(self.path, self.path + ".1")
                with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(text)
        except (OSError, ValueError, TypeError) as e:
            logger.warning(f"[주식 알림] 사건을 기록하지 못했습니다({type(e).__name__})")

    def read(self, limit: int = 50, account_id: str | None = None) -> list[dict]:
        """최신순. 깨진 줄은 건너뜁니다."""
        self.flush()
        out: list[dict] = []
        for path in (self.path, self.path + ".1"):
            with self._lock:
                try:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                except OSError:
                    continue
            for line in reversed(lines):
                if len(out) >= limit:
                    return out
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and (account_id is None or row.get("account_id") == account_id):
                    out.append(row)
        return out

    # ---------------------------------------------------------------- 알림
    def send(self, key: tuple, message: str) -> None:
        if self.discord is None:
            return
        try:
            self.discord.notify(key, message)
        except Exception as e:  # noqa: BLE001  알림 때문에 매매가 멈추지 않게
            logger.warning(f"[주식 알림] 알림을 넣지 못했습니다({type(e).__name__})")

    def toss_conflict(self, text: str) -> None:
        """토스 연결이 토큰 다툼을 알릴 때 부릅니다. 알림을 줄에 넣기만 하고 파일은 만지지 않습니다(다음 기록 때 함께 적음)."""
        self._later.append(self._row("TOKEN_CONFLICT", text, None, "critical", None))
        self.send(("toss", "TOKEN_CONFLICT"), f"[토스] {text}")

    # ---------------------------------------------------------------- 계좌에서 생긴 일
    def fill(self, cfg: AccountConfig, fill: Fill, name: str = "") -> None:
        text = fill_text(cfg, fill, name)
        self.add("FILL", text, cfg.id, data={"symbol": fill.symbol, "side": fill.side, "qty": fill.qty, "price": fill.price,
                                             "reason_code": fill.reason_code}, ts=fill.ts)
        if cfg.notify == "trades":
            self.send((cfg.id, fill.ref), f"{_who(cfg.id, cfg.name)} {text}")

    def auto_stop(self, aid: str, name: str, code: str, text: str, wanted: bool = True, saved: bool = True) -> None:
        if not saved:
            text += " 멈춘 것을 저장하지 못했습니다. 서버가 다시 켜지면 이 계좌도 켜질 수 있으니 화면에서 꺼 주세요."
        self.add("AUTO_STOP", text, aid, "critical", {"reason_code": code})
        if wanted:
            self.send((aid, "AUTO_STOP", code), f"{_who(aid, name)} 자동으로 멈췄습니다. {text}")

    def live(self, aid: str, name: str, code: str, text: str, symbol: str | None = None, level: str = "critical") -> None:
        """실거래에서 사용자가 알아야 하는 일. 알림 설정과 상관없이 보냅니다(info 는 기록만)."""
        self.add(code, text, aid, level, {"symbol": symbol} if symbol else None)
        if level != "info":
            self.send((aid, code, symbol), f"{_who(aid, name)} {text}")

    def day_summary(self, cfg: AccountConfig, date: str, pnl: float, pct: float, buys: int, sells: int, held: int) -> None:
        _, month, day = date.split("-")
        text = (f"{int(month)}/{int(day)} 하루 손익 {signed_money(cfg.market, pnl)}({signed_pct(pct)}). "
                f"산 횟수 {buys}번, 판 횟수 {sells}번, 가진 종목 {held}개")
        self.add("DAY_SUMMARY", text, cfg.id)
        if cfg.notify in ("summary", "trades"):
            self.send((cfg.id, "DAY_SUMMARY", date), f"{_who(cfg.id, cfg.name)} {text}")
