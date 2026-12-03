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
    # (2차, 설계 10-5/10-10) 차량 주행거리가 있으면 기록 주행거리가 없어도 간격 km 를 쓸 수 있다(기준값 저장).
    # requires_odometer 는 이제 "기록·차량 주행거리 둘 다 없을 때"만 → 주행거리 없는 차량으로 검사한다.
    check("(수정) 차량 주행거리 있음 + 기록 주행거리 없음 + 간격 km → 이제 성공",
          err_of(rec, next_interval_km=10000) is None)
    no_odo = mkcar("주행거리없음")
    check("next_interval_km 인데 기록·차량 주행거리 둘 다 없음 → requires_odometer",
          invalid(cm.add_record, "next_interval_km", "requires_odometer", no_odo["id"],
                  {"date": "2026-11-20", "category": "engine_oil", "next_interval_km": 10000}, NOW))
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
    check("응답 schedule 키 집합(+due_km_basis, 10-5)", set(r["schedule"]) == {
        "due_date", "due_km", "due_km_basis", "remaining_days", "remaining_km", "status", "active", "inactive_reason"},
          set(r["schedule"]))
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
        "updated_at", "deleted_at", "purge_at", "record_count", "plan_count"}, set(lst["trash"]["cars"][0]))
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
    check("응답 최상위 키(+plan_date_max, 10-8-1)", set(lst) == {"categories", "settings", "today", "plan_date_max", "cars", "trash"})
    check("settings(+plan_max_months)", lst["settings"] == {"upcoming_km": 500, "upcoming_days": 7, "trash_days": 30,
                                                           "odometer_stale_days": 30, "plan_max_months": 36})
    check("차량 키 집합(4-2, +plans)", set(lst["cars"][0]) == {"id", "nickname", "model", "model_year", "plate", "odometer_km",
                                                       "odometer_updated_at", "odometer_stale", "created_at", "updated_at",
                                                       "records", "plans"})
    check("기록 키 집합(4-2, +base_odometer_km·from_plan_id)", set(recs[0]) == {
        "id", "car_id", "date", "category", "odometer_km", "cost_krw", "place", "memo",
        "next_interval_km", "next_interval_months", "base_odometer_km", "from_plan_id", "schedule_closed_at",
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


# ---------------------------------------------------------------------------
# 2차 확장: 예약(미래 일정) · 주행거리 기준값 (설계 10-10: T-P1~P10, T-B1~B6)
# ---------------------------------------------------------------------------

def mkplan(_cid, now=NOW, **extra):   # 첫 인자 이름을 _cid 로: extra 에 car_id 키(무시 확인용)를 넘길 수 있게
    p = {"date": "2026-12-15", "category": "inspection"}
    p.update(extra)
    return cm.add_plan(_cid, p, now)


def plan_in_list(car_id, plan_id, now=NOW):
    for c in listing(now)["cars"]:
        if c["id"] == car_id:
            for p in c["plans"]:
                if p["id"] == plan_id:
                    return p
    return None


def write_raw(obj):
    with open(cm.CARS_FILE, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def file_bytes():
    with open(cm.CARS_FILE, "rb") as f:
        return f.read()


def test_p1_p2():
    print("\nT-P1/P2. 하위 호환(운영 형태 파일: plans 없음) · plans 손상")
    fresh()
    legacy_car = {"id": "c81f0a2d93b4", "nickname": "아반떼", "model": "아반떼 CN7", "model_year": 2022, "plate": "12가3456",
                  "odometer_km": 48200, "odometer_updated_at": "2026-11-20", "created_at": "2026-11-20 10:02:11",
                  "updated_at": "2026-11-20 10:02:11", "deleted_at": None}
    legacy_rec = {"id": "5e0b7c11aa90", "car_id": "c81f0a2d93b4", "date": "2026-11-20", "category": "engine_oil",
                  "odometer_km": 48200, "cost_krw": 89000, "place": "블루핸즈", "memo": "0W-20", "next_interval_km": 10000,
                  "next_interval_months": 12, "schedule_closed_at": None, "created_at": "2026-11-20 10:05:40",
                  "updated_at": "2026-11-20 10:05:40", "deleted_at": None}
    write_raw({"version": 1, "cars": [legacy_car], "records": [legacy_rec]})
    before = file_bytes()
    lst = listing()
    sched = lst["cars"][0]["records"][0]["schedule"]
    check("T-P1 plans 없는 파일 → 정상 로드, plans: [] / trash.plans: []",
          lst["cars"][0]["plans"] == [] and lst["trash"]["plans"] == [], lst["cars"][0].get("plans"))
    check("T-P1 기존 예정 값이 변경 전과 동일(due_date·due_km·남은 값·상태)",
          sched["due_date"] == "2027-11-20" and sched["due_km"] == 58200 and sched["remaining_days"] == 358
          and sched["remaining_km"] == 10000 and sched["status"] == "ok" and sched["active"] is True
          and sched["due_km_basis"] == "record", sched)
    cm.collect_active_schedules(TODAY)
    cm.collect_active_plans(TODAY)
    cm.purge_expired(NOW)
    check("T-P1 읽기·수집·정리만으로는 파일 바이트가 그대로(첫 쓰기 전 불변)", file_bytes() == before)
    cm.add_car({"nickname": "둘째"}, NOW)
    data = raw()
    check("T-P1 쓰기 1회 후: 기존 차량·기록 필드 값 그대로(키가 늘지 않음) + plans: [] 추가, version 1 유지",
          data["cars"][0] == legacy_car and data["records"][0] == legacy_rec and data["plans"] == []
          and data["version"] == 1 and len(data["cars"]) == 2, data)
    r, _c, _u = cm.update_record("5e0b7c11aa90", {"memo": "수정"}, NOW)
    check("T-P1 옛 기록도 정상 수정(기준값 규칙: 기록 주행거리가 있으니 base 는 None)",
          r["memo"] == "수정" and r["base_odometer_km"] is None and r["from_plan_id"] is None
          and r["schedule"]["due_km"] == 58200)

    fresh()
    bad_cases = (("plans 가 숫자", {"version": 1, "cars": [], "records": [], "plans": 5}),
                 ("plans 가 null", {"version": 1, "cars": [], "records": [], "plans": None}),
                 ("plans 항목이 dict 아님", {"version": 1, "cars": [], "records": [], "plans": [1]}),
                 ("plans 항목에 id 없음", {"version": 1, "cars": [], "records": [], "plans": [{"car_id": "x"}]}),
                 ("plans 항목 id 가 문자열 아님", {"version": 1, "cars": [], "records": [], "plans": [{"id": 5}]}))
    for label, obj in bad_cases:
        write_raw(obj)
        orig = file_bytes()
        results = []
        for fn in (lambda: cm.add_car({"nickname": "x"}, NOW), lambda: cm.list_for_api(NOW),
                   lambda: cm.purge_expired(NOW), lambda: cm.collect_active_plans(TODAY),
                   lambda: cm.collect_active_schedules(TODAY), lambda: cm.add_plan("a" * 12, {"date": "2026-12-15", "category": "etc"}, NOW),
                   lambda: cm.restore_plan("a" * 12, NOW)):
            try:
                fn()
                results.append(False)
            except CarStoreCorrupt:
                results.append(True)
        check(f"T-P2 {label} → 모든 경로 CarStoreCorrupt, 원본 바이트 그대로, .bak/.tmp 안 생김",
              all(results) and file_bytes() == orig and not os.path.exists(cm.BAK_FILE)
              and not os.path.exists(cm.CARS_FILE + ".tmp"), results)


def test_p3_p4():
    print("\nT-P3/P4. 예약 검증 · 수정 시 같은 날짜는 범위 검사 생략")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    today = TODAY
    d = lambda delta: (today + timedelta(days=delta)).isoformat()  # noqa: E731
    check("date 빈칸(키 없음) → required", invalid(cm.add_plan, "date", "required", cid, {"category": "etc"}, NOW))
    check("category 없음 → required", invalid(cm.add_plan, "category", "required", cid, {"date": d(5)}, NOW))
    check("오늘-2일 → past_date", invalid(mkplan, "date", "past_date", cid, date=d(-2)))
    check("오늘-1일 OK", err_of(mkplan, cid, date=d(-1)) is None)
    check("오늘 OK / 내일 OK / 기록과 달리 미래 허용", err_of(mkplan, cid, date=d(0)) is None and err_of(mkplan, cid, date=d(1)) is None
          and err_of(mkplan, cid, date=d(400)) is None)
    limit = cm.add_months(today, 36)
    check("정확히 3년(36개월) OK", err_of(mkplan, cid, date=limit.isoformat()) is None, limit)
    check("3년+1일 → too_far", invalid(mkplan, "date", "too_far", cid, date=(limit + timedelta(days=1)).isoformat()))
    check("2026-02-30 → invalid_date", invalid(mkplan, "date", "invalid_date", cid, date="2026-02-30"))
    check("형식 다름 → invalid_date", invalid(mkplan, "date", "invalid_date", cid, date="2026/12/15"))
    check("date 숫자 → type", invalid(mkplan, "date", "type", cid, date=20261215))
    check("없는 카테고리 → unknown_category", invalid(mkplan, "category", "unknown_category", cid, category="nope"))
    check("category 숫자 → type", invalid(mkplan, "category", "type", cid, category=3))
    with mock.patch.object(cm, "CATEGORIES", cm.CATEGORIES + [
            {"id": "old", "label": "옛것", "supersede": False, "schedulable": True, "hidden": True},
            {"id": "fuel", "label": "주유", "supersede": False, "schedulable": False, "hidden": False}]):
        check("hidden 카테고리로 새 예약 → unknown_category", invalid(mkplan, "category", "unknown_category", cid, category="old"))
        check("schedulable:false 카테고리도 예약은 가능(예약과 무관)", err_of(mkplan, cid, category="fuel") is None)
    for label, val, det in (("true", True, "type"), ('"1"', "1", "type"), ("1.5", 1.5, "type"), ("-1", -1, "range"),
                            ("2000001", 2_000_001, "range")):
        check(f"target_odometer_km {label} → {det}", invalid(mkplan, "target_odometer_km", det, cid, target_odometer_km=val))
    check("target_odometer_km 0 / 2,000,000 OK", err_of(mkplan, cid, target_odometer_km=0) is None
          and err_of(mkplan, cid, target_odometer_km=2_000_000) is None)
    check("expected_cost_krw -1 → range", invalid(mkplan, "expected_cost_krw", "range", cid, expected_cost_krw=-1))
    check("expected_cost_krw 0 허용", err_of(mkplan, cid, expected_cost_krw=0) is None)
    check("expected_cost_krw bool → type", invalid(mkplan, "expected_cost_krw", "type", cid, expected_cost_krw=False))
    check("memo 1001자 → too_long", invalid(mkplan, "memo", "too_long", cid, memo="a" * 1001))
    check("memo 제어문자 → invalid_chars", invalid(mkplan, "memo", "invalid_chars", cid, memo="a\x07b"))
    check("place 51자 → too_long", invalid(mkplan, "place", "too_long", cid, place="a" * 51))
    p = mkplan(cid, memo="오전 10시\r\n<예약>", odometer_km=5, cost_krw=7, next_interval_km=1, next_interval_months=1,
               id="aaaaaaaaaaaa", car_id="bbbbbbbbbbbb", completed_at="2026-01-01 00:00:00", deleted_at="2026-01-01 00:00:00")
    saved = [x for x in raw()["plans"] if x["id"] == p["id"]][0]
    check("예약에 odometer_km·cost_krw·next_interval_*·서버 관리 필드를 보내도 무시(저장 안 됨)",
          not ({"odometer_km", "cost_krw", "next_interval_km", "next_interval_months"} & set(saved))
          and p["id"] != "aaaaaaaaaaaa" and saved["car_id"] == cid and saved["completed_at"] is None
          and saved["deleted_at"] is None and saved["memo"] == "오전 10시\n<예약>", saved)
    check("예약 응답 키 집합(공개 예약, 10-8-1)", set(p) == {
        "id", "car_id", "date", "category", "target_odometer_km", "expected_cost_krw", "place", "memo", "completed_at",
        "completed_record_id", "created_at", "updated_at", "remaining_days", "remaining_km", "status"}, set(p))

    print("T-P4. 수정")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    p = mkplan(cid, date="2026-12-15", memo="처음")
    later = datetime(2026, 12, 20, 9, 0, 0)   # 예약 날짜(12/15)가 이미 지난 시점
    check("T-P4 이미 날짜가 지난 예약에 같은 date + 메모 변경(폼 전체 재전송) → 성공",
          err_of(cm.update_plan, p["id"], {"date": "2026-12-15", "category": "inspection", "memo": "수정"}, later) is None
          and plan_in_list(cid, p["id"], later)["memo"] == "수정")
    check("T-P4 다른 과거 날짜 → past_date", invalid(cm.update_plan, "date", "past_date", p["id"], {"date": "2026-12-01"}, later))
    check("T-P4 미래로 옮기기 OK", err_of(cm.update_plan, p["id"], {"date": "2027-01-10"}, later) is None)
    check("T-P4 3년 초과로 옮기기 → too_far", invalid(cm.update_plan, "date", "too_far", p["id"], {"date": "2031-01-01"}, later))
    check("T-P4 nickname 같은 건 없음 — category 를 비우면 type", invalid(cm.update_plan, "category", "type", p["id"], {"category": None}, later))
    check("T-P4 없는 예약 → not_found", err_of(cm.update_plan, "0" * 12, {"memo": "x"}, NOW) == ("not_found", 404, None, None)
          and err_of(cm.update_plan, "../x", {"memo": "x"}, NOW) == ("not_found", 404, None, None))
    with mock.patch.object(cm, "CATEGORIES", cm.CATEGORIES + [
            {"id": "old", "label": "옛것", "supersede": False, "schedulable": True, "hidden": True}]):
        p2 = cm.add_plan(cid, {"date": "2026-12-15", "category": "etc"}, NOW)
        cm.update_plan(p2["id"], {"category": "etc"}, NOW)
        raw_data = raw()
        for x in raw_data["plans"]:
            if x["id"] == p2["id"]:
                x["category"] = "old"
        write_raw(raw_data)
        check("T-P4 hidden 이 된 기존 카테고리는 같은 값이면 유지 허용(same_as_stored)",
              err_of(cm.update_plan, p2["id"], {"category": "old", "memo": "m"}, NOW) is None)


def test_p5():
    print("\nT-P5. 격리: 예약은 기록 경로(대체·주행거리 갱신·목록·개수 상한)에 섞이지 않는다")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    old, _c, _u = mkrec(cid, date="2026-10-01", odometer_km=900, next_interval_months=12)   # engine_oil, 활성 예정
    p = mkplan(cid, category="engine_oil", date="2026-12-15", target_odometer_km=99999)
    check("기존 기록 예정이 superseded 되지 않음(미래 엔진오일 예약이 '가장 나중'이 되지 않음)",
          sched_of(cid, old["id"])["active"] is True and sched_of(cid, old["id"])["inactive_reason"] is None)
    check("차량 주행거리 불변(목표 km 가 커도 올리지 않음)", [c for c in listing()["cars"] if c["id"] == cid][0]["odometer_km"] == 1000)
    check("기록 목록·파일의 records 에 안 섞임", len(listing()["cars"][0]["records"]) == 1 and len(raw()["records"]) == 1
          and len(raw()["plans"]) == 1)
    check("_superseded_ids 가 예약을 보지 않음", cm._superseded_ids(raw()) == set())
    check("collect_active_schedules 에 예약이 없음", {i["record_id"] for i in cm.collect_active_schedules(TODAY)} == {old["id"]})
    with mock.patch.object(cm, "MAX_RECORDS", 1):
        check("MAX_RECORDS=1 이고 기록 1건이어도 예약 추가는 가능(기록 개수에 안 셈)", err_of(mkplan, cid) is None)
        check("같은 상황에서 기록 추가는 too_many", err_of(cm.add_record, cid, {"date": "2026-11-20", "category": "etc"}, NOW)
              == ("too_many", 409, None, None))
    with mock.patch.object(cm, "MAX_PLANS", 2):
        check("예약 상한(휴지통·완료 포함) → too_many 409", err_of(mkplan, cid) == ("too_many", 409, None, None))
        check("실패한 요청은 파일을 바꾸지 않음", len(raw()["plans"]) == 2)


def test_p6():
    print("\nT-P6. 예약 상태 경계")
    j = cm.judge_plan_status
    for dd, want in ((8, "ok"), (7, "upcoming"), (2, "upcoming"), (1, "d1"), (0, "today"), (-1, "overdue")):
        check(f"remaining_days {dd} → {want}", j(dd, None) == want, j(dd, None))
    for k, want in ((501, "ok"), (500, "upcoming"), (1, "upcoming"), (0, "overdue"), (-1, "overdue")):
        check(f"remaining_km {k}(날짜 여유 100일) → {want}", j(100, k) == want, j(100, k))
    check("날짜 여유 + km 도달 → overdue", j(100, -5) == "overdue")
    check("D-1 이어도 km 도달이면 overdue", j(1, 0) == "overdue")
    check("D-DAY 는 km 임박보다 today 가 우선", j(0, 300) == "today")
    check("D-1 은 km 임박보다 d1 이 우선", j(1, 300) == "d1")
    check("날짜 먼 + km 임박 → upcoming", j(30, 300) == "upcoming")
    fresh()
    c1 = mkcar("주행있음", odo=1000)
    c2 = mkcar("주행없음")
    pa = mkplan(c1["id"], date="2027-06-01", target_odometer_km=1500)   # 500km 남음 → upcoming
    pb = mkplan(c2["id"], date="2027-06-01", target_odometer_km=1500)   # 차량 주행거리 없음 → remaining_km None
    pc = mkplan(c1["id"], date="2026-11-26")                            # 어제 → overdue
    x = plan_in_list(c1["id"], pa["id"])
    check("목표 km 가 있고 차량 주행거리가 있으면 remaining_km = 목표 - 현재", x["remaining_km"] == 500 and x["status"] == "upcoming", x)
    y = plan_in_list(c2["id"], pb["id"])
    check("차량 주행거리가 없으면 remaining_km None → 날짜로만 판정(ok)", y["remaining_km"] is None and y["status"] == "ok", y)
    z = plan_in_list(c1["id"], pc["id"])
    check("어제 날짜 예약 → remaining_days -1, overdue", z["remaining_days"] == -1 and z["status"] == "overdue", z)
    check("cars[].plans 는 날짜 오름차순", [p["id"] for p in listing()["cars"][0]["plans"]] == [pc["id"], pa["id"]])
    check("plan_date_max = 오늘 + 36개월", listing()["plan_date_max"] == "2029-11-27")


def test_p7():
    print("\nT-P7. 예약 휴지통")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    p = mkplan(cid, memo="m")
    q = mkplan(cid, date="2026-12-20")
    out = cm.delete_plan(p["id"], NOW)
    check("삭제 → plan_id/deleted_at/purge_at", set(out) == {"plan_id", "deleted_at", "purge_at"}
          and out["purge_at"] == "2026-12-27 10:00:00", out)
    check("이미 삭제 → already_deleted", err_of(cm.delete_plan, p["id"], NOW) == ("already_deleted", 409, None, None))
    check("휴지통 예약 수정 → deleted", err_of(cm.update_plan, p["id"], {"memo": "x"}, NOW) == ("deleted", 409, None, None))
    check("휴지통에 없는 예약 복원 → not_deleted", err_of(cm.restore_plan, q["id"], NOW) == ("not_deleted", 409, None, None))
    lst = listing()
    check("활성 목록에서 빠지고 trash.plans 에 car_nickname·purge_at 과 함께 보임",
          [x["id"] for x in lst["cars"][0]["plans"]] == [q["id"]] and [x["id"] for x in lst["trash"]["plans"]] == [p["id"]]
          and lst["trash"]["plans"][0]["car_nickname"] == "아반떼" and lst["trash"]["plans"][0]["purge_at"] == "2026-12-27 10:00:00")
    check("trash.plans 키 집합", set(lst["trash"]["plans"][0]) == {
        "id", "car_id", "car_nickname", "date", "category", "target_odometer_km", "expected_cost_krw", "place", "memo",
        "completed_at", "completed_record_id", "created_at", "updated_at", "deleted_at", "purge_at"}, set(lst["trash"]["plans"][0]))
    check("휴지통 예약은 알림 대상에서 빠짐", p["id"] not in {i["plan_id"] for i in cm.collect_active_plans(TODAY)}
          and q["id"] in {i["plan_id"] for i in cm.collect_active_plans(TODAY)})
    r = cm.restore_plan(p["id"], NOW)
    check("복원 → 활성 복귀, 내용 그대로", r["id"] == p["id"] and r["memo"] == "m" and len(listing()["cars"][0]["plans"]) == 2
          and listing()["trash"]["plans"] == [])
    cm.delete_plan(p["id"], NOW)   # 개별로 먼저 휴지통에 보낸 예약
    cm.delete_car(cid, NOW)
    lst = listing()
    check("차량 삭제는 예약의 deleted_at 을 건드리지 않음", {x["id"]: x["deleted_at"] for x in raw()["plans"]}
          == {p["id"]: "2026-11-27 10:00:00", q["id"]: None})
    check("차량 휴지통 → 활성 차량 없음, trash.cars[].plan_count(휴지통 아닌 미완료 예약 수) = 1, trash.plans 는 비어 보임",
          lst["cars"] == [] and lst["trash"]["cars"][0]["plan_count"] == 1 and lst["trash"]["plans"] == [], lst["trash"])
    check("차량 휴지통이면 예약은 알림 대상에서 빠짐", cm.collect_active_plans(TODAY) == [])
    check("차량 휴지통: 예약 개별 복원 → car_deleted", err_of(cm.restore_plan, p["id"], NOW) == ("car_deleted", 409, None, None))
    check("차량 휴지통: 예약 수정/삭제 → car_deleted", err_of(cm.update_plan, q["id"], {"memo": "x"}, NOW) == ("car_deleted", 409, None, None)
          and err_of(cm.delete_plan, q["id"], NOW) == ("car_deleted", 409, None, None))
    check("휴지통 차량에 예약 추가 → car_deleted", err_of(mkplan, cid) == ("car_deleted", 409, None, None))
    cm.restore_car(cid, NOW)
    lst = listing()
    check("차량 복원 → 예약이 삭제 전 상태 그대로(개별 삭제했던 예약은 휴지통 유지)",
          [x["id"] for x in lst["cars"][0]["plans"]] == [q["id"]] and [x["id"] for x in lst["trash"]["plans"]] == [p["id"]])
    check("없는 id → not_found", err_of(cm.delete_plan, "0" * 12, NOW) == ("not_found", 404, None, None)
          and err_of(cm.restore_plan, "ABCDEF123456", NOW) == ("not_found", 404, None, None)
          and err_of(mkplan, "0" * 12) == ("not_found", 404, None, None))


def test_p8():
    print("\nT-P8. 예약 영구삭제")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    a = mkplan(cid, memo="a")
    b = mkplan(cid, memo="b")
    cm.delete_plan(a["id"], NOW)
    t29 = NOW + timedelta(days=29, hours=23)
    t30 = NOW + timedelta(days=30)
    check("29일 23시간 → trash.plans 에 남음, purge_expired 는 아무것도 안 지움",
          [x["id"] for x in cm.list_for_api(t29)["trash"]["plans"]] == [a["id"]] and cm.purge_expired(t29) == (0, 0)
          and len(raw()["plans"]) == 2)
    before = file_bytes()
    lst = cm.list_for_api(t30)
    check("30일 → 조회 응답에서는 빠지지만 파일은 쓰지 않음(GET 은 읽기 전용)",
          lst["trash"]["plans"] == [] and file_bytes() == before)
    res = cm.purge_expired(t30)
    check("purge_expired 반환값은 여전히 (차량 수, 기록 수) 2-튜플이고, 예약만 지워져도 저장됨",
          res == (0, 0) and isinstance(res, tuple) and len(res) == 2 and [x["id"] for x in raw()["plans"]] == [b["id"]], res)
    check("영구삭제된 예약은 not_found", err_of(cm.restore_plan, a["id"], t30) == ("not_found", 404, None, None))
    # 차량 영구삭제 → 그 예약 전부(개별 휴지통 포함)
    other = mkcar("두번째", odo=5)
    o1 = mkplan(other["id"], memo="o1")
    o2 = mkplan(other["id"], memo="o2")
    cm.delete_plan(o1["id"], NOW)
    cm.delete_car(other["id"], NOW)
    check("차량 29일 23시간 → 차량·예약 유지", len(raw()["plans"]) == 3 and cm.purge_expired(t29) == (0, 0)
          and {x["id"] for x in raw()["plans"]} >= {o1["id"], o2["id"]})
    cm.purge_expired(t30)
    check("차량 30일 → 그 차량의 예약 전부(개별 휴지통·활성 모두) 영구삭제, 다른 차 예약은 유지",
          {x["id"] for x in raw()["plans"]} == {b["id"]} and [c["id"] for c in raw()["cars"]] == [cid], raw()["plans"])
    # 고아 예약
    data = raw()
    data["plans"].append({"id": "f" * 12, "car_id": "e" * 12, "date": "2026-12-15", "category": "etc", "deleted_at": None,
                          "completed_at": None})
    write_raw(data)
    cm.purge_expired(NOW)
    check("car_id 차량이 없는 고아 예약 → 영구삭제", {x["id"] for x in raw()["plans"]} == {b["id"]})
    # 완료된 예약: completed_at + 30일
    fresh()
    car = mkcar(odo=1000)
    p = mkplan(car["id"])
    cm.complete_plan(p["id"], {}, NOW)
    check("완료 예약 29일 23시간 → 유지", cm.purge_expired(t29) == (0, 0) and len(raw()["plans"]) == 1)
    check("완료 예약 30일 → 영구삭제(기록은 남음)", cm.purge_expired(t30) == (0, 0) and raw()["plans"] == [] and len(raw()["records"]) == 1)
    # 쓰기 요청이 저장 직전에 함께 정리
    fresh()
    car = mkcar(odo=1000)
    p = mkplan(car["id"])
    cm.delete_plan(p["id"], NOW)
    mkplan(car["id"], now=t30, date="2027-01-10")
    check("쓰기 요청이 같은 락 안에서 만료 예약을 함께 정리", p["id"] not in {x["id"] for x in raw()["plans"]})
    check("해석 불가한 deleted_at/completed_at 은 지우지 않음(안전한 쪽)", cm._is_expired({"deleted_at": "깨짐"}, t30) is False
          and cm._completed_expired({"completed_at": "깨짐"}, t30) is False
          and cm._completed_expired({"completed_at": None}, t30) is False)


def test_p9_p10():
    print("\nT-P9/P10. 완료 처리 · 완료 취소")
    import inspect
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]
    old, _c, _u = mkrec(cid, date="2026-05-01", odometer_km=500, next_interval_months=12)   # engine_oil 활성 예정
    p = mkplan(cid, category="engine_oil", date="2026-12-15", expected_cost_krw=150000, place="블루핸즈", memo="오전 10시")
    check("완료 전: 옛 기록 예정 활성", sched_of(cid, old["id"])["active"] is True)
    check("완료는 add_record 와 같은 _insert_record 를 씀(두 경로가 갈라지지 않음)",
          "_insert_record" in inspect.getsource(cm.complete_plan) and "_insert_record" in inspect.getsource(cm.add_record))
    # 실패 경로: 예약은 변하지 않아야 한다
    before = file_bytes()
    check("T-P9 미래 날짜(오늘+2일) → future_date, 예약·기록 변화 없음",
          invalid(cm.complete_plan, "date", "future_date", p["id"], {"date": (TODAY + timedelta(days=2)).isoformat()}, NOW)
          and file_bytes() == before and plan_in_list(cid, p["id"]) is not None)
    check("T-P9 category 가 숨김/없는 값 → unknown_category", invalid(cm.complete_plan, "category", "unknown_category",
                                                                     p["id"], {"category": "nope"}, NOW))
    check("T-P9 odometer_km 문자열 → type(기록 필드명으로 알림)", invalid(cm.complete_plan, "odometer_km", "type", p["id"],
                                                                    {"odometer_km": "1"}, NOW))
    check("T-P9 없는 예약 → not_found", err_of(cm.complete_plan, "0" * 12, {}, NOW) == ("not_found", 404, None, None))
    with mock.patch.object(cm, "MAX_RECORDS", 1):
        check("T-P9 기록 개수 상한 → too_many, 예약 완료 안 됨", err_of(cm.complete_plan, p["id"], {}, NOW) == ("too_many", 409, None, None)
              and plan_in_list(cid, p["id"]) is not None)
    # 성공
    rec, plan, c, upd = cm.complete_plan(p["id"], {}, NOW)
    check("T-P9 기본값: 날짜=오늘, 종류·장소·메모=예약 값, 비용=None(예상 비용을 자동으로 옮기지 않음)",
          rec["date"] == "2026-11-27" and rec["category"] == "engine_oil" and rec["place"] == "블루핸즈" and rec["memo"] == "오전 10시"
          and rec["cost_krw"] is None and rec["odometer_km"] is None and rec["next_interval_km"] is None, rec)
    check("T-P9 from_plan_id 링크 + 예약 completed_at/completed_record_id", rec["from_plan_id"] == p["id"]
          and plan["completed_at"] == "2026-11-27 10:00:00" and plan["completed_record_id"] == rec["id"], plan)
    check("T-P9 완료한 예약은 활성 목록·알림 수집에서 사라짐", listing()["cars"][0]["plans"] == []
          and cm.collect_active_plans(TODAY) == [] and listing()["trash"]["plans"] == [])
    check("T-P9 완료 기록(엔진오일)이 옛 기록의 예정을 대체함", sched_of(cid, old["id"])["inactive_reason"] == "superseded")
    check("T-P9 주행거리가 없으면 차량 주행거리 불변", upd is False and c["odometer_km"] == 1000)
    check("T-P9 다시 완료 → completed", err_of(cm.complete_plan, p["id"], {}, NOW) == ("completed", 409, None, None))
    check("T-P9 완료 예약 수정/삭제 → completed", err_of(cm.update_plan, p["id"], {"memo": "x"}, NOW) == ("completed", 409, None, None)
          and err_of(cm.delete_plan, p["id"], NOW) == ("completed", 409, None, None))
    check("T-P9 완료 예약 복원 → not_deleted", err_of(cm.restore_plan, p["id"], NOW) == ("not_deleted", 409, None, None))
    check("T-P9 완료로 생긴 기록이 기록 목록에 있음(from_plan_id 포함)",
          [r["from_plan_id"] for r in listing()["cars"][0]["records"] if r["id"] == rec["id"]] == [p["id"]])

    # 주행거리·종류·간격을 함께 보내는 완료
    p2 = mkplan(cid, category="inspection", date="2026-12-01")
    rec2, plan2, c2, upd2 = cm.complete_plan(p2["id"], {"date": "2026-11-27", "category": "tire", "odometer_km": 2000,
                                                         "cost_krw": 99000, "next_interval_km": 5000, "next_interval_months": 6}, NOW)
    check("T-P9 완료 시 종류를 바꿀 수 있고, odometer_km 이 크면 차량 주행거리 갱신(odometer_updated True)",
          rec2["category"] == "tire" and rec2["cost_krw"] == 99000 and upd2 is True and c2["odometer_km"] == 2000
          and rec2["schedule"]["due_km"] == 7000 and rec2["schedule"]["due_km_basis"] == "record", (rec2, c2))
    # 주행거리 없는 차량 + 간격 km → requires_odometer, 예약 변화 없음
    nc = mkcar("무주행")
    p3 = mkplan(nc["id"])
    before = file_bytes()
    check("T-P9 기록·차량 주행거리 둘 다 없는데 간격 km → requires_odometer, 예약 완료 안 됨",
          invalid(cm.complete_plan, "next_interval_km", "requires_odometer", p3["id"], {"next_interval_km": 1000}, NOW)
          and file_bytes() == before)
    rec3, _p, _c, _u = cm.complete_plan(p3["id"], {"next_interval_months": 12}, NOW)
    check("T-P9 날짜 간격만 주면 주행거리 없는 차량도 완료 가능", rec3["schedule"]["due_date"] == "2027-11-27")

    print("T-P10. 완료 취소")
    plan_back, trashed = cm.reopen_plan(p2["id"], NOW)
    check("T-P10 생성 기록이 휴지통으로, 예약 다시 활성", trashed == rec2["id"] and plan_back["completed_at"] is None
          and plan_back["completed_record_id"] is None
          and plan_in_list(cid, p2["id"]) is not None
          and rec2["id"] in {r["id"] for r in listing()["trash"]["records"]}
          and rec2["id"] not in {r["id"] for r in listing()["cars"][0]["records"]})
    check("T-P10 차량 주행거리는 내려가지 않음(완료 때 올라간 2000 유지)",
          [x for x in listing()["cars"] if x["id"] == cid][0]["odometer_km"] == 2000)
    check("T-P10 미완료 reopen → not_completed", err_of(cm.reopen_plan, p2["id"], NOW) == ("not_completed", 409, None, None))
    check("T-P10 없는 예약 → not_found", err_of(cm.reopen_plan, "0" * 12, NOW) == ("not_found", 404, None, None))
    rec2b, _pl, _c, _u = cm.complete_plan(p2["id"], {}, NOW)
    check("T-P10 되돌린 예약을 다시 완료할 수 있음", rec2b["from_plan_id"] == p2["id"] and rec2b["id"] != rec2["id"])
    cm.delete_record(rec2b["id"], NOW)   # 사용자가 완료로 생긴 기록을 먼저 직접 지움
    check("T-P10 완료 예약은 그 기록을 사용자가 지워도 완료 상태 유지(다시 나타나지 않음)", plan_in_list(cid, p2["id"]) is None)
    plan_back, trashed = cm.reopen_plan(p2["id"], NOW)
    check("T-P10 생성 기록을 먼저 지운 뒤 reopen → trashed_record_id None 으로 성공", trashed is None
          and plan_in_list(cid, p2["id"]) is not None)
    # 차량 휴지통 → reopen 불가
    rec4, _p, _c, _u = cm.complete_plan(p2["id"], {}, NOW)
    p4 = mkplan(cid, date="2026-12-24")        # 아직 완료하지 않은 예약
    cm.delete_car(cid, NOW)
    check("T-P10 차량이 휴지통이면 reopen → car_deleted", err_of(cm.reopen_plan, p2["id"], NOW) == ("car_deleted", 409, None, None))
    check("T-P9 차량이 휴지통이면 complete → car_deleted, 예약은 완료되지 않음",
          err_of(cm.complete_plan, p4["id"], {}, NOW) == ("car_deleted", 409, None, None)
          and [x for x in raw()["plans"] if x["id"] == p4["id"]][0]["completed_at"] is None)


def test_p11_restore_relink():
    print("\nT-P11. reopen 으로 휴지통에 간 기록 복원 → 예약 다시 완료(이중 표시 방지)")
    fresh()
    car = mkcar(odo=1000)
    cid = car["id"]

    def plan_raw(pid):
        return [x for x in raw()["plans"] if x["id"] == pid][0]

    # 정상: 완료 → reopen → 기록 복원 → 예약이 다시 완료, 목록에 예약 없음
    p = mkplan(cid, category="tire", date="2026-12-10")
    rec, _p, _c, _u = cm.complete_plan(p["id"], {}, NOW)
    cm.reopen_plan(p["id"], NOW)
    check("T-P11 reopen 직후 예약 활성", plan_in_list(cid, p["id"]) is not None)
    restored = cm.restore_record(rec["id"], NOW)
    pr = plan_raw(p["id"])
    check("T-P11 기록 복원 시 예약이 다시 완료(completed_at/completed_record_id)",
          restored["id"] == rec["id"] and pr["completed_at"] == "2026-11-27 10:00:00" and pr["completed_record_id"] == rec["id"], pr)
    check("T-P11 복원 후 예약 목록에서 사라지고 기록만 보임(이중 표시 없음)", plan_in_list(cid, p["id"]) is None
          and rec["id"] in {r["id"] for r in listing()["cars"][0]["records"]})

    # 예외 1: 예약이 휴지통
    p2 = mkplan(cid, category="wash", date="2026-12-11")
    rec2, _p, _c, _u = cm.complete_plan(p2["id"], {}, NOW)
    cm.reopen_plan(p2["id"], NOW)
    cm.delete_plan(p2["id"], NOW)
    cm.restore_record(rec2["id"], NOW)
    pr2 = plan_raw(p2["id"])
    check("T-P11 예약이 휴지통이면 기록만 복원(예약은 휴지통·미완료 그대로)", pr2["deleted_at"] is not None
          and pr2["completed_at"] is None and pr2["completed_record_id"] is None
          and rec2["id"] in {r["id"] for r in listing()["cars"][0]["records"]})

    # 예외 2: 예약이 이미 다른 기록으로 완료
    p3 = mkplan(cid, category="inspection", date="2026-12-12")
    rec3, _p, _c, _u = cm.complete_plan(p3["id"], {}, NOW)
    cm.reopen_plan(p3["id"], NOW)
    rec3b, _p, _c, _u = cm.complete_plan(p3["id"], {}, NOW)
    cm.restore_record(rec3["id"], NOW)
    pr3 = plan_raw(p3["id"])
    check("T-P11 이미 다른 기록으로 완료된 예약은 덮어쓰지 않음", pr3["completed_record_id"] == rec3b["id"], pr3)

    # 예외 3: 예약이 없음(영구삭제 상당) / from_plan_id 없는 일반 기록
    p4 = mkplan(cid, category="engine_oil", date="2026-12-13")
    rec4, _p, _c, _u = cm.complete_plan(p4["id"], {}, NOW)
    cm.reopen_plan(p4["id"], NOW)
    obj = raw()
    obj["plans"] = [x for x in obj["plans"] if x["id"] != p4["id"]]
    write_raw(obj)
    check("T-P11 예약이 없어도 기록 복원은 성공", err_of(cm.restore_record, rec4["id"], NOW) is None)
    plain, _c, _u = mkrec(cid, date="2026-11-20", category="wash")
    cm.delete_record(plain["id"], NOW)
    before_plans = raw()["plans"]
    cm.restore_record(plain["id"], NOW)
    check("T-P11 from_plan_id 없는 기록 복원은 예약에 영향 없음", raw()["plans"] == before_plans)


def test_b():
    print("\nT-B1~B6. 주행거리 간격 기준값(base_odometer_km)")
    fresh()
    car = mkcar(odo=48200)
    cid = car["id"]
    r, _c, _u = mkrec(cid, date="2026-11-20", next_interval_km=10000)    # 기록 주행거리 빈칸
    stored = [x for x in raw()["records"] if x["id"] == r["id"]][0]
    check("T-B1 차량 48,200 · 기록 주행거리 빈칸 · 간격 10,000 → base_odometer_km 48,200", stored["base_odometer_km"] == 48200
          and stored["odometer_km"] is None and r["base_odometer_km"] == 48200, stored)
    check("T-B1 due_km 58,200, due_km_basis 'car', remaining_km 10,000", r["schedule"]["due_km"] == 58200
          and r["schedule"]["due_km_basis"] == "car" and r["schedule"]["remaining_km"] == 10000, r["schedule"])
    check("T-B1 기록 주행거리가 없으니 차량 주행거리를 올리지 않음", [c for c in listing()["cars"] if c["id"] == cid][0]["odometer_km"] == 48200)

    cm.update_car(cid, {"odometer_km": 49000}, NOW)
    form = {"date": "2026-11-20", "category": "engine_oil", "odometer_km": None, "cost_krw": None, "place": "",
            "memo": "메모만 수정", "next_interval_km": 10000, "next_interval_months": None}   # 화면이 보내는 폼 전체 재전송
    r2, _c, _u = cm.update_record(r["id"], form, NOW)
    check("T-B2 차량 주행거리가 49,000 으로 바뀐 뒤 메모만 수정(폼 전체 재전송) → base 여전히 48,200(기준점이 밀리지 않음)",
          r2["base_odometer_km"] == 48200 and r2["schedule"]["due_km"] == 58200 and r2["memo"] == "메모만 수정", r2)
    check("T-B2 remaining_km 은 현재 차량 주행거리로 계산(58,200 - 49,000)", r2["schedule"]["remaining_km"] == 9200)

    r3, _c, _u = cm.update_record(r["id"], {"odometer_km": 48500}, NOW)
    check("T-B3 기록에 odometer_km 을 넣으면 base → None, due_km_basis 'record', due_km 58,500",
          r3["base_odometer_km"] is None and r3["schedule"]["due_km_basis"] == "record" and r3["schedule"]["due_km"] == 58500, r3)
    r4, _c, _u = cm.update_record(r["id"], {"odometer_km": None}, NOW)
    check("T-B3 주행거리를 다시 비우면 그 시점의 차량 주행거리(49,000)로 새 기준값", r4["base_odometer_km"] == 49000
          and r4["schedule"]["due_km"] == 59000 and r4["schedule"]["due_km_basis"] == "car", r4)
    r5, _c, _u = cm.update_record(r["id"], {"next_interval_km": None}, NOW)
    check("T-B3 간격을 지우면 base → None, 간격 없으면 schedule 없음(날짜 간격도 없을 때)",
          r5["base_odometer_km"] is None and r5["schedule"] is None, r5)
    r6, _c, _u = cm.update_record(r["id"], {"next_interval_km": 3000, "next_interval_months": 6}, NOW)
    check("T-B3 날짜+km 간격 모두 있으면 due_km_basis 'car', 날짜도 계산", r6["schedule"]["due_km_basis"] == "car"
          and r6["schedule"]["due_date"] == "2027-05-20", r6["schedule"])
    r7, _c, _u = cm.update_record(r["id"], {"next_interval_km": None}, NOW)
    check("T-B3 km 간격만 지우고 날짜 간격이 남으면 due_km_basis None", r7["base_odometer_km"] is None
          and r7["schedule"]["due_km_basis"] is None and r7["schedule"]["due_km"] is None)

    nc = mkcar("무주행")
    before = file_bytes()
    check("T-B4 차량·기록 주행거리 둘 다 없음 → requires_odometer",
          invalid(cm.add_record, "next_interval_km", "requires_odometer", nc["id"],
                  {"date": "2026-11-20", "category": "engine_oil", "next_interval_km": 10000}, NOW))
    check("T-B4 저장되지 않음(파일 바이트 그대로)", file_bytes() == before)
    check("T-B4 날짜 간격만이면 주행거리 없는 차량도 OK", err_of(cm.add_record, nc["id"],
          {"date": "2026-11-20", "category": "engine_oil", "next_interval_months": 12}, NOW) is None)
    ok_rec, _c, _u = cm.add_record(nc["id"], {"date": "2026-11-20", "category": "wash"}, NOW)
    before = file_bytes()
    check("T-B4 수정에서도: 간격 km 를 넣으려는데 차량·기록 주행거리가 없으면 requires_odometer, 저장 안 됨",
          invalid(cm.update_record, "next_interval_km", "requires_odometer", ok_rec["id"], {"next_interval_km": 500}, NOW)
          and file_bytes() == before)

    fresh()
    car = mkcar(odo=48200)
    cid = car["id"]
    r, _c, _u = mkrec(cid, odometer_km=100, base_odometer_km=77, from_plan_id="abcdefabcdef", next_interval_km=1000)
    stored = [x for x in raw()["records"] if x["id"] == r["id"]][0]
    check("T-B5 클라이언트가 보낸 base_odometer_km/from_plan_id 는 무시(추가)", stored["base_odometer_km"] is None
          and stored["from_plan_id"] is None, stored)
    r2, _c, _u = mkrec(cid, base_odometer_km=77, from_plan_id="abcdefabcdef", next_interval_km=1000, category="tire")
    check("T-B5 기록 주행거리가 없을 때도 서버가 차량 값으로 채움(보낸 77 무시)", r2["base_odometer_km"] == 48200
          and r2["from_plan_id"] is None, r2)
    r3, _c, _u = cm.update_record(r2["id"], {"base_odometer_km": 5, "from_plan_id": "ffffffffffff", "memo": "x"}, NOW)
    check("T-B5 수정에서도 무시", r3["base_odometer_km"] == 48200 and r3["from_plan_id"] is None)

    fresh()
    car = mkcar(odo=48200)
    cid = car["id"]
    only_base, _c, _u = mkrec(cid, date="2026-11-20", next_interval_km=1000)           # odometer 없음, base=48200
    with_odo, _c, _u = mkrec(cid, date="2026-11-20", odometer_km=100)                   # 같은 날, 실측 100
    raw_recs = {x["id"]: x for x in raw()["records"]}
    check("T-B6 _order_key 는 기록 odometer_km 만 봄(base 는 -1 로 취급)", cm._order_key(raw_recs[only_base["id"]])[1] == -1
          and cm._order_key(raw_recs[with_odo["id"]])[1] == 100)
    check("T-B6 같은 날이면 실측 주행거리가 있는 쪽이 나중(base 48,200 이 100 보다 커도 순서 불변)",
          sched_of(cid, only_base["id"])["inactive_reason"] == "superseded" and sched_of(cid, with_odo["id"]) is None)
    check("T-B6 base 기록은 차량 주행거리를 올리지 않음", [c for c in listing()["cars"] if c["id"] == cid][0]["odometer_km"] == 48200)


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
        test_p1_p2()
        test_p3_p4()
        test_p5()
        test_p6()
        test_p7()
        test_p8()
        test_p9_p10()
        test_p11_restore_relink()
        test_b()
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
