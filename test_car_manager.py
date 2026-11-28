"""
core/car_manager.py 순수 로직 확인용 독립 스크립트 (pytest 아님, 직접 실행). 설계 문서 7-2 의 T-C1 ~ T-C16.
저장 경로를 임시 폴더로 바꿔서 실행하므로 운영 data/ 는 건드리지 않고(시작·끝 해시 비교), 네트워크도 쓰지 않는다.

실행: python test_car_manager.py
"""
import sys

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

import hashlib
import json
import os
import shutil
import tempfile
import threading
from datetime import date, datetime, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
REAL_DATA_DIR = os.path.join(PROJECT_ROOT, "data")


def _hash_tree(path):
    out = {}
    for root, _d, files in os.walk(path):
        for name in sorted(files):
            fp = os.path.join(root, name)
            with open(fp, "rb") as f:
                out[os.path.relpath(fp, path)] = hashlib.sha256(f.read()).hexdigest()
    return out


DATA_BEFORE = _hash_tree(REAL_DATA_DIR) if os.path.isdir(REAL_DATA_DIR) else {}

from core import car_manager as cm  # noqa: E402
from core.car_manager import CarError, CarStoreCorrupt  # noqa: E402
import logging  # noqa: E402

logging.getLogger("butler_car").addHandler(logging.NullHandler())  # 손상 테스트의 오류 로그가 화면에 쏟아지지 않게

PASS = 0
FAILS = []
TMP_ROOT = tempfile.mkdtemp(prefix="car_manager_test_")
NOW = datetime(2026, 11, 27, 10, 0, 0)
TODAY = NOW.date()
_n = [0]


def check(label, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"[OK] {label}")
    else:
        FAILS.append(label)
        print(f"[FAIL] {label}  -- {detail}")


def fresh():
    """새 임시 폴더로 저장 경로를 바꾼다."""
    _n[0] += 1
    d = os.path.join(TMP_ROOT, f"t{_n[0]}")
    os.makedirs(d)
    cm.DATA_DIR = d
    cm.CARS_FILE = os.path.join(d, "cars.json")
    cm.BAK_FILE = os.path.join(d, "cars.bak.json")
    return d


def raw():
    with open(cm.CARS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def err_of(fn, *a, **kw):
    """fn 이 CarError 를 내면 (reason, http, field, detail), 아니면 None."""
    try:
        fn(*a, **kw)
    except CarError as e:
        return (e.reason, e.http, e.field, e.detail)
    return None


def invalid(fn, field, detail, *a, **kw):
    return err_of(fn, *a, **kw) == ("invalid_field", 400, field, detail)


def mkcar(nick="아반떼", odo=None, now=NOW, **extra):
    p = {"nickname": nick}
    if odo is not None:
        p["odometer_km"] = odo
    p.update(extra)
    return cm.add_car(p, now)


def mkrec(car_id, now=NOW, **extra):
    p = {"date": "2026-11-20", "category": "engine_oil"}
    p.update(extra)
    return cm.add_record(car_id, p, now)


def listing(now=NOW):
    return cm.list_for_api(now)


def test_c1_c2():
    print("\nT-C1/C2. 파일 없음·원자적 저장·.bak")
    d = fresh()
    check("T-C1 파일 없음 → 빈 목록(파일을 만들지 않음)", listing()["cars"] == [] and not os.path.exists(cm.CARS_FILE))
    car = mkcar()
    check("T-C1 차량 추가 후 파일 생성", os.path.exists(cm.CARS_FILE) and len(raw()["cars"]) == 1)
    check("T-C1 .tmp 잔존 없음", not [n for n in os.listdir(d) if n.endswith(".tmp")], os.listdir(d))
    check("T-C2 첫 저장 시에는 .bak 없음", not os.path.exists(cm.BAK_FILE))
    with open(cm.CARS_FILE, "rb") as f:
        before = f.read()
    mkrec(car["id"])
    with open(cm.BAK_FILE, "rb") as f:
        bak = f.read()
    check("T-C2 두 번째 저장부터 .bak 이 직전 내용과 같음", bak == before)
    check("T-C2 .bak 임시 파일 잔존 없음", not [n for n in os.listdir(d) if n.endswith(".tmp")])


def test_c3():
    print("\nT-C3. 손상 파일 보호")
    fresh()
    for content in ("{", "[]", '{"cars": 1}', '{"cars": [], "records": 5}', '{"cars": [1], "records": []}',
                    '{"cars": [{"nickname": "x"}], "records": []}', ""):
        with open(cm.CARS_FILE, "w", encoding="utf-8") as f:
            f.write(content)
        with open(cm.CARS_FILE, "rb") as f:
            orig = f.read()
        results = []
        for fn in (lambda: cm.add_car({"nickname": "x"}, NOW), lambda: cm.list_for_api(NOW),
                   lambda: cm.purge_expired(NOW), lambda: cm.collect_active_schedules(TODAY),
                   lambda: cm.delete_car("a" * 12, NOW)):
            try:
                fn()
                results.append(False)
            except CarStoreCorrupt:
                results.append(True)
        with open(cm.CARS_FILE, "rb") as f:
            after = f.read()
        check(f"T-C3 {content[:30]!r} → 모든 경로 CarStoreCorrupt, 원본 바이트 그대로, .bak/.tmp 안 생김",
              all(results) and orig == after and not os.path.exists(cm.BAK_FILE)
              and not os.path.exists(cm.CARS_FILE + ".tmp"), results)


def test_c4():
    print("\nT-C4. 검증")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    check("nickname 빈칸 → required", invalid(cm.add_car, "nickname", "required", {"nickname": "  "}, NOW))
    check("nickname 없음 → required", invalid(cm.add_car, "nickname", "required", {}, NOW))
    check("nickname 31자 → too_long", invalid(cm.add_car, "nickname", "too_long", {"nickname": "가" * 31}, NOW))
    check("nickname 30자 OK", err_of(cm.add_car, {"nickname": "가" * 30}, NOW) is None)
    check("nickname 숫자 → type", invalid(cm.add_car, "nickname", "type", {"nickname": 5}, NOW))
    check("nickname 줄바꿈 → invalid_chars", invalid(cm.add_car, "nickname", "invalid_chars", {"nickname": "a\nb"}, NOW))
    check("nickname 제어문자 → invalid_chars", invalid(cm.add_car, "nickname", "invalid_chars", {"nickname": "a\x00b"}, NOW))
    check("model_year 1949 → range", invalid(cm.add_car, "model_year", "range", {"nickname": "x", "model_year": 1949}, NOW))
    check("model_year 올해+2 → range", invalid(cm.add_car, "model_year", "range", {"nickname": "x", "model_year": NOW.year + 2}, NOW))
    check("model_year 올해+1 OK", err_of(cm.add_car, {"nickname": "x", "model_year": NOW.year + 1}, NOW) is None)
    for label, val, det in (("true", True, "type"), ('"48200"', "48200", "type"), ("1.5", 1.5, "type"),
                            ("-1", -1, "range"), ("2000001", 2_000_001, "range")):
        check(f"odometer_km {label} → {det}", invalid(cm.add_car, "odometer_km", det, {"nickname": "x", "odometer_km": val}, NOW))
    check("plate 21자 → too_long", invalid(cm.add_car, "plate", "too_long", {"nickname": "x", "plate": "1" * 21}, NOW))

    def rec(**kw):
        p = {"date": "2026-11-20", "category": "engine_oil"}
        p.update(kw)
        return cm.add_record(cid, p, NOW)

    check("memo 1001자 → too_long", invalid(rec, "memo", "too_long", memo="a" * 1001))
    check("memo 제어문자 → invalid_chars", invalid(rec, "memo", "invalid_chars", memo="a\x07b"))
    check("memo 단독 \\r → invalid_chars", invalid(rec, "memo", "invalid_chars", memo="a\rb"))
    r, _c, _u = rec(memo="오일 <5W-30>\n에어필터\r\n교체\t완료")
    check("memo 줄바꿈 허용 + \\r\\n 정규화 + 탭→공백 + <> 허용", r["memo"] == "오일 <5W-30>\n에어필터\n교체 완료", repr(r["memo"]))
    check("place 51자 → too_long", invalid(rec, "place", "too_long", place="a" * 51))
    check("date +2일 → future_date", invalid(rec, "date", "future_date", date=(TODAY + timedelta(days=2)).isoformat()))
    check("date +1일 OK", err_of(rec, date=(TODAY + timedelta(days=1)).isoformat()) is None)
    check("date 2026-02-30 → invalid_date", invalid(rec, "date", "invalid_date", date="2026-02-30"))
    check("date 형식 다름 → invalid_date", invalid(rec, "date", "invalid_date", date="2026/11/20"))
    check("date 1989 → invalid_date", invalid(rec, "date", "invalid_date", date="1989-12-31"))
    check("date 숫자 → type", invalid(rec, "date", "type", date=20261120))
    check("date 없음 → required", invalid(cm.add_record, "date", "required", cid, {"category": "etc"}, NOW))
    check("category 없음 → required", invalid(cm.add_record, "category", "required", cid, {"date": "2026-11-20"}, NOW))
    check("없는 카테고리 → unknown_category", invalid(rec, "category", "unknown_category", category="nope"))
    check("cost_krw -1 → range", invalid(rec, "cost_krw", "range", cost_krw=-1))
    check("cost_krw 0 허용(무상)", err_of(rec, cost_krw=0) is None)
    check("next_interval_months 121 → range", invalid(rec, "next_interval_months", "range", next_interval_months=121))
    check("next_interval_km 0 → range", invalid(rec, "next_interval_km", "range", odometer_km=1, next_interval_km=0))
    check("next_interval_km 인데 odometer 없음 → requires_odometer",
          invalid(rec, "next_interval_km", "requires_odometer", next_interval_km=10000))
    with mock.patch.object(cm, "CATEGORIES", cm.CATEGORIES + [
            {"id": "fuel", "label": "주유", "supersede": False, "schedulable": False, "hidden": False},
            {"id": "old", "label": "옛것", "supersede": False, "schedulable": True, "hidden": True}]):
        check("schedulable:false 카테고리에 next_interval → not_schedulable",
              invalid(rec, "next_interval_months", "not_schedulable", category="fuel", next_interval_months=3))
        check("schedulable:false 카테고리도 간격 없이는 OK", err_of(rec, category="fuel") is None)
        check("hidden 카테고리로 새 기록 → unknown_category", invalid(rec, "category", "unknown_category", category="old"))
    check("차량 PUT nickname 비움 → required", invalid(cm.update_car, "nickname", "required", cid, {"nickname": ""}, NOW))
    check("기록 PUT schedule_closed 문자열 → type",
          invalid(cm.update_record, "schedule_closed", "type", "0" * 12, {"schedule_closed": "yes"}, NOW))


def test_c5():
    print("\nT-C5. 서버 관리 필드 무시")
    fresh()
    car = cm.add_car({"nickname": "x", "id": "aaaaaaaaaaaa", "created_at": "1999-01-01 00:00:00",
                      "deleted_at": "2026-01-01 00:00:00", "odometer_updated_at": "1999-01-01", "zzz": 1}, NOW)
    saved = raw()["cars"][0]
    check("차량: id/created_at/deleted_at/odometer_updated_at 무시, 알 수 없는 키 무시",
          car["id"] != "aaaaaaaaaaaa" and saved["created_at"] == "2026-11-27 10:00:00" and saved["deleted_at"] is None
          and saved["odometer_updated_at"] is None and "zzz" not in saved)
    r, _c, _u = cm.add_record(car["id"], {"date": "2026-11-20", "category": "etc", "id": "bbbbbbbbbbbb",
                                          "car_id": "cccccccccccc", "deleted_at": "2026-01-01 00:00:00",
                                          "schedule_closed_at": "2026-01-01 00:00:00"}, NOW)
    s = raw()["records"][0]
    check("기록: id/car_id/deleted_at/schedule_closed_at 무시",
          r["id"] != "bbbbbbbbbbbb" and s["car_id"] == car["id"] and s["deleted_at"] is None and s["schedule_closed_at"] is None)
    cm.update_record(r["id"], {"memo": "m", "car_id": "cccccccccccc", "created_at": "x", "id": "dddddddddddd"}, NOW)
    s = raw()["records"][0]
    check("PUT 으로도 car_id/created_at/id 변경 불가", s["car_id"] == car["id"] and s["created_at"] == "2026-11-27 10:00:00"
          and s["id"] == r["id"] and s["memo"] == "m")


def test_c6():
    print("\nT-C6. add_months")
    check("1/31 + 1개월 = 2/28 (평년)", cm.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28))
    check("1/31 + 1개월 = 2/29 (윤년)", cm.add_months(date(2028, 1, 31), 1) == date(2028, 2, 29))
    check("12/15 + 1개월 = 다음해 1/15", cm.add_months(date(2026, 12, 15), 1) == date(2027, 1, 15))
    check("+120개월 = 10년 뒤", cm.add_months(date(2026, 11, 27), 120) == date(2036, 11, 27))
    check("+12개월", cm.add_months(date(2026, 11, 20), 12) == date(2027, 11, 20))
    check("3/31 + 1개월 = 4/30", cm.add_months(date(2026, 3, 31), 1) == date(2026, 4, 30))


def test_c7():
    print("\nT-C7. 상태 판정 경계")
    j = cm.judge_status
    for d, want in ((8, "ok"), (7, "upcoming"), (0, "upcoming"), (-1, "overdue")):
        check(f"remaining_days {d} → {want}", j(d, None) == want, j(d, None))
    for k, want in ((501, "ok"), (500, "upcoming"), (1, "upcoming"), (0, "overdue"), (-1, "overdue")):
        check(f"remaining_km {k} → {want}", j(None, k, True) == want, j(None, k, True))
    check("둘 다 있으면 급한 쪽: 날짜 ok + km overdue → overdue", j(100, -5, True) == "overdue")
    check("둘 다 있으면 급한 쪽: 날짜 upcoming + km ok → upcoming", j(3, 5000, True) == "upcoming")
    check("둘 다 있으면 급한 쪽: 날짜 overdue + km upcoming → overdue", j(-2, 100, True) == "overdue")
    check("km 간격만 있는데 remaining_km None → unknown", j(None, None, True) == "unknown")
    rec = {"date": "2026-11-20", "odometer_km": 48200, "next_interval_km": 10000, "next_interval_months": None}
    s = cm.compute_schedule(rec, None, TODAY)
    check("차량 odometer null + km 간격만 → unknown, due_km 계산됨", s["status"] == "unknown" and s["due_km"] == 58200
          and s["remaining_km"] is None and s["due_date"] is None, s)
    rec["next_interval_months"] = 12
    s = cm.compute_schedule(rec, None, TODAY)
    check("차량 odometer null 이어도 날짜 기준이 있으면 날짜로 판정(ok)", s["status"] == "ok" and s["remaining_days"] == 358, s)
    s = cm.compute_schedule(rec, 58000, TODAY)
    check("remaining_km = due_km - 차량 주행거리", s["remaining_km"] == 200 and s["status"] == "upcoming", s)
    check("간격 없음 → None", cm.compute_schedule({"date": "2026-11-20"}, 1, TODAY) is None)
    # 저장 후 응답 형태
    fresh()
    car = mkcar(odo=48200)
    r, _c, _u = mkrec(car["id"], odometer_km=48200, next_interval_km=10000, next_interval_months=12)
    check("응답 schedule 키 집합", set(r["schedule"]) == {"due_date", "due_km", "remaining_days", "remaining_km",
                                                           "status", "active", "inactive_reason"}, set(r["schedule"]))
    check("응답 schedule 값(설계 4-2 예시)", r["schedule"]["due_date"] == "2027-11-20" and r["schedule"]["due_km"] == 58200
          and r["schedule"]["remaining_days"] == 358 and r["schedule"]["remaining_km"] == 10000
          and r["schedule"]["status"] == "ok" and r["schedule"]["active"] is True, r["schedule"])


def sched_of(car_id, rec_id, now=NOW):
    for c in listing(now)["cars"]:
        if c["id"] == car_id:
            for r in c["records"]:
                if r["id"] == rec_id:
                    return r["schedule"]
    return "absent"


def test_c8_c9():
    print("\nT-C8/C9. 대체 규칙 · 예정 완료")
    fresh()
    car = mkcar(odo=50000)
    cid = car["id"]
    a, _c, _u = mkrec(cid, date="2026-05-01", odometer_km=40000, next_interval_months=12)
    check("엔진오일 1건 → 활성", sched_of(cid, a["id"])["active"] is True)
    b, _c, _u = mkrec(cid, date="2026-10-01", odometer_km=48000)
    sa = sched_of(cid, a["id"])
    check("T-C8 엔진오일 2건 → 옛 것 superseded (나중 기록에 예정이 없어도)",
          sa["active"] is False and sa["inactive_reason"] == "superseded", sa)
    check("T-C8 나중 기록은 예정 없음(None)", sched_of(cid, b["id"]) is None)
    cm.delete_record(b["id"], NOW)
    check("T-C8 나중 기록을 휴지통에 넣으면 옛 예정 다시 활성", sched_of(cid, a["id"])["active"] is True)
    cm.restore_record(b["id"], NOW)
    check("T-C8 복원하면 다시 superseded", sched_of(cid, a["id"])["inactive_reason"] == "superseded")
    # 같은 날짜: odometer 큰 쪽이 나중
    c1, _c, _u = mkrec(cid, category="tire", date="2026-09-01", odometer_km=45000, next_interval_months=6)
    c2, _c, _u = mkrec(cid, category="tire", date="2026-09-01", odometer_km=46000, next_interval_months=6)
    check("T-C8 같은 날짜면 odometer 큰 쪽이 나중", sched_of(cid, c1["id"])["inactive_reason"] == "superseded"
          and sched_of(cid, c2["id"])["active"] is True)
    # supersede 아닌 카테고리: 부품교체 2건 → 둘 다 활성
    p1, _c, _u = mkrec(cid, category="parts", date="2026-06-01", next_interval_months=12)
    p2, _c, _u = mkrec(cid, category="parts", date="2026-08-01", next_interval_months=24)
    check("T-C8 부품교체 2건 → 둘 다 활성", sched_of(cid, p1["id"])["active"] and sched_of(cid, p2["id"])["active"])
    # 다른 차량은 영향 없음
    other = mkcar("다른차", odo=1000)
    o, _c, _u = mkrec(other["id"], date="2026-01-01", odometer_km=900, next_interval_months=12)
    check("T-C8 다른 차량의 같은 카테고리는 대체하지 않음", sched_of(other["id"], o["id"])["active"] is True
          and sched_of(cid, p1["id"])["active"] is True)
    # C9 완료/해제
    r, _c, _u = cm.update_record(p1["id"], {"schedule_closed": True}, NOW)
    check("T-C9 schedule_closed:true → closed", r["schedule"]["active"] is False and r["schedule"]["inactive_reason"] == "closed"
          and r["schedule_closed_at"] == "2026-11-27 10:00:00", r)
    r, _c, _u = cm.update_record(p1["id"], {"schedule_closed": False}, NOW)
    check("T-C9 schedule_closed:false → 다시 활성", r["schedule"]["active"] is True and r["schedule_closed_at"] is None)
    cm.update_record(p1["id"], {"schedule_closed": True}, NOW)
    keys = {i["record_id"] for i in cm.collect_active_schedules(TODAY)}
    check("T-C9 closed/superseded 는 collect_active_schedules 에서 빠짐", p1["id"] not in keys and a["id"] not in keys
          and p2["id"] in keys)


def test_c10():
    print("\nT-C10. 주행거리 자동 갱신")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    later = datetime(2026, 11, 28, 9, 0, 0)
    _r, c, upd = mkrec(cid, now=later, odometer_km=2000)
    check("큰 값 → 갱신 + odometer_updated_at = 오늘", upd is True and c["odometer_km"] == 2000
          and c["odometer_updated_at"] == "2026-11-28", c)
    _r, c, upd = mkrec(cid, now=later, odometer_km=1500)
    check("작은 값 → 그대로", upd is False and c["odometer_km"] == 2000)
    _r, c, upd = mkrec(cid, now=later)
    check("기록에 주행거리 없음 → 그대로", upd is False and c["odometer_km"] == 2000)
    car2 = mkcar("무주행", None)
    check("차량 주행거리 None 이면 odometer_updated_at 도 None", car2["odometer_km"] is None and car2["odometer_updated_at"] is None)
    _r, c, upd = mkrec(car2["id"], odometer_km=777)
    check("차량 null → 갱신", upd is True and c["odometer_km"] == 777)
    r, _c, _u = mkrec(cid, now=later, odometer_km=2500)
    cm.delete_record(r["id"], later)
    check("기록 삭제해도 내려가지 않음", [x for x in listing(later)["cars"] if x["id"] == cid][0]["odometer_km"] == 2500)
    r2, c, upd = mkrec(cid, now=later, odometer_km=100)
    r2, c, upd = cm.update_record(r2["id"], {"odometer_km": 9999}, later)
    check("기록 수정으로 큰 값 → 갱신", upd is True and c["odometer_km"] == 9999)
    r2, c, upd = cm.update_record(r2["id"], {"odometer_km": 50}, later)
    check("기록 수정으로 작은 값 → 그대로(내려가지 않음)", upd is False and c["odometer_km"] == 9999)
    r2, c, upd = cm.update_record(r2["id"], {"memo": "메모만"}, later)
    check("주행거리를 안 보낸 수정은 차량 주행거리를 건드리지 않음", upd is False and c["odometer_km"] == 9999)
    c = cm.update_car(cid, {"odometer_km": 3000}, later)
    check("차량 직접 편집은 값을 내릴 수 있음 + 날짜 갱신", c["odometer_km"] == 3000 and c["odometer_updated_at"] == "2026-11-28")
    c = cm.update_car(cid, {"nickname": "새이름"}, datetime(2026, 12, 25, 9, 0, 0))
    check("주행거리가 실제로 안 바뀌면 odometer_updated_at 유지", c["odometer_updated_at"] == "2026-11-28" and c["nickname"] == "새이름")
    c = cm.update_car(cid, {"odometer_km": 3000}, datetime(2026, 12, 25, 9, 0, 0))
    check("같은 값을 명시해 재전송하면 odometer_updated_at 갱신(stale 해제)", c["odometer_updated_at"] == "2026-12-25")
    c = cm.update_car(cid, {"nickname": "또바뀜"}, datetime(2027, 3, 1, 9, 0, 0))
    check("주행거리를 안 보낸 편집은 odometer_updated_at 유지", c["odometer_updated_at"] == "2026-12-25")
    lst = cm.list_for_api(datetime(2027, 1, 20, 9, 0, 0))
    check("odometer_stale: 26일 지남 → False / 30일 넘으면 True",
          [x for x in lst["cars"] if x["id"] == cid][0]["odometer_stale"] is False
          and [x for x in cm.list_for_api(datetime(2027, 1, 27, 9, 0, 0))["cars"] if x["id"] == cid][0]["odometer_stale"] is True)


def test_kst():
    print("\nT-KST. 서버 TZ 가 UTC 여도 한국 시각 기준")
    from datetime import timezone

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):  # 서버가 UTC 이고 지금이 UTC 2026-11-27 00:30 (= KST 09:30) 인 상황
            base = datetime(2026, 11, 27, 0, 30, 0, tzinfo=timezone.utc)
            return base.astimezone(tz) if tz else base.replace(tzinfo=None)

    real_dt = cm.datetime
    cm.datetime = FakeDT
    try:
        k = cm.now_kst()
        check("UTC 00:30 -> KST 09:30 (오늘 날짜도 같은 날)", k == datetime(2026, 11, 27, 9, 30, 0) and k.tzinfo is None, k)
        check("_now(None) 도 now_kst 기준", cm._now(None) == datetime(2026, 11, 27, 9, 30, 0))
        import zoneinfo
        real_zi = zoneinfo.ZoneInfo

        def boom(_name):
            raise zoneinfo.ZoneInfoNotFoundError("no tzdata")
        zoneinfo.ZoneInfo = boom
        try:
            check("tzdata 없으면 고정 UTC+9 폴백", cm.now_kst() == datetime(2026, 11, 27, 9, 30, 0))
        finally:
            zoneinfo.ZoneInfo = real_zi
        # UTC 15:30 = KST 다음날 00:30 -> 날짜가 넘어가야 한다
        class FakeDT2(FakeDT):
            @classmethod
            def now(cls, tz=None):
                base = datetime(2026, 11, 27, 15, 30, 0, tzinfo=timezone.utc)
                return base.astimezone(tz) if tz else base.replace(tzinfo=None)
        cm.datetime = FakeDT2
        check("UTC 15:30 -> KST 11/28 00:30 (날짜 넘어감)", cm.now_kst() == datetime(2026, 11, 28, 0, 30, 0))
    finally:
        cm.datetime = real_dt


def test_c11_c12():
    print("\nT-C11/C12. 휴지통")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    a, _c, _u = mkrec(cid, date="2026-11-01", next_interval_months=6)
    b, _c, _u = mkrec(cid, category="wash", date="2026-11-02")
    d = cm.delete_record(a["id"], NOW)
    check("T-C11 기록 삭제 → deleted_at/purge_at", d["deleted_at"] == "2026-11-27 10:00:00" and d["purge_at"] == "2026-12-27 10:00:00", d)
    check("T-C11 이미 삭제 → already_deleted", err_of(cm.delete_record, a["id"], NOW) == ("already_deleted", 409, None, None))
    check("T-C11 휴지통 항목 수정 → deleted", err_of(cm.update_record, a["id"], {"memo": "x"}, NOW) == ("deleted", 409, None, None))
    check("T-C11 미삭제 복원 → not_deleted", err_of(cm.restore_record, b["id"], NOW) == ("not_deleted", 409, None, None))
    lst = listing()
    check("T-C11 활성 목록에서 빠지고 trash.records 에 보임(car_nickname 포함)",
          [r["id"] for r in lst["cars"][0]["records"]] == [b["id"]]
          and [r["id"] for r in lst["trash"]["records"]] == [a["id"]]
          and lst["trash"]["records"][0]["car_nickname"] == "아반떼"
          and lst["trash"]["records"][0]["purge_at"] == "2026-12-27 10:00:00")
    check("T-C11 휴지통 기록은 알림 대상에서 빠짐", a["id"] not in {i["record_id"] for i in cm.collect_active_schedules(TODAY)})
    r = cm.restore_record(a["id"], NOW)
    check("T-C11 복원 → 활성으로 복귀", r["id"] == a["id"] and len(listing()["cars"][0]["records"]) == 2
          and listing()["trash"]["records"] == [])
    # 개별로 먼저 지워 둔 기록 + 차량 삭제
    cm.delete_record(b["id"], NOW)
    out = cm.delete_car(cid, NOW)
    check("T-C12 차량 삭제 → deleted_at/purge_at", out["car_id"] == cid and out["purge_at"] == "2026-12-27 10:00:00")
    check("T-C12 이미 삭제된 차량 → already_deleted", err_of(cm.delete_car, cid, NOW) == ("already_deleted", 409, None, None))
    raw_recs = {r["id"]: r for r in raw()["records"]}
    check("T-C12 차량 삭제는 기록의 deleted_at 을 건드리지 않음", raw_recs[a["id"]]["deleted_at"] is None
          and raw_recs[b["id"]]["deleted_at"] == "2026-11-27 10:00:00")
    lst = listing()
    check("T-C12 활성 차량 목록 비었고 trash.cars 에 record_count(개별 삭제 제외) 포함",
          lst["cars"] == [] and len(lst["trash"]["cars"]) == 1 and lst["trash"]["cars"][0]["record_count"] == 1
          and lst["trash"]["records"] == [], lst["trash"])
    check("T-C12 trash.cars 키 집합", set(lst["trash"]["cars"][0]) == {
        "id", "nickname", "model", "model_year", "plate", "odometer_km", "odometer_updated_at", "created_at",
        "updated_at", "deleted_at", "purge_at", "record_count"}, set(lst["trash"]["cars"][0]))
    check("T-C12 차량 삭제 중 기록은 알림 대상에서 빠짐", cm.collect_active_schedules(TODAY) == [])
    check("T-C12 개별 기록 복원 → car_deleted", err_of(cm.restore_record, a["id"], NOW) == ("car_deleted", 409, None, None)
          and err_of(cm.restore_record, b["id"], NOW) == ("car_deleted", 409, None, None))
    check("T-C12 휴지통 차량에 기록 추가 → car_deleted",
          err_of(cm.add_record, cid, {"date": "2026-11-20", "category": "etc"}, NOW) == ("car_deleted", 409, None, None))
    check("T-C12 휴지통 차량 수정 → deleted", err_of(cm.update_car, cid, {"nickname": "z"}, NOW) == ("deleted", 409, None, None))
    check("T-C12 휴지통 차량의 기록 수정/삭제 → car_deleted",
          err_of(cm.update_record, a["id"], {"memo": "x"}, NOW) == ("car_deleted", 409, None, None)
          and err_of(cm.delete_record, a["id"], NOW) == ("car_deleted", 409, None, None))
    car = cm.restore_car(cid, NOW)
    lst = listing()
    check("T-C12 차량 복원 → 삭제 전 상태 그대로(개별 삭제했던 기록은 휴지통 유지)",
          [r["id"] for r in lst["cars"][0]["records"]] == [a["id"]] and [r["id"] for r in lst["trash"]["records"]] == [b["id"]])
    check("T-C12 미삭제 차량 복원 → not_deleted", err_of(cm.restore_car, cid, NOW) == ("not_deleted", 409, None, None))
    check("없는 id → not_found 404", err_of(cm.delete_car, "0" * 12, NOW) == ("not_found", 404, None, None)
          and err_of(cm.restore_record, "../etc", NOW) == ("not_found", 404, None, None)
          and err_of(cm.update_car, "ABCDEF123456", {}, NOW) == ("not_found", 404, None, None))


def test_c13():
    print("\nT-C13. 영구삭제")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    a, _c, _u = mkrec(cid, date="2026-11-01")
    b, _c, _u = mkrec(cid, category="wash", date="2026-11-02")
    cm.delete_record(a["id"], NOW)
    t29 = NOW + timedelta(days=29, hours=23)
    t30 = NOW + timedelta(days=30)
    check("29일 23시간 → 목록에 남음", [r["id"] for r in cm.list_for_api(t29)["trash"]["records"]] == [a["id"]])
    check("purge_expired(29일 23시간) → 아무것도 안 지움", cm.purge_expired(t29) == (0, 0) and len(raw()["records"]) == 2)
    with open(cm.CARS_FILE, "rb") as f:
        before = f.read()
    lst = cm.list_for_api(t30)
    with open(cm.CARS_FILE, "rb") as f:
        after = f.read()
    check("30일 → 조회 응답에서는 빠지지만 파일은 쓰지 않음(GET 은 읽기 전용)",
          lst["trash"]["records"] == [] and before == after and len(raw()["records"]) == 2)
    check("purge_expired(30일) → 기록 1건 삭제", cm.purge_expired(t30) == (0, 1) and [r["id"] for r in raw()["records"]] == [b["id"]])
    # 차량 영구삭제: 개별 휴지통 기록 포함 전부
    other = mkcar("두번째", odo=5)
    o1, _c, _u = mkrec(other["id"], date="2026-11-01")
    o2, _c, _u = mkrec(other["id"], category="wash", date="2026-11-02")
    cm.delete_record(o1["id"], NOW)
    cm.delete_car(other["id"], NOW)
    lst = cm.list_for_api(t29)
    check("차량 29일 23시간 → trash.cars 에 남음", [c["id"] for c in lst["trash"]["cars"]] == [other["id"]])
    lst = cm.list_for_api(t30)
    check("차량 30일 → 조회에서 빠짐", lst["trash"]["cars"] == [] and [c["id"] for c in lst["cars"]] == [cid])
    check("purge_expired(30일) → 차량 1 + 그 기록 전부(개별 휴지통 포함) 삭제",
          cm.purge_expired(t30) == (1, 2) and [c["id"] for c in raw()["cars"]] == [cid]
          and all(r["car_id"] == cid for r in raw()["records"]), (raw()["cars"], raw()["records"]))
    check("영구삭제된 항목은 not_found", err_of(cm.restore_car, other["id"], t30) == ("not_found", 404, None, None)
          and err_of(cm.restore_record, o1["id"], t30) == ("not_found", 404, None, None))
    # 쓰기 요청이 저장 직전에 함께 정리
    cm.delete_record(b["id"], NOW)
    cm.add_record(cid, {"date": "2026-11-20", "category": "etc"}, t30)
    check("쓰기 요청이 같은 락 안에서 만료 항목을 함께 정리", b["id"] not in {r["id"] for r in raw()["records"]})


def test_c14():
    print("\nT-C14. 개수 상한")
    fresh()
    with mock.patch.object(cm, "MAX_CARS", 2), mock.patch.object(cm, "MAX_RECORDS", 3):
        c1 = mkcar("a")
        c2 = mkcar("b")
        check("차량 상한(휴지통 포함) → too_many 409", err_of(cm.add_car, {"nickname": "c"}, NOW) == ("too_many", 409, None, None))
        cm.delete_car(c2["id"], NOW)
        check("휴지통 차량도 개수에 포함", err_of(cm.add_car, {"nickname": "c"}, NOW) == ("too_many", 409, None, None))
        for _ in range(3):
            mkrec(c1["id"], category="etc")
        check("기록 상한 → too_many 409", err_of(cm.add_record, c1["id"], {"date": "2026-11-20", "category": "etc"}, NOW)
              == ("too_many", 409, None, None))
        check("실패한 요청은 파일을 바꾸지 않음", len(raw()["records"]) == 3 and len(raw()["cars"]) == 2)


def test_c15():
    print("\nT-C15. 동시성")
    fresh()
    car = mkcar(odo=1)
    errors = []

    def work(i):
        try:
            cm.add_record(car["id"], {"date": "2026-11-20", "category": "etc", "memo": f"m{i}"}, NOW)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    ts = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    data = raw()
    check("스레드 20개 동시 추가 → 20건 모두 저장, JSON 정상, 오류 없음",
          not errors and len(data["records"]) == 20 and len({r["id"] for r in data["records"]}) == 20
          and {r["memo"] for r in data["records"]} == {f"m{i}" for i in range(20)}, errors[:2])
    check("동시 쓰기 후 .tmp 잔존 없음", not [n for n in os.listdir(cm.DATA_DIR) if n.endswith(".tmp")])


def test_c16():
    print("\nT-C16. 알 수 없는 카테고리가 저장돼 있어도 죽지 않음")
    fresh()
    car = mkcar(odo=1000)
    r, _c, _u = mkrec(car["id"], category="etc", next_interval_months=1)
    data = raw()
    data["records"][0]["category"] = "legacy_zzz"
    with open(cm.CARS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    try:
        lst = listing(datetime(2026, 12, 25, 9, 0, 0))
        items = cm.collect_alert_items(date(2026, 12, 25))
        ok = lst["cars"][0]["records"][0]["category"] == "legacy_zzz" and lst["cars"][0]["records"][0]["schedule"] is not None
        check("조회·예정 계산·알림 수집이 죽지 않음(label 은 id 그대로)", ok and items and items[0]["label"] == "legacy_zzz", items)
    except Exception as e:  # noqa: BLE001
        check("조회·예정 계산·알림 수집이 죽지 않음", False, repr(e))
    check("그 기록의 다른 필드 수정은 가능(카테고리 유지)", err_of(cm.update_record, r["id"], {"memo": "x"}, NOW) is None)


def test_misc():
    print("\n기타. 정렬·키 집합·알림 수집")
    fresh()
    a = mkcar("첫째", odo=10)
    b = mkcar("둘째", odo=20, now=datetime(2026, 11, 27, 10, 0, 1))
    mkrec(a["id"], category="etc", date="2026-11-01")
    mkrec(a["id"], category="wash", date="2026-11-10")
    mkrec(a["id"], category="tire", date="2026-11-10", now=datetime(2026, 11, 27, 10, 0, 5))
    lst = listing()
    check("cars 는 등록 순", [c["nickname"] for c in lst["cars"]] == ["첫째", "둘째"])
    recs = lst["cars"][0]["records"]
    check("기록은 date 내림차순 → 같으면 created_at 내림차순", [r["category"] for r in recs] == ["tire", "wash", "etc"], recs)
    check("응답 최상위 키", set(lst) == {"categories", "settings", "today", "cars", "trash"})
    check("settings", lst["settings"] == {"upcoming_km": 500, "upcoming_days": 7, "trash_days": 30, "odometer_stale_days": 30})
    check("차량 키 집합(4-2)", set(lst["cars"][0]) == {"id", "nickname", "model", "model_year", "plate", "odometer_km",
                                                       "odometer_updated_at", "odometer_stale", "created_at", "updated_at", "records"})
    check("기록 키 집합(4-2)", set(recs[0]) == {"id", "car_id", "date", "category", "odometer_km", "cost_krw", "place", "memo",
                                                "next_interval_km", "next_interval_months", "schedule_closed_at",
                                                "created_at", "updated_at", "schedule"})
    check("today", lst["today"] == "2026-11-27")
    # 알림 수집: 임박만
    r1, _c, _u = mkrec(b["id"], category="parts", date="2026-11-20", next_interval_months=1)  # 12/20 → 23일 남음(ok)
    r2, _c, _u = mkrec(b["id"], category="insurance_tax", date="2026-05-27", next_interval_months=6)  # 11/27 → 오늘(upcoming)
    r3, _c, _u = mkrec(b["id"], category="etc", date="2026-01-01", next_interval_months=6)  # 7/1 → overdue
    got = {i["record_id"]: i["status"] for i in cm.collect_alert_items(TODAY)}
    check("collect_alert_items: upcoming/overdue 만", got == {r2["id"]: "upcoming", r3["id"]: "overdue"}, got)
    it = [i for i in cm.collect_alert_items(TODAY) if i["record_id"] == r3["id"]][0]
    check("알림 항목 키 = record_id|due_date|due_km", it["key"] == f"{r3['id']}|2026-07-01|" and it["nickname"] == "둘째"
          and it["label"] == "기타" and "plate" not in it and "memo" not in it, it)


def main():
    print(f"임시 폴더: {TMP_ROOT}")
    try:
        test_c1_c2()
        test_c3()
        test_c4()
        test_c5()
        test_c6()
        test_c7()
        test_c8_c9()
        test_c10()
        test_kst()
        test_c11_c12()
        test_c13()
        test_c14()
        test_c15()
        test_c16()
        test_misc()
        after = _hash_tree(REAL_DATA_DIR) if os.path.isdir(REAL_DATA_DIR) else {}
        check("운영 data/ 해시 전후 동일(cars.json 등 생성 없음)", after == DATA_BEFORE)
    finally:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
    print(f"\n통과 {PASS}건, 실패 {len(FAILS)}건")
    for f in FAILS:
        print(f"  FAIL: {f}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
