"""
JSON 파일 보호 검증: 주류 기록(손상 시 덮어쓰지 않음)과 설정 JSON(원자 저장·손상 사본). 임시 폴더만 사용합니다.

실행:  python scripts/test_json_safety.py
"""
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import traceback
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
SYNC_FILE = os.path.join(os.path.dirname(PROJECT_ROOT), "sync_manager", "sync_s9.py")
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

import config.config_manager as conf  # noqa: E402
from core import liquor_manager as lm  # noqa: E402

TMP = tempfile.mkdtemp(prefix="json_safety_test_")
conf.QUEUE_FILE = os.path.join(TMP, "reservations.json")
import api.flask_app as fa  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

lm.LIQUOR_FILE = os.path.join(TMP, "liquor_purchases.json")
lm.BACKUP_FILE = os.path.join(TMP, "liquor_purchases.bak.json")
check = h.check
BROKEN = b'{"liquor_purchases": [{"id": "1"'
CSV = "일자,술이름,가격\n2026-01-01,새술,1000\n".encode("utf-8-sig")


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def corrupt_copies(name):
    return [n for n in os.listdir(TMP) if n.startswith(name + ".corrupt-")]


def raises(fn):
    try:
        fn()
    except lm.LiquorFileError:
        return True
    return False


def test_liquor():
    print("\n1. 주류 기록")
    payload = {"date": "2026-01-01", "name_raw": "술", "price_krw": 1}
    for name, content in (("잘린 JSON", BROKEN), ("빈 파일", b""), ("목록 모양 아님", b'{"liquor_purchases": "x"}'),
                          ("배열", b"[1]"), ("UTF-8 아님", b"\xff\xfe\x00")):
        write(lm.LIQUOR_FILE, content)
        refused = [raises(lm.list_purchases_sorted), raises(lm.load_dismissed_pairs),
                   raises(lambda: lm.create_purchase(payload)), raises(lambda: lm.update_purchase("1", {"note": "x"})),
                   raises(lambda: lm.delete_purchase("1")), raises(lambda: lm.merge_product_keys(["a"], "b")),
                   raises(lambda: lm.dismiss_merge_suggestion("a", "b")), raises(lambda: lm.save_purchases([])),
                   raises(lambda: lm.import_csv(CSV, False, "append")), raises(lambda: lm.import_csv(CSV, True, "append"))]
        check(f"{name}: 조회·추가·수정·삭제·병합·append 거부, 파일 그대로", all(refused) and read(lm.LIQUOR_FILE) == content, refused)

    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    write(lm.LIQUOR_FILE, BROKEN)
    calls = [client.get("/api/liquor_purchases"), client.post("/api/liquor_purchases", json=payload),
             client.put("/api/liquor_purchases", json={"id": "1"}), client.delete("/api/liquor_purchases", json={"id": "1"}),
             client.post("/api/liquor_purchases/merge_key", json={"from_keys": ["a"], "to_key": "b"}),
             client.post("/api/liquor_purchases/dismiss_suggestion", json={"a": "a", "b": "b"}),
             client.post("/api/liquor_purchases/import", data={"file": (io.BytesIO(CSV), "a.csv"), "dry_run": "false",
                                                              "mode": "append"})]
    check("API 는 503 과 한글 message", [r.status_code for r in calls] == [503] * 7
          and all("손상" in r.get_json()["message"] and r.get_json()["status"] == "failed" for r in calls),
          [r.status_code for r in calls])

    status, body = lm.import_csv(CSV, True, "replace")
    check("replace 미리보기는 파일을 건드리지 않음", status == 200 and read(lm.LIQUOR_FILE) == BROKEN
          and not corrupt_copies("liquor_purchases.json"))
    status, body = lm.import_csv(CSV, False, "replace")
    copies = corrupt_copies("liquor_purchases.json")
    check("replace 가져오기: 손상 파일 보관 후 복구", status == 200 and len(copies) == 1
          and read(os.path.join(TMP, copies[0])) == BROKEN and [r["name_raw"] for r in lm.load_purchases()] == ["새술"], copies)

    before = read(lm.LIQUOR_FILE)
    lm.create_purchase(payload)
    check("저장 직전의 정상 파일이 백업으로 남음", read(lm.BACKUP_FILE) == before)
    before = read(lm.LIQUOR_FILE)
    lm.import_csv(CSV, False, "replace")
    check("replace 직전 백업 유지", read(lm.BACKUP_FILE) == before)

    lm.save_purchases([])
    errors = []

    def add():
        try:
            for _ in range(10):
                lm.create_purchase(payload)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=add) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("동시에 추가해도 50건 모두 저장", not errors and len(lm.load_purchases()) == 50, (errors[:1], len(lm.load_purchases())))


def test_undo_recovery():
    print("\n1-2. 되돌리기: 깨진 사본 · 복구 중 저장 실패")
    folder = os.path.dirname(lm.LIQUOR_FILE)
    for name in os.listdir(folder):
        if "before_replace" in name:
            os.remove(os.path.join(folder, name))
    good = os.path.join(folder, "liquor_purchases.before_replace_20260101_000000.json")
    write(good, b'{"liquor_purchases": [{"id": "old"}]}')
    write(os.path.join(folder, "liquor_purchases.before_replace_20260102_000000.json"), BROKEN)
    write(lm.LIQUOR_FILE, b'{"liquor_purchases": [{"id": "now"}]}')
    status, info = lm.undo_replace()
    check("깨진 최신 사본은 건너뛰고 다음 정상 사본", status == 200 and info["available"] and info["restored_count"] == 1
          and info["snapshot_at"].startswith("2026-01-01"), info)

    write(lm.LIQUOR_FILE, BROKEN)
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    shown = client.post("/api/liquor_purchases/undo_replace", json={}).get_json()
    check("본 파일이 깨졌으면 건수는 0 이 아니라 없음", shown["current_count"] is None, shown)
    with mock.patch.object(lm, "_write_file", side_effect=OSError("disk")):
        r = client.post("/api/liquor_purchases/undo_replace",
                        json={"dry_run": False, "snapshot_id": shown["snapshot_id"]})
        status, body = lm.import_csv(CSV, False, "replace")
    check("복구 중 저장 실패는 503, 본 파일 그대로", (r.status_code, status) == (503, 503)
          and read(lm.LIQUOR_FILE) == BROKEN and client.get("/api/liquor_purchases").status_code == 503,
          (r.status_code, status))

    os.remove(good)
    status, info = lm.undo_replace()
    status2, body = lm.undo_replace(dry_run=False, snapshot_id="x")
    check("정상 사본이 없으면 '되돌릴 목록이 없습니다'", info["available"] is False and status2 == 404
          and body["message"] == "되돌릴 목록이 없습니다.", (info, body))
    os.remove(lm.LIQUOR_FILE)


def test_config_json():
    print("\n2. 설정 JSON")
    path = os.path.join(TMP, "keywords.json")
    conf.save_json(path, ["a"])
    check("저장·읽기 왕복", conf.load_json(path, []) == ["a"])
    with mock.patch.object(conf.json, "dump", side_effect=OSError("disk")):
        try:
            conf.save_json(path, ["b"])
        except OSError:
            pass
    check("쓰다가 실패해도 기존 파일 유지, 임시 파일 없음", conf.load_json(path, []) == ["a"]
          and not [n for n in os.listdir(TMP) if n.endswith(".tmp")])
    write(path, b"[broken")
    with mock.patch.object(conf.logging.Logger, "warning") as warning:
        values = [conf.load_json(path, ["기본"]) for _ in range(3)]
    copies = corrupt_copies("keywords.json")
    check("손상 파일: 기본값 + 사본 1개 + 경고 1회", values == [["기본"]] * 3 and len(copies) == 1
          and read(os.path.join(TMP, copies[0])) == b"[broken" and warning.call_count == 1, (copies, warning.call_count))
    check("없는 파일은 기본값", conf.load_json(os.path.join(TMP, "none.json"), {"a": 1}) == {"a": 1})


def test_keyword_groups():
    print("\n2-2. 키워드 그룹")
    os.makedirs(os.path.join(TMP, "data"), exist_ok=True)
    path = os.path.join(TMP, "data", "keyword_groups.json")
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    with mock.patch.object(fa, "PROJECT_ROOT", TMP):
        r = client.post("/api/keyword_groups", json={"group_name": "G", "members": ["a"]})
        check("저장·조회", r.status_code == 200 and client.get("/api/keyword_groups").get_json()["groups"] == {"G": ["a"]})
        write(path, b'{"G": ["a"')
        codes = [client.post("/api/keyword_groups", json={"group_name": "H", "members": []}).status_code,
                 client.delete("/api/keyword_groups", json={"group_name": "G"}).status_code]
        copies = [n for n in os.listdir(os.path.dirname(path)) if n.startswith("keyword_groups.json.corrupt-")]
        check("손상 상태의 쓰기는 503, 파일 그대로, 사본 1개", codes == [503, 503] and read(path) == b'{"G": ["a"'
              and len(copies) == 1, (codes, copies))


def test_subscription_save():
    print("\n2-3. 구독 저장")
    import core.subscription.service as sub
    path = os.path.join(TMP, "subscriptions.yaml")
    sub.save_yaml(path, {"subscriptions": {"u": [
        {"id": "1", "end_date": "2026-02-01", "notify_sent": [30, 7]},
        {"id": "2", "end_date": "2026-02-01", "notify_sent": [30]}]}})
    stale = [{"id": "1", "end_date": "2026-02-01", "notify_sent": ["30d"]},
             {"id": "2", "end_date": "2027-02-01", "notify_sent": []},
             {"id": "3", "end_date": "2026-02-01", "notify_sent": []}]
    with mock.patch.object(fa, "SUBSCRIPTIONS_FILE", path), mock.patch.dict(os.environ, {"BUTLER_API_TOKEN": "t"}):
        r = fa.app.test_client().post("/subscriptions/u", json=stale, headers={"X-Butler-Token": "t"})
    saved = [i["notify_sent"] for i in sub.load_yaml(path)["subscriptions"]["u"]]
    check("옛 notify_sent 는 서버 기록과 합치고, 만료일이 바뀌면 초기화 유지",
          r.status_code == 200 and saved == [["30d", 7], [], []], saved)
    check("알림 기록과 API 저장이 같은 잠금", fa.SUBSCRIPTIONS_LOCK is sub.SUBSCRIPTIONS_LOCK)


def test_replace_and_ignore():
    print("\n2-4. 빈 교체 거부 · git 제외")
    lm.save_purchases([{"id": "keep"}])
    status, body = lm.import_csv("일자,술이름,가격\n".encode("utf-8"), False, "replace")
    check("정상 행 0건 replace 거부", status == 400 and body["reason"] == "no_valid_rows"
          and lm.load_purchases() == [{"id": "keep"}], body)
    with open(os.path.join(PROJECT_ROOT, ".gitignore"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    check(".gitignore 항목", all(x in lines for x in ("*.corrupt-*", "data/*.tmp", "*.bkp")))


def test_sync_excludes():
    print("\n3. 동기화 제외")
    with open(SYNC_FILE, encoding="utf-8") as f:
        source = f.read()
    block = source[source.index("BASE_EXCLUDES = ["):source.index("REMOTE_DELETE_PROTECT")]
    check("손상 사본·임시 파일은 전송 제외", '"data/*.corrupt-*"' in block and '"data/*.tmp"' in block)


def main():
    for fn in (test_liquor, test_undo_recovery, test_config_json, test_keyword_groups, test_subscription_save,
               test_replace_and_ignore, test_sync_excludes):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            traceback.print_exc()
    print("\n4. 안전")
    check("네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print(f"\n 결과: {passed}/{len(h.RESULTS)} 통과")
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
