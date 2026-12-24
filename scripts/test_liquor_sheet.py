"""
Google 시트 가져오기 검증. 네트워크는 전부 가짜이고 임시 폴더만 사용합니다.

실행:  python scripts/test_liquor_sheet.py
"""
import contextlib
import hashlib
import io
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False  # 테스트는 .env 를 읽지 않음

import test_vwap_reliability as h  # noqa: E402  (VWAP DATA_DIR 임시화 + 운영 data/ 해시)

NET_ATTEMPTS = []


def _blocked_connect(self, address, *a, **k):
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _blocked_connect
socket.socket.connect_ex = _blocked_connect

import requests  # noqa: E402
import api.flask_app as fa  # noqa: E402
from core import liquor_manager as lm  # noqa: E402
from core import liquor_sheet as ls  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

TMP = tempfile.mkdtemp(prefix="liquor_sheet_test_")
lm.LIQUOR_FILE = os.path.join(TMP, "liquor_purchases.json")
lm.BACKUP_FILE = os.path.join(TMP, "liquor_purchases.bak.json")
ls.SHEET_FILE = os.path.join(TMP, "liquor_sheet.json")
check = h.check

DOC_ID = "SheetIdForTest_0123456789-abcdef"
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{DOC_ID}/edit?gid=5#gid=77"


class Response:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.body = body
        self.headers = headers if headers is not None else {"Content-Type": "text/csv"}
        self.closed = False

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def close(self):
        self.closed = True


def redirect(location, status=307):
    return Response(status, headers={"Location": location})


def csv_bytes(*rows):
    lines = ["일자,술이름,가격"] + [",".join(str(v) for v in row) for row in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


def fake_get(*responses):
    calls = []
    queue = list(responses)

    def get(url, **kw):
        calls.append((url, kw))
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    return get, calls


def fetch(*responses):
    """(결과 bytes 또는 SheetError, 호출 목록, 출력)"""
    get, calls = fake_get(*responses)
    out = io.StringIO()
    with mock.patch.object(ls.requests, "get", get), contextlib.redirect_stdout(out):
        try:
            result = ls.fetch_csv(DOC_ID, "0")
        except ls.SheetError as e:
            result = e
    return result, calls, out.getvalue()


def admin():
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    return client


def seed(records):
    if os.path.exists(lm.LIQUOR_FILE):
        os.remove(lm.LIQUOR_FILE)
    lm.save_purchases(records)


def rec(rid, date, name, price, key=None, approx=None):
    return {"id": rid, "date": date, "name_raw": name, "price_krw": price,
            "product_key": key or lm.normalize_product_key(name), "approx_fields": approx or []}


def test_url():
    print("\n1. 주소 해석")
    check("ID·gid 추출(#gid 우선)", ls.parse_sheet_url(SHEET_URL) == (DOC_ID, "77"))
    check("gid 없으면 0", ls.parse_sheet_url(f"https://docs.google.com/spreadsheets/d/{DOC_ID}") == (DOC_ID, "0"))
    bad = [None, "", 1, "http://docs.google.com/spreadsheets/d/" + DOC_ID,
           "https://evil.example/spreadsheets/d/" + DOC_ID,
           "https://docs.google.com.evil.example/spreadsheets/d/" + DOC_ID,
           "https://u@docs.google.com/spreadsheets/d/" + DOC_ID,
           "https://docs.google.com/document/d/" + DOC_ID,
           "https://docs.google.com/spreadsheets/d/short/edit",
           f"https://docs.google.com/spreadsheets/d/{DOC_ID}/edit?gid=abc"]
    check("허용 형식이 아니면 거부", all(ls.parse_sheet_url(u) is None for u in bad),
          [u for u in bad if ls.parse_sheet_url(u)])


def test_fetch():
    print("\n2. 받기")
    ok = csv_bytes(("2026-01-01", "술", 1000))
    good = Response(body=ok)
    result, calls, _ = fetch(redirect("https://doc-0.sheets.googleusercontent.com/x"), good)
    check("googleusercontent 리다이렉트를 따라감", result == ok and len(calls) == 2 and good.closed, result)
    check("자동 리다이렉트 끔·스트리밍·5초/15초",
          all(k["allow_redirects"] is False and k["stream"] is True and k["timeout"] == (5, 15) for _, k in calls))
    check("export 주소 형식", calls[0][0] == f"https://docs.google.com/spreadsheets/d/{DOC_ID}/export?format=csv&gid=0")

    for label, location in (("다른 호스트", "https://evil.example/x"), ("http", "http://docs.google.com/x"),
                            ("비슷한 도메인", "https://evilgoogleusercontent.com/x")):
        result, calls, _ = fetch(redirect(location), Response(body=ok))
        check(f"리다이렉트 거부: {label}", isinstance(result, ls.SheetError) and len(calls) == 1, result)
    result, calls, _ = fetch(redirect("https://docs.google.com/again"))
    check("리다이렉트는 최대 3번", isinstance(result, ls.SheetError) and len(calls) == 4, len(calls))

    private = [Response(body=b"<!DOCTYPE html><html>login</html>", headers={"Content-Type": "text/html; charset=utf-8"}),
               Response(body=b"\n<html>x</html>"), redirect("https://accounts.google.com/ServiceLogin", 302),
               Response(401), Response(403)]
    for i, response in enumerate(private):
        result, calls, _ = fetch(response)
        check(f"비공개 시트 안내 {i + 1}", isinstance(result, ls.SheetError) and str(result) == ls.PRIVATE_MESSAGE
              and result.status == 400 and len(calls) == 1, result)

    result, _, _ = fetch(Response(body=b"a" * (ls.MAX_BYTES + 1)))
    check("2MB 초과 거부", isinstance(result, ls.SheetError) and result.status == 413, str(result)[:40])
    result, _, _ = fetch(Response(body=b"a" * ls.MAX_BYTES))
    check("2MB 는 허용", isinstance(result, bytes) and len(result) == ls.MAX_BYTES)
    result, _, out = fetch(requests.ConnectionError(f"failed /spreadsheets/d/{DOC_ID}"))
    check("연결 오류 문구·로그에 ID 없음", isinstance(result, ls.SheetError) and DOC_ID not in str(result) + out, out)


def test_merge():
    print("\n3. 전체 교체 때 이어받기")
    seed([rec("old1", "2026-01-01", "발렌타인 17", 1000, key="발렌타인 17년", approx=["date"]),
          rec("old2", "2026-01-01", "발렌타인 17", 1000, key="발렌타인 17년", approx=["price_krw"]),
          rec("old3", "2026-01-02", "사라질 술", 5000)])
    content = csv_bytes(("2026-01-01", "발렌타인 17", 1000), ("2026-01-01", "발렌타인 17", 1000),
                        ("2026-01-01", "발렌타인 17", 1000), ("2026-03-03", "발렌타인 17", 2000))
    before = open(lm.LIQUOR_FILE, "rb").read()
    status, body = lm.import_csv(content, True, "replace")
    check("미리보기: 추가 2 / 사라짐 1, 저장 안 함", status == 200 and body["added_count"] == 2
          and body["removed_count"] == 1 and body["removed"] == [{"date": "2026-01-02", "name_raw": "사라질 술", "price_krw": 5000}]
          and open(lm.LIQUOR_FILE, "rb").read() == before, body)
    status, body = lm.import_csv(content, False, "replace")
    records = lm.load_purchases()
    ids = [r["id"] for r in records]
    check("id·대략 표시를 순서대로 하나씩 이어받음", ids[:2] == ["old1", "old2"] and len(set(ids)) == 4
          and [r["approx_fields"] for r in records] == [["date"], ["price_krw"], [], []], (ids, records))
    check("합친 이름(product_key) 유지(새 행 포함)", {r["product_key"] for r in records} == {"발렌타인 17년"}, records)
    check("직전 목록 백업", open(lm.BACKUP_FILE, "rb").read() == before)

    seed([rec("a", "2026-01-01", "술", 1, key="합친 이름")])
    r = admin().post("/api/liquor_purchases/import", data={
        "file": (io.BytesIO(csv_bytes(("2026-02-02", "술", 9))), "a.csv"), "dry_run": "false", "mode": "replace"})
    check("CSV 파일 업로드 replace 도 이름 유지", r.status_code == 200 and lm.load_purchases()[0]["product_key"] == "합친 이름")

    seed([rec("a", "2026-01-01", "술", 1)])
    before = open(lm.LIQUOR_FILE, "rb").read()
    for dry in (True, False):
        status, body = lm.import_csv(csv_bytes(("날짜아님", "술", 1)), dry, "replace")
        check(f"정상 행 0건 replace 거부(dry_run={dry})", status == 400 and body["reason"] == "no_valid_rows"
              and open(lm.LIQUOR_FILE, "rb").read() == before, body)


def test_api():
    print("\n4. API")
    anon = fa.app.test_client()
    calls = [anon.get("/api/liquor_purchases/sheet"), anon.post("/api/liquor_purchases/sheet", json={"url": SHEET_URL}),
             anon.post("/api/liquor_purchases/import_sheet", json={"dry_run": True})]
    check("비로그인 401, 저장 없음", [r.status_code for r in calls] == [401] * 3 and not os.path.exists(ls.SHEET_FILE),
          [r.status_code for r in calls])
    client = admin()
    r = client.post("/api/liquor_purchases/import_sheet", json={"dry_run": True})
    check("주소 저장 전에는 안내", r.status_code == 400 and r.get_json()["message"] == ls.NOT_CONFIGURED_MESSAGE)
    r = client.post("/api/liquor_purchases/sheet", json={"url": "https://evil.example/x"})
    check("잘못된 주소 400", r.status_code == 400 and not os.path.exists(ls.SHEET_FILE))
    r = client.post("/api/liquor_purchases/sheet", json={"url": SHEET_URL})
    stored = open(ls.SHEET_FILE, encoding="utf-8").read()
    check("ID 와 gid 만 저장", r.status_code == 200 and r.get_json()["configured"] and DOC_ID in stored
          and "https" not in stored and '"77"' in stored, stored)
    check("관리자 조회", DOC_ID in client.get("/api/liquor_purchases/sheet").get_json()["url"])

    seed([rec(str(i), "2026-01-01", f"술{i}", i) for i in range(10)])
    shrunk = csv_bytes(*[("2026-01-01", f"술{i}", i) for i in range(6)])
    get, _ = fake_get(Response(body=shrunk))
    with mock.patch.object(ls.requests, "get", get):
        preview = client.post("/api/liquor_purchases/import_sheet", json={}).get_json()
        check("dry_run 기본, 70% 미만 경고", preview["dry_run"] is True and preview["shrink"] is True
              and preview["removed_count"] == 4 and len(lm.load_purchases()) == 10, preview)
        hashes = {"sha256": preview["sha256"], "list_sha256": preview["list_sha256"]}
        r = client.post("/api/liquor_purchases/import_sheet", json={"dry_run": False, **hashes})
        check("confirm_shrink 없으면 409", r.status_code == 409 and r.get_json()["reason"] == "shrink_not_confirmed"
              and len(lm.load_purchases()) == 10, r.get_json())
        check("시각은 아직 없음", ls.load_config()["last_imported_at"] is None)
        r = client.post("/api/liquor_purchases/import_sheet", json={"dry_run": False, "confirm_shrink": True, **hashes})
        check("confirm_shrink 면 실행, 시각 기록", r.status_code == 200 and len(lm.load_purchases()) == 6
              and ls.load_config()["last_imported_at"], r.get_json())

    seed([rec(str(i), "2026-01-01", f"술{i}", i) for i in range(10)])
    get, _ = fake_get(Response(body=csv_bytes(*[("2026-01-01", f"술{i}", i) for i in range(7)])))
    with mock.patch.object(ls.requests, "get", get):
        check("정확히 70% 는 경고 아님", client.post("/api/liquor_purchases/import_sheet", json={}).get_json()["shrink"] is False)
    get, _ = fake_get(Response(body=csv_bytes()))
    with mock.patch.object(ls.requests, "get", get):
        hashes = {"sha256": hashlib.sha256(csv_bytes()).hexdigest(), "list_sha256": "x"}
        r = client.post("/api/liquor_purchases/import_sheet", json={"dry_run": False, "confirm_shrink": True, **hashes})
        check("0건 시트는 확인해도 거부", r.status_code == 400 and len(lm.load_purchases()) == 10, r.get_json())

    public = [anon.get("/api/liquor_purchases"), anon.get("/liquor")]
    check("공개 응답에 시트 ID 없음", all(r.status_code == 200 and DOC_ID not in r.get_data(as_text=True) for r in public))


def snapshots():
    return [path for _, _, path in lm._list_snapshots()]


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def clear_snapshots():
    for path in snapshots():
        os.remove(path)


def test_snapshots():
    print("\n4-2. 교체 직전 사본 · 되돌리기")
    clear_snapshots()
    seed([rec(str(i), "2026-01-01", f"술{i}", i) for i in range(7)])
    before = read_bytes(lm.LIQUOR_FILE)
    five = csv_bytes(*[("2026-01-01", f"술{i}", i) for i in range(5)])
    lm.import_csv(five, False, "replace")
    lm.update_purchase("0", {"note": "메모"})
    lm.dismiss_merge_suggestion("a", "b")
    check("P3: 교체 뒤에 저장해도 교체 직전 7건이 남음", len(snapshots()) == 1 and read_bytes(snapshots()[0]) == before)

    anon = fa.app.test_client()
    check("되돌리기는 비로그인 401", anon.post("/api/liquor_purchases/undo_replace", json={}).status_code == 401
          and len(lm.load_purchases()) == 5)
    client = admin()
    info = client.post("/api/liquor_purchases/undo_replace", json={}).get_json()
    check("미리보기: 시각·건수만, 저장 안 함", info["dry_run"] is True and info["available"] is True
          and (info["current_count"], info["restored_count"]) == (5, 7) and len(info["snapshot_at"]) == 19
          and len(lm.load_purchases()) == 5 and len(snapshots()) == 1, info)
    r = client.post("/api/liquor_purchases/undo_replace", json={"dry_run": False, "snapshot_id": "x"})
    check("보여 준 사본과 다르면 409, 저장 안 함", r.status_code == 409 and len(lm.load_purchases()) == 5, r.get_json())

    def undo():
        shown = client.post("/api/liquor_purchases/undo_replace", json={}).get_json()
        return client.post("/api/liquor_purchases/undo_replace",
                           json={"dry_run": False, "snapshot_id": shown.get("snapshot_id")})

    undo()
    check("되돌리기: 7건, '병합 안 함'은 유지", len(lm.load_purchases()) == 7
          and lm.load_dismissed_pairs() == [["a", "b"]] and len(snapshots()) == 2)
    undo()
    check("다시 되돌리면 교체 뒤 목록(메모 포함)", len(lm.load_purchases()) == 5 and lm.load_purchases()[0]["note"] == "메모")

    undo()
    undo()
    check("오가며 되돌려도 같은 내용의 사본은 늘지 않음",
          len(snapshots()) == 2 and len({read_bytes(p) for p in snapshots()}) == 2, len(snapshots()))

    for i in range(8):
        lm.import_csv(csv_bytes(("2026-01-01", "술0", 100 + i)), False, "replace")
    check("사본은 최근 5개", len(snapshots()) == lm.SNAPSHOT_KEEP, len(snapshots()))

    current = read_bytes(lm.LIQUOR_FILE)
    with mock.patch.object(lm.shutil, "copyfile", side_effect=OSError("disk")), contextlib.redirect_stdout(io.StringIO()):
        status, body = lm.import_csv(csv_bytes(("2026-01-01", "새술", 1)), False, "replace")
        shown = lm.undo_replace()[1]
        status2, _ = lm.undo_replace(dry_run=False, snapshot_id=shown["snapshot_id"])
    check("사본을 못 만들면 교체·되돌리기 중단", (status, status2, body["reason"]) == (500, 500, "backup_failed")
          and read_bytes(lm.LIQUOR_FILE) == current, (status, status2))

    clear_snapshots()
    info = client.post("/api/liquor_purchases/undo_replace", json={}).get_json()
    r = client.post("/api/liquor_purchases/undo_replace", json={"dry_run": False})
    check("사본이 없으면 available=False / 404", info["available"] is False and r.status_code == 404)


def test_carry_over():
    print("\n4-3. 이어받기 · 바뀌는 값 안내")
    a = rec("a", "2026-01-01", "술", 1, key="술 700")
    a["opened_date"] = "2026-02-01"
    seed([a, rec("b", "2026-01-02", "술", 2, key="술 1000")])
    content = csv_bytes(("2026-01-01", "술", 1), ("2026-01-02", "술", 2), ("2026-03-03", "술", 3))
    _, body = lm.import_csv(content, True, "replace")
    check("P4: 미리보기에 바뀌는 기록·항목 이름", body["overwritten_count"] == 1
          and body["overwritten"] == [{"date": "2026-01-01", "name_raw": "술", "fields": ["개봉일"]}], body["overwritten"])
    lm.import_csv(content, False, "replace")
    keys = [r["product_key"] for r in lm.load_purchases()]
    check("P4: 짝지은 행은 자기 이름, 새 행은 후보가 여럿이면 새로 계산", keys == ["술 700", "술 1000", "술"], keys)

    many = [dict(rec(str(i), "2026-01-01", f"술{i}", i), note="앱 메모") for i in range(25)]
    seed(many)
    _, body = lm.import_csv(csv_bytes(*[("2026-01-01", f"술{i}", i) for i in range(25)]), True, "replace")
    check("예시는 최대 20건", body["overwritten_count"] == 25 and len(body["overwritten"]) == 20)


def test_changed_after_preview():
    print("\n4-4. 미리보기 뒤에 바뀐 경우")
    client = admin()
    seed([rec("a", "2026-01-01", "술", 1)])
    old, new = csv_bytes(("2026-01-01", "술", 1), ("2026-01-02", "둘", 2)), csv_bytes(("2026-01-01", "술", 1))
    url = "/api/liquor_purchases/import_sheet"

    def post(content, payload):
        get, _ = fake_get(Response(body=content))
        with mock.patch.object(ls.requests, "get", get):
            return client.post(url, json=payload)

    preview = post(old, {}).get_json()
    hashes = {"sha256": preview["sha256"], "list_sha256": preview["list_sha256"]}
    before = read_bytes(lm.LIQUOR_FILE)
    for label, content, payload in (("값 없음", old, {}), ("시트 변경", new, hashes)):
        r = post(content, {"dry_run": False, "confirm_shrink": True, **payload})
        check(f"{label} → 409 sheet_changed", r.status_code == 409 and r.get_json()["reason"] == "sheet_changed"
              and r.get_json()["message"] == ls.SHEET_CHANGED_MESSAGE and read_bytes(lm.LIQUOR_FILE) == before, r.get_json())
    lm.update_purchase("a", {"note": "미리보기 뒤 수정"})
    before = read_bytes(lm.LIQUOR_FILE)
    r = post(old, {"dry_run": False, **hashes})
    check("목록 변경 → 409 list_changed", r.status_code == 409 and r.get_json()["reason"] == "list_changed"
          and read_bytes(lm.LIQUOR_FILE) == before, r.get_json())


def test_unsafe_and_slow():
    print("\n4-5. 이동 주소 · 전체 시간 상한")
    for label, location in (("P1: 역슬래시", "https://other.example\\.googleusercontent.com/x"),
                            ("형식 오류", "https://[abc"),
                            ("공백", "https://docs.google.com/a b"), ("제어문자", "https://docs.google.com/a\tb")):
        result, calls, _ = fetch(redirect(location), Response(body=b"x"))
        check(f"이동 주소 거부: {label}", isinstance(result, ls.SheetError) and len(calls) == 1, result)

    release = threading.Event()

    class Slow(Response):
        def iter_content(self, size):
            release.wait(10)  # 조각이 넘어오지 않는 상태
            yield b"a"

    started = time.monotonic()
    with mock.patch.object(ls, "TOTAL_DEADLINE_SEC", 0.3):
        result, _, _ = fetch(Slow())
    elapsed = time.monotonic() - started
    release.set()
    check("조각이 안 와도 전체 상한에서 끊음", isinstance(result, ls.SheetError) and elapsed < 5, (result, elapsed))


def test_excludes():
    print("\n5. 제외 목록")
    with open(os.path.join(os.path.dirname(PROJECT_ROOT), "sync_manager", "sync_s9.py"), encoding="utf-8") as f:
        source = f.read()
    block = source[source.index("BASE_EXCLUDES = ["):source.index("REMOTE_DELETE_PROTECT")]
    check("sync 제외", '"data/liquor_sheet.json"' in block and '"data/backup_state.json"' in block
          and '"data/liquor_purchases.before_replace_*.json"' in block)


def main():
    for fn in (test_url, test_fetch, test_merge, test_api, test_snapshots, test_carry_over,
               test_changed_after_preview, test_unsafe_and_slow, test_excludes):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            traceback.print_exc()
    print("\n6. 안전")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print(f"\n 결과: {passed}/{len(h.RESULTS)} 통과")
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
