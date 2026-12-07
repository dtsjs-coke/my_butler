"""
카드 관리(/card) - 순수 로직 모듈. Flask / Discord / requests 를 import 하지 않는다.

설계 문서: docs/card_manager_design.md   관련 ADR: docs/adr/0015-card-manager-grounded-search-text-rag.md

- 저장: data/cards.json (네 개의 평평한 배열: cards, benefits, drafts, documents). 원자적 쓰기 + RLock + 직전 1세대 .bak.
  AI 초안(drafts)은 확정 혜택(benefits)과 **다른 배열**이라 질문·목록 같은 확정 경로는 초안을 구조적으로 볼 수 없다(설계 2-1).
- 손상 파일(JSON 깨짐, 형식 이상)은 CardStoreCorrupt 로 알리고 절대 덮어쓰지 않는다 (설계 2-8).
- 삭제는 deleted_at 소프트 삭제 → 30일 뒤 자동 영구삭제. 초안은 휴지통 없이 14일 뒤 자동 삭제 (설계 3-5, 2-4).
- 카드 번호 보호(설계 0-3): 모든 사용자 문자열에 13~19자리 숫자열·CVC/비밀번호 패턴을 거부하고, 금지 키가 오면 400.
- AI 호출 중에는 _LOCK 을 잡지 않는다(설계 0-7, 5-5): 락 안에서 입력 읽기 → 락 해제 → AI 호출 → 락 안에서 카드가
  아직 활성인지 다시 확인한 뒤 저장.
- 시각은 now / today 인자로 받는다(테스트가 고정 시각을 넘김). 없으면 now_kst().
"""
import calendar
import json
import logging
import os
import re
import shutil
import threading
import unicodedata
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from core.car_manager import now_kst  # 서버 TZ 와 무관한 한국 시각 (설계 1장 재사용 목록)

logger = logging.getLogger("butler_card")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
CARDS_FILE = os.path.join(DATA_DIR, "cards.json")
BAK_FILE = os.path.join(DATA_DIR, "cards.bak.json")

_LOCK = threading.RLock()   # Flask(threaded=True) 스레드와 알림 루프(asyncio.to_thread)가 함께 쓴다

# --- 상수 (설계 2장, 3장) ---------------------------------------------------
TRASH_DAYS = 30
DRAFT_TTL_DAYS = 14
BENEFIT_STALE_DAYS = 180
ORPHAN_FILE_HOURS = 24            # 메타 없는 청크 파일은 수정 후 24시간이 지나야 정리(업로드 진행 중인 파일 보호)
MAX_CARDS = 50                    # 휴지통 포함
MAX_BENEFITS_PER_CARD = 100       # 휴지통 포함
MAX_BENEFITS = 2000               # 휴지통 포함
MAX_DOCS_PER_CARD = 10            # 활성 + 휴지통
MAX_DOCS = 50
MAX_DRAFTS_PER_CARD = 3
MAX_DRAFT_ITEMS = 40
MAX_SOURCES = 8
MAX_SOURCE_PAGES = 10
MAX_MIN_PREV_SPEND = 100_000_000
ANNUAL_FEE_STATUSES = ("unknown", "none", "yes")
MAX_ANNUAL_FEE = 1_000_000
MAX_ANNUAL_FEE_NOTE = 100
EXPIRY_LEVELS_DAYS = (60, 30, 7)
TS_FORMAT = "%Y-%m-%d %H:%M:%S"

# 저장값은 영문 id, 표시는 label. 한 번 쓴 id 는 지우지 않는다(안 쓰려면 hidden: True).
BENEFIT_CATEGORIES = [
    {"id": "all_merchants", "label": "전 가맹점",     "hidden": False},
    {"id": "cafe",          "label": "카페·베이커리", "hidden": False},
    {"id": "convenience",   "label": "편의점",       "hidden": False},
    {"id": "dining",        "label": "외식",         "hidden": False},
    {"id": "delivery",      "label": "배달",         "hidden": False},
    {"id": "mart",          "label": "마트·장보기",   "hidden": False},
    {"id": "online_shop",   "label": "온라인쇼핑",    "hidden": False},
    {"id": "dept_store",    "label": "백화점·아울렛", "hidden": False},
    {"id": "transport",     "label": "대중교통·택시", "hidden": False},
    {"id": "fuel",          "label": "주유·충전",     "hidden": False},
    {"id": "telecom",       "label": "통신",         "hidden": False},
    {"id": "subscription",  "label": "구독·OTT",     "hidden": False},
    {"id": "utility",       "label": "공과금·생활요금", "hidden": False},
    {"id": "travel",        "label": "여행·항공·호텔", "hidden": False},
    {"id": "overseas",      "label": "해외결제",      "hidden": False},
    {"id": "culture",       "label": "영화·문화",     "hidden": False},
    {"id": "medical",       "label": "병원·약국",     "hidden": False},
    {"id": "education",     "label": "교육",         "hidden": False},
    {"id": "lounge",        "label": "공항라운지·발레", "hidden": False},
    {"id": "insurance",     "label": "보험",         "hidden": False},
    {"id": "etc",           "label": "기타",         "hidden": False},
]
BENEFIT_TYPES = ["discount", "cashback", "point", "mileage", "interest_free", "service", "etc"]
BENEFIT_TYPE_LABELS = {"discount": "할인", "cashback": "캐시백", "point": "포인트", "mileage": "마일리지",
                       "interest_free": "무이자", "service": "서비스", "etc": "기타"}
ISSUER_SUGGESTIONS = ["신한카드", "삼성카드", "현대카드", "KB국민카드", "롯데카드", "하나카드", "우리카드",
                      "BC카드", "NH농협카드", "IBK기업은행", "카카오뱅크", "토스뱅크", "케이뱅크"]

ID_RE = re.compile(r"[0-9a-f]{12}")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_NO_NL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")
_YM_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_LAST4_RE = re.compile(r"^[0-9]{4}$")
_URL_BAD_RE = re.compile(r"[\s\x00-\x1f\x7f]")

# 설계 3-2: 13~19자리 숫자(숫자 사이에 공백 또는 하이픈 1개까지 허용), CVC/비밀번호 패턴
CARD_NUMBER_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
# 우회 보강(R4): 숫자 묶음 사이에 공백·점·슬래시·하이픈·줄바꿈 등 구분 문자가 최대 3자(예: "  ", " - ", "\r\n") 끼어도,
# **같은 구분 문자로 이어진 묶음들**의 숫자 합이 13자리 이상이면 카드번호로 본다. 구분 문자가 서로 다르면 이어 붙이지 않는다
# ("010-1234-5678 / 2026-12-03" 처럼 전화번호·날짜가 " / " 로 나란히 있는 정상 글이 과잉 차단되지 않게). 쉼표는 구분 문자가 아니다
# (15,000 / 300,000 같은 금액 표기).
_CARD_SEP = r"[\s.\-/\\|_·•* ‐-―−－]{1,3}"
_DIGIT_RUN_RE = re.compile(r"\d+(?:" + _CARD_SEP + r"\d+)+")
_DIGIT_GROUP_RE = re.compile(r"\d+")
_CARD_MIN_DIGITS = 13
# 쉼표는 위 구분 문자에서 빼되, 금액 표기(천 단위 3자리)에 나올 수 없는 "정확히 4자리 × 4묶음" 만 따로 잡는다.
_COMMA_CARD_RE = re.compile(r"(?<!\d)(?<!\d,)\d{4}(?:, ?\d{4}){3}(?!,?\d)")
# 눈에 안 보이는 제로폭 문자(U+200B~U+200D, U+2060, U+FEFF) — 숫자·키워드 사이에 끼운 우회를 막으려고 지우고 검사한다.
_ZERO_WIDTH_RE = re.compile("[​-‍⁠﻿]")


def loose_card_spans(text):
    """같은 구분 문자로 이어진 숫자 묶음의 합이 13자리 이상인 구간 [(start, end)]. 기존 CARD_NUMBER_RE 와 별개로 쓴다."""
    spans = []
    for m in _DIGIT_RUN_RE.finditer(text):
        base = m.start()
        run = m.group()
        groups = [(g.start(), g.end()) for g in _DIGIT_GROUP_RE.finditer(run)]
        seps = [run[groups[k][1]:groups[k + 1][0]] for k in range(len(groups) - 1)]
        i = 0
        while i < len(seps):
            j = i
            while j + 1 < len(seps) and seps[j + 1] == seps[i]:
                j += 1
            digits = sum(e - s for s, e in groups[i:j + 2])
            if digits >= _CARD_MIN_DIGITS:
                spans.append((base + groups[i][0], base + groups[j + 1][1]))
            i = j + 1
    return spans


def sub_loose_card(text, repl):
    """loose_card_spans 구간을 repl(구간 문자열) 결과로 바꾼다."""
    out, pos = [], 0
    for s, e in loose_card_spans(text):
        out.append(text[pos:s])
        out.append(repl(text[s:e]))
        pos = e
    out.append(text[pos:])
    return "".join(out)
SECRET_RE = re.compile(r"(?i)(cvc2?|cvv2?|보안\s*코드|비밀\s*번호|비번|pin)\s*(?:번호|코드|number)?\s*(?:[:=]|은|는|이|가|-)?\s*\d{2,6}")
# 설계 3-3: 금지 키(소문자 비교). password 는 재인증 경로(API 계층이 직접 읽음)에서만 허용된다.
FORBIDDEN_KEYS = {"card_number", "number", "full_number", "pan", "cvc", "cvv", "cvc2", "pin",
                  "card_password", "password"}


class CardStoreCorrupt(Exception):
    """data/cards.json 이 있는데 읽을 수 없거나 형식이 이상하다. 절대 덮어쓰지 않는다."""


class CardError(Exception):
    """API 가 그대로 응답으로 바꿀 수 있는 업무 오류. http 는 HTTP 상태 코드. extra 는 응답에 그대로 붙는다."""

    def __init__(self, reason, http, field=None, detail=None, **extra):
        super().__init__(reason)
        self.reason = reason
        self.http = http
        self.field = field
        self.detail = detail
        self.extra = extra

    def to_dict(self):
        out = {"status": "failed", "reason": self.reason}
        if self.field is not None:
            out["field"] = self.field
        if self.detail is not None:
            out["detail"] = self.detail
        out.update(self.extra)
        return out


def _bad(field, detail):
    raise CardError("invalid_field", 400, field, detail)


# ---------------------------------------------------------------------------
# 시각 / ID
# ---------------------------------------------------------------------------

def new_id():
    return uuid.uuid4().hex[:12]


def now_str(now):
    return now.strftime(TS_FORMAT)


def _now(now):
    return now if now is not None else now_kst()


def _parse_ts(value):
    try:
        return datetime.strptime(value, TS_FORMAT)
    except (TypeError, ValueError):
        return None


def purge_at_str(deleted_at):
    ts = _parse_ts(deleted_at)
    return (ts + timedelta(days=TRASH_DAYS)).strftime(TS_FORMAT) if ts else None


def _is_expired(item, now):
    """휴지통에 들어간 지 TRASH_DAYS 이상 지났는지. deleted_at 이 없거나 해석 불가면 False(지우지 않음)."""
    ts = _parse_ts(item.get("deleted_at"))
    return bool(ts and now >= ts + timedelta(days=TRASH_DAYS))


def _draft_expired(draft, now):
    """초안 배치가 DRAFT_TTL_DAYS 를 넘겼는지. created_at 을 해석할 수 없으면 False(지우지 않음)."""
    ts = _parse_ts(draft.get("created_at"))
    return bool(ts and now >= ts + timedelta(days=DRAFT_TTL_DAYS))


def draft_expires_at(draft):
    ts = _parse_ts(draft.get("created_at"))
    return (ts + timedelta(days=DRAFT_TTL_DAYS)).strftime(TS_FORMAT) if ts else None


# ---------------------------------------------------------------------------
# 문서 청크 파일(core.card_docs) — 순환 import 를 피하려고 함수 안에서 가져온다
# ---------------------------------------------------------------------------

def _docs():
    from core import card_docs
    return card_docs


def _delete_doc_files(doc_ids):
    """영구삭제된 문서의 청크 파일 삭제. 실패는 로그만 남기고 넘어간다(고아 정리가 다음 회차에 처리)."""
    if not doc_ids:
        return
    docs = _docs()
    for doc_id in doc_ids:
        try:
            docs.delete_chunks(doc_id)
        except OSError as e:
            logger.warning(f"[Card] 문서 파일 삭제 실패: {type(e).__name__}")


# ---------------------------------------------------------------------------
# 로드 / 저장 (설계 2-8)
# ---------------------------------------------------------------------------

_ARRAYS = ("cards", "benefits", "drafts", "documents")


def _empty():
    return {"version": 1, "cards": [], "benefits": [], "drafts": [], "documents": []}


def _load():
    """호출자는 _LOCK 을 잡는다. 파일이 없으면 빈 데이터, 있는데 이상하면 CardStoreCorrupt.
    배열 키가 없으면 [] 로 채운다(앞으로 추가되는 배열도 같은 규칙). 배열이 리스트가 아니면 손상."""
    if not os.path.exists(CARDS_FILE):
        return _empty()
    try:
        with open(CARDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        logger.error("[Card] data/cards.json 손상 — cards.bak.json 확인")
        raise CardStoreCorrupt("unreadable")
    ok = isinstance(data, dict) and all(isinstance(data.get(k, []), list) for k in _ARRAYS)
    if ok:
        ok = all(isinstance(x, dict) and isinstance(x.get("id"), str) for k in _ARRAYS for x in data.get(k, []))
    if not ok:
        logger.error("[Card] data/cards.json 손상 — cards.bak.json 확인")
        raise CardStoreCorrupt("bad_shape")
    data.setdefault("version", 1)
    for k in _ARRAYS:
        data.setdefault(k, [])
    return data


def _save(data):
    """호출자는 반드시 _LOCK 을 잡은 상태. 직전 내용을 .bak 으로 1세대 백업한 뒤 임시 파일 -> os.replace."""
    os.makedirs(os.path.dirname(CARDS_FILE) or ".", exist_ok=True)
    if os.path.exists(CARDS_FILE):
        shutil.copyfile(CARDS_FILE, BAK_FILE + ".tmp")
        os.replace(BAK_FILE + ".tmp", BAK_FILE)
    tmp = CARDS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CARDS_FILE)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _save_or_500(data):
    try:
        _save(data)
    except (OSError, ValueError, TypeError) as e:
        logger.error(f"[Card] 저장 실패: {type(e).__name__}")
        raise CardError("save_failed", 500)


def _mutate(now, fn):
    """락 안에서 읽기 -> 휴지통·초안 정리 -> fn(data) -> 저장. fn 이 CardError 를 내면 저장하지 않는다(정리도 취소).
    영구삭제된 문서의 청크 파일은 메타를 저장한 **뒤에** 지운다(설계 2-6)."""
    with _LOCK:
        data = _load()
        removed = _purge(data, now)["doc_ids"]
        result = fn(data)
        _save_or_500(data)
        _delete_doc_files(removed)
        return result


def _purge(data, now):
    """기한이 지난 휴지통 항목·초안을 제거(메모리상). 카드가 영구삭제되면 그 혜택·초안·문서 전부 함께 삭제.
    {"cards", "benefits", "documents", "drafts", "doc_ids"(청크 파일을 지울 문서 id 목록)} 반환."""
    before = {k: len(data[k]) for k in _ARRAYS}
    gone_cards = {c["id"] for c in data["cards"] if _is_expired(c, now)}
    if gone_cards:
        data["cards"] = [c for c in data["cards"] if c["id"] not in gone_cards]
    live = {c["id"] for c in data["cards"]}
    data["benefits"] = [b for b in data["benefits"] if b.get("card_id") in live and not _is_expired(b, now)]
    doc_ids = []
    kept_docs = []
    for d in data["documents"]:
        if d.get("card_id") in live and not _is_expired(d, now):
            kept_docs.append(d)
        else:
            doc_ids.append(d["id"])
    data["documents"] = kept_docs
    data["drafts"] = [x for x in data["drafts"] if x.get("card_id") in live and not _draft_expired(x, now)]
    out = {k: before[k] - len(data[k]) for k in _ARRAYS}
    out["doc_ids"] = doc_ids
    if any(out[k] for k in _ARRAYS):
        logger.info(f"[Card] 영구삭제: 카드 {out['cards']}, 혜택 {out['benefits']}, 문서 {out['documents']}, 초안 {out['drafts']}")
    return out


def purge_expired(now=None):
    """알림 루프가 매 회차 부른다(설계 12-2). 지울 게 있을 때만 저장한다.
    (카드 수, 혜택 수, 문서 수, 초안 수) 반환. 메타가 없는 고아 청크 파일(수정 후 24시간 경과)도 함께 정리한다."""
    now = _now(now)
    with _LOCK:
        data = _load()
        res = _purge(data, now)
        if any(res[k] for k in _ARRAYS):
            _save_or_500(data)
            _delete_doc_files(res["doc_ids"])
        known = {d["id"] for d in data["documents"]}
    try:
        _docs().sweep_orphans(known, now)   # 락 밖: 파일 목록만 보고 지운다(메타에 없는 오래된 파일만)
    except OSError as e:
        logger.warning(f"[Card] 고아 파일 정리 실패: {type(e).__name__}")
    return res["cards"], res["benefits"], res["documents"], res["drafts"]


# ---------------------------------------------------------------------------
# 입력 검증 (설계 3-1 ~ 3-3). 첫 번째로 걸린 필드 하나만 CardError(invalid_field) 로 알린다.
# ---------------------------------------------------------------------------

def check_sensitive(text, field="text"):
    """3-2: 13~19자리 숫자열 → card_number_like, CVC/비밀번호 패턴 → secret_like. 사용자 입력에는 룬 검사 없이
    '의심되면 거부'(고쳐 쓰면 그만이지만 통과된 번호는 백업 없는 파일에 남는다)."""
    if has_card_number(text):
        _bad(field, "card_number_like")
    if has_secret(text):
        _bad(field, "secret_like")


def _scan_variants(text):
    """검사 대상: 원문 + (제로폭 문자가 있으면) 그것을 지운 사본. 저장하는 값은 바꾸지 않는다."""
    stripped = _ZERO_WIDTH_RE.sub("", text)
    return (text,) if stripped == text else (text, stripped)


def has_card_number(text):
    """기존 정규식(CARD_NUMBER_RE), 같은 구분 문자(최대 3자)로 이어진 13자리 이상 숫자(loose_card_spans),
    또는 쉼표로 이어진 4자리×4묶음. 제로폭 문자를 끼운 우회도 본다."""
    return any(CARD_NUMBER_RE.search(v) or loose_card_spans(v) or _COMMA_CARD_RE.search(v)
               for v in _scan_variants(text))


def has_secret(text):
    return any(SECRET_RE.search(v) for v in _scan_variants(text))


def is_sensitive(text):
    return has_card_number(text) or has_secret(text)


def reject_forbidden_keys(obj, allow=()):
    """3-3: 금지 키는 조용히 무시하지 않고 400. 값은 읽지도 로그에 남기지도 않는다."""
    if not isinstance(obj, dict):
        return
    for k in obj:
        if isinstance(k, str) and k.lower() in FORBIDDEN_KEYS and k.lower() not in allow:
            raise CardError("forbidden_field", 400, field=k[:40])


def _int_field(payload, key, lo, hi, field=None, lenient=False):
    """JSON 정수만(bool·문자열·소수 거부). null 이면 None. lenient(모델 출력)면 이상한 값은 None 으로 만든다."""
    v = payload[key]
    if v is None:
        return None
    if type(v) is not int or v < lo or v > hi:
        if lenient:
            return None
        _bad(field or key, "type" if type(v) is not int else "range")
    return v


def _str_field(payload, key, max_len, required=False, multiline=False, field=None, lenient=False):
    """lenient(모델 출력): 제어문자는 공백으로 바꾸고 길이는 거부 대신 자른다. 번호·비밀 패턴 검사는 똑같이 한다."""
    name = field or key
    v = payload[key]
    if v is None and lenient:
        v = ""
    if not isinstance(v, str):
        _bad(name, "type")
    if multiline:
        v = v.replace("\r\n", "\n")
    v = v.replace("\t", " ")
    ctrl = _CTRL_NO_NL_RE if multiline else _CTRL_RE
    if lenient:
        v = ctrl.sub(" ", v)
    elif ctrl.search(v):
        _bad(name, "invalid_chars")
    v = v.strip()
    if required and not v:
        _bad(name, "required")
    check_sensitive(v, name)
    if len(v) > max_len:
        if lenient:
            return v[:max_len].rstrip()
        _bad(name, "too_long")
    return v


def category_info(cat_id):
    for c in BENEFIT_CATEGORIES:
        if c["id"] == cat_id:
            return c
    return None


def _category_field(payload, existing, lenient=False):
    """알 수 없는/hidden 카테고리는 새로 못 쓰지만, 저장돼 있던 값과 같으면 허용. lenient(모델 출력)면 etc 로 바꾼다."""
    v = payload["category"]
    if not isinstance(v, str):
        if lenient:
            return "etc"
        _bad("category", "type")
    info = category_info(v)
    same_as_stored = existing is not None and existing.get("category") == v
    if info is None or info["hidden"]:
        if same_as_stored:
            return v
        if lenient:
            return "etc"
        _bad("category", "unknown_category")
    return v


def validate_url(url, field="url"):
    """3-1·7-4: https:// 로 시작, 2,000자 이하, 공백·제어문자 없음, netloc 있음. 아니면 invalid_url."""
    if not isinstance(url, str):
        _bad(field, "type")
    if not url.startswith("https://") or len(url) > 2000 or _URL_BAD_RE.search(url):
        _bad(field, "invalid_url")
    try:
        parts = urlsplit(url)
    except ValueError:
        _bad(field, "invalid_url")
    if parts.scheme != "https" or not parts.netloc:
        _bad(field, "invalid_url")
    check_sensitive(url, field)
    return url


def _sources_field(payload, key="sources", field=None):
    name = field or key
    v = payload[key]
    if not isinstance(v, list):
        _bad(name, "type")
    if len(v) > MAX_SOURCES:
        _bad(name, "too_many")
    out = []
    for i, s in enumerate(v):
        if not isinstance(s, dict):
            _bad(f"{name}[{i}]", "type")
        if "url" not in s:
            _bad(f"{name}[{i}].url", "required")
        url = validate_url(s["url"], f"{name}[{i}].url")
        title = _str_field(s, "title", 100, field=f"{name}[{i}].title") if "title" in s else ""
        if not title:
            title = urlsplit(url).netloc[:100]
        out.append({"title": title, "url": url})
    return out


def _pages_field(payload, key="source_pages", field=None, lenient=False, max_page=None):
    name = field or key
    v = payload[key]
    if not isinstance(v, list):
        if lenient:
            return []
        _bad(name, "type")
    out = []
    for p in v:
        if type(p) is not int or p < 1 or (max_page is not None and p > max_page):
            if lenient:
                continue
            _bad(name, "range" if type(p) is int else "type")
        if p not in out:
            out.append(p)
    if len(out) > MAX_SOURCE_PAGES:
        if lenient:
            return out[:MAX_SOURCE_PAGES]
        _bad(name, "too_many")
    return out


def _expiry_ym_value(v, now):
    if v is None:
        return None
    if not isinstance(v, str):
        _bad("expiry_ym", "type")
    m = _YM_RE.match(v)
    if not m:
        _bad("expiry_ym", "invalid_date")
    year = int(m.group(1))
    if year < 2000 or year > now.year + 20:
        _bad("expiry_ym", "range")
    return v


def _fee_status_field(payload):
    v = payload["annual_fee_status"]
    if not isinstance(v, str):
        _bad("annual_fee_status", "type")
    if v not in ANNUAL_FEE_STATUSES:
        _bad("annual_fee_status", "unknown_status")
    return v


def validate_card(payload, now, partial):
    """카드 입력 검증. partial=False(추가)면 모든 필드를 채운 dict, True(수정)면 보낸 키만."""
    now = _now(now)
    out = {}
    if "issuer" in payload:
        out["issuer"] = _str_field(payload, "issuer", 30, required=True)
    elif not partial:
        _bad("issuer", "required")
    if "name" in payload:
        out["name"] = _str_field(payload, "name", 50, required=True)
    elif not partial:
        _bad("name", "required")
    if "last4" in payload:
        v = payload["last4"]
        if not isinstance(v, str):
            _bad("last4", "type")
        if v != "" and not _LAST4_RE.match(v):
            _bad("last4", "invalid_last4")
        out["last4"] = v
    elif not partial:
        out["last4"] = ""
    if "expiry_ym" in payload:
        out["expiry_ym"] = _expiry_ym_value(payload["expiry_ym"], now)
    elif not partial:
        out["expiry_ym"] = None
    if "payment_day" in payload:
        out["payment_day"] = _int_field(payload, "payment_day", 1, 31)
    elif not partial:
        out["payment_day"] = None
    if "memo" in payload:
        out["memo"] = _str_field(payload, "memo", 300, multiline=True)
    elif not partial:
        out["memo"] = ""
    if "annual_fee_status" in payload:
        out["annual_fee_status"] = _fee_status_field(payload)
    elif not partial:
        out["annual_fee_status"] = "unknown"
    if "annual_fee_krw" in payload:
        out["annual_fee_krw"] = _int_field(payload, "annual_fee_krw", 0, MAX_ANNUAL_FEE)
    elif not partial:
        out["annual_fee_krw"] = None
    if "annual_fee_note" in payload:
        out["annual_fee_note"] = _str_field(payload, "annual_fee_note", MAX_ANNUAL_FEE_NOTE)
    elif not partial:
        out["annual_fee_note"] = ""
    if "min_prev_month_spend_krw" in payload:
        out["min_prev_month_spend_krw"] = _int_field(payload, "min_prev_month_spend_krw", 0, MAX_MIN_PREV_SPEND)
    elif not partial:
        out["min_prev_month_spend_krw"] = None
    return out


def _drop_fee_amount_unless_yes(card):
    """연회비가 '있음'이 아니면 금액을 비운다. 부분 수정은 상태와 금액이 따로 올 수 있어 합친 결과에 적용한다."""
    if card.get("annual_fee_status", "unknown") != "yes":
        card["annual_fee_krw"] = None


def validate_benefit(payload, now, partial, existing=None, lenient=False):
    """혜택 입력 검증(설계 2-3). 사용자가 고친 값(확정)·직접 추가·모델 출력(lenient=True)이 **같은 함수**를 쓴다.
    서버 관리 필드(id, card_id, source_type, ...)는 payload 에 있어도 무시한다. 확정 전용 키(sources, source_pages)는 포함."""
    out = {}
    if "category" in payload:
        out["category"] = _category_field(payload, existing, lenient)
    elif not partial:
        _bad("category", "required")
    if "merchant" in payload:
        out["merchant"] = _str_field(payload, "merchant", 60, lenient=lenient)
    elif not partial:
        out["merchant"] = ""
    if "benefit_type" in payload:
        v = payload["benefit_type"]
        if not isinstance(v, str) or v not in BENEFIT_TYPES:
            _bad("benefit_type", "type" if not isinstance(v, str) else "unknown_type")
        out["benefit_type"] = v
    elif not partial:
        _bad("benefit_type", "required")
    if "rate_text" in payload:
        out["rate_text"] = _str_field(payload, "rate_text", 40, lenient=lenient)
    elif not partial:
        out["rate_text"] = ""
    if "monthly_cap_text" in payload:
        out["monthly_cap_text"] = _str_field(payload, "monthly_cap_text", 60, lenient=lenient)
    elif not partial:
        out["monthly_cap_text"] = ""
    if "min_prev_month_spend_krw" in payload:
        out["min_prev_month_spend_krw"] = _int_field(payload, "min_prev_month_spend_krw", 0, MAX_MIN_PREV_SPEND,
                                                     lenient=lenient)
    elif not partial:
        out["min_prev_month_spend_krw"] = None
    if "conditions" in payload:
        out["conditions"] = _str_field(payload, "conditions", 300, multiline=True, lenient=lenient)
    elif not partial:
        out["conditions"] = ""
    if "memo" in payload:
        out["memo"] = _str_field(payload, "memo", 300, multiline=True, lenient=lenient)
    elif not partial:
        out["memo"] = ""
    if "sources" in payload:
        out["sources"] = _sources_field(payload)
    if "source_pages" in payload:
        out["source_pages"] = _pages_field(payload, lenient=lenient)
    return out


# ---------------------------------------------------------------------------
# 만료 계산 (설계 3-4)
# ---------------------------------------------------------------------------

def expiry_info(expiry_ym, today):
    """(expires_on ISO | None, remaining_days | None, status | None). 만료일 = 표기된 달의 말일."""
    m = _YM_RE.match(expiry_ym) if isinstance(expiry_ym, str) else None
    if not m:
        return None, None, None
    year, month = int(m.group(1)), int(m.group(2))
    expires_on = date(year, month, calendar.monthrange(year, month)[1])
    remaining = (expires_on - today).days
    if remaining < 0:
        status = "expired"
    elif remaining <= EXPIRY_LEVELS_DAYS[2]:
        status = "d7"
    elif remaining <= EXPIRY_LEVELS_DAYS[1]:
        status = "d30"
    elif remaining <= EXPIRY_LEVELS_DAYS[0]:
        status = "d60"
    else:
        status = "ok"
    return expires_on.isoformat(), remaining, status


_STATUS_ORDER = {"expired": 0, "d7": 1, "d30": 2, "d60": 3, "ok": 4, None: 5}


# ---------------------------------------------------------------------------
# 응답용 객체
# ---------------------------------------------------------------------------

def _public_card(card, today):
    expires_on, remaining, status = expiry_info(card.get("expiry_ym"), today)
    return {
        "id": card["id"],
        "issuer": card.get("issuer", ""),
        "name": card.get("name", ""),
        "last4": card.get("last4", ""),
        "expiry_ym": card.get("expiry_ym"),
        "expires_on": expires_on,
        "remaining_days": remaining,
        "expiry_status": status,
        "payment_day": card.get("payment_day"),
        "memo": card.get("memo", ""),
        "annual_fee_status": card.get("annual_fee_status", "unknown"),
        "annual_fee_krw": card.get("annual_fee_krw"),
        "annual_fee_note": card.get("annual_fee_note", ""),
        "min_prev_month_spend_krw": card.get("min_prev_month_spend_krw"),
        "created_at": card.get("created_at"),
        "updated_at": card.get("updated_at"),
    }


def _benefit_stale(benefit, now):
    ts = _parse_ts(benefit.get("confirmed_at"))
    return bool(ts and now - ts > timedelta(days=BENEFIT_STALE_DAYS))


def _public_benefit(b, now):
    return {
        "id": b["id"],
        "card_id": b.get("card_id"),
        "category": b.get("category"),
        "merchant": b.get("merchant", ""),
        "benefit_type": b.get("benefit_type"),
        "rate_text": b.get("rate_text", ""),
        "monthly_cap_text": b.get("monthly_cap_text", ""),
        "min_prev_month_spend_krw": b.get("min_prev_month_spend_krw"),
        "conditions": b.get("conditions", ""),
        "memo": b.get("memo", ""),
        "sources": [dict(s) for s in b.get("sources", []) if isinstance(s, dict)],
        "source_type": b.get("source_type"),
        "source_doc_id": b.get("source_doc_id"),
        "source_pages": list(b.get("source_pages", [])),
        "searched_at": b.get("searched_at"),
        "confirmed_at": b.get("confirmed_at"),
        "created_at": b.get("created_at"),
        "updated_at": b.get("updated_at"),
        "stale": _benefit_stale(b, now),
    }


def _public_doc(d):
    return {
        "id": d["id"],
        "card_id": d.get("card_id"),
        "display_name": d.get("display_name", ""),
        "file_type": d.get("file_type"),
        "size_bytes": d.get("size_bytes"),
        "sha256": d.get("sha256"),
        "page_count": d.get("page_count"),
        "char_count": d.get("char_count"),
        "chunk_count": d.get("chunk_count"),
        "masked_count": d.get("masked_count"),
        "created_at": d.get("created_at"),
        "updated_at": d.get("updated_at"),
        "text_missing": not _docs().chunks_exist(d["id"]),
    }


def _public_draft_summary(x):
    return {
        "id": x["id"],
        "kind": x.get("kind"),
        "state": x.get("state"),
        "item_count": len(x.get("items", [])),
        "dropped_items": x.get("dropped_items", 0),
        "created_at": x.get("created_at"),
        "expires_at": draft_expires_at(x),
        "card_info": x.get("card_info"),
    }


def _find(items, item_id):
    if not isinstance(item_id, str) or not ID_RE.fullmatch(item_id):
        return None
    for it in items:
        if it.get("id") == item_id:
            return it
    return None


def _card_or_404(data, card_id):
    card = _find(data["cards"], card_id)
    if card is None:
        raise CardError("not_found", 404)
    return card


def _active_card_or_error(data, card_id):
    """404(없음) / 409 card_deleted(휴지통). 혜택 추가·업로드·AI 검색·질문 범위가 쓴다(설계 3-5)."""
    card = _card_or_404(data, card_id)
    if card.get("deleted_at"):
        raise CardError("card_deleted", 409)
    return card


def _benefit_or_404(data, benefit_id):
    b = _find(data["benefits"], benefit_id)
    if b is None:
        raise CardError("not_found", 404)
    return b


def _category_order(b):
    ids = [c["id"] for c in BENEFIT_CATEGORIES]
    cat = b.get("category")
    return (ids.index(cat) if cat in ids else len(ids), b.get("merchant") or "", b.get("created_at") or "")


# ---------------------------------------------------------------------------
# 조회 (파일을 쓰지 않는다. 기한 지난 휴지통 항목·초안은 응답에서 뺀다)
# ---------------------------------------------------------------------------

def list_for_api(now=None):
    now = _now(now)
    today = now.date()
    with _LOCK:
        data = _load()
    cards_out, trash_cards = [], []
    active_ids, name_of = set(), {c["id"]: c.get("name", "") for c in data["cards"]}
    live_benefits = [b for b in data["benefits"] if not b.get("deleted_at")]
    live_docs = [d for d in data["documents"] if not d.get("deleted_at")]
    for card in sorted(data["cards"], key=lambda c: c.get("created_at") or ""):
        if card.get("deleted_at"):
            if _is_expired(card, now):
                continue
            item = _public_card(card, today)
            item["deleted_at"] = card["deleted_at"]
            item["purge_at"] = purge_at_str(card["deleted_at"])
            item["benefit_count"] = sum(1 for b in live_benefits if b.get("card_id") == card["id"])
            item["document_count"] = sum(1 for d in live_docs if d.get("card_id") == card["id"])
            trash_cards.append(item)
            continue
        active_ids.add(card["id"])
        pub = _public_card(card, today)
        mine = sorted((b for b in live_benefits if b.get("card_id") == card["id"]), key=_category_order)
        pub["benefits"] = [_public_benefit(b, now) for b in mine]
        drafts = [x for x in data["drafts"] if x.get("card_id") == card["id"] and not _draft_expired(x, now)]
        drafts.sort(key=lambda x: x.get("created_at") or "")
        pub["drafts"] = [_public_draft_summary(x) for x in drafts]
        docs = [d for d in live_docs if d.get("card_id") == card["id"]]
        docs.sort(key=lambda d: d.get("created_at") or "")
        pub["documents"] = [_public_doc(d) for d in docs]
        cards_out.append(pub)
    cards_out.sort(key=lambda c: (_STATUS_ORDER.get(c["expiry_status"], 5), c.get("created_at") or ""))
    trash_cards.sort(key=lambda c: c["deleted_at"], reverse=True)

    trash_benefits = []
    for b in data["benefits"]:
        if not b.get("deleted_at") or b.get("card_id") not in active_ids or _is_expired(b, now):
            continue
        item = _public_benefit(b, now)
        item["card_name"] = name_of.get(b.get("card_id"), "")
        item["deleted_at"] = b["deleted_at"]
        item["purge_at"] = purge_at_str(b["deleted_at"])
        trash_benefits.append(item)
    trash_benefits.sort(key=lambda b: b["deleted_at"], reverse=True)
    trash_docs = []
    for d in data["documents"]:
        if not d.get("deleted_at") or d.get("card_id") not in active_ids or _is_expired(d, now):
            continue
        item = _public_doc(d)
        item["card_name"] = name_of.get(d.get("card_id"), "")
        item["deleted_at"] = d["deleted_at"]
        item["purge_at"] = purge_at_str(d["deleted_at"])
        trash_docs.append(item)
    trash_docs.sort(key=lambda d: d["deleted_at"], reverse=True)

    return {
        "today": today.isoformat(),
        "categories": [dict(c) for c in BENEFIT_CATEGORIES],
        "benefit_types": list(BENEFIT_TYPES),
        "issuer_suggestions": list(ISSUER_SUGGESTIONS),
        "settings": {"trash_days": TRASH_DAYS, "draft_ttl_days": DRAFT_TTL_DAYS,
                     "benefit_stale_days": BENEFIT_STALE_DAYS, "expiry_levels_days": list(EXPIRY_LEVELS_DAYS),
                     **_docs_settings()},
        "cards": cards_out,
        "trash": {"cards": trash_cards, "benefits": trash_benefits, "documents": trash_docs},
    }


def _docs_settings():
    """settings 에 합칠 업로드·AI 상태: 업로드 상한, Gemini 키 설정 여부, 오늘 남은 AI 호출 수, 혜택 찾기 검색 모델명."""
    from core import card_ai
    return {"max_upload_bytes": _docs().MAX_UPLOAD_BYTES, "ai_configured": card_ai.is_configured(),
            "ai_remaining_today": card_ai.remaining_today(), "search_model": card_ai.search_model()}


def collect_expiry_items(today):
    """휴지통이 아닌 카드 중 만료 알림 대상(d60/d30/d7/expired). CardStoreCorrupt 가능(설계 12-2)."""
    with _LOCK:
        data = _load()
    out = []
    for card in data["cards"]:
        if card.get("deleted_at"):
            continue
        _exp_on, remaining, status = expiry_info(card.get("expiry_ym"), today)
        if status not in ("d60", "d30", "d7", "expired"):
            continue
        out.append({"key": f"card:{card['id']}|{card['expiry_ym']}", "card_id": card["id"],
                    "issuer": card.get("issuer", ""), "name": card.get("name", ""),
                    "expiry_ym": card["expiry_ym"], "remaining_days": remaining, "status": status})
    return out


# ---------------------------------------------------------------------------
# 카드 CRUD / 휴지통
# ---------------------------------------------------------------------------

def add_card(payload, now=None):
    now = _now(now)
    reject_forbidden_keys(payload)
    cleaned = validate_card(payload, now, partial=False)

    def op(data):
        if len(data["cards"]) >= MAX_CARDS:
            raise CardError("too_many", 409)
        ts = now_str(now)
        card = {"id": new_id(), **cleaned, "created_at": ts, "updated_at": ts, "deleted_at": None}
        _drop_fee_amount_unless_yes(card)
        data["cards"].append(card)
        return _public_card(card, now.date())
    return _mutate(now, op)


def update_card(card_id, payload, now=None):
    now = _now(now)
    reject_forbidden_keys(payload)
    cleaned = validate_card(payload, now, partial=True)

    def op(data):
        card = _card_or_404(data, card_id)
        if card.get("deleted_at"):
            raise CardError("deleted", 409)
        if cleaned:
            card.update(cleaned)
            _drop_fee_amount_unless_yes(card)
            card["updated_at"] = now_str(now)
        return _public_card(card, now.date())
    return _mutate(now, op)


def delete_card(card_id, now=None):
    """카드를 휴지통으로. 하위 혜택·문서의 deleted_at 은 건드리지 않는다(설계 3-5). 비밀번호 확인은 API 계층 몫."""
    now = _now(now)

    def op(data):
        card = _card_or_404(data, card_id)
        if card.get("deleted_at"):
            raise CardError("already_deleted", 409)
        card["deleted_at"] = now_str(now)
        return {"card_id": card["id"], "deleted_at": card["deleted_at"], "purge_at": purge_at_str(card["deleted_at"])}
    return _mutate(now, op)


def restore_card(card_id, now=None):
    now = _now(now)

    def op(data):
        card = _card_or_404(data, card_id)
        if not card.get("deleted_at"):
            raise CardError("not_deleted", 409)
        card["deleted_at"] = None
        card["updated_at"] = now_str(now)
        return _public_card(card, now.date())
    return _mutate(now, op)


# ---------------------------------------------------------------------------
# 확정 혜택 CRUD / 휴지통
# ---------------------------------------------------------------------------

def _check_benefit_room(data, card_id, adding):
    if sum(1 for b in data["benefits"] if b.get("card_id") == card_id) + adding > MAX_BENEFITS_PER_CARD \
            or len(data["benefits"]) + adding > MAX_BENEFITS:
        raise CardError("too_many", 409)


def add_benefit(card_id, payload, now=None):
    """직접 입력(source_type: manual)."""
    now = _now(now)
    reject_forbidden_keys(payload)
    cleaned = validate_benefit(payload, now, partial=False)

    def op(data):
        _active_card_or_error(data, card_id)
        _check_benefit_room(data, card_id, 1)
        ts = now_str(now)
        b = {"id": new_id(), "card_id": card_id, **cleaned}
        b.setdefault("sources", [])
        b.setdefault("source_pages", [])
        b.update({"source_type": "manual", "source_doc_id": None, "searched_at": None, "confirmed_at": ts,
                  "created_at": ts, "updated_at": ts, "deleted_at": None})
        data["benefits"].append(b)
        return _public_benefit(b, now)
    return _mutate(now, op)


def update_benefit(benefit_id, payload, now=None):
    """수정할 때마다 confirmed_at(확인 시각)도 갱신한다(설계 2-3)."""
    now = _now(now)
    reject_forbidden_keys(payload)

    def op(data):
        b = _benefit_or_404(data, benefit_id)
        if b.get("deleted_at"):
            raise CardError("deleted", 409)
        _active_card_or_error(data, b.get("card_id"))
        cleaned = validate_benefit(payload, now, partial=True, existing=b)
        if cleaned:
            b.update(cleaned)
            b["confirmed_at"] = b["updated_at"] = now_str(now)
        return _public_benefit(b, now)
    return _mutate(now, op)


def delete_benefit(benefit_id, now=None):
    now = _now(now)

    def op(data):
        b = _benefit_or_404(data, benefit_id)
        if b.get("deleted_at"):
            raise CardError("already_deleted", 409)
        _active_card_or_error(data, b.get("card_id"))
        b["deleted_at"] = now_str(now)
        b["updated_at"] = b["deleted_at"]
        return {"benefit_id": b["id"], "deleted_at": b["deleted_at"], "purge_at": purge_at_str(b["deleted_at"])}
    return _mutate(now, op)


def restore_benefit(benefit_id, now=None):
    now = _now(now)

    def op(data):
        b = _benefit_or_404(data, benefit_id)
        if not b.get("deleted_at"):
            raise CardError("not_deleted", 409)
        _active_card_or_error(data, b.get("card_id"))   # 휴지통 카드의 혜택 개별 복원 → 409 card_deleted
        b["deleted_at"] = None
        b["updated_at"] = now_str(now)
        return _public_benefit(b, now)
    return _mutate(now, op)


# ---------------------------------------------------------------------------
# 문서 메타 / 휴지통 (설계 2-5, 3-5). 추출·청크 파일은 core.card_docs 가 만든다.
# ---------------------------------------------------------------------------

def _doc_or_404(data, doc_id):
    d = _find(data["documents"], doc_id)
    if d is None:
        raise CardError("not_found", 404)
    return d


def _check_document_room(data, card_id, sha256):
    """카드당 10개(휴지통 포함)·전체 50개, 같은 카드에 같은 해시가 활성으로 있으면 409 duplicate_document."""
    mine = [d for d in data["documents"] if d.get("card_id") == card_id]
    for d in mine:
        if not d.get("deleted_at") and d.get("sha256") == sha256:
            raise CardError("duplicate_document", 409, doc_id=d["id"])
    if len(mine) + 1 > MAX_DOCS_PER_CARD or len(data["documents"]) + 1 > MAX_DOCS:
        raise CardError("too_many", 409)


def precheck_document(card_id, sha256):
    """업로드 추출 전에 카드 활성·상한·중복을 거절한다(추출은 비싸다). 저장은 하지 않는다."""
    with _LOCK:
        data = _load()
        _active_card_or_error(data, card_id)
        _check_document_room(data, card_id, sha256)


def add_document(card_id, meta, now=None):
    """card_docs.process_upload 가 청크 파일을 쓴 뒤 부른다. 락 안에서 다시 검사하므로 동시 업로드에도 안전하다."""
    now = _now(now)

    def op(data):
        _active_card_or_error(data, card_id)
        _check_document_room(data, card_id, meta["sha256"])
        ts = now_str(now)
        doc = {"id": meta["id"], "card_id": card_id, "display_name": meta["display_name"],
               "file_type": meta["file_type"], "size_bytes": meta["size_bytes"], "sha256": meta["sha256"],
               "page_count": meta["page_count"], "char_count": meta["char_count"],
               "chunk_count": meta["chunk_count"], "masked_count": meta["masked_count"],
               "created_at": ts, "updated_at": ts, "deleted_at": None}
        data["documents"].append(doc)
        return _public_doc(doc)
    return _mutate(now, op)


def delete_document(doc_id, now=None):
    now = _now(now)

    def op(data):
        d = _doc_or_404(data, doc_id)
        if d.get("deleted_at"):
            raise CardError("already_deleted", 409)
        _active_card_or_error(data, d.get("card_id"))
        d["deleted_at"] = now_str(now)
        d["updated_at"] = d["deleted_at"]
        return {"document_id": d["id"], "deleted_at": d["deleted_at"], "purge_at": purge_at_str(d["deleted_at"])}
    return _mutate(now, op)


def restore_document(doc_id, now=None):
    now = _now(now)

    def op(data):
        d = _doc_or_404(data, doc_id)
        if not d.get("deleted_at"):
            raise CardError("not_deleted", 409)
        _active_card_or_error(data, d.get("card_id"))
        d["deleted_at"] = None
        d["updated_at"] = now_str(now)
        return _public_doc(d)
    return _mutate(now, op)


def get_document(doc_id, now=None):
    """추출 텍스트 보기(마스킹 후 청크). 휴지통 문서도 볼 수 있다(복원 전 확인용). 기한 지난 것·휴지통 카드의 문서는 404."""
    now = _now(now)
    with _LOCK:
        data = _load()
        d = _doc_or_404(data, doc_id)
        card = _find(data["cards"], d.get("card_id"))
        if card is None or card.get("deleted_at") or _is_expired(d, now):
            raise CardError("not_found", 404)
        pub = _public_doc(d)
    if d.get("deleted_at"):
        pub["deleted_at"] = d["deleted_at"]
        pub["purge_at"] = purge_at_str(d["deleted_at"])
    chunks = _docs().read_chunks(doc_id)       # 락 밖: 불변 파일이라 락이 필요 없다
    pub["text_missing"] = chunks is None
    return {"document": pub, "chunks": chunks or []}


# ---------------------------------------------------------------------------
# AI 초안 배치 (설계 2-4, 5-3, 5-5, 7-3, 7-4)
# 초안(drafts)은 확정 혜택(benefits)과 다른 배열이다. 확정·질문·목록 경로는 benefits 만 읽는다.
# ---------------------------------------------------------------------------

_DRAFT_ITEM_FIELDS = ("category", "merchant", "benefit_type", "rate_text", "monthly_cap_text",
                      "min_prev_month_spend_krw", "conditions")
MAX_DRAFT_SOURCE_REFS = 20


def _vocab():
    """모델에게 줄 구조화 스키마용 어휘(hidden 카테고리 제외). card_ai 는 card_manager 를 import 하지 않으므로 넘겨 준다."""
    return [c["id"] for c in BENEFIT_CATEGORIES if not c["hidden"]], list(BENEFIT_TYPES)


def _ai(fn):
    """card_ai 호출을 감싸 CardAIError 를 API 가 그대로 응답으로 바꿀 수 있는 CardError 로 바꾼다.
    AI 호출은 수십 초 걸리므로 이 함수는 **_LOCK 을 잡지 않은 상태에서만** 부른다(설계 0-7)."""
    from core import card_ai
    try:
        return fn(card_ai)
    except card_ai.CardAIError as e:
        raise CardError(e.reason, e.http, detail=e.detail, **e.extra)


def _draft_items_from_model(raw_items, valid_ns=None, page_count=None):
    """모델 출력 -> (초안 항목 목록, 버린 개수). 확정 혜택과 **같은 검증 함수**(lenient)를 거치고, 카드번호가 걸리거나
    형식이 이상한 항목은 버린다. source_refs 는 valid_ns(그라운딩 출처 번호)에 있는 값만, source_pages 는 문서 쪽수 범위만."""
    items, dropped = [], 0
    for idx, raw in enumerate(raw_items):
        if len(items) >= MAX_DRAFT_ITEMS:
            dropped += len(raw_items) - idx
            break
        if not isinstance(raw, dict):
            dropped += 1
            continue
        try:
            cleaned = validate_benefit({k: raw[k] for k in _DRAFT_ITEM_FIELDS if k in raw}, None, partial=False, lenient=True)
        except CardError:
            dropped += 1
            continue
        refs = []
        for n in (raw.get("source_refs") if isinstance(raw.get("source_refs"), list) else []):
            if type(n) is int and valid_ns and n in valid_ns and n not in refs and len(refs) < MAX_DRAFT_SOURCE_REFS:
                refs.append(n)
        pages = []
        if page_count is not None and isinstance(raw.get("source_pages"), list):
            pages = _pages_field({"source_pages": raw["source_pages"]}, lenient=True, max_page=page_count)
        items.append({"draft_item_id": str(len(items)), **{k: cleaned[k] for k in _DRAFT_ITEM_FIELDS},
                      "source_refs": refs, "source_pages": pages})
    return items, dropped


def _card_info_from_model(raw, sources=None, page_count=None):
    """모델의 card_info -> 초안에 저장할 연회비·기본 전월실적 제안(카드에는 쓰지 않는다 — 사용자가 확인 후 PUT).
    카드 입력과 같은 규칙을 lenient 로 적용: 잘못된 값만 버리고 나머지는 살린다. 전부 비면 None.
    출처는 sources(검색: source_refs 번호 -> {n,title,url}) 또는 page_count(문서: source_pages)로 해석한다."""
    if not isinstance(raw, dict):
        return None
    status = raw.get("annual_fee_status")
    if status not in ANNUAL_FEE_STATUSES:
        status = "unknown"
    fee = _int_field({"v": raw.get("annual_fee_krw")}, "v", 0, MAX_ANNUAL_FEE, lenient=True)
    if status != "yes":
        fee = None
    try:
        note = _str_field({"v": raw.get("annual_fee_note")}, "v", MAX_ANNUAL_FEE_NOTE, lenient=True)
    except CardError:      # 문자열이 아니거나 카드번호·비밀값이 들어 있으면 메모만 버린다
        note = ""
    spend = _int_field({"v": raw.get("min_prev_month_spend_krw")}, "v", 0, MAX_MIN_PREV_SPEND, lenient=True)
    if status == "unknown" and not note and spend is None:
        return None
    by_n = {s["n"]: s for s in (sources or [])}
    refs = raw.get("source_refs") if isinstance(raw.get("source_refs"), list) else []
    picked = []
    for n in refs:
        if type(n) is int and n in by_n and by_n[n] not in picked and len(picked) < MAX_SOURCES:
            picked.append(by_n[n])
    pages = []
    if page_count is not None:
        pages = _pages_field({"source_pages": raw.get("source_pages")}, lenient=True, max_page=page_count)
    return {"annual_fee_status": status, "annual_fee_krw": fee, "annual_fee_note": note,
            "min_prev_month_spend_krw": spend,
            "sources": [{"n": s["n"], "title": s["title"], "url": s["url"]} for s in picked],
            "source_pages": pages}


def _push_draft(data, batch):
    """카드당 미확정 배치는 최대 3개. 넘으면 가장 오래된 배치를 지운다."""
    data["drafts"].append(batch)
    mine = [x for x in data["drafts"] if x.get("card_id") == batch["card_id"]]
    mine.sort(key=lambda x: x.get("created_at") or "")
    for old in mine[:-MAX_DRAFTS_PER_CARD]:
        data["drafts"].remove(old)


def _active_draft_or_404(data, draft_id, now):
    """기한 지난 초안·휴지통 카드의 초안은 없는 것으로 본다(404)."""
    x = _find(data["drafts"], draft_id)
    if x is None or _draft_expired(x, now):
        raise CardError("not_found", 404)
    card = _find(data["cards"], x.get("card_id"))
    if card is None or card.get("deleted_at"):
        raise CardError("not_found", 404)
    return x


def _copy(obj):
    return json.loads(json.dumps(obj))


def get_draft(draft_id, now=None):
    now = _now(now)
    with _LOCK:
        data = _load()
        draft = _copy(_active_draft_or_404(data, draft_id, now))
    draft.setdefault("card_info", None)      # 이 필드가 생기기 전에 저장된 초안
    return draft


def search_benefits(card_id, now=None):
    """그라운딩 검색 -> 초안 배치(설계 5-5). 락 순서: 읽기 -> 해제 -> AI -> 다시 잡고 카드 활성 재확인 -> 저장."""
    now0 = now
    with _LOCK:                                   # 1) 짧게: 입력만 읽는다
        data = _load()
        card = _active_card_or_error(data, card_id)
        issuer, name = card["issuer"], card["name"]   # 외부로 나가는 카드 정보는 이 두 개뿐(설계 0-3)
    result = _ai(lambda ai: ai.grounded_search(issuer, name, _vocab()))   # 2) 락 없이 AI 호출
    now = _now(now0)
    valid_ns = {s["n"] for s in result["sources"]}
    items, dropped = _draft_items_from_model(result["items"], valid_ns) if result["structured"] else ([], 0)
    card_info = _card_info_from_model(result.get("card_info"), result["sources"]) if result["structured"] else None

    def op(data):                                 # 3) 카드가 그새 지워졌는지 확인 후 저장
        _active_card_or_error(data, card_id)
        batch = {
            "id": new_id(), "card_id": card_id, "kind": "web", "doc_id": None,
            "state": "structured" if result["structured"] else "raw",
            "raw_text": result["raw_text"], "sources": result["sources"],
            "search_queries": result["search_queries"], "entry_point_html": result["entry_point_html"],
            "items": items, "card_info": card_info, "dropped_items": dropped, "partial": bool(result["partial"]),
            "model": result["model"], "search_model": result["search_model"], "created_at": now_str(now),
        }
        _push_draft(data, batch)
        return _copy(batch)
    batch = _mutate(now, op)
    return {"structured": batch["state"] == "structured", "draft": batch}


def structure_draft(draft_id, now=None):
    """raw 배치의 2단계만 다시 시도(검색 없음, 하루 '추출' 상한 사용)."""
    now0 = now
    with _LOCK:
        data = _load()
        x = _active_draft_or_404(data, draft_id, _now(now0))
        if x.get("state") != "raw":
            raise CardError("draft_state", 409)
        raw_text, sources = x.get("raw_text", ""), [dict(s) for s in x.get("sources", [])]
    result = _ai(lambda ai: ai.structure_summary(raw_text, sources, _vocab()))
    now = _now(now0)
    items, dropped = _draft_items_from_model(result["items"], {s["n"] for s in sources})
    card_info = _card_info_from_model(result.get("card_info"), sources)

    def op(data):
        y = _active_draft_or_404(data, draft_id, now)     # 그새 버려졌거나 카드가 휴지통에 갔으면 404
        if y.get("state") != "raw":
            raise CardError("draft_state", 409)
        y.update({"state": "structured", "items": items, "card_info": card_info, "dropped_items": dropped,
                  "partial": bool(result["partial"]), "model": result["model"]})
        return _copy(y)
    return {"structured": True, "draft": _mutate(now, op)}


def extract_benefits(card_id, doc_id, now=None):
    """업로드 문서의 청크에서 혜택 초안을 만든다(그라운딩 없음, 근거 = 문서 쪽수)."""
    now0 = now
    with _LOCK:
        data = _load()
        _active_card_or_error(data, card_id)
        doc = _find(data["documents"], doc_id)
        if doc is None or doc.get("card_id") != card_id or doc.get("deleted_at"):
            raise CardError("not_found", 404)
        page_count = doc.get("page_count") or 1
    docs = _docs()
    chunks = docs.read_chunks(doc_id)                 # 불변 파일이라 락 밖에서 읽는다
    if not chunks:
        raise CardError("text_missing", 409)
    text = docs.build_extract_input(chunks)
    result = _ai(lambda ai: ai.extract_from_document(text, _vocab()))
    now = _now(now0)
    items, dropped = _draft_items_from_model(result["items"], None, page_count)
    card_info = _card_info_from_model(result.get("card_info"), page_count=page_count)

    def op(data):
        _active_card_or_error(data, card_id)
        d = _find(data["documents"], doc_id)
        if d is None or d.get("deleted_at"):
            raise CardError("not_found", 404)
        batch = {"id": new_id(), "card_id": card_id, "kind": "document", "doc_id": doc_id, "state": "structured",
                 "raw_text": "", "sources": [], "search_queries": [], "entry_point_html": "",
                 "items": items, "card_info": card_info, "dropped_items": dropped, "partial": bool(result["partial"]),
                 "model": result["model"], "search_model": None, "created_at": now_str(now)}
        _push_draft(data, batch)
        return _copy(batch)
    return {"structured": True, "draft": _mutate(now, op)}


def discard_draft(draft_id, now=None):
    """배치 버리기(하드 삭제 — 다시 만들 수 있는 AI 출력이라 휴지통이 없다)."""
    now = _now(now)

    def op(data):
        x = _active_draft_or_404(data, draft_id, now)
        data["drafts"].remove(x)
        return {"draft_id": x["id"]}
    return _mutate(now, op)


MAX_CONFIRM_ITEMS = MAX_DRAFT_ITEMS


def confirm_draft(draft_id, payload, now=None):
    """초안 확정(설계 7-4). 보낸 항목만, **사람이 고친 값 기준으로 다시 검증**해 benefits 로 복사하고 배치를 지운다.
    하나라도 검증에 실패하거나 상한을 넘으면 아무것도 저장하지 않는다(원자적)."""
    now = _now(now)
    reject_forbidden_keys(payload)
    items = payload.get("items")
    if not isinstance(items, list):
        _bad("items", "type" if "items" in payload else "required")
    if not items:
        _bad("items", "required")
    if len(items) > MAX_CONFIRM_ITEMS:
        _bad("items", "too_many")
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            _bad(f"items[{i}]", "type")
        reject_forbidden_keys(it)

    def op(data):
        x = _active_draft_or_404(data, draft_id, now)
        if x.get("state") == "raw":
            raise CardError("draft_state", 409)
        by_id = {it["draft_item_id"]: it for it in x.get("items", [])}
        seen, new = set(), []
        ts = now_str(now)
        for i, it in enumerate(items):
            dii = it.get("draft_item_id")
            if not isinstance(dii, str) or dii not in by_id or dii in seen:
                _bad(f"items[{i}].draft_item_id", "invalid_ref")
            seen.add(dii)
            orig = by_id[dii]
            # 화면이 일부 키를 생략해도 값이 조용히 비워지지 않게 초안 값을 바탕으로 사람이 보낸 값을 덮어쓴다
            # (명시적으로 보낸 "" 는 그대로 비움). 합친 결과 전체를 확정 혜택과 같은 검증에 다시 통과시킨다.
            merged = {k: orig.get(k) for k in _DRAFT_ITEM_FIELDS if orig.get(k) is not None or k == "min_prev_month_spend_krw"}
            merged.update(it)
            try:
                cleaned = validate_benefit(merged, now, partial=False)
            except CardError as e:
                raise CardError(e.reason, e.http, f"items[{i}].{e.field}" if e.field else f"items[{i}]", e.detail)
            if "sources" not in cleaned:     # 보내지 않으면 초안 항목의 source_refs 로 배치 sources 에서 복사
                srcs = {s["n"]: s for s in x.get("sources", []) if isinstance(s, dict)}
                cleaned["sources"] = [{"title": srcs[n]["title"], "url": srcs[n]["url"]}
                                      for n in orig.get("source_refs", []) if n in srcs][:MAX_SOURCES]
            if "source_pages" not in cleaned:
                cleaned["source_pages"] = list(orig.get("source_pages", []))
            new.append({"id": new_id(), "card_id": x["card_id"], **cleaned,
                        "source_type": "document" if x.get("kind") == "document" else "web",
                        "source_doc_id": x.get("doc_id"), "searched_at": x.get("created_at"),
                        "confirmed_at": ts, "created_at": ts, "updated_at": ts, "deleted_at": None})
        _check_benefit_room(data, x["card_id"], len(new))   # 상한 초과면 아무것도 저장하지 않고 409
        data["benefits"].extend(new)
        data["drafts"].remove(x)
        return {"benefits": [_public_benefit(b, now) for b in new], "discarded": len(x.get("items", [])) - len(new)}
    return _mutate(now, op)


# ---------------------------------------------------------------------------
# 질문 답변 (설계 6장) — 확정 혜택 + 활성 문서 청크만 근거. 초안은 구조적으로 볼 수 없다(drafts 를 읽지 않는다).
# ---------------------------------------------------------------------------

ASK_BENEFIT_CHARS = 10_000
MAX_QUESTION = 300
NO_MATERIAL_ANSWER = "저장된 혜택이나 문서가 없습니다. 먼저 [혜택 찾기] 나 문서 업로드를 해 주세요."
NO_RELEVANT_ANSWER = "질문과 관련된 저장 자료를 찾지 못했습니다. [혜택 찾기] 를 눌러 보세요."


def _spend_text(n):
    if n is None:
        return ""
    if n == 0:
        return "전월실적 없음"
    return f"전월 {n // 10000}만원" if n % 10000 == 0 else f"전월 {n:,}원"


def _card_info_line(card):
    """질문 컨텍스트의 카드 요약 줄(연회비·기본 전월실적). 아는 값이 없으면 None.
    annual_fee_note 는 연회비 설명이라 보낸다 — 카드 memo·끝 4자리·만료월·결제일은 보내지 않는다(설계 0-3)."""
    status = card.get("annual_fee_status", "unknown")
    fee = card.get("annual_fee_krw")
    note = card.get("annual_fee_note") or ""
    spend = card.get("min_prev_month_spend_krw")
    parts = []
    if status == "none":
        fee_text = "연회비 없음"
    elif status == "yes":
        fee_text = f"연회비 {fee:,}원" if fee is not None else "연회비 있음(금액 모름)"
    else:
        fee_text = "연회비" if note else ""
    if fee_text:
        parts.append(f"{fee_text}({note})" if note else fee_text)
    if spend == 0:
        parts.append("기본 전월실적 없음")
    elif spend is not None:
        parts.append(f"기본 전월실적 {spend // 10000}만원" if spend % 10000 == 0 else f"기본 전월실적 {spend:,}원")
    if not parts:
        return None
    return f"[C:{card['id']}] {card.get('issuer', '')} {card.get('name', '')} · " + " / ".join(parts)


def _benefit_label(b):
    info = category_info(b.get("category"))
    parts = [info["label"] if info else (b.get("category") or ""), b.get("merchant") or "", b.get("rate_text") or ""]
    return " · ".join(p for p in parts if p)


def _benefit_line(b, card):
    """질문 컨텍스트 한 줄. 카드사·카드명과 혜택 필드만 — 끝 4자리·만료월·결제일·카드 메모·혜택 메모는 넣지 않는다(설계 0-3)."""
    info = category_info(b.get("category"))
    typ = BENEFIT_TYPE_LABELS.get(b.get("benefit_type"), b.get("benefit_type") or "")
    parts = [f"{card.get('issuer', '')} {card.get('name', '')}".strip(),
             info["label"] if info else (b.get("category") or ""), b.get("merchant") or "",
             f"{typ} {b.get('rate_text') or ''}".strip(), b.get("monthly_cap_text") or "",
             _spend_text(b.get("min_prev_month_spend_krw")),
             f"조건 {b['conditions']}" if b.get("conditions") else ""]
    return f"[B:{b['id']}] " + " · ".join(p for p in parts if p)


def build_ask_context(card_id, question, now=None):
    """질문에 쓸 자료를 모은다. card_id 가 None 이면 모든 활성 카드, 아니면 그 카드(없으면 404, 휴지통이면 409 card_deleted).
    반환: {"cards": {id: {issuer, name}}, "card_lines", "card_line_ids"(카드정보 줄을 실제로 보내는 카드 id 목록),"benefits": [{id, card_id, card_name, label, line}], "chunks": [...],
          "doc_count": 활성 문서 수}. 확정 혜택(benefits)과 활성 문서만 읽는다 — 초안(drafts)은 읽지 않는다."""
    now = _now(now)
    with _LOCK:
        data = _load()
        if card_id is not None:
            _active_card_or_error(data, card_id)
        cards = {c["id"]: c for c in data["cards"]
                 if not c.get("deleted_at") and (card_id is None or c["id"] == card_id)}
        benefits = [b for b in data["benefits"] if not b.get("deleted_at") and b.get("card_id") in cards]
        docs = [d for d in data["documents"] if not d.get("deleted_at") and d.get("card_id") in cards]
        benefits.sort(key=lambda b: (b.get("card_id") or "", _category_order(b)))
        entries = [{"id": b["id"], "card_id": b["card_id"], "card_name": cards[b["card_id"]].get("name", ""),
                    "label": _benefit_label(b), "line": _benefit_line(b, cards[b["card_id"]])} for b in benefits]
        doc_meta = {d["id"]: {"name": d.get("display_name", ""), "card_id": d.get("card_id")} for d in docs}
        info_lines = {cid: line for cid, line in ((cid, _card_info_line(c)) for cid, c in cards.items()) if line}
    docs_mod = _docs()
    if sum(len(e["line"]) + 1 for e in entries) > ASK_BENEFIT_CHARS:    # 질문 토큰과 겹치는 혜택을 우선해 자른다
        q = set(docs_mod.tokenize(question))
        ranked = sorted(range(len(entries)), key=lambda i: (-len(q & set(docs_mod.tokenize(entries[i]["line"]))), i))
        kept, used = set(), 0
        for i in ranked:
            size = len(entries[i]["line"]) + 1
            if used + size <= ASK_BENEFIT_CHARS:
                kept.add(i)
                used += size
        entries = [e for i, e in enumerate(entries) if i in kept]
    all_chunks = []
    for doc_id, meta in doc_meta.items():
        for c in (docs_mod.read_chunks(doc_id) or []):
            all_chunks.append({"doc_id": doc_id, "i": c["i"], "page": c["page"], "text": c["text"],
                               "doc_name": meta["name"], "card_id": meta["card_id"]})
    top_k = docs_mod.ASK_TOP_K if card_id is not None else docs_mod.ASK_TOP_K_ALL
    chunks = docs_mod.select_chunks(question, all_chunks, top_k, docs_mod.ASK_DOC_CHARS)
    return {"cards": {cid: {"issuer": c.get("issuer", ""), "name": c.get("name", "")} for cid, c in cards.items()},
            "card_lines": list(info_lines.values()), "card_line_ids": list(info_lines),"benefits": entries, "chunks": chunks, "doc_count": len(doc_meta)}


def ask(payload, now=None):
    """질문 답변. 질문은 카드번호·비밀값 검사를 거친다(Gemini 로 나가는 글이므로). 자료가 하나도 없으면 AI 를 부르지 않고
    하루 상한도 쓰지 않는다. 답변은 저장하지 않는다."""
    now = _now(now)
    reject_forbidden_keys(payload)
    if "question" not in payload:
        _bad("question", "required")
    question = _str_field(payload, "question", MAX_QUESTION, required=True, multiline=True)
    card_id = payload.get("card_id")
    if card_id is not None and not (isinstance(card_id, str) and ID_RE.fullmatch(card_id)):
        raise CardError("not_found", 404)
    ctx = build_ask_context(card_id, question, now)
    if not ctx["benefits"] and not ctx["chunks"] and not ctx["card_lines"]:
        msg = NO_MATERIAL_ANSWER if ctx["doc_count"] == 0 and not ctx["benefits"] else NO_RELEVANT_ANSWER
        return {"answer": msg, "insufficient": True, "citations": [], "recommended_cards": [],
                "used": {"benefits": 0, "chunks": 0}}
    lines = [b["line"] for b in ctx["benefits"]]
    blocks = [f"[D:{c['doc_id']}#{c['i']} p.{c['page']}] {c['text']}" for c in ctx["chunks"]]
    out = _ai(lambda ai: ai.ask(question, lines, blocks, ctx["card_lines"]))
    sent_b = {b["id"]: b for b in ctx["benefits"]}
    sent_c = {(c["doc_id"], c["i"]): c for c in ctx["chunks"]}
    cites, seen = [], set()
    for c in out["citations"]:           # 이번에 실제로 보낸 카드 id / 혜택 id / (문서 id, 청크 번호) 만 남긴다
        if c["kind"] == "card" and c["id"] in ctx["card_line_ids"] and ("c", c["id"]) not in seen:
            seen.add(("c", c["id"]))
            owner = ctx["cards"][c["id"]]
            cites.append({"kind": "card", "id": c["id"], "card_name": f"{owner['issuer']} {owner['name']}".strip()})
        elif c["kind"] == "benefit" and c["id"] in sent_b and ("b", c["id"]) not in seen:
            seen.add(("b", c["id"]))
            b = sent_b[c["id"]]
            cites.append({"kind": "benefit", "id": b["id"], "card_name": b["card_name"], "label": b["label"]})
        elif c["kind"] == "doc" and (c["id"], c.get("chunk")) in sent_c and ("d", c["id"], c.get("chunk")) not in seen:
            seen.add(("d", c["id"], c.get("chunk")))
            ch = sent_c[(c["id"], c["chunk"])]
            cites.append({"kind": "doc", "id": ch["doc_id"], "chunk": ch["i"], "page": ch["page"],
                          "doc_name": ch["doc_name"], "excerpt": ch["text"][:200]})
    rec, rec_seen = [], set()
    for cid in out["recommended_card_ids"]:
        if cid in ctx["cards"] and cid not in rec_seen:
            rec_seen.add(cid)
            rec.append({"id": cid, "issuer": ctx["cards"][cid]["issuer"], "name": ctx["cards"][cid]["name"]})
    return {"answer": out["answer"], "insufficient": out["insufficient"], "recommended_cards": rec, "citations": cites,
            "used": {"benefits": len(ctx["benefits"]), "chunks": len(ctx["chunks"])}}
