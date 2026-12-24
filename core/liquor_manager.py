"""
주류 구매 이력 관리 - 순수 로직 모듈.

설계 문서: docs/liquor_purchases_design.md
관련 ADR: docs/adr/0004-liquor-purchase-tracker.md

라우트(api/flask_app.py)는 이 모듈의 함수만 호출하고, 파싱/정규화/저장 로직을
직접 갖지 않는다(설계 문서 1장에 명시된 계층 분리).
"""
import os
import re
import csv
import io
import json
import uuid
import shutil
import hashlib
import functools
import threading
from collections import Counter, deque
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIQUOR_FILE = os.path.join(PROJECT_ROOT, "data", "liquor_purchases.json")
BACKUP_FILE = os.path.join(PROJECT_ROOT, "data", "liquor_purchases.bak.json")

# 읽기-수정-쓰기 전체를 묶는 락 (안에서 save_purchases 를 다시 부르므로 RLock)
_LOCK = threading.RLock()

LIQUOR_ERROR_MESSAGE = ("주류 구매 기록 파일이 손상되어 읽을 수 없습니다. 파일은 그대로 두었습니다. "
                        "백업 파일을 확인하거나 CSV '전체 교체' 가져오기로 복구해 주세요.")


class LiquorFileError(Exception):
    """기록 파일이 있는데 읽지 못함. '비어 있음'으로 보면 다음 저장 때 전체가 사라지므로 구분합니다."""


def _locked(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return func(*args, **kwargs)
    return wrapper

# ---------------------------------------------------------------------------
# 로드 / 저장 (원자적 쓰기 + 락 — 설계 문서 2-4)
# ---------------------------------------------------------------------------

def _read_data(path=None) -> dict:
    """파일 내용 전체. 파일이 없으면 {}, 있는데 읽지 못하거나 모양이 다르면 LiquorFileError."""
    path = path or LIQUOR_FILE
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("객체가 아님")
        records = data.get("liquor_purchases") or []
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise ValueError("구매 목록 모양이 아님")
        if not isinstance(data.get("dismissed_merge_pairs") or [], list):
            raise ValueError("병합 제외 목록 모양이 아님")
    except (OSError, ValueError, RecursionError) as e:
        print(f"[Liquor Read Error] {type(e).__name__}")
        raise LiquorFileError(LIQUOR_ERROR_MESSAGE) from e
    return data


def load_purchases() -> list:
    """파일이 없으면 빈 리스트. 읽을 수 없으면 LiquorFileError."""
    return _read_data().get("liquor_purchases") or []


def load_dismissed_pairs() -> list:
    """'병합 안 함' 처리된 product_key 쌍 목록. 없으면 빈 리스트(하위호환 - 기존 파일에는 이 필드가 없다)."""
    return _read_data().get("dismissed_merge_pairs") or []


@_locked
def save_purchases(records: list, dismissed_merge_pairs=None) -> None:
    """임시 파일에 다 쓴 뒤 os.replace()로 교체한다(원자적 쓰기).

    읽을 수 없는 파일 위에는 저장하지 않는다(LiquorFileError). 저장 직전의 파일은 백업으로 남긴다.
    dismissed_merge_pairs를 넘기지 않으면(대부분의 호출부가 그렇다) 파일에 이미 저장된
    값을 그대로 보존한다 - create/update/delete/merge_key 등 record만 다루는 기존 호출부가
    이 필드를 몰라도 실수로 지우지 않게 하기 위함이다.
    """
    current = _read_data()
    if dismissed_merge_pairs is None:
        dismissed_merge_pairs = current.get("dismissed_merge_pairs") or []
    backup_purchases()
    _write_file(records, dismissed_merge_pairs)


def _write_file(records: list, dismissed_merge_pairs: list) -> None:
    """원자적 쓰기. 손상 파일 복구처럼 지금 파일을 읽지 않고 바꿀 때도 씁니다."""
    payload = {
        "version": 1,
        "liquor_purchases": records,
        "dismissed_merge_pairs": dismissed_merge_pairs,
    }
    os.makedirs(os.path.dirname(LIQUOR_FILE), exist_ok=True)
    tmp_path = LIQUOR_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=4)
    os.replace(tmp_path, LIQUOR_FILE)


@_locked
def dismiss_merge_suggestion(key_a: str, key_b: str) -> None:
    """product_key 쌍을 '병합 제안 안 보이게' 목록에 영구 추가한다. 순서 무관하게 정렬 저장.
    이미 등록된 쌍이면 아무 것도 하지 않는다(중복 추가 방지)."""
    if key_a == key_b:
        return
    pair = sorted([key_a, key_b])
    dismissed = load_dismissed_pairs()
    if pair in dismissed:
        return
    dismissed.append(pair)
    save_purchases(load_purchases(), dismissed)


def backup_purchases() -> None:
    """지금 파일을 백업 파일로 복사 (저장 직전)."""
    if not os.path.exists(LIQUOR_FILE):
        return
    try:
        shutil.copyfile(LIQUOR_FILE, BACKUP_FILE + ".tmp")
        os.replace(BACKUP_FILE + ".tmp", BACKUP_FILE)
    except OSError as e:
        print(f"[Liquor Backup Error] {e}")


# ---------------------------------------------------------------------------
# 전체 교체 직전 사본 · 되돌리기
# ---------------------------------------------------------------------------

SNAPSHOT_KEEP = 5
_SNAPSHOT_RE = re.compile(r"^liquor_purchases\.before_replace_(\d{8}_\d{6})(?:_(\d+))?\.json$")
SNAPSHOT_FAILED_MESSAGE = "지금 목록의 사본을 만들지 못해 바꾸지 않았습니다. 저장 공간을 확인해 주세요."
NO_SNAPSHOT_MESSAGE = "되돌릴 목록이 없습니다."
SNAPSHOT_CHANGED_MESSAGE = "확인하는 사이에 되돌릴 목록이 바뀌었습니다. 다시 눌러 주세요."
RECOVERY_SAVE_MESSAGE = "목록을 저장하지 못했습니다. 파일은 그대로입니다. 저장 공간을 확인해 주세요."


def _list_snapshots() -> list:
    """(시각 문자열, 순번, 경로) 목록. 오래된 것부터."""
    folder = os.path.dirname(LIQUOR_FILE)
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        match = _SNAPSHOT_RE.match(name)
        if match:
            found.append((match.group(1), int(match.group(2) or 0), os.path.join(folder, name)))
    return sorted(found)


def _file_hash(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _records_of(path):
    """파일의 구매 목록. 읽을 수 없으면 None."""
    try:
        return _read_data(path).get("liquor_purchases") or []
    except LiquorFileError:
        return None


def _save_snapshot() -> None:
    """지금 파일을 시각이 붙은 이름으로 남깁니다. 실패하면 OSError.

    같은 내용의 사본이 이미 있으면 새로 만들지 않고 그 사본을 가장 최근 것으로 옮깁니다."""
    if not os.path.exists(LIQUOR_FILE):
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    same = [number for when, number, _ in _list_snapshots() if when == stamp]
    suffix = f"_{max(same) + 1}" if same else ""  # 같은 초에 또 남길 때
    path = os.path.join(os.path.dirname(LIQUOR_FILE), f"liquor_purchases.before_replace_{stamp}{suffix}.json")
    records = _records_of(LIQUOR_FILE)
    existing = [old for _, _, old in _list_snapshots() if records is not None and _records_of(old) == records]
    if existing:
        if existing[-1] != _list_snapshots()[-1][2]:
            os.replace(existing[-1], path)
        return
    shutil.copyfile(LIQUOR_FILE, path + ".tmp")
    os.replace(path + ".tmp", path)
    for _, _, old in _list_snapshots()[:-SNAPSHOT_KEEP]:
        try:
            os.remove(old)
        except OSError as e:
            print(f"[Liquor Snapshot Error] {type(e).__name__}")


def _snapshot_failed():
    return 500, {"status": "failed", "reason": "backup_failed", "message": SNAPSHOT_FAILED_MESSAGE}


def _replace_corrupt_file(records: list, dismissed_merge_pairs: list):
    """손상 파일은 다른 이름으로 복사해 두고 새 목록을 씁니다. 실패하면 (503, 응답), 성공하면 None.

    본 파일을 먼저 옮기지 않으므로 저장에 실패해도 '0건'으로 보이지 않습니다."""
    try:
        shutil.copyfile(LIQUOR_FILE, f"{LIQUOR_FILE}.corrupt-{datetime.now():%Y%m%d-%H%M%S-%f}")
        _write_file(records, dismissed_merge_pairs)
    except OSError as e:
        print(f"[Liquor Recovery Error] {type(e).__name__}")
        return 503, {"status": "failed", "reason": "save_failed", "message": RECOVERY_SAVE_MESSAGE}
    return None


def _undo_target(current):
    """되돌릴 사본 (시각, 경로, 내용). 읽을 수 없거나 지금 목록과 같은 사본은 건너뜁니다. 없으면 None."""
    for stamp, _, path in reversed(_list_snapshots()):
        try:
            data = _read_data(path)
        except LiquorFileError:
            continue
        if current is not None and (data.get("liquor_purchases") or []) == current:
            continue
        if data:
            return stamp, path, data
    return None


@_locked
def undo_replace(dry_run: bool = True, snapshot_id: str = None):
    """가장 최근의 정상 '교체 직전 사본'으로 되돌립니다. 반환: (http_status, response_dict).

    실행에는 미리보기가 준 snapshot_id 가 필요하며, 대상이 달라졌으면 409."""
    try:
        current = load_purchases()
    except LiquorFileError:
        current = None
    target = _undo_target(current)
    if target is None:
        if dry_run:
            return 200, {"status": "success", "dry_run": True, "available": False}
        return 404, {"status": "failed", "reason": "no_snapshot", "message": NO_SNAPSHOT_MESSAGE}
    stamp, path, snapshot = target
    records = snapshot.get("liquor_purchases") or []
    digest = _file_hash(path)
    body = {
        "status": "success",
        "dry_run": dry_run,
        "available": True,
        "snapshot_id": digest,
        "snapshot_at": datetime.strptime(stamp, "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M:%S"),
        "current_count": None if current is None else len(current),
        "restored_count": len(records),
    }
    if dry_run:
        return 200, body
    if snapshot_id != digest:
        return 409, {"status": "failed", "reason": "snapshot_changed", "message": SNAPSHOT_CHANGED_MESSAGE}
    if current is None:
        failed = _replace_corrupt_file(records, snapshot.get("dismissed_merge_pairs") or [])
        return failed or (200, body)
    try:
        _save_snapshot()  # 되돌리기 전 목록도 남겨 다시 되돌릴 수 있게
    except OSError as e:
        print(f"[Liquor Snapshot Error] {type(e).__name__}")
        return _snapshot_failed()
    save_purchases(records)  # 지금 파일의 '병합 안 함' 목록은 그대로 둠
    return 200, body


def list_purchases_sorted() -> list:
    """date 내림차순, 같은 날짜면 created_at 내림차순 (설계 문서 5-2)."""
    records = load_purchases()
    return sorted(
        records,
        key=lambda r: (r.get("date", ""), r.get("created_at", "")),
        reverse=True,
    )


# ---------------------------------------------------------------------------
# ID / 타임스탬프
# ---------------------------------------------------------------------------

def new_id() -> str:
    """시간 기반이 아니라 난수 기반이라 CSV 일괄 저장 루프에서도 절대 겹치지 않는다(설계 문서 2-3)."""
    return uuid.uuid4().hex[:12]


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# product_key 정규화 (설계 문서 3-3)
# ---------------------------------------------------------------------------

# 상품 식별과 무관한 잡음 토큰만 제거한다. 여기에 '년', 'CS', 숫자를 절대 추가하지 말 것.
_NOISE = ["면세", "免稅", "1병", "증정", "행사", "할인", "(정품)", "정품"]


def normalize_product_key(name_raw: str) -> str:
    s = (name_raw or "").strip()
    for token in _NOISE:
        s = s.replace(token, " ")
    s = s.upper()  # 영문만 영향받음. 한글은 그대로
    s = re.sub(r"\s+", " ", s).strip()
    return s or (name_raw or "").strip()


# ---------------------------------------------------------------------------
# 주종(category) 추정 (설계 문서 4-6)
# ---------------------------------------------------------------------------

_CATEGORY_KEYWORDS = {
    "위스키": ["위스키", "싱글몰트", "발렌타인", "글렌", "맥캘란", "카발란", "야마자키",
              "버번", "스카치", "라프로익", "아드벡", "WHISKY", "BOURBON"],
    "와인": ["와인", "샴페인", "까베르네", "피노", "메를로", "WINE"],
    "사케": ["사케", "니혼슈", "청주", "준마이", "다이긴조"],
    "브랜디": ["꼬냑", "코냑", "브랜디", "헤네시", "레미마르탱"],
}


def guess_category(name_raw: str) -> str:
    s = (name_raw or "").upper()
    for category, keywords in _CATEGORY_KEYWORDS.items():
        for kw in keywords:
            if kw.upper() in s:
                return category
    return "미분류"


# ---------------------------------------------------------------------------
# 검증 / 숫자 파싱 헬퍼
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_valid_date(s: str) -> bool:
    if not _DATE_RE.match(s or ""):
        return False
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _to_int_or_none(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None


def _to_number_or_none(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# CRUD (설계 문서 5-2 ~ 5-6)
# ---------------------------------------------------------------------------

@_locked
def create_purchase(payload: dict):
    """1건 추가. 반환: (record, error_reason). 성공 시 error_reason은 None."""
    date = (payload.get("date") or "").strip()
    name_raw = (payload.get("name_raw") or "").strip()

    if not _is_valid_date(date):
        return None, "invalid_date"
    if not name_raw:
        return None, "empty_name"

    price_krw = _to_int_or_none(payload.get("price_krw"))
    # 가격이 기억나지 않아 0으로 기록해온 사용자 패턴이 있어 0은 유효값으로 허용한다(음수만 오류).
    if price_krw is None or price_krw < 0:
        return None, "invalid_price"

    product_key = (payload.get("product_key") or "").strip() or normalize_product_key(name_raw)
    category = (payload.get("category") or "").strip() or guess_category(name_raw)

    approx_fields = payload.get("approx_fields")

    ts = now_str()
    record = {
        "id": new_id(),
        "date": date,
        "store": payload.get("store") or "",
        "name_raw": name_raw,
        "product_key": product_key,
        "category": category,
        "volume_ml": _to_int_or_none(payload.get("volume_ml")),
        "promo": payload.get("promo") or "",
        "price_krw": price_krw,
        "fx_amount": _to_number_or_none(payload.get("fx_amount")),
        "fx_currency": (payload.get("fx_currency") or None),
        "fx_rate": _to_number_or_none(payload.get("fx_rate")),
        "note": payload.get("note") or "",
        "opened_date": payload.get("opened_date") or None,
        "emptied_date": payload.get("emptied_date") or None,
        "moved_date": payload.get("moved_date") or None,
        "cask": payload.get("cask") or None,
        "region": payload.get("region") or None,
        "classification1": payload.get("classification1") or None,
        "classification2": payload.get("classification2") or None,
        "approx_fields": approx_fields if isinstance(approx_fields, list) else [],
        "created_at": ts,
        "updated_at": ts,
    }

    records = load_purchases()
    records.append(record)
    save_purchases(records)
    return record, None


# PUT으로 부분 수정이 허용되는 필드들. id/created_at은 절대 덮어쓰지 않는다(설계 문서 5-4).
_EDITABLE_FIELDS_STR = (
    "date", "store", "name_raw", "product_key", "category", "promo", "note",
    "cask", "region", "classification1", "classification2",
)
_EDITABLE_FIELDS_INT = ("volume_ml",)
_EDITABLE_FIELDS_NUM = ("fx_amount", "fx_rate")


@_locked
def update_purchase(purchase_id: str, payload: dict):
    """부분 수정. 반환: (record, error_reason)."""
    records = load_purchases()
    for rec in records:
        if rec.get("id") == purchase_id:
            for field in _EDITABLE_FIELDS_STR:
                if field in payload:
                    rec[field] = payload[field] if payload[field] is not None else ""
            for field in _EDITABLE_FIELDS_INT:
                if field in payload:
                    rec[field] = _to_int_or_none(payload[field])
            for field in _EDITABLE_FIELDS_NUM:
                if field in payload:
                    rec[field] = _to_number_or_none(payload[field])
            if "fx_currency" in payload:
                rec["fx_currency"] = payload["fx_currency"] or None
            if "price_krw" in payload:
                price_krw = _to_int_or_none(payload["price_krw"])
                # 0원은 유효값(가격 미상 기록 패턴)이라 허용하고, 음수만 무시한다.
                if price_krw is not None and price_krw >= 0:
                    rec["price_krw"] = price_krw
            if "opened_date" in payload:
                rec["opened_date"] = payload["opened_date"] or None
            if "emptied_date" in payload:
                rec["emptied_date"] = payload["emptied_date"] or None
            if "moved_date" in payload:
                rec["moved_date"] = payload["moved_date"] or None
            if "approx_fields" in payload:
                approx_fields = payload["approx_fields"]
                rec["approx_fields"] = approx_fields if isinstance(approx_fields, list) else []
            rec["updated_at"] = now_str()
            save_purchases(records)
            return rec, None
    return None, "not_found"


@_locked
def delete_purchase(purchase_id: str) -> bool:
    records = load_purchases()
    new_records = [r for r in records if r.get("id") != purchase_id]
    if len(new_records) == len(records):
        return False
    save_purchases(new_records)
    return True


@_locked
def merge_product_keys(from_keys: list, to_key: str) -> int:
    """3-4의 병합 기능. name_raw는 건드리지 않는다. 반환: 변경된 레코드 수."""
    records = load_purchases()
    from_set = set(from_keys)
    ts = now_str()
    updated = 0
    for rec in records:
        if rec.get("product_key") in from_set:
            rec["product_key"] = to_key
            rec["updated_at"] = ts
            updated += 1
    if updated:
        save_purchases(records)
    return updated


# ---------------------------------------------------------------------------
# CSV 가져오기 (설계 문서 4장)
# ---------------------------------------------------------------------------

_HEADER_ALIASES = {
    "date": ["일자", "날짜", "구매일", "구매일자", "date"],
    "store": ["구매장소", "장소", "구매처", "store"],
    "name_raw": ["술이름", "이름", "상품명", "제품명", "name"],
    "volume_ml": ["용량", "사이즈", "volume"],
    "promo": ["상품/행사", "상품행사", "행사", "프로모션", "promo"],
    "price_krw": ["가격", "금액", "원화", "price"],
    "fx_amount": ["외화", "외화금액", "fx"],
    "fx_rate": ["당시환율", "환율", "rate"],
    "note": ["비고", "메모", "note", "부가설명"],
    # 현재 시트에는 없는 컬럼이지만, 나중에 사용자가 시트에 추가할 수도 있어 미리 매핑해둔다.
    "opened_date": ["개봉일", "오픈일"],
    "emptied_date": ["비운날", "비운날짜", "완음일"],
    # 2026-09-18 시트 컬럼 확장(18개 컬럼)에 맞춘 매핑. "오픈기간"은 opened_date/emptied_date의
    # 파생값(차이일수)이라 의도적으로 매핑하지 않는다 - 화면에서 매번 계산한다(ADR-0004 3번 결정과 동일 원칙).
    "category": ["주종", "category"],
    "cask": ["캐스크", "cask"],
    "region": ["나라/지역", "지역", "나라", "region"],
    "classification1": ["분류1", "classification1"],
    "classification2": ["분류2", "classification2"],
    "moved_date": ["병옮긴날", "moved_date"],
}

_REQUIRED_FIELDS = ["date", "name_raw", "price_krw"]
_REQUIRED_DISPLAY = {"date": "일자", "name_raw": "술이름", "price_krw": "가격"}

_NUM_RE = re.compile(r"[0-9][0-9,.]*")


def _normalize_header(h: str) -> str:
    return (h or "").strip().lower().replace(" ", "")


def _build_header_map(header_row: list) -> dict:
    """헤더 행(list[str]) -> {internal_field: col_index}. 매칭 안 되는 컬럼은 조용히 무시한다."""
    alias_to_field = {}
    for field, aliases in _HEADER_ALIASES.items():
        for a in aliases:
            alias_to_field[_normalize_header(a)] = field

    col_map = {}
    for idx, h in enumerate(header_row):
        field = alias_to_field.get(_normalize_header(h))
        if field and field not in col_map:  # 먼저 매칭된 컬럼 우선
            col_map[field] = idx
    return col_map


def _cell(row: list, idx) -> str:
    if idx is None or idx >= len(row):
        return ""
    return (row[idx] or "").strip()


def parse_date(raw: str):
    """'24/4/6', '2024-04-06', '2024. 4. 6' 등을 YYYY-MM-DD로 변환. 실패 시 None."""
    s = (raw or "").strip()
    if not s:
        return None
    s = re.sub(r"[./]", "-", s)
    parts = [p.strip() for p in s.split("-") if p.strip() != ""]
    if len(parts) != 3:
        return None
    y, m, d = parts
    try:
        y_i, m_i, d_i = int(y), int(m), int(d)
    except ValueError:
        return None
    if y_i < 100:
        y_i += 2000
    try:
        dt = datetime(y_i, m_i, d_i)
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%d")


def parse_price(raw: str):
    """'₩101,810' -> 101810. 실패/빈값이면 None."""
    s = re.sub(r"[^\d.-]", "", raw or "")
    if not s:
        return None
    try:
        return int(round(float(s)))
    except ValueError:
        return None


def parse_number(raw: str):
    s = re.sub(r"[^\d.-]", "", raw or "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_volume(raw: str):
    """실패/빈칸이면 None(오류 아님). 'ml'이 없는데 'l'/'L'/'리터'가 있으면 x1000."""
    s = (raw or "").strip()
    if not s:
        return None
    m = re.search(r"[\d.]+", s)
    if not m:
        return None
    try:
        num = float(m.group())
    except ValueError:
        return None
    lower = s.lower()
    if "ml" not in lower and ("l" in lower or "리터" in s):
        num *= 1000
    return int(round(num))


def parse_fx(raw: str):
    """'$262' / '262 USD' / 'NT$262' -> (금액, 기호원문). 실패 시 (None, None)."""
    s = (raw or "").strip()
    if not s:
        return None, None
    m = _NUM_RE.search(s)
    if not m:
        return None, None
    num_str = m.group().replace(",", "")
    try:
        amount = float(num_str)
    except ValueError:
        return None, None
    symbol = (s[:m.start()] + s[m.end():]).strip()
    return amount, (symbol or None)


def resolve_fx_currency(symbol, fx_rate):
    """환율 크기를 힌트로 통화를 추정한다(설계 문서 4-5). 확신 없으면 기호 원문을 그대로 쓴다."""
    if fx_rate is not None:
        if fx_rate >= 800:
            return "USD/EUR"
        if 30 <= fx_rate < 100:
            return "TWD/HKD"
    return symbol or None


def _decode_csv_bytes(file_bytes: bytes):
    """utf-8-sig 우선, 실패 시 cp949. 둘 다 실패하면 None."""
    for enc in ("utf-8-sig", "cp949"):
        try:
            return file_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


SHRINK_RATIO = 0.7  # 새 건수가 기존의 이 비율 미만이면 "크게 줄어듦"
REMOVED_PREVIEW_LIMIT = 20


def _row_key(r: dict):
    return (r.get("date"), r.get("name_raw"), r.get("price_krw"))


def _diff_records(existing: list, incoming: list) -> dict:
    """날짜·이름·가격 기준으로 추가·삭제될 건수를 계산한다."""
    remaining = Counter(_row_key(r) for r in incoming)
    removed = []
    for r in existing:
        key = _row_key(r)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            removed.append({"date": key[0], "name_raw": key[1], "price_krw": key[2]})
    return {
        "existing_count": len(existing),
        "added_count": sum(remaining.values()),
        "removed_count": len(removed),
        "removed": removed[:REMOVED_PREVIEW_LIMIT],
        "shrink": len(incoming) < len(existing) * SHRINK_RATIO,
    }


# 전체 교체 때 시트 값으로 바뀔 수 있는 항목 (화면에 보여 줄 이름)
_SHEET_FIELD_NAMES = {
    "store": "구매장소", "category": "주종", "volume_ml": "용량", "promo": "상품·행사",
    "fx_amount": "외화 금액", "fx_currency": "외화 통화", "fx_rate": "당시환율", "note": "비고",
    "opened_date": "개봉일", "emptied_date": "비운 날짜", "moved_date": "병 옮긴 날", "cask": "캐스크",
    "region": "나라/지역", "classification1": "분류1", "classification2": "분류2",
}


def _overwritten_fields(old: dict, new: dict) -> list:
    """앱에 값이 있었는데 새 행에서 달라지는 항목의 이름."""
    names = []
    for field, label in _SHEET_FIELD_NAMES.items():
        before, after = old.get(field), new.get(field)
        before = before.strip() if isinstance(before, str) else before
        if before not in (None, "") and before != after:
            names.append(label)
    return names


def _list_hash(records: list) -> str:
    text = json.dumps(records, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _carry_over(existing: list, incoming: list) -> list:
    """전체 교체 때 앱에서만 관리하는 값을 새 행에 옮긴다. 반환: 앱 값이 바뀌는 기록 목록."""
    # 같은 원문 이름의 product_key 가 하나뿐일 때만 짝이 없는 행에 물려줌
    keys = {}
    for r in existing:
        name, key = r.get("name_raw"), r.get("product_key")
        if name and key:
            keys.setdefault(name, set()).add(key)
    # 날짜·이름·가격이 같은 행끼리 순서대로 하나씩 짝지음
    same_rows = {}
    for r in existing:
        same_rows.setdefault(_row_key(r), deque()).append(r)
    overwritten = []
    for record in incoming:
        matches = same_rows.get(_row_key(record))
        old = matches.popleft() if matches else None
        if old:
            if old.get("id"):
                record["id"] = old["id"]
            record["approx_fields"] = list(old.get("approx_fields") or [])
            record["product_key"] = old.get("product_key") or record["product_key"]
            fields = _overwritten_fields(old, record)
            if fields:
                overwritten.append({"date": record["date"], "name_raw": record["name_raw"], "fields": fields})
        else:
            candidates = keys.get(record["name_raw"], set())
            if len(candidates) == 1:
                record["product_key"] = next(iter(candidates))
    return overwritten


@_locked
def import_csv(file_bytes: bytes, dry_run: bool, mode: str,
               require_shrink_confirm: bool = False, confirm_shrink: bool = False,
               expected_list_sha256: str = None):
    """CSV 가져오기. 반환: (http_status, response_dict).

    dry_run=True면 저장하지 않고 미리보기만 계산한다(설계 문서 4-7).
    replace 는 정상 행이 0건이면 거부하고, 합친 이름·대략 표시·id 를 이어받는다.
    replace 직전 목록은 사본으로 남기며, 사본을 못 만들면 저장하지 않는다.
    expected_list_sha256: 미리보기 때의 목록과 다르면 저장하지 않는다(409).
    require_shrink_confirm(시트 가져오기): 건수가 크게 줄면 confirm_shrink 없이는 저장하지 않는다.
    """
    mode = mode if mode in ("append", "replace") else "append"

    text = _decode_csv_bytes(file_bytes)
    if text is None:
        return 400, {"status": "failed", "reason": "encoding_error"}

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return 400, {"status": "failed", "reason": "empty_file"}

    header_row = rows[0]
    col_map = _build_header_map(header_row)

    missing = [
        _REQUIRED_DISPLAY[f] for f in _REQUIRED_FIELDS if f not in col_map
    ]
    if missing:
        return 400, {"status": "failed", "reason": "missing_columns", "missing": missing}

    corrupted = False
    try:
        existing_records = load_purchases()
    except LiquorFileError:
        if mode != "replace":
            raise
        existing_records, corrupted = [], True  # 전체 교체는 손상 파일의 복구 경로

    errors = []
    warnings = []
    to_import = []
    # 자연키((date, name_raw, price_krw)) 기반 중복 스킵은 제거했다: 같은 날 같은 술을
    # 여러 병 사서 병마다 행을 따로 적는 것이 사용자의 정상적인 기록 패턴이라, dedupe가
    # 실제 구매 기록을 유실시켰다(사용자 피드백, 2026-09-18). 파싱에 성공한 행은 전부 저장한다.
    # skipped_duplicates 키는 프론트가 참조할 수 있어 응답에는 남기되 항상 0을 반환한다.
    skipped_duplicates = 0
    ts = now_str()

    for i, row in enumerate(rows[1:], start=1):
        row_number = i + 1  # 헤더가 1행이므로 데이터 첫 행은 2행

        date_raw = _cell(row, col_map.get("date"))
        name_raw = _cell(row, col_map.get("name_raw"))
        price_raw = _cell(row, col_map.get("price_krw"))

        # 일자·술이름·가격이 전부 비어 있는 행은 조용히 건너뛴다(시트 끝의 빈 줄).
        if not date_raw and not name_raw and not price_raw:
            continue

        date = parse_date(date_raw)
        if date is None:
            errors.append({
                "row": row_number, "column": "일자", "value": date_raw,
                "reason": "날짜 형식을 해석할 수 없음",
            })
            continue

        if not name_raw:
            errors.append({
                "row": row_number, "column": "술이름", "value": name_raw,
                "reason": "이름이 비어 있음",
            })
            continue

        price_krw = parse_price(price_raw)
        # 가격이 기억나지 않아 0으로 적어온 행이 있어 0은 허용하고, 음수/파싱 불가만 오류로 본다.
        if price_krw is None or price_krw < 0:
            errors.append({
                "row": row_number, "column": "가격", "value": price_raw,
                "reason": "가격이 비어 있거나 숫자가 아님",
            })
            continue

        store = _cell(row, col_map.get("store"))
        promo = _cell(row, col_map.get("promo"))
        note = _cell(row, col_map.get("note"))
        volume_ml = parse_volume(_cell(row, col_map.get("volume_ml")))
        opened_date = parse_date(_cell(row, col_map.get("opened_date")))
        emptied_date = parse_date(_cell(row, col_map.get("emptied_date")))
        moved_date = parse_date(_cell(row, col_map.get("moved_date")))

        # 주종은 CSV에 값이 있으면 그대로 쓰고, 비어 있을 때만 name_raw로 추정한다(2026-09-18 변경).
        category_raw = _cell(row, col_map.get("category"))
        category = category_raw or guess_category(name_raw)

        cask = _cell(row, col_map.get("cask")) or None
        region = _cell(row, col_map.get("region")) or None
        classification1 = _cell(row, col_map.get("classification1")) or None
        classification2 = _cell(row, col_map.get("classification2")) or None

        fx_amount, fx_symbol = parse_fx(_cell(row, col_map.get("fx_amount")))
        fx_rate = parse_number(_cell(row, col_map.get("fx_rate")))
        fx_currency = resolve_fx_currency(fx_symbol, fx_rate)

        if fx_amount is not None and fx_rate is not None and price_krw:
            estimated = fx_amount * fx_rate
            diff_ratio = abs(price_krw - estimated) / price_krw
            if diff_ratio > 0.15:
                warnings.append({
                    "row": row_number,
                    "reason": f"외화×환율({estimated:,.0f}원)과 가격({price_krw:,}원) 차이가 큼 — 통화 확인 필요",
                })

        record = {
            "id": new_id(),
            "date": date,
            "store": store,
            "name_raw": name_raw,
            "product_key": normalize_product_key(name_raw),
            "category": category,
            "volume_ml": volume_ml,
            "promo": promo,
            "price_krw": price_krw,
            "fx_amount": fx_amount,
            "fx_currency": fx_currency,
            "fx_rate": fx_rate,
            "note": note,
            "opened_date": opened_date,
            "emptied_date": emptied_date,
            "moved_date": moved_date,
            "cask": cask,
            "region": region,
            "classification1": classification1,
            "classification2": classification2,
            # CSV에서는 대략값 여부를 추정하지 않는다 - 사용자가 앱에서 직접 표시한다.
            "approx_fields": [],
            "created_at": ts,
            "updated_at": ts,
        }
        to_import.append(record)

    parsed = len(to_import)

    diff = {}
    if mode == "replace":
        if not parsed:
            message = "가져올 수 있는 행이 하나도 없어 전체 교체를 하지 않았습니다. 내용을 확인해 주세요."
            return 400, {"status": "failed", "reason": "no_valid_rows", "message": message, "errors": errors}
        list_sha256 = _list_hash(existing_records)
        if not dry_run and expected_list_sha256 is not None and expected_list_sha256 != list_sha256:
            message = "미리보기 뒤에 Butler 목록이 바뀌었습니다. 다시 미리보기 해 주세요."
            return 409, {"status": "failed", "reason": "list_changed", "message": message}
        diff = _diff_records(existing_records, to_import)
        overwritten = _carry_over(existing_records, to_import)
        diff.update(list_sha256=list_sha256, overwritten_count=len(overwritten),
                    overwritten=overwritten[:REMOVED_PREVIEW_LIMIT])
        if not dry_run and require_shrink_confirm and diff["shrink"] and not confirm_shrink:
            message = "기록이 크게 줄어듭니다. 미리보기의 경고를 확인하고 다시 실행해 주세요."
            return 409, {"status": "failed", "reason": "shrink_not_confirmed", "message": message, **diff}

    if dry_run:
        base_count = len(existing_records) if mode == "append" else 0
        imported = 0
        total_after = base_count + parsed
    else:
        if mode == "replace":
            if not corrupted:
                try:
                    _save_snapshot()
                except OSError as e:
                    print(f"[Liquor Snapshot Error] {type(e).__name__}")
                    return _snapshot_failed()
            base_records = []
        else:
            base_records = existing_records
        final_records = base_records + to_import
        if corrupted:
            failed = _replace_corrupt_file(final_records, [])
            if failed:
                return failed
        else:
            save_purchases(final_records)
        imported = parsed
        total_after = len(final_records)

    return 200, {
        "status": "success",
        "dry_run": dry_run,
        "mode": mode,
        "parsed": parsed,
        "imported": imported,
        "skipped_duplicates": skipped_duplicates,
        "total_after": total_after,
        "errors": errors,
        "warnings": warnings,
        "preview": to_import[:5],
        **diff,
    }
