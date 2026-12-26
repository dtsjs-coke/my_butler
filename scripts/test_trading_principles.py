"""
공개 '판단 원리' 페이지의 격리와 예시 자료 검증 (설계 11·13장, ADR-0023). 네트워크·운영 data/ 를 쓰지 않습니다.

실행: PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_trading_principles.py
"""
import ast
import builtins
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False  # 테스트는 .env 를 읽지 않음
os.environ["BUTLER_API_TOKEN"] = "test-principles-token"

import test_vwap_reliability as h  # noqa: E402  (VWAP DATA_DIR 임시화 + 운영 data/ 해시)

NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import config.config_manager as conf  # noqa: E402

TMP = tempfile.mkdtemp(prefix="principles_test_")
conf.QUEUE_FILE = os.path.join(TMP, "reservations.json")

import api.flask_app as fa  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

import build_principles_data as builder  # noqa: E402

check = h.check
STATIC = os.path.join(PROJECT_ROOT, "api", "static", "trading")
DATA_FILE = os.path.join(STATIC, "principles-data.js")
FORBIDDEN = ("/api/", "/vwap/api", "fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "sendBeacon")


def anon():
    return fa.app.test_client()


def admin():
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return client


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def load_data():
    text = read(DATA_FILE)
    return json.JSONDecoder().raw_decode(text[text.index("window.PRINCIPLES_DATA = ") + 25:])[0]


def test_route():
    print("\n1. 로그인 없이 열리고, 로그인해도 같음")
    first = anon().get("/principles")
    check("비로그인 200", first.status_code == 200)
    def page(response):         # 요청마다 다른 스크립트 허가 값만 빼고 비교
        return re.sub(rb'nonce="[^"]+"', b"", response.data)

    check("로그인해도 바이트까지 같음", page(admin().get("/principles")) == page(first))
    check("쿠키를 만들지 않음", "Set-Cookie" not in first.headers)

    tree = ast.parse(read(os.path.join(PROJECT_ROOT, "api", "principles.py")))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module)
    check("api/principles.py 는 flask 만 import", imported == ["flask"], imported)

    opened = []
    real_open, real_io_open, real_os_open = builtins.open, io.open, os.open

    def watch(real):
        def inner(file, *a, **k):
            opened.append(str(file))
            return real(file, *a, **k)
        return inner

    fa.app.jinja_env.cache.clear()      # 틀을 다시 읽게 해서, 열기 감시가 실제로 동작하는지도 봄
    with mock.patch.object(builtins, "open", watch(real_open)), mock.patch.object(io, "open", watch(real_io_open)), \
            mock.patch.object(os, "open", watch(real_os_open)):
        status = admin().get("/principles").status_code
    normal = [os.path.abspath(p).replace("\\", "/").lower() for p in opened]
    data_dir = os.path.join(PROJECT_ROOT, "data").replace("\\", "/").lower() + "/"
    private = [p for p in normal if p.startswith(data_dir) or os.path.basename(p).startswith(".env")
               or p.startswith(h.TMP_DIR.replace("\\", "/").lower())]
    check("열기 감시가 동작함(틀 파일이 보임)", status == 200 and any(p.endswith("principles.html") for p in normal), normal)
    check("그리는 동안 data/·.env 를 열지 않음", not private, private)


def test_scripts():
    print("\n2. 페이지와 스크립트에 통신 코드·비공개 주소 없음")
    html = anon().get("/principles").get_data(as_text=True)
    sources = re.findall(r'<script[^>]*\ssrc="([^"]+)"', html)
    check("바깥 주소의 스크립트 없음", not [s for s in sources if not s.startswith("/static/")], sources)
    used = [s.split("?")[0] for s in sources if s.startswith("/static/trading/")]
    check("페이지가 예시 자료를 불러옴", "/static/trading/principles-data.js" in used, sources)
    stored = ["/static/trading/" + n for n in os.listdir(STATIC) if n.startswith("principles") and n.endswith(".js")]
    check("HTML 에 통신 코드·비공개 주소 없음", not [w for w in FORBIDDEN if w in html],
          [w for w in FORBIDDEN if w in html])
    for url in sorted(set(used + stored)):
        response = anon().get(url)
        text = response.get_data(as_text=True)
        response.close()
        found = [w for w in FORBIDDEN if w in text]
        check(f"{url}: 200 + 통신 코드·비공개 주소 없음", response.status_code == 200 and not found, found)


def test_headers():
    print("\n3. 보안 헤더(CSP)")
    def csp(path):
        return anon().get(path).headers.get("Content-Security-Policy", "")

    page = csp("/principles")
    check("/principles: connect-src 'none'", "connect-src 'none'" in page, page)
    check("/principles: 외부 스크립트 주소 없음", "https://" not in page, page)
    for path in ("/", "/news", "/liquor", "/trains", "/nope"):
        policy = csp(path)
        check(f"{path}: 외부 주소 없음 + connect-src 제한 없음",
              "https://" not in policy and "connect-src" not in policy and "script-src 'self'" in policy, policy)
    check("/settlement 만 cdnjs", "https://cdnjs.cloudflare.com" in csp("/settlement") and "tradingview" not in csp("/settlement"))
    check("tradingview 를 허용하는 화면 없음", all("tradingview" not in csp(p) for p in ("/vwap/", "/vwap/legacy", "/vwap/real")))
    templates = os.path.join(PROJECT_ROOT, "api", "templates")
    used = {(name, src.split("/")[2]) for name in os.listdir(templates)
            for src in re.findall(r'<script[^>]*\ssrc="(https://[^"]+)"', read(os.path.join(templates, name)))}
    check("외부 스크립트를 쓰는 화면이 CSP 와 맞음",
          used == {("settlement.html", "cdnjs.cloudflare.com")}, used)


def same(a, b, where="data"):
    """글자와 구조는 완전히, 숫자는 1e-4 이내."""
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return None if abs(a - b) <= 1e-4 else f"{where}: {a} != {b}"
    if type(a) is not type(b):
        return f"{where}: 모양이 다름"
    if isinstance(a, dict):
        if list(a) != list(b):
            return f"{where}: 칸이 다름"
        return next(filter(None, (same(a[k], b[k], f"{where}.{k}") for k in a)), None)
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{where}: 길이가 다름"
        return next(filter(None, (same(x, y, f"{where}[{n}]") for n, (x, y) in enumerate(zip(a, b)))), None)
    return None if a == b else f"{where}: {a!r} != {b!r}"


def test_data():
    print("\n4. 예시 자료")
    data = load_data()
    size = len(read(DATA_FILE).encode("utf-8"))
    check("600KB 이하", size <= 600 * 1024, size)
    again = json.loads(json.dumps(builder.build_data()))
    difference = same(data, again)
    check("지금 코드로 다시 만들면 같음", difference is None, difference)
    text = read(DATA_FILE)
    codes = re.findall(r"\b(?:AAA|AAPL|TSLA|NVDA|SOXL|TQQQ|QQQ|SPY|[0-9]{6})\b", text)
    check("실제 종목 코드 모양 없음", not codes, sorted(set(codes))[:5])
    check("기법 11 · 거르개 5 · 지키기 6", (len(data["methods"]), len(data["filters"]), len(data["guards"])) == (11, 5, 6))

    sentences = data["sentences"]
    rules = [(kind, entry) for kind in ("filters", "guards") for entry in data[kind]]
    remade = [(f"{kind}:{entry['id']}", same(entry["example"].get("without"), new["example"].get("without")))
              for kind, entry in rules for new in again[kind] if new["id"] == entry["id"]]
    check("without 도 지금 코드로 다시 만들면 같음", len(remade) == len(rules) and not [r for r in remade if r[1]],
          [r for r in remade if r[1]][:3])
    check("규칙을 끄면 체결이 달라짐", all(e["example"]["without"]["fills"] != e["example"]["fills"] for _, e in rules))
    wrong = []
    for kind, entry in rules:
        ex = entry["example"]
        for fill in ex["without"]["fills"]:
            bar = ex["bars"][fill["i"]]
            if not bar[3] - 1e-6 <= fill["price"] <= bar[2] + 1e-6 or not all(0 <= n < len(sentences) for n in fill["reason"]):
                wrong.append(f"{kind}:{entry['id']} {fill['i']}")
    check("without 의 체결가·문장 번호가 맞음", not wrong, wrong[:5])
    for spec in data["methods"]:
        check(f"{spec['id']}: 잘된 예·안된 예", [e["id"] for e in spec["examples"]] == ["good", "bad"])
    check("잘된 예는 안된 예보다 결과가 좋음",
          all(m["examples"][0]["result"]["profit_pct"] > m["examples"][1]["result"]["profit_pct"] for m in data["methods"]))

    def merged():
        """(정의, 이름, 예시). variants 는 파일 맨 위 설명의 규칙대로 합칩니다."""
        for spec in data["methods"]:
            for ex in spec["examples"]:
                yield spec, f"{spec['id']}/{ex['id']}", ex
            variants = spec["variants"]
            if not variants:
                continue
            base = spec["examples"][0]
            for key, item in variants["items"].items():
                made = {**base, **item}
                made["steps"] = [{**old, **new} for old, new in zip(base["steps"], item.get("steps") or base["steps"])]
                lines = {line["key"]: line for line in item.get("lines", [])}
                made["lines"] = [lines.get(line["key"], line) for line in base["lines"]]
                yield spec, f"{spec['id']}/{key}", made
        for kind in ("filters", "guards"):
            for entry in data[kind]:
                yield entry, f"{kind}:{entry['id']}", entry["example"]

    broken = []
    for spec, name, ex in merged():
        count = len(ex["bars"])
        if len(ex["steps"]) != count or any(len(line["values"]) != count for line in ex["lines"]):
            broken.append(f"{name} 길이")
        numbers = [n for r in ex["reasons"] for n in r] + [n for f in ex["fills"] for n in f["reason"]]
        if not all(0 <= n < len(sentences) for n in numbers) or not all(ex["reasons"]):
            broken.append(f"{name} 문장 번호")
        for i, step in enumerate(ex["steps"]):
            if not 0 <= step["r"] < len(ex["reasons"]):
                broken.append(f"{name} {i} 문장")
            if not all(0 <= row[0] < len(spec["check_defs"]) for row in step["c"]):
                broken.append(f"{name} {i} 검사 번호")
        for fill in ex["fills"]:
            bar = ex["bars"][fill["i"]]
            if not bar[3] - 1e-6 <= fill["price"] <= bar[2] + 1e-6:
                broken.append(f"{name} 체결가 {fill['price']}")
    check("모든 예(설정값 조합 포함)의 번호·길이·체결가가 맞음", not broken, broken[:5])

    said = re.compile(r"VWAP\(\$([\d.]+)\)보다 ([\d.]+)% (높은|낮은) 가격에 [가-힣]+니다\. 지정가 \$([\d.]+)\.")
    seen, wrong = {"높은": 0, "낮은": 0}, []
    for _, name, ex in merged():
        for i, step in enumerate(ex["steps"]):
            found = said.search(" ".join(sentences[n] for n in ex["reasons"][step["r"]]))
            if not found:
                continue
            average, pct, way, price = float(found[1]), float(found[2]), found[3], float(found[4])
            seen[way] += 1
            if abs(average * (1 + (pct if way == "높은" else -pct) / 100) - price) > 0.02:
                wrong.append(f"{name} {i} {found[0]}")
    check(f"문장 속 VWAP 과 지정가가 서로 맞음(파는 문장 {seen['높은']}, 사는 문장 {seen['낮은']})",
          min(seen.values()) > 50 and not wrong, wrong[:3])

    variants = data["methods"][0]["variants"]
    keys = {f"{n:g}|{m:g}|{s:g}" for n in variants["n"] for m in variants["m"] for s in variants["stop"]}
    check("설정값 조합 27가지", set(variants["items"]) == keys and len(keys) == 27)


def main():
    for fn in (test_route, test_scripts, test_headers, test_data):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            traceback.print_exc()
    print("\n5. 안전")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print(f"\n 결과: {passed}/{len(h.RESULTS)} 통과")
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
