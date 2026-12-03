"""
내 차 관리(/car) - 순수 로직 모듈. Flask / Discord 를 import 하지 않는다.

설계 문서: docs/car_manager_design.md   관련 ADR: docs/adr/0013-car-manager-trash-reauth-alerts.md

- 저장: data/cars.json (차량·기록 두 개의 평평한 배열). 원자적 쓰기 + RLock + 직전 1세대 .bak.
- 손상 파일(JSON 깨짐, 형식 이상)은 CarStoreCorrupt 로 알리고 절대 덮어쓰지 않는다 (설계 2-5).
- 삭제는 deleted_at 소프트 삭제 → 30일 뒤 자동 영구삭제 (설계 3-5).
- 파생값(다음 예정일·남은 일수·상태·purge_at)은 저장하지 않고 응답 시점에 계산한다.
- 모든 변경은 `with _LOCK: 읽기 -> 바꾸기 -> 저장` 한 덩어리다.
- 시각은 now / today 인자로 받는다(테스트가 고정 시각을 넘김). 없으면 datetime.now().
"""
import calendar
import json
import logging
import os
import re
import shutil
import threading
import uuid
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("butler_car")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
CARS_FILE = os.path.join(DATA_DIR, "cars.json")
BAK_FILE = os.path.join(DATA_DIR, "cars.bak.json")

_LOCK = threading.RLock()   # Flask(threaded=True) 스레드와 알림 루프(asyncio.to_thread)가 함께 쓴다

# --- 상수 (설계 3장) -------------------------------------------------------
TRASH_DAYS = 30
UPCOMING_KM = 500
UPCOMING_DAYS = 7
ODOMETER_STALE_DAYS = 30
MAX_CARS = 20            # 휴지통 포함
MAX_RECORDS = 5000       # 휴지통 포함
MAX_PLANS = 1000         # 예약(휴지통·완료 포함, 설계 10-2-3)
PLAN_MAX_MONTHS = 36     # 예약 날짜 상한: 오늘 + 36개월 (설계 10-3-2)
MAX_ODOMETER = 2_000_000
MAX_COST = 100_000_000
TS_FORMAT = "%Y-%m-%d %H:%M:%S"

# 저장값은 영문 id, 표시는 label. 한 번 쓴 id 는 지우지 않는다(안 쓰려면 hidden: True). 주유는
# {"id": "fuel", "label": "주유", "supersede": False, "schedulable": False, "hidden": False} 한 줄로 추가한다.
# supersede: 같은 차의 같은 카테고리 새 기록이 생기면 옛 기록의 '다음 예정'을 자동 종료할지 (설계 3-3)
CATEGORIES = [
    {"id": "inspection",    "label": "정기점검",  "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "engine_oil",    "label": "엔진오일",  "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "parts",         "label": "부품교체",  "supersede": False, "schedulable": True,  "hidden": False},
    {"id": "tire",          "label": "타이어",    "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "wash",          "label": "세차",      "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "insurance_tax", "label": "보험·세금", "supersede": False, "schedulable": True,  "hidden": False},
    {"id": "etc",           "label": "기타",      "supersede": False, "schedulable": True,  "hidden": False},
]

ID_RE = re.compile(r"[0-9a-f]{12}")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_NO_NL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


class CarStoreCorrupt(Exception):
    """data/cars.json 이 있는데 읽을 수 없거나 형식이 이상하다. 절대 덮어쓰지 않는다."""


class CarError(Exception):
    """API 가 그대로 응답으로 바꿀 수 있는 업무 오류. http 는 HTTP 상태 코드."""

    def __init__(self, reason, http, field=None, detail=None):
        super().__init__(reason)
        self.reason = reason
        self.http = http
        self.field = field
        self.detail = detail

    def to_dict(self):
        out = {"status": "failed", "reason": self.reason}
        if self.field is not None:
            out["field"] = self.field
        if self.detail is not None:
            out["detail"] = self.detail
        return out


def _bad(field, detail):
    raise CarError("invalid_field", 400, field, detail)


# ---------------------------------------------------------------------------
# 시각 / ID
# ---------------------------------------------------------------------------

def new_id():
    return uuid.uuid4().hex[:12]


def now_str(now):
    return now.strftime(TS_FORMAT)


_KST_FIXED = timezone(timedelta(hours=9))


def now_kst():
    """서버 TZ 와 무관한 한국 시각(naive datetime). zoneinfo 데이터가 없으면(tzdata 미설치) 고정 UTC+9.
    알림 시간 창·'오늘' 판정·만료 계산이 모두 이 한 곳을 기준으로 한다."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Seoul")
    except Exception:
        tz = _KST_FIXED
    return datetime.now(tz).replace(tzinfo=None)


def _now(now):
    return now if now is not None else now_kst()


def _parse_ts(value):
    try:
        return datetime.strptime(value, TS_FORMAT)
    except (TypeError, ValueError):
        return None


def _parse_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def purge_at_str(deleted_at):
    ts = _parse_ts(deleted_at)
    return (ts + timedelta(days=TRASH_DAYS)).strftime(TS_FORMAT) if ts else None


def _is_expired(item, now):
    """휴지통에 들어간 지 TRASH_DAYS 이상 지났는지. deleted_at 이 없거나 해석 불가면 False(지우지 않음)."""
    ts = _parse_ts(item.get("deleted_at"))
    return bool(ts and now >= ts + timedelta(days=TRASH_DAYS))


# ---------------------------------------------------------------------------
# 로드 / 저장 (설계 2-5)
# ---------------------------------------------------------------------------

def _empty():
    return {"version": 1, "cars": [], "records": [], "plans": []}


def _load():
    """호출자는 _LOCK 을 잡는다. 파일이 없으면 빈 데이터, 있는데 이상하면 CarStoreCorrupt.

    하위 호환(설계 10-2-4): 운영 파일에는 `plans` 키가 없다 → 메모리에서만 빈 리스트로 채운다(파일은 안 건드림,
    다음 저장 때 자연히 "plans": [] 가 써진다). `plans` 가 있는데 리스트가 아니거나 항목이 이상하면 손상으로 본다."""
    if not os.path.exists(CARS_FILE):
        return _empty()
    try:
        with open(CARS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        logger.error("[Car] data/cars.json 손상 — cars.bak.json 확인")
        raise CarStoreCorrupt("unreadable")
    ok = (isinstance(data, dict) and isinstance(data.get("cars"), list) and isinstance(data.get("records"), list)
          and isinstance(data.get("plans", []), list)
          and all(isinstance(x, dict) and isinstance(x.get("id"), str)
                  for x in data["cars"] + data["records"] + data.get("plans", [])))
    if not ok:
        logger.error("[Car] data/cars.json 손상 — cars.bak.json 확인")
        raise CarStoreCorrupt("bad_shape")
    data.setdefault("version", 1)
    data.setdefault("plans", [])
    return data


def _save(data):
    """호출자는 반드시 _LOCK 을 잡은 상태. 직전 내용을 .bak 으로 1세대 백업한 뒤 임시 파일 -> os.replace."""
    os.makedirs(os.path.dirname(CARS_FILE) or ".", exist_ok=True)
    if os.path.exists(CARS_FILE):
        shutil.copyfile(CARS_FILE, BAK_FILE + ".tmp")
        os.replace(BAK_FILE + ".tmp", BAK_FILE)
    tmp = CARS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CARS_FILE)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _mutate(now, fn):
    """락 안에서 읽기 -> 휴지통 정리 -> fn(data) -> 저장. fn 이 CarError 를 내면 저장하지 않는다."""
    with _LOCK:
        data = _load()
        _purge(data, now)
        result = fn(data)
        try:
            _save(data)
        except (OSError, ValueError, TypeError) as e:
            logger.error(f"[Car] 저장 실패: {type(e).__name__}")
            raise CarError("save_failed", 500)
        return result


def _completed_expired(plan, now):
    """완료된 예약은 completed_at + TRASH_DAYS 이후 영구삭제(설계 10-3-3). 해석 불가면 False(지우지 않음)."""
    ts = _parse_ts(plan.get("completed_at"))
    return bool(ts and now >= ts + timedelta(days=TRASH_DAYS))


def _purge(data, now):
    """기한이 지난 휴지통 항목을 제거(메모리상). 차량이 영구삭제되면 그 기록·예약 전부 함께 삭제.
    (차량 수, 기록 수, 예약 수) 반환. 예약은 ① 휴지통 30일 경과 ② 차량이 영구삭제됐거나 없는 고아
    ③ 완료 후 30일 경과 중 하나면 지운다(설계 10-3-3)."""
    gone_cars = {c["id"] for c in data["cars"] if _is_expired(c, now)}
    before_cars, before_recs, before_plans = len(data["cars"]), len(data["records"]), len(data["plans"])
    if gone_cars:
        data["cars"] = [c for c in data["cars"] if c["id"] not in gone_cars]
    data["records"] = [r for r in data["records"]
                       if r.get("car_id") not in gone_cars and not _is_expired(r, now)]
    car_ids = {c["id"] for c in data["cars"]}
    data["plans"] = [p for p in data["plans"]
                     if p.get("car_id") in car_ids and not _is_expired(p, now) and not _completed_expired(p, now)]
    n_cars = before_cars - len(data["cars"])
    n_recs = before_recs - len(data["records"])
    n_plans = before_plans - len(data["plans"])
    if n_cars or n_recs or n_plans:
        logger.info(f"[Car] 휴지통 영구삭제: 차량 {n_cars}, 기록 {n_recs}, 예약 {n_plans}")
    return n_cars, n_recs, n_plans


def purge_expired(now=None):
    """알림 루프가 매 회차 부른다. 지울 게 있을 때만 저장한다. (차량 수, 기록 수) 2-튜플 반환(기존 계약 유지).
    예약만 지워진 경우에도 저장은 한다."""
    now = _now(now)
    with _LOCK:
        data = _load()
        n_cars, n_recs, n_plans = _purge(data, now)
        if n_cars or n_recs or n_plans:
            try:
                _save(data)
            except (OSError, ValueError, TypeError) as e:
                logger.error(f"[Car] 저장 실패: {type(e).__name__}")
                raise CarError("save_failed", 500)
        return n_cars, n_recs


# ---------------------------------------------------------------------------
# 입력 검증 (설계 3-4). 첫 번째로 걸린 필드 하나만 CarError(invalid_field) 로 알린다.
# ---------------------------------------------------------------------------

def _int_field(payload, key, lo, hi):
    """JSON 정수만(bool·문자열·소수 거부). null 이면 None."""
    v = payload[key]
    if v is None:
        return None
    if type(v) is not int:
        _bad(key, "type")
    if v < lo or v > hi:
        _bad(key, "range")
    return v


def _str_field(payload, key, max_len, required=False, multiline=False):
    v = payload[key]
    if not isinstance(v, str):
        _bad(key, "type")
    if multiline:
        v = v.replace("\r\n", "\n")
    v = v.replace("\t", " ")
    if (_CTRL_NO_NL_RE if multiline else _CTRL_RE).search(v):
        _bad(key, "invalid_chars")
    v = v.strip()
    if required and not v:
        _bad(key, "required")
    if len(v) > max_len:
        _bad(key, "too_long")
    return v


def category_info(cat_id):
    for c in CATEGORIES:
        if c["id"] == cat_id:
            return c
    return None


def _category_field(payload, existing):
    """기록·예약 공통: 알 수 없는/hidden 카테고리는 새로 못 쓰지만, 저장돼 있던 값과 같으면 허용(same_as_stored)."""
    v = payload["category"]
    if not isinstance(v, str):
        _bad("category", "type")
    info = category_info(v)
    same_as_stored = existing is not None and existing.get("category") == v
    if info is None and not same_as_stored:
        _bad("category", "unknown_category")
    if info is not None and info["hidden"] and not same_as_stored:
        _bad("category", "unknown_category")
    return v


def validate_car(payload, now, partial):
    """차량 입력 검증. partial=False(추가)면 모든 필드를 채운 dict, True(수정)면 보낸 키만."""
    now = _now(now)
    out = {}
    if "nickname" in payload:
        out["nickname"] = _str_field(payload, "nickname", 30, required=True)
    elif not partial:
        _bad("nickname", "required")
    if "model" in payload:
        out["model"] = _str_field(payload, "model", 50)
    elif not partial:
        out["model"] = ""
    if "model_year" in payload:
        out["model_year"] = _int_field(payload, "model_year", 1950, now.year + 1)
    elif not partial:
        out["model_year"] = None
    if "plate" in payload:
        out["plate"] = _str_field(payload, "plate", 20)
    elif not partial:
        out["plate"] = ""
    if "odometer_km" in payload:
        out["odometer_km"] = _int_field(payload, "odometer_km", 0, MAX_ODOMETER)
    elif not partial:
        out["odometer_km"] = None
    return out


def validate_record(payload, now, partial, existing=None):
    """기록 입력 검증. existing 은 수정 시 저장돼 있던 기록(hidden 카테고리 유지·교차 검사에 사용)."""
    now = _now(now)
    today = now.date()
    out = {}

    if "date" in payload:
        v = payload["date"]
        if not isinstance(v, str):
            _bad("date", "type")
        d = _parse_date(v) if _DATE_RE.match(v) else None
        if d is None or d < date(1990, 1, 1):
            _bad("date", "invalid_date")
        if d > today + timedelta(days=1):
            _bad("date", "future_date")
        out["date"] = v
    elif not partial:
        _bad("date", "required")

    if "category" in payload:
        out["category"] = _category_field(payload, existing)
    elif not partial:
        _bad("category", "required")

    if "odometer_km" in payload:
        out["odometer_km"] = _int_field(payload, "odometer_km", 0, MAX_ODOMETER)
    elif not partial:
        out["odometer_km"] = None
    if "cost_krw" in payload:
        out["cost_krw"] = _int_field(payload, "cost_krw", 0, MAX_COST)
    elif not partial:
        out["cost_krw"] = None
    if "place" in payload:
        out["place"] = _str_field(payload, "place", 50)
    elif not partial:
        out["place"] = ""
    if "memo" in payload:
        out["memo"] = _str_field(payload, "memo", 1000, multiline=True)
    elif not partial:
        out["memo"] = ""
    if "next_interval_km" in payload:
        out["next_interval_km"] = _int_field(payload, "next_interval_km", 1, 200_000)
    elif not partial:
        out["next_interval_km"] = None
    if "next_interval_months" in payload:
        out["next_interval_months"] = _int_field(payload, "next_interval_months", 1, 120)
    elif not partial:
        out["next_interval_months"] = None

    # 교차 검사: 수정이면 저장돼 있던 값과 합친 결과로 본다
    merged = dict(existing or {})
    merged.update(out)
    info = category_info(merged.get("category"))
    touched = partial is False or "category" in payload or "next_interval_km" in payload \
        or "next_interval_months" in payload
    if info is not None and not info["schedulable"] and touched:
        if merged.get("next_interval_km") is not None:
            _bad("next_interval_km", "not_schedulable")
        if merged.get("next_interval_months") is not None:
            _bad("next_interval_months", "not_schedulable")
    # (2차) 예전에는 여기서 "간격 km 인데 기록 주행거리 없음 → requires_odometer" 를 검사했다. 차량 주행거리를 알아야
    # 하는 검사라 락 밖(이 함수)에서는 할 수 없으므로 _apply_base_odometer 가 락 안에서 한다(설계 10-5).
    return out


def validate_plan(payload, now, partial, existing=None):
    """예약 입력 검증(설계 10-3-2). existing 은 수정 시 저장돼 있던 예약.
    date: 오늘-1일 ~ 오늘+36개월. 수정에서 보낸 date 가 저장된 값과 같으면 범위 검사를 건너뛴다(지난 예약의 메모만
    고쳐도 past_date 로 막히면 안 됨). 예약에는 odometer_km·cost_krw·next_interval_* 가 없고, 보내도 무시된다."""
    now = _now(now)
    today = now.date()
    out = {}

    if "date" in payload:
        v = payload["date"]
        if not isinstance(v, str):
            _bad("date", "type")
        d = _parse_date(v) if _DATE_RE.match(v) else None
        if d is None:
            _bad("date", "invalid_date")
        if not (existing is not None and existing.get("date") == v):
            if d < today - timedelta(days=1):
                _bad("date", "past_date")
            if d > add_months(today, PLAN_MAX_MONTHS):
                _bad("date", "too_far")
        out["date"] = v
    elif not partial:
        _bad("date", "required")

    if "category" in payload:
        out["category"] = _category_field(payload, existing)
    elif not partial:
        _bad("category", "required")

    if "target_odometer_km" in payload:
        out["target_odometer_km"] = _int_field(payload, "target_odometer_km", 0, MAX_ODOMETER)
    elif not partial:
        out["target_odometer_km"] = None
    if "expected_cost_krw" in payload:
        out["expected_cost_krw"] = _int_field(payload, "expected_cost_krw", 0, MAX_COST)
    elif not partial:
        out["expected_cost_krw"] = None
    if "place" in payload:
        out["place"] = _str_field(payload, "place", 50)
    elif not partial:
        out["place"] = ""
    if "memo" in payload:
        out["memo"] = _str_field(payload, "memo", 1000, multiline=True)
    elif not partial:
        out["memo"] = ""
    return out


# ---------------------------------------------------------------------------
# 다음 예정 계산 (설계 3-2, 3-3)
# ---------------------------------------------------------------------------

def add_months(d, n):
    """말일 보정(1/31 + 1개월 = 2/28 또는 2/29). 표준 라이브러리만 사용."""
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


_RANK = {"ok": 0, "upcoming": 1, "overdue": 2}


def judge_status(remaining_days, remaining_km, has_km_interval=False):
    """날짜·주행거리 기준 중 더 급한 쪽. 날짜 기준이 없고 주행거리 간격만 있는데 remaining_km 이 None 이면 unknown."""
    levels = []
    if remaining_days is not None:
        levels.append("overdue" if remaining_days < 0
                      else "upcoming" if remaining_days <= UPCOMING_DAYS else "ok")
    if remaining_km is not None:
        levels.append("overdue" if remaining_km <= 0
                      else "upcoming" if remaining_km <= UPCOMING_KM else "ok")
    if not levels:
        return "unknown" if has_km_interval else "ok"
    return max(levels, key=_RANK.__getitem__)


def compute_schedule(record, car_odometer, today):
    """기록의 '다음 예정'(active/inactive_reason 제외). 간격이 없으면 None."""
    months = record.get("next_interval_months")
    km = record.get("next_interval_km")
    if months is None and km is None:
        return None
    due_date = None
    if months is not None:
        base = _parse_date(record.get("date"))
        if base is not None:
            try:
                due_date = add_months(base, months)
            except (ValueError, OverflowError):
                due_date = None
    # 기준 주행거리: 기록의 실측값이 우선, 없으면 입력 당시 차량 주행거리를 저장해 둔 base_odometer_km (설계 10-5)
    odo = record.get("odometer_km")
    base = record.get("base_odometer_km")
    due_km, basis = None, None
    if km is not None:
        if isinstance(odo, int):
            due_km, basis = odo + km, "record"
        elif isinstance(base, int):
            due_km, basis = base + km, "car"
    remaining_days = (due_date - today).days if due_date is not None else None
    remaining_km = due_km - car_odometer if (due_km is not None and car_odometer is not None) else None
    return {
        "due_date": due_date.isoformat() if due_date else None,
        "due_km": due_km,
        "due_km_basis": basis,
        "remaining_days": remaining_days,
        "remaining_km": remaining_km,
        "status": judge_status(remaining_days, remaining_km, has_km_interval=km is not None),
    }


def judge_plan_status(remaining_days, remaining_km):
    """예약 상태(설계 10-3-4). 위에서부터 먼저 맞는 것: overdue > today > d1 > upcoming > ok.
    날짜는 필수라 unknown 은 없다. remaining_km 은 목표 주행거리가 없거나 차량 주행거리가 없으면 None."""
    if (remaining_days is not None and remaining_days < 0) or (remaining_km is not None and remaining_km <= 0):
        return "overdue"
    if remaining_days == 0:
        return "today"
    if remaining_days == 1:
        return "d1"
    if (remaining_days is not None and remaining_days <= UPCOMING_DAYS) \
            or (remaining_km is not None and remaining_km <= UPCOMING_KM):
        return "upcoming"
    return "ok"


def _apply_base_odometer(rec, car):
    """기준값 규칙(설계 10-5). 병합이 끝난 기록에 대해 락 안에서 호출한다. CarError 를 내면 저장되지 않는다.
    - 간격 km 없음 / 기록 주행거리 있음 → None (실측값이 우선)
    - 이미 저장된 값이 있으면 그대로 유지(폼 전체를 다시 보내는 수정에서 기준점이 밀리지 않게)
    - 없으면 차량 현재 주행거리로 채움. 차량 주행거리도 없으면 requires_odometer."""
    if rec.get("next_interval_km") is None or rec.get("odometer_km") is not None:
        rec["base_odometer_km"] = None
        return
    if rec.get("base_odometer_km") is not None:
        return
    cur = car.get("odometer_km")
    if cur is None:
        _bad("next_interval_km", "requires_odometer")
    rec["base_odometer_km"] = cur


def _order_key(r):
    odo = r.get("odometer_km")
    return (r.get("date") or "", odo if isinstance(odo, int) else -1, r.get("created_at") or "")


def _superseded_ids(data):
    """대체된 기록 id 집합: supersede 카테고리에서 같은 차·같은 카테고리의 더 나중 활성 기록이 있는 것."""
    groups = {}
    for r in data["records"]:
        if r.get("deleted_at"):
            continue
        info = category_info(r.get("category"))
        if info is None or not info["supersede"]:
            continue
        groups.setdefault((r.get("car_id"), r.get("category")), []).append(r)
    out = set()
    for recs in groups.values():
        if len(recs) > 1:
            recs.sort(key=_order_key)
            out.update(r["id"] for r in recs[:-1])
    return out


def _schedule_for(record, car, superseded, today):
    sched = compute_schedule(record, car.get("odometer_km"), today)
    if sched is None:
        return None
    if record.get("schedule_closed_at"):
        sched["active"], sched["inactive_reason"] = False, "closed"
    elif record["id"] in superseded:
        sched["active"], sched["inactive_reason"] = False, "superseded"
    else:
        sched["active"], sched["inactive_reason"] = True, None
    return sched


# ---------------------------------------------------------------------------
# 응답용 객체
# ---------------------------------------------------------------------------

def _odometer_stale(car, today):
    if car.get("odometer_km") is None:
        return False
    d = _parse_date(car.get("odometer_updated_at"))
    return d is None or (today - d).days > ODOMETER_STALE_DAYS


def _public_car(car, today):
    return {
        "id": car["id"],
        "nickname": car.get("nickname", ""),
        "model": car.get("model", ""),
        "model_year": car.get("model_year"),
        "plate": car.get("plate", ""),
        "odometer_km": car.get("odometer_km"),
        "odometer_updated_at": car.get("odometer_updated_at"),
        "odometer_stale": _odometer_stale(car, today),
        "created_at": car.get("created_at"),
        "updated_at": car.get("updated_at"),
    }


def _public_record(record, car, superseded, today):
    return {
        "id": record["id"],
        "car_id": record.get("car_id"),
        "date": record.get("date"),
        "category": record.get("category"),
        "odometer_km": record.get("odometer_km"),
        "cost_krw": record.get("cost_krw"),
        "place": record.get("place", ""),
        "memo": record.get("memo", ""),
        "next_interval_km": record.get("next_interval_km"),
        "next_interval_months": record.get("next_interval_months"),
        "base_odometer_km": record.get("base_odometer_km"),
        "from_plan_id": record.get("from_plan_id"),
        "schedule_closed_at": record.get("schedule_closed_at"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "schedule": _schedule_for(record, car, superseded, today),
    }


def _plan_remaining(plan, car, today):
    """(remaining_days, remaining_km). 날짜가 해석 불가면 days 는 None."""
    d = _parse_date(plan.get("date"))
    days = (d - today).days if d is not None else None
    target, cur = plan.get("target_odometer_km"), car.get("odometer_km")
    km = target - cur if (isinstance(target, int) and isinstance(cur, int)) else None
    return days, km


def _public_plan(plan, car, today):
    days, km = _plan_remaining(plan, car, today)
    return {
        "id": plan["id"],
        "car_id": plan.get("car_id"),
        "date": plan.get("date"),
        "category": plan.get("category"),
        "target_odometer_km": plan.get("target_odometer_km"),
        "expected_cost_krw": plan.get("expected_cost_krw"),
        "place": plan.get("place", ""),
        "memo": plan.get("memo", ""),
        "completed_at": plan.get("completed_at"),
        "completed_record_id": plan.get("completed_record_id"),
        "created_at": plan.get("created_at"),
        "updated_at": plan.get("updated_at"),
        "remaining_days": days,
        "remaining_km": km,
        "status": judge_plan_status(days, km),
    }


def _find(items, item_id):
    if not isinstance(item_id, str) or not ID_RE.fullmatch(item_id):
        return None
    for it in items:
        if it.get("id") == item_id:
            return it
    return None


def _car_or_404(data, car_id):
    car = _find(data["cars"], car_id)
    if car is None:
        raise CarError("not_found", 404)
    return car


def _record_or_404(data, record_id):
    rec = _find(data["records"], record_id)
    if rec is None:
        raise CarError("not_found", 404)
    return rec


def _plan_or_404(data, plan_id):
    plan = _find(data["plans"], plan_id)
    if plan is None:
        raise CarError("not_found", 404)
    return plan


def _car_of(data, record):
    """기록·예약의 소속 차량. 없으면(고아) 404."""
    for c in data["cars"]:
        if c["id"] == record.get("car_id"):
            return c
    raise CarError("not_found", 404)


def _sorted_records(recs):
    return sorted(recs, key=lambda r: (r.get("date") or "", r.get("created_at") or ""), reverse=True)


# ---------------------------------------------------------------------------
# 조회 (파일을 쓰지 않는다. 기한 지난 휴지통 항목은 응답에서 뺀다)
# ---------------------------------------------------------------------------

def list_for_api(now=None):
    now = _now(now)
    today = now.date()
    with _LOCK:
        data = _load()
    superseded = _superseded_ids(data)
    cars_out, trash_cars = [], []
    active_ids = set()
    for car in sorted(data["cars"], key=lambda c: c.get("created_at") or ""):
        if car.get("deleted_at"):
            if _is_expired(car, now):
                continue
            recs = [r for r in data["records"] if r.get("car_id") == car["id"] and not r.get("deleted_at")]
            live_plans = [p for p in data["plans"] if p.get("car_id") == car["id"]
                          and not p.get("deleted_at") and not p.get("completed_at")]
            item = _public_car(car, today)
            item.pop("odometer_stale")
            item["deleted_at"] = car["deleted_at"]
            item["purge_at"] = purge_at_str(car["deleted_at"])
            item["record_count"] = len(recs)
            item["plan_count"] = len(live_plans)
            trash_cars.append(item)
            continue
        active_ids.add(car["id"])
        pub = _public_car(car, today)
        mine = [r for r in data["records"] if r.get("car_id") == car["id"] and not r.get("deleted_at")]
        pub["records"] = [_public_record(r, car, superseded, today) for r in _sorted_records(mine)]
        my_plans = [p for p in data["plans"] if p.get("car_id") == car["id"]
                    and not p.get("deleted_at") and not p.get("completed_at")]
        my_plans.sort(key=lambda p: (p.get("date") or "", p.get("created_at") or ""))
        pub["plans"] = [_public_plan(p, car, today) for p in my_plans]
        cars_out.append(pub)
    trash_cars.sort(key=lambda c: c["deleted_at"], reverse=True)

    nick = {c["id"]: c.get("nickname", "") for c in data["cars"]}
    trash_recs = []
    for r in data["records"]:
        if not r.get("deleted_at") or r.get("car_id") not in active_ids or _is_expired(r, now):
            continue
        trash_recs.append({
            "id": r["id"], "car_id": r.get("car_id"), "car_nickname": nick.get(r.get("car_id"), ""),
            "date": r.get("date"), "category": r.get("category"), "odometer_km": r.get("odometer_km"),
            "cost_krw": r.get("cost_krw"), "place": r.get("place", ""), "memo": r.get("memo", ""),
            "next_interval_km": r.get("next_interval_km"), "next_interval_months": r.get("next_interval_months"),
            "base_odometer_km": r.get("base_odometer_km"), "from_plan_id": r.get("from_plan_id"),
            "schedule_closed_at": r.get("schedule_closed_at"),
            "created_at": r.get("created_at"), "updated_at": r.get("updated_at"),
            "deleted_at": r["deleted_at"], "purge_at": purge_at_str(r["deleted_at"]),
        })
    trash_recs.sort(key=lambda r: r["deleted_at"], reverse=True)

    # 개별로 휴지통에 간 예약(차량이 활성인 것만, 기한 지난 것 제외). 완료된 예약은 휴지통에 들어갈 수 없다.
    trash_plans = []
    for p in data["plans"]:
        if not p.get("deleted_at") or p.get("car_id") not in active_ids or _is_expired(p, now):
            continue
        trash_plans.append({
            "id": p["id"], "car_id": p.get("car_id"), "car_nickname": nick.get(p.get("car_id"), ""),
            "date": p.get("date"), "category": p.get("category"),
            "target_odometer_km": p.get("target_odometer_km"), "expected_cost_krw": p.get("expected_cost_krw"),
            "place": p.get("place", ""), "memo": p.get("memo", ""),
            "completed_at": p.get("completed_at"), "completed_record_id": p.get("completed_record_id"),
            "created_at": p.get("created_at"), "updated_at": p.get("updated_at"),
            "deleted_at": p["deleted_at"], "purge_at": purge_at_str(p["deleted_at"]),
        })
    trash_plans.sort(key=lambda p: p["deleted_at"], reverse=True)

    return {
        "categories": [dict(c) for c in CATEGORIES],
        "settings": {"upcoming_km": UPCOMING_KM, "upcoming_days": UPCOMING_DAYS,
                     "trash_days": TRASH_DAYS, "odometer_stale_days": ODOMETER_STALE_DAYS,
                     "plan_max_months": PLAN_MAX_MONTHS},
        "today": today.isoformat(),
        "plan_date_max": add_months(today, PLAN_MAX_MONTHS).isoformat(),
        "cars": cars_out,
        "trash": {"cars": trash_cars, "records": trash_recs, "plans": trash_plans},
    }


def alert_key(item):
    """알림 중복 방지 키: record_id|due_date|due_km (없는 값은 빈칸)."""
    return f"{item['record_id']}|{item['due_date'] or ''}|{'' if item['due_km'] is None else item['due_km']}"


def collect_active_schedules(today):
    """휴지통이 아닌 차량의 활성(대체·완료되지 않은) 예정 전부(상태 무관). CarStoreCorrupt 가능."""
    with _LOCK:
        data = _load()
    superseded = _superseded_ids(data)
    out = []
    for car in data["cars"]:
        if car.get("deleted_at"):
            continue
        for r in data["records"]:
            if r.get("car_id") != car["id"] or r.get("deleted_at"):
                continue
            sched = _schedule_for(r, car, superseded, today)
            if sched is None or not sched["active"]:
                continue
            info = category_info(r.get("category"))
            item = {
                "kind": "schedule",
                "record_id": r["id"], "car_id": car["id"], "nickname": car.get("nickname", ""),
                "category": r.get("category"), "label": info["label"] if info else r.get("category"),
                "due_date": sched["due_date"], "due_km": sched["due_km"],
                "remaining_days": sched["remaining_days"], "remaining_km": sched["remaining_km"],
                "status": sched["status"], "car_odometer_km": car.get("odometer_km"),
                "odometer_updated_at": car.get("odometer_updated_at"),
                "odometer_stale": _odometer_stale(car, today),
            }
            item["key"] = alert_key(item)
            out.append(item)
    return out


def plan_alert_key(plan):
    """예약 알림 중복 방지 키: plan:<plan_id>|<date>|<target_odometer_km 또는 빈칸>. 기록 예정 키와 접두사로 구분."""
    t = plan.get("target_odometer_km")
    return f"plan:{plan['id']}|{plan.get('date') or ''}|{'' if t is None else t}"


def collect_active_plans(today):
    """휴지통이 아닌 차량의 예약 중 휴지통 아님 + 미완료 전부(상태 무관). CarStoreCorrupt 가능(설계 10-6-1)."""
    with _LOCK:
        data = _load()
    out = []
    for car in data["cars"]:
        if car.get("deleted_at"):
            continue
        for p in data["plans"]:
            if p.get("car_id") != car["id"] or p.get("deleted_at") or p.get("completed_at"):
                continue
            days, km = _plan_remaining(p, car, today)
            info = category_info(p.get("category"))
            out.append({
                "kind": "plan", "plan_id": p["id"], "car_id": car["id"], "nickname": car.get("nickname", ""),
                "category": p.get("category"), "label": info["label"] if info else p.get("category"),
                "due_date": p.get("date"), "due_km": p.get("target_odometer_km"),
                "remaining_days": days, "remaining_km": km,
                "status": judge_plan_status(days, km), "car_odometer_km": car.get("odometer_km"),
                "odometer_updated_at": car.get("odometer_updated_at"),
                "odometer_stale": _odometer_stale(car, today),
                "key": plan_alert_key(p),
            })
    return out


def collect_alert_items(today):
    """활성 예정 중 임박(upcoming)·기한 경과(overdue)인 것."""
    return [i for i in collect_active_schedules(today) if i["status"] in ("upcoming", "overdue")]


# ---------------------------------------------------------------------------
# 차량 CRUD / 휴지통
# ---------------------------------------------------------------------------

def add_car(payload, now=None):
    now = _now(now)
    cleaned = validate_car(payload, now, partial=False)

    def op(data):
        if len(data["cars"]) >= MAX_CARS:
            raise CarError("too_many", 409)
        ts = now_str(now)
        car = {"id": new_id(), **cleaned,
               "odometer_updated_at": now.date().isoformat() if cleaned["odometer_km"] is not None else None,
               "created_at": ts, "updated_at": ts, "deleted_at": None}
        data["cars"].append(car)
        return _public_car(car, now.date())
    return _mutate(now, op)


def update_car(car_id, payload, now=None):
    now = _now(now)
    cleaned = validate_car(payload, now, partial=True)

    def op(data):
        car = _car_or_404(data, car_id)
        if car.get("deleted_at"):
            raise CarError("deleted", 409)
        if "odometer_km" in cleaned:  # 같은 값이라도 사용자가 명시해서 보냈으면 기준일 갱신(stale 해제)
            car["odometer_updated_at"] = now.date().isoformat() if cleaned["odometer_km"] is not None else None
        if cleaned:
            car.update(cleaned)
            car["updated_at"] = now_str(now)
        return _public_car(car, now.date())
    return _mutate(now, op)


def delete_car(car_id, now=None):
    """차량을 휴지통으로. 기록의 deleted_at 은 건드리지 않는다(설계 3-5). 비밀번호 확인은 API 계층 몫."""
    now = _now(now)

    def op(data):
        car = _car_or_404(data, car_id)
        if car.get("deleted_at"):
            raise CarError("already_deleted", 409)
        car["deleted_at"] = now_str(now)
        return {"car_id": car["id"], "deleted_at": car["deleted_at"], "purge_at": purge_at_str(car["deleted_at"])}
    return _mutate(now, op)


def restore_car(car_id, now=None):
    now = _now(now)

    def op(data):
        car = _car_or_404(data, car_id)
        if not car.get("deleted_at"):
            raise CarError("not_deleted", 409)
        car["deleted_at"] = None
        car["updated_at"] = now_str(now)
        return _public_car(car, now.date())
    return _mutate(now, op)


# ---------------------------------------------------------------------------
# 관리 기록 CRUD / 휴지통
# ---------------------------------------------------------------------------

def _raise_odometer(car, record_odo, now):
    """기록의 주행거리가 차량 값보다 크면(또는 차량 값이 없으면) 차량 값을 올린다. 내리지는 않는다(설계 2-4)."""
    if record_odo is None:
        return False
    cur = car.get("odometer_km")
    if cur is None or record_odo > cur:
        car["odometer_km"] = record_odo
        car["odometer_updated_at"] = now.date().isoformat()
        car["updated_at"] = now_str(now)
        return True
    return False


def _insert_record(data, car, cleaned, now, from_plan_id=None):
    """새 기록을 만들어 data 에 넣는다. add_record 와 complete_plan 이 **같이** 쓴다(설계 10-4-1 구현 메모) —
    두 경로가 갈라지면 대체 규칙·주행거리 자동 갱신·기준값이 어긋난다. 락 안에서 호출. (rec, odometer_updated) 반환."""
    if len(data["records"]) >= MAX_RECORDS:
        raise CarError("too_many", 409)
    ts = now_str(now)
    rec = {"id": new_id(), "car_id": car["id"], **cleaned,
           "base_odometer_km": None, "from_plan_id": from_plan_id,
           "schedule_closed_at": None, "created_at": ts, "updated_at": ts, "deleted_at": None}
    _apply_base_odometer(rec, car)   # requires_odometer 면 여기서 CarError → 저장 안 됨
    data["records"].append(rec)
    updated = _raise_odometer(car, rec.get("odometer_km"), now)
    return rec, updated


def add_record(car_id, payload, now=None):
    """Returns (record, car, odometer_updated)."""
    now = _now(now)
    cleaned = validate_record(payload, now, partial=False)

    def op(data):
        car = _car_or_404(data, car_id)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        rec, updated = _insert_record(data, car, cleaned, now)
        today = now.date()
        return (_public_record(rec, car, _superseded_ids(data), today), _public_car(car, today), updated)
    return _mutate(now, op)


def update_record(record_id, payload, now=None):
    """Returns (record, car, odometer_updated). payload 의 schedule_closed(bool)로 예정 완료/해제."""
    now = _now(now)
    closed = None
    if "schedule_closed" in payload:
        closed = payload["schedule_closed"]
        if type(closed) is not bool:
            _bad("schedule_closed", "type")

    def op(data):
        rec = _record_or_404(data, record_id)
        if rec.get("deleted_at"):
            raise CarError("deleted", 409)
        car = _car_of(data, rec)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        cleaned = validate_record(payload, now, partial=True, existing=rec)
        ts = now_str(now)
        if cleaned:
            rec.update(cleaned)
        _apply_base_odometer(rec, car)   # 병합 결과 기준(설계 10-5). 이미 저장된 기준값은 유지된다
        if closed is True and not rec.get("schedule_closed_at"):
            rec["schedule_closed_at"] = ts
        elif closed is False:
            rec["schedule_closed_at"] = None
        if cleaned or closed is not None:
            rec["updated_at"] = ts
        updated = _raise_odometer(car, rec.get("odometer_km"), now) if "odometer_km" in cleaned else False
        today = now.date()
        return (_public_record(rec, car, _superseded_ids(data), today), _public_car(car, today), updated)
    return _mutate(now, op)


def delete_record(record_id, now=None):
    now = _now(now)

    def op(data):
        rec = _record_or_404(data, record_id)
        if rec.get("deleted_at"):
            raise CarError("already_deleted", 409)
        if _car_of(data, rec).get("deleted_at"):
            raise CarError("car_deleted", 409)
        rec["deleted_at"] = now_str(now)
        rec["updated_at"] = rec["deleted_at"]
        return {"record_id": rec["id"], "deleted_at": rec["deleted_at"], "purge_at": purge_at_str(rec["deleted_at"])}
    return _mutate(now, op)


def restore_record(record_id, now=None):
    now = _now(now)

    def op(data):
        rec = _record_or_404(data, record_id)
        car = _car_of(data, rec)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        if not rec.get("deleted_at"):
            raise CarError("not_deleted", 409)
        ts = now_str(now)
        rec["deleted_at"] = None
        rec["updated_at"] = ts
        # 예약 완료 취소(reopen)로 휴지통에 간 기록을 되살리면 예약이 미완료로 남아 이중 표시되므로,
        # 그 예약이 아직 살아 있고 미완료일 때만 같은 트랜잭션에서 다시 완료로 표시한다(설계 10-4-2).
        pid = rec.get("from_plan_id")
        if pid:
            plan = _find(data["plans"], pid)
            if plan is not None and not plan.get("deleted_at") and not plan.get("completed_at"):
                plan["completed_at"] = ts
                plan["completed_record_id"] = rec["id"]
                plan["updated_at"] = ts
        return _public_record(rec, car, _superseded_ids(data), now.date())
    return _mutate(now, op)


# ---------------------------------------------------------------------------
# 예약(미래 일정) CRUD / 휴지통 / 완료 처리 (설계 10장, ADR-0014)
# 예약은 records 와 분리된 data["plans"] 에만 산다 → 대체 규칙·주행거리 자동 갱신·기록 목록·기록 개수 상한은
# 예약을 구조적으로 볼 수 없다(필터 누락 회귀 원천 차단).
# ---------------------------------------------------------------------------

def add_plan(car_id, payload, now=None):
    """예약 추가. 공개 예약 dict 를 돌려준다."""
    now = _now(now)
    cleaned = validate_plan(payload, now, partial=False)

    def op(data):
        car = _car_or_404(data, car_id)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        if len(data["plans"]) >= MAX_PLANS:
            raise CarError("too_many", 409)
        ts = now_str(now)
        plan = {"id": new_id(), "car_id": car["id"], **cleaned,
                "completed_at": None, "completed_record_id": None,
                "created_at": ts, "updated_at": ts, "deleted_at": None}
        data["plans"].append(plan)
        return _public_plan(plan, car, now.date())
    return _mutate(now, op)


def update_plan(plan_id, payload, now=None):
    """예약 부분 수정. 휴지통 → deleted, 차량 휴지통 → car_deleted, 완료됨 → completed."""
    now = _now(now)

    def op(data):
        plan = _plan_or_404(data, plan_id)
        if plan.get("deleted_at"):
            raise CarError("deleted", 409)
        car = _car_of(data, plan)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        if plan.get("completed_at"):
            raise CarError("completed", 409)
        cleaned = validate_plan(payload, now, partial=True, existing=plan)
        if cleaned:
            plan.update(cleaned)
            plan["updated_at"] = now_str(now)
        return _public_plan(plan, car, now.date())
    return _mutate(now, op)


def delete_plan(plan_id, now=None):
    """예약을 휴지통으로(비밀번호 없음). 완료된 예약은 삭제할 수 없다(completed)."""
    now = _now(now)

    def op(data):
        plan = _plan_or_404(data, plan_id)
        if plan.get("deleted_at"):
            raise CarError("already_deleted", 409)
        if _car_of(data, plan).get("deleted_at"):
            raise CarError("car_deleted", 409)
        if plan.get("completed_at"):
            raise CarError("completed", 409)
        plan["deleted_at"] = now_str(now)
        plan["updated_at"] = plan["deleted_at"]
        return {"plan_id": plan["id"], "deleted_at": plan["deleted_at"], "purge_at": purge_at_str(plan["deleted_at"])}
    return _mutate(now, op)


def restore_plan(plan_id, now=None):
    now = _now(now)

    def op(data):
        plan = _plan_or_404(data, plan_id)
        car = _car_of(data, plan)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        if not plan.get("deleted_at"):
            raise CarError("not_deleted", 409)
        plan["deleted_at"] = None
        plan["updated_at"] = now_str(now)
        return _public_plan(plan, car, now.date())
    return _mutate(now, op)


_COMPLETE_KEYS = ("date", "category", "odometer_km", "cost_krw", "place", "memo",
                  "next_interval_km", "next_interval_months")


def complete_plan(plan_id, payload, now=None):
    """예약 완료 처리 = 새 기록 생성(+from_plan_id 링크) + 예약에 완료 표시(설계 10-4-1).
    Returns (record, plan, car, odometer_updated). payload 에 없는 키는 기본값:
    date=오늘, category·place·memo=예약 값, odometer_km·cost_krw·next_interval_*=None(예상 비용을 자동으로 옮기지 않음)."""
    now = _now(now)

    def op(data):
        plan = _plan_or_404(data, plan_id)
        if plan.get("deleted_at"):
            raise CarError("deleted", 409)
        if plan.get("completed_at"):
            raise CarError("completed", 409)
        car = _car_of(data, plan)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        body = {"date": now.date().isoformat(), "category": plan.get("category"), "odometer_km": None,
                "cost_krw": None, "place": plan.get("place", ""), "memo": plan.get("memo", ""),
                "next_interval_km": None, "next_interval_months": None}
        body.update({k: payload[k] for k in _COMPLETE_KEYS if k in payload})
        # 기록 규칙 그대로(미래 날짜 불가 등). 예약이 hidden/옛 카테고리여도 그대로 완료할 수 있게 existing 을 넘긴다
        cleaned = validate_record(body, now, partial=False, existing={"category": plan.get("category")})
        rec, updated = _insert_record(data, car, cleaned, now, from_plan_id=plan["id"])   # too_many·기준값 포함
        plan["completed_at"] = now_str(now)
        plan["completed_record_id"] = rec["id"]
        plan["updated_at"] = plan["completed_at"]
        today = now.date()
        return (_public_record(rec, car, _superseded_ids(data), today), _public_plan(plan, car, today),
                _public_car(car, today), updated)
    return _mutate(now, op)


def reopen_plan(plan_id, now=None):
    """완료 취소: 완료로 생긴 기록을 휴지통으로 보내고 예약을 다시 활성으로(설계 10-4-2).
    Returns (plan, trashed_record_id|None). 차량 주행거리는 내리지 않는다."""
    now = _now(now)

    def op(data):
        plan = _plan_or_404(data, plan_id)
        if not plan.get("completed_at"):
            raise CarError("not_completed", 409)
        if plan.get("deleted_at"):
            raise CarError("deleted", 409)
        car = _car_of(data, plan)
        if car.get("deleted_at"):
            raise CarError("car_deleted", 409)
        ts = now_str(now)
        trashed = None
        rec = _find(data["records"], plan.get("completed_record_id"))
        if rec is not None and not rec.get("deleted_at"):
            rec["deleted_at"] = ts
            rec["updated_at"] = ts
            trashed = rec["id"]
        plan["completed_at"] = None
        plan["completed_record_id"] = None
        plan["updated_at"] = ts
        return _public_plan(plan, car, now.date()), trashed
    return _mutate(now, op)
