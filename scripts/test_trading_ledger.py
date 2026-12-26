"""
장부와 저장(core/trading/ledger.py, storage.py) 검증 — 임시 폴더만 쓰고 네트워크·운영 data/ 를 쓰지 않습니다. 설계 7.2, 12.5장.

  1. 설계 문서의 예와 같은 숫자   2. 거부해야 하는 사건   3. 같은 ref 는 한 번만   4. 나눠 체결·reset·adjust·성적
  5. 원자적 저장                  6. 깨진 파일(마지막 줄 / 중간 줄 / 번호 건너뜀)

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_ledger.py
"""
import copy
import io
import json
import os
import shutil
import sys
import tempfile
from unittest import mock

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import test_trading_engine as h  # noqa: E402
from core.trading import ledger, storage  # noqa: E402
from core.trading.ledger import LedgerError, LedgerState  # noqa: E402
from core.trading.storage import CorruptFileError  # noqa: E402

check, raises = h.check, h.raises
TMP = tempfile.mkdtemp(prefix="trading_ledger_test_")

OPEN = {"ts": 1, "type": "open", "cash": 10_000}


def buy(qty=12, price=99.42, fee=1.19, symbol="AAA", ref="o_1:12", method="vwap_reversion", **more):
    return {"ts": 2, "type": "buy", "symbol": symbol, "qty": qty, "price": price, "fee": fee, "tax": 0, "method": method,
            "day": "2026-01-05", "reason_code": "ENTRY", "reason": "샀습니다", "ref": ref, "method_stop": None, **more}


def sell(qty=12, price=100.80, fee=1.21, symbol="AAA", ref="o_2:12", code="METHOD_EXIT", **more):
    return {"ts": 3, "type": "sell", "symbol": symbol, "qty": qty, "price": price, "fee": fee, "tax": 0,
            "day": "2026-01-05", "reason_code": code, "reason": "팔았습니다", "ref": ref, **more}


def path_of(name):
    return os.path.join(TMP, name)


def write(name, data):
    with open(path_of(name), "wb") as f:
        f.write(data)
    return path_of(name)


def copies(name):
    return [f for f in os.listdir(TMP) if f.startswith(name + ".corrupt-")]


def test_example():
    """1. 설계 문서의 예"""
    path = path_of("example.jsonl")
    state = LedgerState()
    lines = []
    for event in (OPEN, buy(), sell()):
        state, line = ledger.record(path, state, event, sync=True)
        lines.append(line)
    check("산 뒤 현금 8,805.77", lines[1]["cash_after"] == 8805.77, str(lines[1]))
    check("판 뒤 손익 14.16, 현금 10,014.16", (lines[2]["pnl"], lines[2]["cash_after"]) == (14.16, 10_014.16), str(lines[2]))
    check("번호가 1부터 이어짐", [line["seq"] for line in lines] == [1, 2, 3])
    loaded, events, dropped = ledger.load(path)
    check("파일에서 다시 계산해도 같은 상태", loaded == state and events == lines and not dropped)
    check("없는 파일은 빈 장부", ledger.load(path_of("none.jsonl")) == (LedgerState(), [], False))
    held = ledger.replay([OPEN, buy(method_stop=95.0)]).positions["AAA"]
    check("보유 기록(산 기법, 산 날, 손절선, 수수료)을 되살림",
          (held.method_id, held.entry_day, held.method_stop, held.cost_buy, held.entry_ts) == ("vwap_reversion", "2026-01-05", 95.0, 1.19, 2))
    last = state.last_exit["AAA"]
    check("마지막으로 판 기록도 되살림", (last.price, last.day, last.reason_code, last.method_id)
          == (100.80, "2026-01-05", "METHOD_EXIT", "vwap_reversion"))


def test_rejects():
    """2. 거부해야 하는 사건"""
    state = ledger.replay([OPEN, buy()])
    frozen = copy.deepcopy(state)
    bad = {
        "돈보다 많이 삼": buy(qty=1000, ref="x"), "수수료 때문에 모자람": buy(qty=1, price=8805.0, fee=1.0, ref="x"),
        "가진 것보다 많이 팜": sell(qty=13), "없는 종목을 팜": sell(symbol="BBB"),
        "가진 돈보다 많이 뺌": {"ts": 3, "type": "withdraw", "amount": 8805.78},
        "음수 입금": {"ts": 3, "type": "deposit", "amount": -5}, "수량 0": buy(qty=0, ref="x"),
        "음수 수량": sell(qty=-1), "가격 NaN": sell(price=float("nan")), "수수료 무한대": sell(fee=float("inf")),
        "수량이 참/거짓": sell(qty=True), "가격이 글자": sell(price="100"), "음수 수수료": sell(fee=-1),
        "ref 없음": {k: v for k, v in sell().items() if k != "ref"}, "거래일 없음": {k: v for k, v in sell().items() if k != "day"},
        "모르는 종류": {"ts": 3, "type": "gift", "amount": 5}, "두 번째 시작": OPEN, "번호 건너뜀": sell(seq=4),
        "번호 되돌아감": sell(seq=2), "시각 없음": {"type": "deposit", "amount": 5}, "묶음이 아님": [1],
        "적힌 손익이 계산과 다름": sell(pnl=99.0), "적힌 현금이 계산과 다름": sell(cash_after=1.0),
    }
    path = path_of("reject.jsonl")
    for label, event in bad.items():
        check(f"거부: {label}", raises(LedgerError, lambda: ledger.apply(state, event))
              and raises(LedgerError, lambda: ledger.record(path, state, event)))
    check("거부한 사건은 상태도 파일도 바꾸지 않음", state == frozen and not os.path.exists(path))
    check("시작 기록 없이 다른 사건은 거부", raises(LedgerError, lambda: ledger.replay([buy()])))
    check("가진 돈을 전부 빼는 것은 됨", ledger.apply(state, {"ts": 3, "type": "withdraw", "amount": 8805.77}).cash == 0)
    ledger.apply(state, sell())
    check("apply 는 입력을 바꾸지 않음", state == frozen)
    with mock.patch.object(ledger, "append_jsonl", side_effect=OSError("디스크 가득")):
        check("저장에 실패하면 예외이고 상태는 그대로", raises(OSError, lambda: ledger.record(path, state, sell())) and state == frozen)


def test_same_ref():
    """3. 같은 ref 는 한 번만"""
    path = path_of("ref.jsonl")
    state = LedgerState()
    for event in (OPEN, buy(), sell()):
        state, _ = ledger.record(path, state, event)
    again, line = ledger.record(path, state, sell())
    check("이미 적은 체결은 다시 적지 않음", line is None and again == state and len(ledger.load(path)[1]) == 3)
    state, _, _ = ledger.load(path)
    again, line = ledger.record(path, state, buy())
    check("파일에서 다시 읽은 뒤(재시작)에도 마찬가지", line is None and again == state)
    twice = ledger.replay([OPEN, buy(), buy(), sell()])
    check("파일에 두 번 들어 있어도 한 번만 셈", twice.cash == state.cash and twice.seq == 4)
    after_reset = ledger.replay([OPEN, buy(), {"ts": 4, "type": "reset", "cash": 500}, buy()])
    check("새로 시작한 뒤에도 옛 체결은 다시 세지 않음", after_reset.cash == 500 and not after_reset.positions)


def test_partial_and_stats():
    """4. 나눠 체결, reset, adjust, 성적"""
    state = ledger.replay([OPEN, buy(10, 100.0, 1.0, ref="a:10"), buy(30, 104.0, 3.0, ref="a:40")])
    held = state.positions["AAA"]
    check("나눠 산 것은 평균 가격으로 합침", (held.qty, held.entry_price, held.cost_buy) == (40, 103.0, 4.0))
    state = ledger.apply(state, sell(10, 105.0, 1.0, ref="b:10"))
    check("일부만 팔면 산 수수료도 나눠 셈", state.realized_pnl == 18.0 and state.positions["AAA"].cost_buy == 3.0
          and state.positions["AAA"].qty == 30)

    events = [
        OPEN, buy(10, 100.0, 1.0, ref="1"), sell(4, 110.0, 0.5, ref="2"), sell(6, 99.0, 0.5, ref="3"),     # 합치면 이익
        buy(10, 100.0, 0.0, "BBB", "4", "swing_repeat"), sell(10, 90.0, 0.0, "BBB", "5", "STOP_LOSS"),      # 손해
        buy(5, 100.0, 0.0, "AAA", "6", "swing_repeat"), sell(5, 100.0, 0.0, "AAA", "7"),                    # 본전 = 이익 아님
        buy(5, 100.0, 0.0, "AAA", "8", "swing_repeat"),
    ]
    got = ledger.stats(events)
    total = got["total"]
    check("청산 3번, 이익 1번, 승률 33.3%", (total["closes"], total["wins"], total["win_rate_pct"]) == (3, 1, 33.3), str(total))
    check("손익과 비용", (total["pnl"], total["cost"]) == (32.0 - 100.0, 2.0), str(total))
    check("기법별", (got["by_method"]["vwap_reversion"]["pnl"], got["by_method"]["swing_repeat"]["closes"]) == (32.0, 2), str(got["by_method"]))
    check("종목별", (got["by_symbol"]["BBB"]["pnl"], got["by_symbol"]["AAA"]["closes"]) == (-100.0, 2))
    check("가격을 주지 않으면 안 판 것의 손익은 0", total["open_pnl"] == 0)
    held = ledger.stats(events, {"AAA": 90.0, "BBB": 1.0})
    check("가격을 주면 안 판 것(5주, 100 → 90)의 손익을 따로", (held["total"]["open_pnl"], held["by_symbol"]["AAA"]["open_pnl"],
          held["by_method"]["swing_repeat"]["open_pnl"], held["by_symbol"]["BBB"]["open_pnl"], held["total"]["pnl"])
          == (-50.0, -50.0, -50.0, 0.0, -68.0), str(held))
    adjusted = [*events, {"ts": 9, "type": "adjust", "symbol": "AAA", "qty": 5, "price": 120.0, "day": "2026-01-05"}]
    after = ledger.replay(adjusted)
    got = ledger.stats(adjusted)["total"]
    check("사용자가 직접 판 것(adjust): 그 가격에 판 것으로 계산하고 청산 수에는 넣지 않음",
          not after.positions and got["pnl"] == 32.0 and got["closes"] == 3)
    reset = [*adjusted, {"ts": 10, "type": "reset", "cash": 700}]
    after = ledger.replay(reset)
    check("reset 뒤에는 돈·보유·성적을 새로 셈", (after.cash, after.invested, after.realized_pnl, after.positions) == (700, 700, 0.0, {})
          and ledger.stats(reset)["total"]["closes"] == 0)
    moved = ledger.replay([OPEN, {"ts": 2, "type": "deposit", "amount": 500}, {"ts": 3, "type": "withdraw", "amount": 200}])
    check("넣고 뺀 돈", (moved.cash, moved.invested) == (10_300, 10_300))
    check("거래가 없으면 승률을 내지 않음", ledger.stats([OPEN])["total"]["win_rate_pct"] is None)


def test_atomic_json():
    """5. 원자적 저장"""
    path = path_of("account.json")
    steps = []
    real_sync, real_replace = os.fsync, os.replace
    with mock.patch.object(storage.os, "fsync", side_effect=lambda fd: (steps.append("fsync"), real_sync(fd))[1]), \
            mock.patch.object(storage.os, "replace", side_effect=lambda a, b: (steps.append("replace"), real_replace(a, b))[1]):
        storage.write_json(path, {"이름": "연습", "n": 1})
    check("임시 파일에 쓰고 fsync 한 다음 바꿔치기", steps == ["fsync", "replace"])
    check("다시 읽으면 같은 내용", storage.read_json(path) == {"이름": "연습", "n": 1})
    with mock.patch.object(storage.os, "replace", side_effect=OSError("실패")):
        failed = raises(OSError, lambda: storage.write_json(path, {"n": 2}))
    check("바꿔치기에 실패하면 옛 내용이 남고 임시 파일도 치움", failed and storage.read_json(path)["n"] == 1
          and not [f for f in os.listdir(TMP) if f.endswith(".tmp")])
    check("NaN 은 저장하지 않음", raises(ValueError, lambda: storage.write_json(path, {"n": float("nan")}))
          and storage.read_json(path)["n"] == 1)
    check("없는 파일은 None", storage.read_json(path_of("none.json")) is None)
    for name, data in (("cut.json", b'{"n": 1'), ("nan.json", b'{"n": NaN}'), ("list.json", b"[1]"), ("empty.json", b""), ("bytes.json", b"\xff\xfe\x00")):
        broken = write(name, data)
        ok = raises(CorruptFileError, lambda: storage.read_json(broken)) and raises(CorruptFileError, lambda: storage.read_json(broken))
        with open(broken, "rb") as f:
            kept = f.read() == data
        check(f"깨진 {name}: 예외, 사본 하나, 원본은 그대로", ok and kept and len(copies(name)) == 1, str(copies(name)))


def test_broken_lines():
    """6. 깨진 장부 파일"""
    good = [{"seq": 1, **OPEN}, {"seq": 2, **buy()}, {"seq": 3, **sell()}]
    lines = [json.dumps(e, ensure_ascii=False).encode() for e in good]
    for label, tail in (("잘린 줄", lines[2][:40]), ("잘린 줄 + 줄바꿈", lines[2][:40] + b"\n"), ("0으로 채워진 줄", b"\x00" * 64),
                        ("글자가 깨진 줄", b'{"seq":3,"x":"\xed\x95'), ("묶음이 아닌 줄", b"123\n")):
        name = f"tail{len(tail)}.jsonl"
        path = write(name, lines[0] + b"\n" + lines[1] + b"\n" + tail)
        state, events, dropped = ledger.load(path)
        check(f"{label}: 마지막 줄만 버리고 사본을 남김", dropped and events == good[:2] and len(copies(name)) == 1)
        state, line = ledger.record(path, state, sell())
        check(f"{label}: 그 뒤에 이어 적을 수 있음", line["seq"] == 3 and ledger.load(path)[1:] == ([*good[:2], line], False))

    path = write("nonewline.jsonl", lines[0] + b"\n" + lines[1])
    check("줄바꿈만 빠진 온전한 줄은 살림", ledger.load(path)[1:] == (good[:2], False) and not copies("nonewline.jsonl"))
    ledger.record(path, ledger.load(path)[0], sell())
    check("그 뒤에 적어도 줄이 붙지 않음", len(ledger.load(path)[1]) == 3)
    path = write("only.jsonl", lines[0][:10])
    check("한 줄뿐인데 깨졌으면 빈 장부", ledger.load(path) == (LedgerState(), [], True) and os.path.getsize(path) == 0)
    path = write("unread.jsonl", lines[0] + b"\n" + lines[1][:20])
    check("깨진 끝을 정리하지 않고 이어 적으면 거부", raises(CorruptFileError, lambda: storage.append_jsonl(path, {"a": 1})))

    path = os.path.join(TMP, "full.jsonl")                  # 저장 공간이 모자라 한 줄의 앞부분만 써짐
    storage.append_jsonl(path, {"n": 1})
    before = open(path, "rb").read()

    class Half(io.FileIO):
        def write(self, data):
            return super().write(data[:len(data) // 2])
    storage.open = lambda p, mode, buffering=-1: Half(p, mode)
    try:
        failed = raises(OSError, lambda: storage.append_jsonl(path, {"n": 2, "text": "가" * 50}))
    finally:
        del storage.open
    check("한 줄을 다 쓰지 못하면 예외이고 파일은 그대로", failed and open(path, "rb").read() == before)
    storage.append_jsonl(path, {"n": 3})
    check("그 뒤에는 이어서 쓸 수 있음", storage.read_jsonl(path) == ([{"n": 1}, {"n": 3}], False))

    for label, middle in (("깨진 줄", lines[1][:30]), ("빈 줄", b""), ("NaN 이 든 줄", b'{"seq":2,"ts":NaN}')):
        name = f"middle{len(middle)}.jsonl"
        data = lines[0] + b"\n" + middle + b"\n" + lines[2] + b"\n"
        path = write(name, data)
        try:
            ledger.load(path)
            message = ""
        except CorruptFileError as e:
            message = str(e)
        with open(path, "rb") as f:
            kept = f.read() == data
        check(f"중간의 {label}: 읽기를 멈추고 몇 번째 줄인지 알림, 파일은 그대로", "2번째 줄" in message and kept, message)
    path = write("skip.jsonl", lines[0] + b"\n" + lines[2] + b"\n")
    check("번호가 건너뛰면 멈춤", raises(LedgerError, lambda: ledger.load(path)))


if __name__ == "__main__":
    try:
        code = h.finish([test_example, test_rejects, test_same_ref, test_partial_and_stats, test_atomic_json, test_broken_lines])
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
