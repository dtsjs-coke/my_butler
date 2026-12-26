"""실제 계좌의 저장소(RealStore)와 주문 한 건의 처음부터 끝까지(OrderDesk). 설계 9.2·12.5장, ADR-0024. 매매 조건은 여기에 없습니다.

주문 한 건
  orders.jsonl 에 intent + fsync → POST → ack(토스 주문 번호) → 체결을 장부에 → done
                                    ├ 거부가 확실함        → done
                                    └ 처리됐는지 모름      → 같은 번호·같은 본문으로만 다시 물음(처음 뒤 9분까지)
                                                             → 그래도 모르면 주문 목록에서 찾음 → 없음이 두 번 확인되면 done
                                                                                              → 비슷한 주문이 있으면 ask(사용자에게 물음)
규칙
- 적지 못한 주문은 보내지 않습니다. 보낸 뒤의 기록(ack 등)을 적지 못하면 모아 두고, 다 적기 전에는 새 주문을 내지 않습니다.
- 한 번이라도 답을 모르는 전송이 있었던 주문(doubt)은 뒤에 온 거부를 믿지 않고 목록에서 확인합니다.
- 돈과 주식은 장부가 정본입니다. 주문마다 이미 적은 수량도 장부의 ref("<토스 주문 번호>:<누적 체결>")에서 셉니다.
- 우리가 낸 주문 번호로만 취소합니다. 모르는 주문은 사용자의 주문으로 봅니다.
- 끝났는지는 상태 이름만으로 정하지 않습니다. 미체결 목록에 없고 끝난 주문 목록에 있으면 끝난 것입니다(_gone).
- 네트워크를 부르는 동안 계좌 락을 잡지 않습니다. 로그와 문장에 토스 주문 번호, 계좌 번호, 응답 본문을 넣지 않습니다.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import secrets
from dataclasses import dataclass, field, fields, replace

from core.trading import ledger, storage
from core.trading import market_time as mt
from core.trading.accounts import AccountError, AccountMeta, AccountStore, Book, RunState, _Account, follow_ledger
from core.trading.config_schema import MAX_ORDER_AMOUNT, default_config, validate_config
from core.trading.fills import Fill
from core.trading.ledger import LedgerError, LedgerState
from core.trading.models import STOP_CODES, AccountConfig, AccountState, Cost, PendingOrder
from core.trading.toss_client import LIVE, ORDER

logger = logging.getLogger("vwap_bot")

AID = "real"
RESEND_SEC = 540            # 토스는 같은 번호를 10분 기억합니다. 여유를 두고 9분까지만 다시 묻습니다
MATCH_SEC = 65              # 주문 목록에서 찾을 때 봐 주는 시각 차이
SEARCH_GAP_SEC = 60         # "없음"을 두 번 확인하는 간격
CANCEL_WAIT_SEC = 10        # 한 바퀴에서 취소가 끝나기를 기다리는 시간의 합
CANCEL_AGAIN_SEC = 10
MISSING_SEC = 120           # 우리 주문을 토스가 이만큼 모른다고 하면 알림
GONE_SEC = 15               # 미체결 목록에서 이만큼 보이지 않으면 끝난 주문 목록에서 찾습니다
# 지정가로 한 번에 파는 금액의 상한. 토스는 1억 원부터 확인 값을 요구하는데 봇은 그 값을 보내지 않으므로, 더 크면 나눠 팝니다
MAX_SELL_AMOUNT = {"US": 50_000, "KR": 90_000_000}
MAX_PAGES = 20
FINAL = frozenset({"FILLED", "CANCELED", "REJECTED", "REPLACED"})        # 모르는 상태는 끝나지 않은 것으로 봅니다
_SIDE_RECORDS = frozenset({"CANCEL_REJECTED", "REPLACE_REJECTED"})       # 취소·정정 요청이 거부된 기록. 주문이 아님
_ALREADY = frozenset({"already-filled", "already-canceled", "already-modified", "already-rejected", "already-processing",
                      "order-hours-closed"})            # 장이 끝난 주문은 토스가 알아서 끝냅니다

DRAFT = "아직 채우지 않은 칸이 있습니다. 종목, 봇에게 맡길 총액, 1회 최대 금액을 정해 주세요."


def toss_name(market: str, symbol: str) -> str:
    """토스의 종목 표기(BRK-B → BRK.B)."""
    return symbol.replace("-", ".") if market == "US" else symbol


def number(value: object) -> float | None:
    """토스가 글자로 주는 숫자. 비었거나 읽을 수 없으면 None(0 으로 보지 않습니다)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def sell_piece(market: str, kind: str, qty: float, price: float | None) -> int:
    """한 번에 팔 수량. 시장가는 토스가 어떤 가격으로 금액을 셀지 알 수 없어 더 낮은 상한을 씁니다."""
    top = MAX_ORDER_AMOUNT[market] if kind == "market" else MAX_SELL_AMOUNT[market]
    return math.floor((min(qty, max(1.0, top / price)) if price else qty) + 1e-9)


def _execution(row: dict) -> dict:
    return row["execution"] if isinstance(row.get("execution"), dict) else {}


def count_text(qty: float) -> str:
    return str(int(round(qty)))


def price_text(market: str, price: float) -> str:
    return str(int(round(price))) if market == "KR" else f"{price:.2f}" if price >= 1 else f"{price:.4f}"


# ---------------------------------------------------------------- 토스 계좌 조회. 모르면 None 입니다
class BoundClient:
    """같은 계좌인 것을 확인한 키로만 보내는 통로. 바퀴를 도는 사이에 토스 키가 바뀌어도 새 계좌를 읽거나 그 계좌로 주문하지 않습니다."""

    def __init__(self, client):
        self.client = client
        self.keys: str | None = None        # 확인한 키의 표시(TossClient.mark). None 이면 가리지 않음

    def request(self, method, path, **kwargs):
        return self.client.request(method, path, only=self.keys, **kwargs)


def _get(client, path: str, group: str, params: dict | None = None):
    result = client.request("GET", path, group=group, priority=LIVE, params=params, account=True)
    return result.data if result.outcome == "ok" else None


def read_holdings(client) -> dict[str, float] | None:
    """{토스 종목 이름: 수량}. 하나라도 읽을 수 없으면 전체를 모르는 것으로 봅니다."""
    data = _get(client, "/api/v1/holdings", "ASSET")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out: dict[str, float] = {}
    for item in items:
        symbol = item.get("symbol") if isinstance(item, dict) else None
        qty = number(item.get("quantity")) if isinstance(item, dict) else None
        if not isinstance(symbol, str) or qty is None or qty < 0:
            return None
        out[symbol] = out.get(symbol, 0.0) + qty
    return out


def read_account_no(client) -> str | None:
    """지금 고른 토스 계좌의 번호. 같은 계좌인지 견주는 데만 씁니다. 저장하거나 로그·문장에 넣지 않습니다."""
    result = client.request("GET", "/api/v1/accounts", group="ACCOUNT", priority=LIVE)
    rows = result.data if result.outcome == "ok" and isinstance(result.data, list) else ()
    row = next((r for r in rows if isinstance(r, dict) and client.is_account(r.get("accountSeq"))), {})
    return str(row["accountNo"]) if row.get("accountNo") else None


def read_buying_power(client, market: str) -> float | None:
    data = _get(client, "/api/v1/buying-power", "ORDER_INFO", {"currency": "KRW" if market == "KR" else "USD"})
    return number(data.get("cashBuyingPower")) if isinstance(data, dict) else None


def read_sellable(client, name: str) -> float | None:
    data = _get(client, "/api/v1/sellable-quantity", "ORDER_INFO", {"symbol": name})
    return number(data.get("sellableQuantity")) if isinstance(data, dict) else None


def read_orders(client, status: str, symbol: str | None = None, since: str | None = None) -> list[dict] | None:
    """주문 목록 전부. 한 쪽이라도 못 읽으면 None."""
    rows, cursor = [], None
    for _page in range(MAX_PAGES):
        params = {"status": status}
        if symbol:
            params["symbol"] = symbol
        if status == "CLOSED":
            params["limit"] = 100
            if since:
                params["from"] = since
            if cursor:
                params["cursor"] = cursor
        data = _get(client, "/api/v1/orders", "ORDER_HISTORY", params)
        orders = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(orders, list) or not all(isinstance(o, dict) and isinstance(o.get("orderId"), str) for o in orders):
            return None
        rows += orders
        if not data.get("hasNext"):
            return rows
        cursor = data.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            return None
    return None


# ---------------------------------------------------------------- 저장소
MINE, OTHER, LOST, WAIT = "MINE", "OTHER", "LOST", "WAIT"       # RealStore.owner 의 답


@dataclass
class Booked:
    """주문 하나에서 장부에 이미 적은 것."""
    qty: float = 0.0
    amount: float = 0.0
    fee: float = 0.0
    tax: float = 0.0


class RealStore(AccountStore):
    """실제 계좌(하나). 저장 규칙은 AccountStore 와 같고, 장부는 디스크에 써질 때까지 기다립니다.

    - 총액·1회 최대 금액·종목이 비어 있는 설정은 초안으로 저장할 수 있지만, 켤 수는 없습니다(get_config 가 INVALID).
    - 봇의 돈은 장부로 셉니다. 처음 켤 때 총액으로 장부를 열고, 총액을 바꾸면 차이만큼 넣거나 뺍니다(sync_budget).
    """
    ID, KIND = re.compile(AID), "real"
    LOCKED = ("실제 계좌의 파일이 깨져 읽을 수 없습니다. 더 망가지지 않게 잠가 두었습니다. 봇이 산 종목의 손절도 하지 못하니 "
              "토스 앱에서 직접 확인하고, 백업에서 되돌려 주세요.")
    NAMELESS = "실거래"
    TAG = "[실거래]"
    SYNC = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.booked: dict[str, Booked] = {}
        self._asked_owner: dict | None = None       # 마지막으로 토스에 물어 만든 표시

    def exists(self) -> bool:
        return AID in self._accounts()

    # ---- 어느 토스 계좌의 기록인지
    def owner(self, client, sent_with: str = "") -> tuple[str, dict | None]:
        """(이 기록이 지금 연결된 토스 계좌의 것인지, claim 으로 새로 적을 표시).

        MINE 맞음 · OTHER 다른 계좌의 것 · LOST 견줄 것이 없어 모름(처음 켤 때도 같음) · WAIT 토스에 확인하지 못함.
        OTHER 와 LOST 면 봇의 기록이 비어 있고 사용자가 점검한 뒤 켤 때만 지금 계좌의 것으로 새로 적습니다.
        적어 둔 것과 키가 같으면 토스에 묻지 않습니다. 적어 둔 표시가 없거나 깨졌으면 마지막 주문을 보낸 키(sent_with)와 견줍니다.
        계좌 번호는 적지 않고, 견줄 수만 있는 표시(PBKDF2)로 바꿔 둡니다.
        """
        keys = client.mark
        if not keys:
            return WAIT, None
        saved = self._saved_owner()
        if saved.get("keys") == keys:
            return MINE, None
        mine = self._asked_owner
        if mine is None or mine["keys"] != keys or mine["salt"] != saved.get("salt", mine["salt"]):
            account = read_account_no(client)
            if account is None or client.mark != keys:
                return WAIT, None
            salt = saved.get("salt") or secrets.token_hex(16)
            mine = self._asked_owner = {"keys": keys, "salt": salt, "account": hashlib.pbkdf2_hmac(
                "sha256", account.encode("utf-8"), salt.encode("ascii", "replace"), 200_000).hex()}
        if not saved:
            return MINE if sent_with and sent_with == keys[:16] else LOST, mine
        return MINE if mine["account"] == saved["account"] else OTHER, mine

    def _saved_owner(self) -> dict:
        """적어 둔 표시. 없거나 깨졌으면 빈 dict."""
        try:
            saved = storage.read_json(self._path(AID, "owner.json")) or {}
        except storage.CorruptFileError:
            return {}
        return saved if all(isinstance(saved.get(k), str) for k in ("keys", "salt", "account")) else {}

    def used(self, mark: str, sent_with: str) -> bool:
        """봇이 매매하던 키와 계좌 순번의 표시(TossCredentials.mark)인지."""
        return mark == self._saved_owner().get("keys") or bool(sent_with) and mark[:16] == sent_with

    def claim(self, owner: dict) -> None:
        """이 기록이 어느 토스 계좌의 것인지 적습니다(owner 가 준 표시). 적지 못하면 예외."""
        storage.write_json(self._path(AID, "owner.json"), owner)

    def _size(self, name: str) -> int:
        try:
            return os.path.getsize(self._path(AID, name))
        except FileNotFoundError:
            return 0

    # ---- 없는 기능
    def _never(self, *_args, **_kwargs):
        raise AccountError("INVALID", "실제 계좌에서는 할 수 없는 일입니다. 봇에게 맡길 총액은 설정에서 바꿔 주세요.")

    copy = archive = delete = reset = deposit = withdraw = _never

    # ---- 설정
    def create(self, market: str, config: dict | None = None) -> AccountMeta:       # noqa: 가상과 달리 금액을 받지 않습니다
        """꺼진 상태, 기법도 모두 꺼진 상태로 만듭니다. 한 번도 켜지 않은 계좌가 있으면 새것으로 바꿉니다."""
        with self.admin_lock:
            if market not in ("US", "KR"):
                raise AccountError("INVALID", "시장은 미국(US) 또는 국내(KR)만 고를 수 있습니다.")
            if self.exists() and (self._size("ledger.jsonl") or self._size("orders.jsonl") or self.run_state(AID).running):
                raise AccountError("INVALID", "실제 계좌는 하나만 둘 수 있습니다. 이미 만든 계좌의 설정을 바꿔 주세요.")
            raw = {**default_config("real", market), **(config or {})}
            raw["methods"] = {k: {**v, "on": False} for k, v in raw["methods"].items()}
            raw["real_limits"] = {**raw["real_limits"], "budget_total": 0, "max_order_amount": 0}
            old = self.raw_config(AID).get("rev") if self.exists() else None
            raw.update(id=AID, kind="real", market=market, name=raw.get("name") or "실거래", created_at=int(self._now()),
                       archived=False, rev=old + 1 if isinstance(old, int) else 1)
            acc = _Account()
            acc.run = RunState()
            try:
                storage.write_json(self._path(AID, "run.json"), acc.run.to_dict())
                self._write_config(AID, acc, raw)
            except OSError as e:
                logger.error(f"{self.TAG} 새 계좌를 저장하지 못했습니다({type(e).__name__})")
                raise AccountError("SAVE_FAILED", "계좌를 저장하지 못했습니다. 저장 공간을 확인한 뒤 다시 해 주세요.") from None
            with self._table_lock:
                self._table = {**self._table, AID: acc}
            return self.meta(AID)

    @staticmethod
    def _blanks(raw: dict) -> dict:
        """초안에서 비워 둘 수 있는 칸 중 지금 비어 있는 것."""
        limits = raw.get("real_limits")
        out = {key: 0 for key in ("budget_total", "max_order_amount")
               if isinstance(limits, dict) and (limits.get(key, 1) is None or limits.get(key) == 0)}
        return {**out, **({"symbols": []} if raw.get("symbols") == [] else {})}

    def _load_config(self, aid: str):
        acc = super()._load_config(aid)
        if acc.cfg is None and acc.error.code == "INVALID" and self._blanks(acc.raw) and not self._size("ledger.jsonl"):
            acc.error = AccountError("INVALID", DRAFT, acc.error.fields)
        return acc

    def check(self, raw: dict) -> tuple[AccountConfig | None, bool, list]:
        """저장하지 않고 검사만 합니다: (설정, 초안인지, 틀린 칸).
        초안은 총액·1회 금액·종목 가운데 빈 것이 있는 설정입니다. 그 칸 말고는 모두 맞아야 하고, 한 번이라도 켠 계좌에는 둘 수 없습니다."""
        blanks = self._blanks(raw)
        if not blanks or not isinstance(raw.get("real_limits"), dict):
            cfg, errors = validate_config(raw)
            return cfg, False, errors
        filled = {**raw, "real_limits": {**raw["real_limits"], **{key: 1 for key in blanks if key != "symbols"}}}
        if "symbols" in blanks:
            filled["symbols"] = [{"symbol": "000000" if raw.get("market") == "KR" else "AAA", "name": ""}]
        cfg, errors = validate_config(filled)
        if not errors and self._size("ledger.jsonl"):
            errors = self._missing(raw, blanks)
        return cfg, True, errors

    @staticmethod
    def _missing(raw: dict, blanks: dict) -> list:
        """켜기 전에 채워야 하는 칸."""
        return validate_config({**raw, "real_limits": {**raw["real_limits"], **{k: 0 for k in blanks if k != "symbols"}}})[1]

    def _write_config(self, aid: str, acc, raw: dict) -> AccountConfig:
        cfg, draft, errors = self.check(raw)
        if errors:
            raise AccountError("INVALID", "설정을 확인해 주세요.", errors)
        if not draft:
            return super()._write_config(aid, acc, raw)
        blanks, clean = self._blanks(raw), cfg.to_dict()
        clean["real_limits"].update({key: 0 for key in blanks if key != "symbols"})
        if "symbols" in blanks:
            clean["symbols"] = []
        storage.write_json(self._path(aid, "account.json"), clean)
        acc.raw, acc.cfg, acc.error = clean, None, AccountError("INVALID", DRAFT, self._missing(raw, blanks))
        return cfg

    # ---- 장부
    @staticmethod
    def follow(state: AccountState, book: LedgerState) -> AccountState:
        """장부의 수량·가격을 따르되, 같은 보유의 최고가·들고 있던 날은 나눠 체결돼도 이어 갑니다."""
        new = follow_ledger(state, book)
        for symbol, pos in new.positions.items():
            old = state.positions.get(symbol)
            if old is not None and old.entry_ts == pos.entry_ts and old.method_id == pos.method_id:
                new.positions[symbol] = replace(old, qty=pos.qty, entry_price=pos.entry_price, cost_buy=pos.cost_buy,
                                                method_stop=pos.method_stop)
        return new

    def _loaded(self, aid: str, events: list[dict]) -> None:
        self.booked = {}
        for e in events:
            if e["type"] in ("buy", "sell"):
                self._count(e)

    def _count(self, e: dict) -> None:
        done = self.booked.setdefault(e["ref"].rsplit(":", 1)[0], Booked())
        done.qty += e["qty"]
        done.amount += e["qty"] * e["price"]
        done.fee += e.get("fee", 0.0)
        done.tax += e.get("tax", 0.0)

    def _load_book(self, aid: str, acc) -> Book:
        if not self._size("ledger.jsonl"):
            if self._size("orders.jsonl"):
                raise LedgerError("주문 기록은 있는데 장부가 비어 있습니다.")
            self.booked = {}
            return Book(LedgerState(), AccountState(0.0))
        book = super()._load_book(aid, acc)
        if book.missed:
            book.state, book.missed = self.follow(book.state, book.ledger), []
        state = book.state                          # 상태 파일이 장부보다 뒤처졌어도 오늘 한 일을 기억합니다
        for symbol, last in state.last_exit.items():
            if last.day == state.day:
                state.entered_today.add((symbol, last.method_id))
                if last.reason_code in STOP_CODES:
                    state.stopped_today.add(symbol)
        state.entered_today |= {(s, p.method_id) for s, p in state.positions.items() if p.entry_day == state.day}
        return book

    def record(self, aid: str, event: dict) -> dict | None:
        try:
            line = super().record(aid, event)
        except storage.CorruptFileError:            # 지난번에 쓰다 만 줄. 정리하고 다음 바퀴에 다시 적습니다
            storage.read_jsonl(self._path(aid, "ledger.jsonl"))
            raise OSError("장부의 마지막 줄을 정리함") from None
        if line is not None and line["type"] in ("buy", "sell"):
            self._count(line)
        return line

    def sync_budget(self, target: float, reserved: float) -> None:
        """장부에 넣은 돈을 설정의 총액과 맞춥니다. 줄일 때는 쓰지 않는 현금만큼만 빼고, 나머지는 돈이 생기는 대로 뺍니다."""
        with self.lock(AID):
            book = self.book(AID)
            if not book.ledger.opened:
                self.record(AID, {"ts": int(self._now()), "type": "open", "cash": round(float(target), 6)})
                book.state = self.follow(book.state, book.ledger)
                self.save_state(AID)
                return
            gap = round(float(target) - book.ledger.invested, 6)
            if gap > 0.005:
                self._transfer(AID, "deposit", gap)
            elif gap < -0.005:
                amount = math.floor(min(-gap, book.state.cash - reserved) * 100) / 100
                if amount > 0:
                    self._transfer(AID, "withdraw", amount)

    def book_fill(self, order: "LiveOrder", filled: float, amount: float, fee: float, tax: float, ts: int) -> Fill | None:
        """누적 체결이 늘어난 만큼만 장부에 적습니다. 이미 적은 만큼이면 None."""
        with self.lock(AID):
            book, done = self.book(AID), self.booked.get(order.order_id) or Booked()
            more = filled - done.qty
            if more <= 1e-9:
                return None
            price = (amount - done.amount) / more
            price = round(price if price > 0 else amount / filled, 6)
            fee, tax = (round(max(total - old, 0.0), 6) for total, old in ((fee, done.fee), (tax, done.tax)))
            if order.side == "BUY":
                short = more * price + fee - book.ledger.cash
                if short > 0:                       # 수수료가 어림보다 큰 때 등. 실제로 나간 돈이므로 넣은 것으로 적고 나중에 도로 뺍니다
                    self._transfer(AID, "deposit", math.ceil(short * 100) / 100)
            fill = Fill(ts, order.symbol, order.side, more, price, fee, tax, order.method_id, order.reason_code, order.reason,
                        f"{order.order_id}:{filled:g}", order.id, order.method_stop)
            if self.record(AID, ledger.fill_event(fill, order.day)) is None:
                raise LedgerError("같은 체결이 이미 적혀 있습니다.")
            state = self.follow(book.state, book.ledger)
            if state.day == order.day:
                if order.side == "BUY":
                    state.entered_today.add((order.symbol, order.method_id))
                elif order.reason_code in STOP_CODES:
                    state.stopped_today.add(order.symbol)
            book.state = state
            return fill


# ---------------------------------------------------------------- 주문
@dataclass
class LiveOrder:
    # orders.jsonl 의 intent 에 적는 것
    id: str                         # clientOrderId
    symbol: str                     # 설정의 표기
    side: str
    kind: str                       # "limit" | "market"
    qty: float
    price: float | None
    ts: int                         # 처음 보낸 시각
    day: str
    method_id: str
    reason_code: str
    reason: str
    budget: float = 0.0             # 매수에 잡아 둔 돈(수수료 포함)
    method_stop: float | None = None
    stop_pct: float | None = None
    plan_kind: str = "limit"        # 판단 엔진이 부르는 이름("limit" | "breakout" | "market")
    trigger_base: str = "price"
    trigger: float = 0.0
    cap_pct: float = 0.0
    decided_ts: int = 0
    body: dict = field(default_factory=dict)
    keys: str = ""                  # 어느 토스 키로 보냈는지(표시의 앞부분). 키가 바뀌면 다시 보내지 않습니다
    # 기록에서 되살아나는 것
    order_id: str | None = None     # 토스 주문 번호
    late: bool = False              # 다시 물어서 뒤늦게 확인됨
    found: list | None = None       # 사용자에게 물어볼 비슷한 주문들
    # 메모리에만 두는 것
    doubt: bool = False             # 처리됐는지 모르는 전송이 있었음
    lost: bool = False              # 다시 보내지 않고 목록에서 찾는 중
    odd: bool = False               # 토스의 답이 우리 기록과 맞지 않음
    tries: int = 0
    next_try: float = 0.0
    last_sent: float = 0.0
    looked: float | None = None     # 주문 목록에서 찾아본 때
    gone_since: float | None = None # 미체결 목록에서 보이지 않기 시작한 때
    cancel_at: float | None = None  # 처음 취소를 보낸 시각
    cancel_sent: float = 0.0        # 마지막으로 취소를 보낸 시각
    status: str = ""
    sure_at: float = -math.inf      # 체결 수량이 토스와 같은 것을 마지막으로 확인한 때
    missing_since: float | None = None
    code: str = ""                  # 끝난 까닭(토스 오류 코드)
    hint: object = None             # 거부하면서 토스가 준 힌트
    done: bool = False

    @property
    def unsure(self) -> bool:
        return self.order_id is None or self.odd


_INTENT = [f.name for f in fields(LiveOrder)][:21]           # id 부터 keys 까지


def new_id() -> str:
    return "bt-" + secrets.token_hex(12)


class OrderDesk:
    """주문을 내고, 확인하고, 취소합니다. 실행기 스레드 하나만 부릅니다(resolve 만 예외)."""

    def __init__(self, store: RealStore, client, now, sleep, alert, on_fill=None):
        """alert(code, text, symbol, level): 사용자에게 알릴 일. on_fill(order, fill): 장부에 적은 체결마다."""
        self.store, self.client = store, client
        self._now, self._sleep, self._alert, self._on_fill = now, sleep, alert, on_fill
        self.orders: dict[str, LiveOrder] = {}      # 아직 끝나지 않은 주문
        self.known: set[str] = set()                # 우리 것인 토스 번호(주문, 취소 요청)
        self.sent_with = ""                         # 마지막 주문을 보낸 키(LiveOrder.keys). 봇이 산 종목은 모두 그 계좌에 있습니다
        self.unsaved: list[dict] = []
        self.foreign: list[dict] = []               # 사용자의 미체결 [{"symbol","side","qty"}]
        self.open_ok = False                        # 이번 바퀴에 미체결 목록을 읽었는지
        self.wait_left = float(CANCEL_WAIT_SEC)
        self.market, self.cost = "US", Cost()
        self._ids: set[str] = set()
        self._loaded = False

    # ================================================================ 기록
    def load(self) -> None:
        """기록에서 끝나지 않은 주문을 되살립니다. 처음 한 번만 읽습니다. 중간이 깨졌으면 AccountError(CORRUPT)."""
        if self._loaded:
            return
        path = self.store._path(AID, "orders.jsonl")
        try:
            records, _dropped = storage.read_jsonl(path)    # 마지막 줄만 깨졌으면 버립니다. 그 줄은 보내기 전이거나 다시 확인할 것입니다
            for record in records:
                self._apply(record)
        except (storage.CorruptFileError, KeyError, TypeError, ValueError) as e:
            self.orders, self.known, self._ids, self.sent_with = {}, set(), set(), ""
            logger.error(f"[실거래] 주문 기록을 읽을 수 없습니다({type(e).__name__})")
            raise AccountError("CORRUPT", "주문 기록이 깨져 읽을 수 없습니다. 더 망가지지 않게 잠가 두었습니다. "
                                          "토스 앱에서 미체결 주문을 확인해 주세요.") from None
        now = self._now()
        for order in self.orders.values():
            if order.order_id is None:              # 보냈는지, 처리됐는지 모름
                order.doubt, order.last_sent = True, max(order.ts, min(now, order.ts + RESEND_SEC + SEARCH_GAP_SEC))
        self._loaded = True

    def _apply(self, r: dict) -> None:
        kind = r["type"]
        if kind == "intent":
            order = LiveOrder(**{name: r[name] for name in _INTENT})
            if order.id in self._ids:
                raise ValueError("같은 주문이 두 번 적혀 있음")
            self._add(order)
            return
        order = self.orders.get(r["id"])
        if order is None:
            return
        if kind == "ack":
            order.order_id, order.late, order.lost = r["order_id"], r["late"], False
            self.known.add(order.order_id)
        elif kind == "cancel":
            self.known.add(r["op_id"])
        elif kind == "ask":
            order.found = r["found"]
        elif kind == "resolve":
            order.found = None
            if r["order_id"]:
                order.order_id, order.late = r["order_id"], True
                self.known.add(order.order_id)
        elif kind == "done":
            order.done, order.status, order.code = True, r["status"], r["code"]
            del self.orders[order.id]
        else:
            raise ValueError("모르는 주문 기록")

    def _add(self, order: LiveOrder) -> None:
        self._ids.add(order.id)
        self.orders[order.id], self.sent_with = order, order.keys

    def _write(self, record: dict) -> None:
        path = self.store._path(AID, "orders.jsonl")
        try:
            storage.append_jsonl(path, record, sync=True)
        except storage.CorruptFileError:            # 지난번에 쓰다 만 줄을 정리하고 한 번 더
            storage.read_jsonl(path)
            storage.append_jsonl(path, record, sync=True)

    def _note(self, kind: str, order: LiveOrder, **data) -> None:
        """이미 일어난 일을 메모리에 반영하고 적습니다. 적지 못하면 모아 두었다가 다시 적습니다."""
        record = {"ts": int(self._now()), "type": kind, "id": order.id, **data}
        with self.store.lock(AID):
            self._apply(record)
            self.unsaved.append(record)
        try:
            self.flush()
        except (OSError, storage.CorruptFileError) as e:
            logger.error(f"[실거래] 주문 기록을 적지 못해 모아 두었습니다({type(e).__name__})")

    def flush(self) -> None:
        """모아 둔 기록을 순서대로 적습니다. 실패하면 예외."""
        with self.store.lock(AID):
            while self.unsaved:
                self._write(self.unsaved[0])
                self.unsaved.pop(0)

    # ================================================================ 셈
    def of(self, symbol: str, side: str | None = None) -> list[LiveOrder]:
        return [o for o in list(self.orders.values()) if o.symbol == symbol and side in (None, o.side)]

    def filled(self, order: LiveOrder) -> float:
        done = self.store.booked.get(order.order_id) if order.order_id else None
        return done.qty if done else 0.0

    def left_budget(self, order: LiveOrder) -> float:
        return order.budget * max(order.qty - self.filled(order), 0.0) / order.qty

    def committed(self) -> float:
        """끝나지 않은 매수에 잡아 둔 돈. 접수됐는지 모르는 주문도 넣습니다."""
        return sum(self.left_budget(o) for o in list(self.orders.values()) if o.side == "BUY")

    def unsure_symbols(self) -> set[str]:
        return {o.symbol for o in list(self.orders.values()) if o.unsure}

    def pending(self) -> dict[str, PendingOrder]:
        return {o.id: PendingOrder(
            o.id, o.symbol, o.side, o.plan_kind, o.price, o.trigger_base, o.trigger, o.qty, self.filled(o), o.decided_ts or o.ts,
            o.method_id, o.reason_code, o.reason, o.cap_pct, self.left_budget(o), o.stop_pct, o.method_stop)
            for o in list(self.orders.values())}

    # ================================================================ 내기
    def submit(self, order: LiveOrder) -> str:
        """"ok" | "rejected" | "not_sent" | "unknown". 의도를 적지 못하면 보내지 않고 예외를 냅니다."""
        if self.unsaved:
            return "not_sent"
        over = order.side == "BUY" and (order.price or 0.0) * order.qty > MAX_ORDER_AMOUNT[self.market] * (1 + 1e-9)
        if order.qty < 1 or order.qty != int(order.qty) or over:
            raise ValueError("주문 수량이나 금액이 허용 범위를 벗어남")
        order.body = {"clientOrderId": order.id, "symbol": toss_name(self.market, order.symbol), "side": order.side,
                      "orderType": order.kind.upper(), "timeInForce": "DAY", "quantity": count_text(order.qty)}
        if order.kind == "limit":
            order.body["price"] = price_text(self.market, order.price)
        order.keys = (self.client.keys or "")[:16]
        record = {"type": "intent", **{name: getattr(order, name) for name in _INTENT}}
        with self.store.lock(AID):
            self._write(record)                     # 여기서 실패하면 아래로 가지 않습니다
            self._add(order)
        return self._post(order)

    def _post(self, order: LiveOrder) -> str:
        order.tries += 1
        result = self.client.request("POST", "/api/v1/orders", group="ORDER", priority=ORDER, body=order.body, account=True)
        now = order.last_sent = self._now()
        if result.outcome == "ok":
            data = result.data if isinstance(result.data, dict) else {}
            if isinstance(data.get("orderId"), str) and data["orderId"] and data.get("clientOrderId") in (None, order.id):
                self._note("ack", order, order_id=data["orderId"], late=order.doubt)
                return "ok"
        elif not order.doubt and result.outcome in ("rejected", "unavailable"):
            order.hint = result.data
            sent = result.outcome == "rejected"
            self._note("done", order, status="REJECTED" if sent else "NOT_SENT", code=result.code)
            return "rejected" if sent else "not_sent"
        order.doubt = True
        order.next_try = now + min(60.0, 2.0 ** order.tries)
        if order.tries == 2:                        # 한 번 더 물어도 모르면 바로 알립니다
            self._alert("ORDER_DOUBT", f"{order.symbol} {'매수' if order.side == 'BUY' else '매도'} 주문이 접수됐는지 아직 모릅니다. 확인하는 동안 "
                        "이 종목은 사고팔지 않습니다(손절도 멈춤).", order.symbol, "critical")
        return "unknown"

    def resend(self, allowed) -> None:
        """답을 모르는 주문을 같은 번호·같은 본문으로 다시 묻습니다. allowed(order) 가 거짓이면 보내지 않고 목록에서 찾습니다."""
        for order in list(self.orders.values()):
            if order.order_id is not None or order.found is not None or order.lost:
                continue
            if self._now() - order.ts >= RESEND_SEC or not allowed(order):
                order.lost = True
                self._alert("ORDER_UNKNOWN", f"{order.symbol} {'매수' if order.side == 'BUY' else '매도'} 주문이 접수됐는지 토스가 답하지 않아 "
                            "확인하고 있습니다. 확인될 때까지 이 종목은 사고팔지 않습니다(손절도 멈춤).", order.symbol, "critical")
            elif self._now() >= order.next_try:
                self._post(order)

    # ================================================================ 확인
    def refresh_foreign(self, client=None) -> dict[str, dict]:
        """미체결 목록을 읽고, 우리가 낸 번호가 아닌 것을 사용자의 주문으로 봅니다. client: 켜기 전 점검처럼 아직 확인한 키가 없을 때."""
        rows = read_orders(client or self.client, "OPEN")
        self.open_ok = rows is not None
        table = {row["orderId"]: row for row in rows or ()}
        if rows is not None:
            self.foreign = [{"symbol": row.get("symbol"), "side": row.get("side"), "qty": number(row.get("quantity"))}
                            for key, row in table.items() if key not in self.known]
        return table

    def refresh(self) -> None:
        """사용자의 주문을 가려내고, 달라진 우리 주문만 자세히 봅니다."""
        table = self.refresh_foreign()
        for order in list(self.orders.values()):
            if order.order_id is None:
                continue
            row = table.get(order.order_id)
            if row is not None:
                order.gone_since = None
                if (row.get("status") in ("PENDING", "PARTIAL_FILLED") and not order.odd
                        and number(_execution(row).get("filledQuantity")) == self.filled(order)):
                    order.status, order.missing_since, order.sure_at = row["status"], None, self._now()
                    continue
            self.check(order)
            if row is None and self.open_ok and not order.done:
                self._gone(order)

    def check(self, order: LiveOrder) -> None:
        """주문 하나를 토스에 물어 체결을 장부에 적고, 끝났으면 끝냅니다."""
        result = self.client.request("GET", f"/api/v1/orders/{order.order_id}", group="ORDER_HISTORY", priority=LIVE, account=True)
        if result.outcome == "ok":
            order.missing_since = None
            self._absorb(order, result.data if isinstance(result.data, dict) else {})
        elif result.status == 404:
            order.missing_since = order.missing_since or self._now()
            if self._now() - order.missing_since >= MISSING_SEC:
                self._strange(order, "토스에서 봇이 낸 주문을 찾을 수 없습니다.")

    def _gone(self, order: LiveOrder) -> None:
        """미체결 목록에는 없는데 끝난 상태로도 보이지 않는 주문. 끝난 주문 목록에 있으면 끝난 것입니다.

        일부만 체결된 채 장이 끝난 주문은 상태가 PARTIAL_FILLED 로 남을 수 있습니다. 끝난 줄 모르면 그 종목을 팔지 못합니다.
        """
        now = self._now()
        order.gone_since = order.gone_since or now
        waited = now - order.gone_since
        if waited < GONE_SEC or (order.looked is not None and now - order.looked < GONE_SEC):
            return
        rows = read_orders(self.client, "CLOSED", order.body["symbol"], mt.to_iso(order.ts - MATCH_SEC)[:10])
        if rows is None:
            return
        order.looked = now
        row = next((r for r in rows if r["orderId"] == order.order_id), None)
        if row is not None:
            self._absorb(order, row, closed=True)
        if not order.done and waited >= MISSING_SEC:
            self._strange(order, "봇이 낸 주문이 끝났는지 토스의 주문 목록에서 확인할 수 없습니다.")

    def _absorb(self, order: LiveOrder, row: dict, closed: bool = False) -> None:
        """토스가 보여 준 주문 한 줄을 장부와 맞춥니다. closed: 끝난 주문 목록에서 본 줄(상태 이름과 상관없이 끝난 주문)."""
        done = _execution(row)
        status, filled = row.get("status"), number(done.get("filledQuantity"))
        same = (row.get("orderId") == order.order_id and row.get("symbol") == order.body["symbol"]
                and row.get("side") == order.side and number(row.get("quantity")) == order.qty)
        if not isinstance(status, str) or filled is None:
            return                                  # 읽을 수 없는 답은 모르는 것으로 둡니다
        if not same or not 0 <= filled <= order.qty or filled != int(filled):
            return self._strange(order, "토스가 알려 준 주문 내용이 봇의 기록과 다릅니다.")
        if filled < self.filled(order) or (status == "FILLED" and filled != order.qty):
            return                                  # 늦게 갱신된 답. 다음에 다시 봅니다
        if filled > self.filled(order) and not self._book(order, filled, done):
            return
        order.status, order.odd, order.sure_at = status, False, self._now()
        if status in FINAL or closed:
            self._note("done", order, status=status, code="")
            if status == "REPLACED":
                self._alert("ORDER_REPLACED", f"{order.symbol} 주문을 앱에서 고치셨습니다. 고친 주문은 봇이 관리하지 않습니다.",
                            order.symbol, "warn")
            elif status == "REJECTED":
                self._alert("ORDER_REJECTED", f"{order.symbol} {'매수' if order.side == 'BUY' else '매도'} 주문을 토스가 접수한 뒤 거래소가 "
                            "거부했습니다. 토스 앱의 주문 내역에서 까닭을 볼 수 있습니다.", order.symbol, "warn")

    def _book(self, order: LiveOrder, filled: float, done: dict) -> bool:
        amount, average = number(done.get("filledAmount")), number(done.get("averageFilledPrice"))
        if amount is None or amount <= 0:
            amount = None if average is None else average * filled
        if amount is None or amount <= 0:
            return False                            # 체결 가격을 아직 모름
        fee, tax = number(done.get("commission")), number(done.get("tax"))
        if fee is None:                             # 아직 정해지지 않았으면 설정의 수수료로 어림합니다
            fee = amount * (self.cost.fee_buy_pct if order.side == "BUY" else self.cost.fee_sell_pct) / 100.0
        if tax is None:
            tax = amount * self.cost.tax_sell_pct / 100.0 if order.side == "SELL" else 0.0
        try:
            ts = mt.parse_iso(done.get("filledAt"))
        except ValueError:
            ts = int(self._now())
        try:
            fill = self.store.book_fill(order, filled, amount, max(fee, 0.0), max(tax, 0.0), ts)
        except LedgerError as e:
            logger.error(f"[실거래] 체결을 장부에 넣을 수 없습니다. {e}")
            self._strange(order, "체결된 수량이 봇의 장부와 맞지 않습니다.")
            return False
        if fill is not None and self._on_fill:
            self._on_fill(order, fill)
        return True

    def _strange(self, order: LiveOrder, text: str) -> None:
        order.odd = True
        self._alert("ORDER_ODD", f"{order.symbol}: {text} 이 종목은 사고팔지 않습니다(손절도 멈춤). 토스 앱의 주문 내역을 확인해 주세요.",
                    order.symbol, "critical")

    # ================================================================ 끝내 모를 때
    def search(self) -> None:
        """다시 묻지 못하는 주문을 목록에서 찾습니다. 비슷한 주문이 있으면 정하지 않고 사용자에게 묻습니다."""
        for order in list(self.orders.values()):
            if not order.lost or order.order_id is not None or order.found is not None:
                continue
            ready = order.last_sent + MATCH_SEC if order.looked is None else order.looked + SEARCH_GAP_SEC
            if self._now() < ready:
                continue
            found = self._similar(order)
            if found is None:
                continue
            if found:
                self._note("ask", order, found=found)
                self._alert("ORDER_ASK", f"{order.symbol} {'매수' if order.side == 'BUY' else '매도'} {order.qty:g}주와 똑같은 주문이 토스에 있는데, "
                            "봇이 낸 주문인지 알 수 없습니다. 화면에서 확인해 주세요. 확인할 때까지 이 종목은 사고팔지 않습니다(손절도 멈춤).",
                            order.symbol, "critical")
            elif order.looked is None:
                order.looked = self._now()
            else:
                self._note("done", order, status="NOT_FOUND", code="")
                self._alert("ORDER_NOT_FOUND", f"{order.symbol} 주문은 접수되지 않은 것으로 확인했습니다.", order.symbol, "info")

    def _similar(self, order: LiveOrder) -> list[dict] | None:
        first = order.ts - MATCH_SEC
        lists = [read_orders(self.client, "OPEN", order.body["symbol"]),
                 read_orders(self.client, "CLOSED", order.body["symbol"], mt.to_iso(first)[:10])]
        if None in lists:
            return None
        out = {}
        for row in [*lists[0], *lists[1]]:
            if row["orderId"] in self.known or row.get("status") in _SIDE_RECORDS:
                continue
            if row.get("symbol") != order.body["symbol"] or row.get("side") != order.side \
                    or row.get("orderType") != order.kind.upper() or number(row.get("quantity")) != order.qty:
                continue
            price = number(row.get("price"))
            if order.kind == "limit" and price is not None and abs(price - float(order.body["price"])) > 1e-9:
                continue
            try:
                at = mt.parse_iso(row.get("orderedAt"))
            except ValueError:
                at = None                           # 시각을 모르면 뺄 수 없습니다
            if at is None or first <= at <= order.last_sent + MATCH_SEC:
                out[row["orderId"]] = {"order_id": row["orderId"], "at": at, "status": str(row.get("status"))[:30],
                                       "qty": order.qty, "price": price, "filled": number(_execution(row).get("filledQuantity"))}
        return list(out.values())

    def _asked(self, local_id: object) -> LiveOrder:
        if not isinstance(local_id, str) or local_id not in self._ids:
            raise AccountError("NOT_FOUND", "주문을 찾을 수 없습니다.")
        if local_id not in self.orders:
            raise AccountError("RESOLVED", "이미 확인이 끝난 주문입니다.")
        return self.orders[local_id]

    def settle(self, local_id: str) -> None:
        """토스의 답이 봇의 기록과 맞지 않는 주문(odd)을 사용자가 토스 앱에서 확인하고 끝냅니다. 아직 걸려 있으면 끝내지 않습니다.

        체결된 수량이 기록과 다르면 실행기가 계좌의 보유와 비교할 때 드러납니다. 네트워크를 부르므로 계좌 락 없이 부릅니다.
        """
        order = self._asked(local_id)
        if not order.odd:
            raise AccountError("RESOLVED", "확인할 것이 없는 주문입니다.")
        table = self.refresh_foreign()
        if not self.open_ok:
            raise AccountError("BUSY", "토스의 미체결 주문을 확인하지 못했습니다. 잠시 뒤 다시 해 주세요.")
        if order.order_id in table:
            raise AccountError("INVALID", "아직 토스에 걸려 있는 주문입니다. 토스 앱에서 먼저 취소한 뒤 다시 눌러 주세요.")
        self._note("done", order, status="SETTLED", code="")

    def resolve(self, local_id: str, is_bot_order: bool, order_id: str | None = None) -> None:
        """사용자의 대답. 비슷한 주문이 여럿이면 어느 것인지 order_id 도 있어야 합니다. 이미 끝난 물음이면 AccountError(RESOLVED)."""
        with self.store.lock(AID):
            order = self._asked(local_id)
            if order.found is None:
                raise AccountError("RESOLVED", "이미 확인이 끝난 주문입니다.")
            chosen = None
            if is_bot_order:
                ids = [row["order_id"] for row in order.found]
                chosen = ids[0] if order_id is None and len(ids) == 1 else order_id
                if chosen not in ids:
                    raise AccountError("INVALID", "비슷한 주문이 여럿입니다. 봇이 낸 주문을 하나 골라 주세요.")
            now = int(self._now())
            try:
                self.flush()
                self._write({"ts": now, "type": "resolve", "id": order.id, "order_id": chosen})
            except (OSError, storage.CorruptFileError):
                raise AccountError("SAVE_FAILED", "저장하지 못했습니다. 저장 공간을 확인한 뒤 다시 해 주세요.") from None
            self._apply({"type": "resolve", "id": order.id, "order_id": chosen})
            if chosen is None:
                self._note("done", order, status="NOT_OURS", code="")

    # ================================================================ 취소
    def cancel(self, orders: list[LiveOrder]) -> bool:
        """취소를 보내고 원래 주문이 끝난 것을 확인합니다. 모두 끝났으면 True, 아직이면 False(다음 바퀴에 다시)."""
        waiting = [o for o in orders if not o.done]
        for order in waiting:
            self._send_cancel(order)
        while waiting:
            for order in waiting:
                if order.order_id is not None:
                    self.check(order)
            waiting = [o for o in waiting if not o.done]
            if not any(o.order_id is not None and not o.odd for o in waiting) or self.wait_left <= 0:
                break
            self._sleep(1.0)
            self.wait_left -= 1.0
        return not waiting

    def _send_cancel(self, order: LiveOrder) -> None:
        now = self._now()
        if order.order_id is None or (order.cancel_at is not None and now - order.cancel_sent < CANCEL_AGAIN_SEC):
            return
        order.cancel_at = order.cancel_at or now
        result = self.client.request("POST", f"/api/v1/orders/{order.order_id}/cancel", group="ORDER", priority=ORDER,
                                     body={}, account=True)
        order.cancel_sent = self._now()
        if result.outcome == "ok":
            new = result.data.get("orderId") if isinstance(result.data, dict) else None
            if isinstance(new, str) and new and new != order.order_id:
                self._note("cancel", order, op_id=new)
        elif result.outcome == "rejected" and result.code not in _ALREADY:
            logger.warning(f"[실거래] 취소가 거부됐습니다({result.code})")
            self._alert("CANCEL_FAILED", f"{order.symbol} 주문을 취소하지 못했습니다. 계속 다시 해 봅니다. 급하면 토스 앱에서 취소해 주세요.",
                        order.symbol, "critical")
        elif now - order.cancel_at > MISSING_SEC:
            self._alert("CANCEL_FAILED", f"{order.symbol} 주문의 취소를 아직 확인하지 못했습니다. 토스 앱에서 확인해 주세요.",
                        order.symbol, "critical")


def public_order(order: LiveOrder) -> dict:
    """화면이 읽는 주문 한 줄. 사용자가 확인해야 하는 주문에만 토스의 비슷한 주문 목록(found)이 있습니다."""
    out = {name: getattr(order, name) for name in ("id", "symbol", "side", "kind", "qty", "price", "ts", "method_id", "reason_code",
                                                   "reason", "status")}
    out["state"] = ("ask" if order.found is not None else "odd" if order.odd else
                    ("checking" if order.doubt else "sending") if order.order_id is None else   # sending: 지금 보내고 답을 기다리는 중
                    "canceling" if order.cancel_at is not None else "open")
    out["found"] = [dict(row) for row in order.found or ()]
    return out

