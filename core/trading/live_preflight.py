"""실거래를 켜기 전 점검 (설계 9.2장). 조회만 합니다. 주문을 만들지 않습니다.

항목: {"id", "label", "level": "ok" | "warn" | "block", "text"}. block 이 하나라도 있으면 켤 수 없습니다.
확인하지 못한 것은 "괜찮음"으로 보지 않습니다. 돈이나 종목을 확인하지 못하면 block 입니다.
계좌 번호와 토스의 응답 본문은 문장에도 로그에도 넣지 않습니다.
"""
from __future__ import annotations

from core.trading import live_lease
from core.trading import market_time as mt
from core.trading.accounts import AccountError, equity_of
from core.trading.guards import stop_line
from core.trading.live_orders import AID, LOST, MINE, OTHER, WAIT, OrderDesk, RealStore, number, read_buying_power, read_holdings, toss_name
from core.trading.models import AccountConfig, money
from core.trading.notify import called
from core.trading.toss_client import LIVE

OTHER_ACCOUNT = ("등록한 토스 키가 봇이 매매하던 계좌의 것이 아닙니다. 원래 계좌의 키로 되돌리거나, 봇이 산 종목마다 '더 보기'의 '봇에서 빼기'를 "
                 "누른 뒤 다시 점검해 주세요.")
LOST_ACCOUNT = ("등록한 토스 키가 봇이 매매하던 계좌의 것인지 견줄 기록이 없습니다. 봇이 마지막으로 주문할 때 쓰던 키로 되돌리거나, "
                "봇이 산 종목마다 '더 보기'의 '봇에서 빼기'를 누른 뒤 다시 점검해 주세요.")
_WARNINGS = {"OVERHEATED": "단기 과열", "INVESTMENT_WARNING": "투자 경고", "INVESTMENT_RISK": "투자 위험", "STOCK_WARRANTS": "신주인수권"}


def item(key: str, label: str, level: str, text: str) -> dict:
    return {"id": key, "label": label, "level": level, "text": text}


def _get(client, path: str, group: str, params=None, account=False):
    return client.request("GET", path, group=group, priority=LIVE, params=params, account=account)


# ---------------------------------------------------------------- 종목 (실행기도 하루 한 번 씁니다)
def stock_problem(client, market: str, symbol: str) -> tuple[str, str] | None:
    """(level, 문장). 사면 안 되는 종목이면 block, 조심할 종목이면 warn, 문제가 없으면 ok. 확인하지 못하면 None."""
    name = toss_name(market, symbol)
    info, warned = _get(client, "/api/v1/stocks", "STOCK", {"symbols": name}), _get(client, f"/api/v1/stocks/{name}/warnings", "STOCK")
    if warned.status == 404 or (info.outcome == "ok" and info.data == []):
        return "block", f"{symbol}: 토스에서 찾을 수 없는 종목입니다."
    rows = info.data if info.outcome == "ok" and isinstance(info.data, list) else None
    row = next((r for r in rows or () if isinstance(r, dict) and r.get("symbol") == name), None)
    if row is None or warned.outcome != "ok" or not isinstance(warned.data, list):
        return None
    detail = row.get("koreanMarketDetail") if isinstance(row.get("koreanMarketDetail"), dict) else {}
    types = {w.get("warningType") for w in warned.data if isinstance(w, dict)}
    if row.get("status") == "DELISTED":
        return "block", f"{symbol}: 상장이 폐지된 종목입니다."
    if row.get("status") == "SCHEDULED":
        return "block", f"{symbol}: 아직 상장되지 않은 종목입니다."
    if detail.get("liquidationTrading") is True or "LIQUIDATION_TRADING" in types:
        return "block", f"{symbol}: 정리매매 중인 종목입니다."
    if detail.get("krxTradingSuspended") is True:
        return "block", f"{symbol}: 거래가 정지된 종목입니다."
    notes = [text for key, text in _WARNINGS.items() if key in types]
    leverage = number(row.get("leverageFactor"))
    if leverage is not None and leverage not in (0.0, 1.0):
        notes.append(f"{leverage:g}배로 움직이는 상품")
    return ("warn", f"{symbol}: {', '.join(notes)}") if notes else ("ok", "")


# ---------------------------------------------------------------- 점검
def run(store: RealStore, client, data, desk: OrderDesk, now) -> list[dict]:
    """모든 항목을 확인합니다. 계좌 락을 잡지 않고 부릅니다."""
    out = _settings(store)
    try:
        cfg = store.get_config(AID)
    except AccountError:
        cfg = None
    call = _caller(store, cfg)
    ok, why = live_lease.check("new")
    out.append(item("lease", "다른 실거래 봇", "ok" if ok else "block", why or "함께 켜진 봇이 없습니다."))
    connected = _account(store, client, desk)
    out.append(connected)
    out += _records(store, desk, call)
    if cfg is not None and connected["level"] != "block":
        out += [_money(store, client, cfg), _session(data, cfg, now), _commission(client, cfg), _stocks(client, cfg, call),
                *_mine(store, client, desk, cfg, call), *_sold_at_once(store, data, cfg, now, call)]
    return out


def _caller(store: RealStore, cfg: AccountConfig | None):
    """종목 코드를 화면에서 부르는 말로 바꾸는 함수. 목록에서 뺀 종목은 계좌 기록에 남은 이름을 씁니다."""
    names = {}
    try:
        with store.lock(AID):
            names.update(store.book(AID).memo.get("names", {}))
    except AccountError:
        pass                                            # 깨진 기록은 _records 가 알립니다
    if cfg is not None:
        names.update({entry.symbol: entry.name for entry in cfg.symbols if entry.name})
    return lambda symbol: called(symbol, names.get(symbol, ""))


def _settings(store: RealStore) -> list[dict]:
    label = "설정"
    try:
        cfg = store.get_config(AID)
    except AccountError as e:
        return [item("config", label, "block", " ".join(dict.fromkeys(f.message for f in e.fields[:5])) or str(e))]
    if cfg.guard("stop_loss") is None:
        return [item("config", label, "block", "손절이 꺼져 있습니다. 실거래에서는 손절을 켜야 합니다.")]
    out = []
    if cfg.real_limits.emergency_stop.on:
        out.append(item("emergency", "비상 손절", "block", "비상 손절은 아직 없는 기능입니다. 설정에서 꺼 주세요."))
    if not any(switch.on for switch in cfg.methods.values()):
        out.append(item("methods", "기법", "warn", "켜 둔 기법이 없어 아무것도 사지 않습니다."))
    whole = cfg.limits.position_pct * cfg.limits.max_positions
    if whole > 100:
        out.append(item("config", label, "warn", f"한 종목 비중 {cfg.limits.position_pct:g}%로 {cfg.limits.max_positions}종목이면 100%를 넘습니다. "
                                                 "먼저 산 종목이 돈을 다 쓰면 나머지는 사지 못합니다."))
    else:
        out.append(item("config", label, "ok", "설정에 틀린 값이 없습니다."))
    return out


def has_left(store: RealStore, desk: OrderDesk) -> bool:
    """봇의 기록에 종목이나 끝나지 않은 주문이 남아 있는지. 읽지 못하면 남은 것으로 봅니다."""
    try:
        with store.lock(AID):
            desk.load()
            return bool(store.book(AID).state.positions or desk.orders)
    except AccountError:
        return True


def _account(store: RealStore, client, desk: OrderDesk) -> dict:
    label = "토스 연결"
    if not client.configured:
        return item("account", label, "block", "토스 키가 등록되지 않았습니다.")
    result = _get(client, "/api/v1/accounts", "ACCOUNT")
    if result.outcome != "ok" or not isinstance(result.data, list) or not result.data:
        if result.code == "token-conflict":
            return item("account", label, "block", "다른 곳에서 같은 토스 키를 쓰고 있습니다. 다른 서버를 꺼 주세요.")
        return item("account", label, "block", "토스 계좌를 확인하지 못했습니다. 잠시 뒤 다시 해 주세요.")
    if read_holdings(client) is None:                   # 등록한 계좌로 실제로 조회되는지
        return item("account", label, "block", "등록한 토스 계좌의 보유 종목을 조회하지 못했습니다. 계좌 설정을 확인해 주세요.")
    left = has_left(store, desk)                        # 주문 기록도 함께 읽습니다(마지막 주문을 보낸 키)
    same, _owner = store.owner(client, desk.sent_with)
    if same == WAIT:
        return item("account", label, "block", "토스의 계좌 목록에서 등록한 계좌를 찾지 못했습니다. 계좌 설정을 확인해 주세요.")
    if same != MINE and left:
        return item("account", label, "block", LOST_ACCOUNT if same == LOST else OTHER_ACCOUNT)
    if same == OTHER:
        return item("account", label, "warn", "지난번에 매매하던 것과 다른 토스 계좌입니다. 켜면 이 계좌로 매매합니다.")
    return item("account", label, "ok", "토스 계좌에 연결됐습니다.")


def _records(store: RealStore, desk: OrderDesk, call) -> list[dict]:
    label = "남은 주문"
    try:
        with store.lock(AID):
            store.book(AID)
            desk.load()
    except AccountError as e:
        return [item("records", "계좌 기록", "block", str(e))]
    unsure = sorted(desk.unsure_symbols())
    if unsure:
        return [item("orders", label, "block", f"접수됐는지 확인하지 못한 주문이 있습니다({', '.join(map(call, unsure))}). 먼저 확인해 주세요.")]
    return [item("orders", label, "ok", "확인하지 못한 주문이 없습니다.")]


def _money(store: RealStore, client, cfg: AccountConfig) -> dict:
    label, power = "살 수 있는 돈", read_buying_power(client, cfg.market)
    if power is None:
        return item("money", label, "block", "토스 계좌에서 살 수 있는 돈을 확인하지 못했습니다. 잠시 뒤 다시 해 주세요.")
    if power <= 0:
        hint = " 원화는 자동으로 환전되지 않습니다. 토스 앱에서 달러로 바꿔 주세요." if cfg.market == "US" else ""
        return item("money", label, "block", f"토스 계좌에 살 수 있는 돈이 없습니다.{hint}")
    with store.lock(AID):
        book = store.book(AID)
        left = book.state.cash if book.ledger.opened else cfg.real_limits.budget_total
    if power < left:
        return item("money", label, "warn", f"토스에서 살 수 있는 돈이 {money(cfg.market, power)}로, 봇에게 남은 돈 {money(cfg.market, left)}보다 적습니다. "
                                            "모자라면 덜 삽니다(자동 환전 없음).")
    return item("money", label, "ok", "봇에게 맡긴 돈만큼 살 수 있습니다.")


def _session(data, cfg: AccountConfig, now) -> dict:
    label, today = "장 운영", mt.local_date(cfg.market, now())
    day = data.market_day(cfg.market, today, LIVE)
    if day is not None and day.source != "toss":
        return item("session", label, "block", "오늘 장이 열리는지 토스에서 확인하지 못했습니다. 잠시 뒤 다시 해 주세요.")
    if day is None or now() >= day.close_ts:
        return item("session", label, "warn", "지금은 장이 닫혀 있습니다. 다음 장이 열리면 시작합니다.")
    if now() < day.open_ts:
        return item("session", label, "warn", "아직 장이 열리지 않았습니다. 장이 열리면 시작합니다.")
    return item("session", label, "ok", "장이 열려 있습니다.")


def _commission(client, cfg: AccountConfig) -> dict:
    label, result = "수수료", _get(client, "/api/v1/commissions", "ORDER_INFO", account=True)
    rows = result.data if result.outcome == "ok" and isinstance(result.data, list) else []
    rates = [number(r.get("commissionRate")) for r in rows if isinstance(r, dict) and r.get("marketCountry") == cfg.market]
    if not rates or rates[0] is None:
        return item("commission", label, "warn", "토스의 수수료를 확인하지 못했습니다. 설정한 수수료로 계산합니다.")
    actual = max(rate for rate in rates if rate is not None) * 100.0
    if any(abs(actual - mine) > 0.0005 for mine in (cfg.cost.fee_buy_pct, cfg.cost.fee_sell_pct)):
        return item("commission", label, "warn", f"토스가 알려 준 수수료는 {actual:g}%인데 설정은 살 때 {cfg.cost.fee_buy_pct:g}%, "
                                                 f"팔 때 {cfg.cost.fee_sell_pct:g}%입니다. 설정을 맞춰 주세요.")
    return item("commission", label, "ok", f"수수료 {actual:g}%가 설정과 같습니다.")


def _stocks(client, cfg: AccountConfig, call) -> dict:
    label, found, unknown = "종목", {"block": [], "warn": []}, []
    for entry in cfg.symbols:
        answer = stock_problem(client, cfg.market, entry.symbol)
        if answer is None:
            unknown.append(call(entry.symbol))
        elif answer[0] != "ok":
            found[answer[0]].append(call(entry.symbol) + answer[1][len(entry.symbol):])
    if found["block"] or unknown:
        texts = found["block"] + ([f"확인하지 못한 종목: {', '.join(unknown)}"] if unknown else [])
        return item("stocks", label, "block", " / ".join(texts) + ". 목록에서 빼거나 잠시 뒤 다시 해 주세요.")
    if found["warn"]:
        return item("stocks", label, "warn", " / ".join(found["warn"]))
    return item("stocks", label, "ok", f"{len(cfg.symbols)}개 종목을 모두 사고팔 수 있습니다.")


def _sold_at_once(store: RealStore, data, cfg: AccountConfig, now, call) -> list[dict]:
    """꺼져 있는 동안 값이 내려, 켜자마자 팔게 되는 종목. 놀라지 않게 먼저 알립니다."""
    def warn(text):
        return [item("sell_now", "켜면 바로 파는 종목", "warn", text)]
    with store.lock(AID):
        state = store.book(AID).state.copy()
    if not state.positions:
        return []
    found = data.last_prices([toss_name(cfg.market, s) for s in state.positions]) or {}
    prices = {s: q.price for s in state.positions if (q := found.get(toss_name(cfg.market, s))) is not None and q.price > 0}
    unknown = [call(s) for s in state.positions if s not in prices]
    if unknown:
        return warn(f"지금 가격을 받지 못해 확인하지 못한 종목이 있습니다({', '.join(unknown)}).")
    limit, equity = cfg.limits.daily_loss_pct, state.cash + sum(p.qty * prices[s] for s, p in state.positions.items())
    base = equity_of(state) if state.day_halted else state.day_start_equity     # 한도에 닿아 멈춘 날 다시 켜면 그때부터 새로 셉니다
    if state.day == mt.local_date(cfg.market, now()) and base > 0 and equity <= base * (1.0 - limit / 100.0):
        return warn(f"오늘 손실이 이미 하루 손실 한도({limit:g}%)를 넘었습니다. 켜면 봇이 산 종목을 바로 모두 팔고 다시 멈춥니다.")
    low = [(s, line[0]) for s, p in state.positions.items() if (line := stop_line(cfg, p)) is not None and prices[s] <= line[0]]
    if not low:
        return []
    each = ", ".join(f"{call(s)} 지금 {money(cfg.market, prices[s])}, 손절가 {money(cfg.market, line)}" for s, line in low)
    return warn(f"지금 가격이 손절가 아래라 켜면 바로 팝니다({each}). 팔지 않으려면 켜기 전에 봇에서 빼 주세요.")


def _mine(store: RealStore, client, desk: OrderDesk, cfg: AccountConfig, call) -> list[dict]:
    """사용자가 직접 가진 종목과 직접 낸 주문."""
    held = read_holdings(client)
    if held is None:
        return [item("holdings", "직접 가진 종목", "block", "토스 계좌의 보유 종목을 확인하지 못했습니다. 잠시 뒤 다시 해 주세요.")]
    with store.lock(AID):
        mine = {s: p.qty for s, p in store.book(AID).state.positions.items()}
    names = [s.symbol for s in cfg.symbols]
    shared = [s for s in names if held.get(toss_name(cfg.market, s), 0.0) > mine.get(s, 0.0) + 1e-9]
    if shared:
        rule = "봇도 함께 삽니다. 팔 때는 봇이 산 만큼만 팝니다." if cfg.real_limits.allow_shared_symbols else "봇은 이 종목을 사지 않습니다."
        first = item("holdings", "직접 가진 종목", "warn", f"이미 직접 가지고 있는 종목이 있습니다({', '.join(map(call, shared))}). {rule}")
    else:
        first = item("holdings", "직접 가진 종목", "ok", "직접 가진 종목과 겹치지 않습니다.")
    short = [s for s, qty in mine.items() if held.get(toss_name(cfg.market, s), 0.0) < qty - 1e-9]
    out = [first]
    if mine:
        kept = ", ".join(f"{call(s)} {qty:g}주" for s, qty in mine.items())
        out.append(item("kept", "봇이 산 종목", "warn", f"봇의 기록에 남아 있는 종목을 이어서 관리합니다({kept}). 꺼져 있는 동안 팔고 다시 사신 종목이 있으면 "
                                                    "봇은 구분하지 못합니다. 그런 종목은 켜기 전에 봇에서 빼 주세요."))
    if short:
        out.append(item("short", "봇이 산 종목", "warn", f"봇의 기록보다 계좌에 적게 있는 종목이 있습니다({', '.join(map(call, short))}). 직접 파셨다면 켠 뒤 기록을 맞춥니다."))
    desk.refresh_foreign(client)
    if not desk.open_ok:
        out.append(item("open", "직접 낸 주문", "block", "토스의 미체결 주문을 확인하지 못했습니다. 잠시 뒤 다시 해 주세요."))
    else:
        mixed = sorted({s for s in names for o in desk.foreign if o["symbol"] == toss_name(cfg.market, s)})
        if mixed:
            out.append(item("open", "직접 낸 주문", "warn", f"직접 낸 미체결 주문이 있는 종목이 있습니다({', '.join(map(call, mixed))}). 봇은 그 주문을 건드리지 않으며, "
                                                          "그 주문이 있는 동안은 이 종목을 사지 않습니다."))
    return out
