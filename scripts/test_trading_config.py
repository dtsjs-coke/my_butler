"""
계좌 설정 검사(core/trading/config_schema.py) 검증 — 네트워크·운영 data/ 를 쓰지 않습니다. 설계 3장, 9.2장.

  1. 기본값과 다시 저장  2. 거부해야 하는 값  3. 값 범위의 양 끝  4. 비밀번호가 필요한 변경(9.2장 목록 전부)

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_config.py
"""
import copy
import json
import os
import sys
from dataclasses import replace

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import test_trading_engine as h  # noqa: E402
from core.trading import config_schema as cs  # noqa: E402
from core.trading.config_schema import default_config, risk_increases, validate_config  # noqa: E402
from core.trading.filters import FILTERS  # noqa: E402
from core.trading.guards import GUARDS  # noqa: E402
from core.trading.methods.base import MethodSpec, ParamSpec, slow_above_fast  # noqa: E402
from core.trading.methods.registry import METHODS  # noqa: E402

check, make_raw, make_cfg = h.check, h.make_raw, h.make_cfg
MESSAGES = []


def errors_of(raw):
    before = copy.deepcopy(raw)
    cfg, errors = validate_config(raw)
    assert (cfg is None) == bool(errors)
    if repr(raw) != repr(before):
        raise AssertionError("검사가 입력을 바꿨습니다")
    MESSAGES.extend(e.message for e in errors)
    return {e.path: e.message for e in errors}


def test_defaults():
    """1. 기본값과 다시 저장"""
    for kind, market, symbol in (("paper", "US", "AAA"), ("paper", "KR", "005930"), ("real", "US", "BRK.B"), ("real", "KR", "0001A0")):
        blank = default_config(kind, market)
        paths = set(errors_of(blank))
        need = {"name", "symbols"} | ({"id"} if kind == "paper" else {"real_limits.budget_total", "real_limits.max_order_amount"})
        check(f"{kind}/{market}: 기본값은 이름·종목(·금액)만 비어 있음", paths == need, str(paths))
        raw = make_raw(market, kind, (symbol,))
        cfg, errors = validate_config(raw)
        check(f"{kind}/{market}: 채우면 통과", cfg is not None, str(errors))
        saved = json.loads(json.dumps(cfg.to_dict()))
        check(f"{kind}/{market}: 저장했다 다시 읽어도 같은 설정", saved == raw and validate_config(saved)[0] == cfg)
    us, kr = default_config("paper", "US"), default_config("paper", "KR")
    check("시장마다 다른 기본 비용과 거래대금", (us["cost"]["fee_buy_pct"], kr["cost"]["fee_buy_pct"], kr["cost"]["tax_sell_pct"]) == (0.1, 0.015, 0.20)
          and (us["filters"]["liquidity"]["params"]["min_value"], kr["filters"]["liquidity"]["params"]["min_value"]) == (5e6, 1e9))
    check("새 기법은 모두 꺼져 있고 우선순위는 등록 순서", [(m["on"], m["priority"]) for m in us["methods"].values()]
          == [(False, n) for n in range(1, len(METHODS) + 1)])
    check("기본값을 두 번 만들어도 서로 섞이지 않음", us is not default_config("paper", "US")
          and us["cost"] is not default_config("paper", "US")["cost"])
    padded = make_raw()
    padded["name"] = "  연습  "
    check("이름 앞뒤 공백은 지움", validate_config(padded)[0].name == "연습")
    old = make_raw()
    del old["methods"]["swing_repeat"], old["guards"]["trailing"]
    check("기본이 꺼짐인 항목은 없어도 됨(나중에 기법이 늘어도 옛 계좌를 씀)", validate_config(old)[0] is not None)
    check("기본이 켜짐인 보호가 없으면 거부", all(errors_of({**make_raw(), section: {k: v for k, v in make_raw()[section].items() if k != key}})
                                 for section, key in (("guards", "stop_loss"), ("guards", "flatten"), ("filters", "liquidity"))))


def test_rejects():
    """2. 거부해야 하는 값"""
    nan, inf = float("nan"), float("inf")
    n = "methods.vwap_reversion.params.n_pct"

    def one(path, value, expect=None, base=None):
        raw = copy.deepcopy(base or make_raw())
        *parents, last = path.split(".")
        target = raw
        for part in parents:
            target = target[int(part)] if part.isdigit() else target[part]
        target[int(last) if last.isdigit() else last] = value
        found = errors_of(raw)
        shown = repr(value) if len(repr(value)) < 40 else repr(value)[:40] + "…"
        check(f"거부: {path} = {shown}", set(found) == {expect or path}, str(found))

    for value in (nan, inf, -inf, True, "1", None, [1], 0.04, 20.01, -1, 10 ** 400):
        one(n, value)
    for value in (1.0, 2.5, True, nan, 0, 21, "3"):
        one("limits.max_positions", value)
    one("methods.vwap_reversion.params.use_band", 1)
    one("methods.vwap_reversion.on", "true")
    one("methods.vwap_reversion.priority", 0)
    one("methods.vwap_reversion.priority", 100)
    one("methods.vwap_reversion.params.extra", 1)
    one("methods.no_such_method", {"on": True})
    one("methods.vwap_reversion", "켜기")
    one("methods", [])
    one("guards.flatten.params.scope", "none")
    one("guards.flatten.params.scope", ["all"])
    one("guards.stop_loss.params.pct", 0)
    one("filters.session_edges.params.last_min", 181)
    one("cost.fee_buy_pct", 2.1)
    one("limits.reprice_min_sec", 59)
    one("extra", 1)
    one("bar", "3m")
    one("bar", ["5m"])
    one("notify", "all")
    one("archived", 0)
    one("rev", 0)
    one("schema", 2)
    one("schema", True)
    for value in ("p_123", "real", "p_0000000G", "../p_00000001", "p_00000001\n", 7):
        one("id", value)
    for value in ("", "   ", "가" * 31, "줄\n바꿈", "뒤집기\u202e", "널\x00", 5):
        one("name", value)
    one("symbols", [])
    one("symbols", "AAA")
    one("symbols", [{"symbol": "A" + chr(65 + k), "name": ""} for k in range(21)])
    one("symbols.0", {"symbol": "AAA"}, "symbols.0.name")
    one("symbols.0.name", "이름\n")
    for value in ("aaa", "TOOLONG", "AA A", "../A", "AAA\n", "005930", None, 5):
        one("symbols.0.symbol", value)
    for value in ("AAA", "00593", "A05930", "0059300"):
        one("symbols.0.symbol", value, base=make_raw("KR", symbols=("005930",)))
    twice = make_raw(symbols=("AAA", "BBB", "AAA"))
    check("거부: 같은 종목 두 번", set(errors_of(twice)) == {"symbols.2.symbol"})
    same = make_raw(on=("vwap_reversion", "swing_repeat"), methods__swing_repeat__priority=1)
    check("거부: 켠 기법끼리 같은 우선순위", set(errors_of(same)) == {"methods.swing_repeat.priority"})
    same["methods"]["swing_repeat"]["on"] = False
    check("꺼 둔 기법과는 같아도 됨", not errors_of(same))
    missing = make_raw()
    del missing["limits"]["daily_loss_pct"], missing["methods"]["vwap_reversion"]["params"]["m_pct"]
    check("거부: 빠진 칸", set(errors_of(missing)) == {"limits.daily_loss_pct", "methods.vwap_reversion.params.m_pct"})
    texts = [e.message for e in validate_config(missing)[1]]
    check("빠진 칸은 화면에 보이는 이름으로", all(not t.startswith(":") and "_pct" not in t for t in texts), str(texts))
    several = make_raw(limits__max_positions=0, cost__tax_sell_pct=3, bar="1h")
    check("틀린 칸을 한꺼번에 모두 알림", set(errors_of(several)) == {"limits.max_positions", "cost.tax_sell_pct", "bar"})
    for value in (None, [], "설정", 5, {}, {"market": ["US"], "kind": {}}, {"market": "JP", "kind": "paper"}):
        check(f"거부: 설정 전체가 {value!r}", errors_of(value))

    real = make_raw(kind="real")
    one("guards.stop_loss.on", False, base=real)
    one("notify", "summary", base=real)
    one("id", "p_00000001", base=real)
    for value in (0, -1, nan, True, 30_001):
        one("real_limits.max_order_amount", value, base=real)
    one("real_limits.budget_total", 0, base=real)
    one("real_limits.allow_shared_symbols", 1, base=real)
    one("real_limits.emergency_stop.gap_pct", 0.4, base=real)
    one("real_limits.emergency_stop", None, base=real)
    one("real_limits.extra", 1, base=real)
    one("real_limits", None, base=real)
    check("거부: 가상 계좌에 실거래 한도", errors_of({**make_raw(), "real_limits": real["real_limits"]}))
    paper = make_raw()
    paper["guards"]["stop_loss"]["on"] = False
    check("가상은 손절을 끌 수 있음", not errors_of(paper))

    base = METHODS["vwap_reversion"].spec

    class TwoLines:
        spec = replace(base, id="test_lines", name="시험용 두 선", check_params=slow_above_fast, params=(
            ParamSpec("fast", "빠른 선", "int", 20, 5, 100), ParamSpec("slow", "느린 선", "int", 60, 20, 250)))

    METHODS["test_lines"] = TwoLines()
    try:
        path = "methods.test_lines.params.slow"
        for fast, slow, ok in ((20, 21, True), (30, 30, False), (31, 30, False)):
            found = errors_of(make_raw(methods__test_lines__params__fast=fast, methods__test_lines__params__slow=slow))
            check(f"빠른 선 {fast}, 느린 선 {slow}: {'통과' if ok else '거부'}", set(found) == (set() if ok else {path}), str(found))
        found = errors_of(make_raw(methods__test_lines__params__fast="x", methods__test_lines__params__slow=30))
        check("한쪽이 숫자가 아니면 그 칸만 알림", set(found) == {"methods.test_lines.params.fast"})
    finally:
        del METHODS["test_lines"]

    banned = [m for m in MESSAGES if not m or any(w in m.split("(입력값")[0] for w in h.BANNED_WORDS) or not any("가" <= ch <= "힣" for ch in m)]
    check(f"틀린 이유 {len(set(MESSAGES))}가지가 모두 쉬운 한글", not banned, str(banned[:3]))
    MESSAGES.clear()


def test_edges():
    """3. 값 범위의 양 끝은 통과하고, 그 설정으로 판단해도 오류가 없음"""
    def every(market, pick):
        raw = make_raw(market, symbols=("AAA",) if market == "US" else ("005930",), on=tuple(METHODS))
        groups = [(raw["limits"], cs.LIMIT_SPECS), (raw["cost"], cs.COST_SPECS)]
        groups += [(raw["methods"][k]["params"], m.spec.params) for k, m in METHODS.items()]
        groups += [(raw["filters"][k]["params"], f.spec.params) for k, f in FILTERS.items()]
        groups += [(raw["guards"][k]["params"], g.params) for k, g in GUARDS.items()]
        for target, specs in groups:
            for spec in specs:
                if spec.kind in ("int", "float"):
                    target[spec.key] = pick(spec)
        for section in ("filters", "guards"):
            for item in raw[section].values():
                item["on"] = True
        for key, method in METHODS.items():         # 값끼리의 관계 때문에 틀린 것은 기본값으로 되돌립니다
            if method.spec.check_params(raw["methods"][key]["params"], 5):
                raw["methods"][key]["params"] = default_config("paper", market)["methods"][key]["params"]
        return raw

    for label, pick in (("가장 작은 값", lambda s: s.min), ("가장 큰 값", lambda s: s.max)):
        for market in ("US", "KR"):
            raw = every(market, pick)
            cfg, errors = validate_config(raw)
            check(f"{label} ({market}) 통과", cfg is not None, str(errors))
            days = [h.market_day(d, market) for d in h.trading_dates(3)]
            symbol = cfg.symbols[0].symbol
            bars = h.walk(9, days, price=100.0 if market == "US" else 70_000.0)
            h.simulate(cfg, {symbol: bars}, days, cash=1e8)
            check(f"{label} ({market}) 으로 사흘을 돌려도 오류 없음", True)


def test_risk():
    """4. 비밀번호가 필요한 변경"""
    base = make_raw(kind="real", symbols=("AAA", "BBB"))
    base["real_limits"]["emergency_stop"]["on"] = True
    base["guards"]["trailing"]["on"] = True
    before, errors = validate_config(base)
    assert before, errors

    def risks(**changes):
        raw = copy.deepcopy(base)
        for path, value in changes.items():
            *parents, last = path.split("__")
            target = raw
            for part in parents:
                target = target[part]
            target[last] = value
        after, errors = validate_config(raw)
        assert after, errors
        return risk_increases(before, after)

    more = [*base["symbols"], {"symbol": "CCC", "name": ""}]
    needed = {
        "기법 켜기": dict(methods__swing_repeat__on=True), "종목 추가": dict(symbols=more),
        "총액 올리기": dict(real_limits__budget_total=10_001), "1회 금액 올리기": dict(real_limits__max_order_amount=5_001),
        "종목 수 올리기": dict(limits__max_positions=4), "비중 올리기": dict(limits__position_pct=21),
        "하루 손실 한도 올리기": dict(limits__daily_loss_pct=5.5), "1시간 주문 상한 올리기": dict(limits__orders_per_hour=21),
        "하루 주문 상한 올리기": dict(limits__orders_per_day=61), "예비 현금 줄이기": dict(limits__cash_reserve_pct=4),
        "손절 넓히기": dict(guards__stop_loss__params__pct=3.1), "밤을 넘기는 손절 넓히기": dict(guards__stop_loss__params__overnight_pct=9),
        "거르개 끄기": dict(filters__liquidity__on=False), "지키기 끄기": dict(guards__flatten__on=False),
        "내가 가진 종목도 사기": dict(real_limits__allow_shared_symbols=True), "비상 손절 끄기": dict(real_limits__emergency_stop__on=False),
        "비상 손절 간격 넓히기": dict(real_limits__emergency_stop__gap_pct=2), "기법 값": dict(methods__vwap_reversion__params__n_pct=2.0),
        "기법 값(참/거짓)": dict(methods__vwap_reversion__params__no_loss_take_profit=False),
        "꺼 둔 기법의 값(산 종목을 팔 때 씀)": dict(methods__swing_repeat__params__up_pct=9),
        "거르개 값": dict(filters__liquidity__params__min_value=0), "지키기 값": dict(guards__flatten__params__scope="all"),
        "따라가는 손절 값": dict(guards__trailing__params__trail_pct=9), "판단 봉": dict(bar="1m"),
        "살 때 수수료 낮추기": dict(cost__fee_buy_pct=0), "팔 때 수수료 낮추기": dict(cost__fee_sell_pct=0.05), "체결 오차 낮추기": dict(cost__slippage_side_pct=0),
        "주문 간격 줄이기": dict(limits__reprice_min_sec=60), "주문을 바꿀 차이 줄이기": dict(limits__reprice_pct=0.05),
    }
    for label, changes in needed.items():
        got = risks(**changes)
        MESSAGES.extend(got)
        check(f"필요: {label}", len(got) == 1, str(got))
    named = [*base["symbols"], {"symbol": "CCC", "name": "예시화학"}]
    got = risks(real_limits__budget_total=10_001) + risks(symbols=named)
    check("금액은 돈 표시로, 종목은 이름으로", got == ["봇에게 맡길 총액 올리기: $10,000.00 → $10,001.00", "종목 추가: 예시화학"], str(got))
    everything = {k: v for changes in needed.values() for k, v in changes.items()}
    # 비상 손절은 끄면 간격이 뜻이 없고, 거래대금 거르개도 끄면 값이 뜻이 없음. 마감 정리도 마찬가지
    check("한꺼번에 바꿔도 모두 알림", len(risks(**everything)) == len(needed) - 3, str(len(risks(**everything))))

    free = {
        "이름": dict(name="새 이름"), "기법 끄기": dict(methods__vwap_reversion__on=False), "종목 빼기": dict(symbols=base["symbols"][:1]),
        "총액 내리기": dict(real_limits__budget_total=9_000), "종목 수 내리기": dict(limits__max_positions=2),
        "예비 현금 늘리기": dict(limits__cash_reserve_pct=10), "손절 좁히기": dict(guards__stop_loss__params__pct=2),
        "지키기 켜기": dict(guards__take_profit__on=True), "주문 상한 내리기": dict(limits__orders_per_hour=5),
        "수수료 올리기": dict(cost__fee_buy_pct=0.2, cost__tax_sell_pct=0.1), "주문 간격 늘리기": dict(limits__reprice_min_sec=600, limits__reprice_pct=1),
    }
    for label, changes in free.items():
        check(f"필요 없음: {label}", risks(**changes) == [], str(risks(**changes)))
    check("바뀐 것이 없으면 빈 목록", risks() == [])
    less = copy.deepcopy(base)
    del less["methods"]["swing_repeat"]
    check("설정에 없던 기법이 꺼진 기본값으로 생기는 것은 변경이 아님", risk_increases(validate_config(less)[0], before) == [])
    raw = copy.deepcopy(base)
    raw["methods"]["swing_repeat"]["on"] = True
    check("설정에 없던 기법을 켜면 알림", risk_increases(validate_config(less)[0], validate_config(raw)[0]) == ["기법 켜기: 사팔사팔"])
    check("문장이 쉬운 한글", all(not any(w in m for w in h.BANNED_WORDS) for m in MESSAGES), str(MESSAGES))
    print("      예: " + " / ".join(MESSAGES[:3] + MESSAGES[-4:-1]))


if __name__ == "__main__":
    sys.exit(h.finish([test_defaults, test_rejects, test_edges, test_risk]))
