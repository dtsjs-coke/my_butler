"""
카드 문서(PDF/txt) 업로드 처리 — 추출 워커 실행, 마스킹, 청크, 키워드(BM25) 검색 (설계 4장, 6-2).

설계 문서: docs/card_manager_design.md   관련 ADR: docs/adr/0015-card-manager-grounded-search-text-rag.md

- 클라이언트 파일명은 경로로 절대 쓰지 않는다. 저장 파일명은 서버가 만든 doc_id 뿐이다(설계 4-4).
- 원본 파일은 보관하지 않는다: 업로드 바이트는 임시 파일에 쓴 뒤 추출이 끝나면 반드시 지운다(설계 2-5, ADR-0015 결정 3).
- PDF 추출은 별도 프로세스(core/card_pdf_worker.py)에서 한다 — 악성 PDF 가 봇 프로세스를 멈추지 못하게(설계 4-3).
- 카드번호로 보이는 숫자는 청크로 나누기 **전에** 마스킹한다(설계 4-6).
- 네트워크를 쓰지 않는다. 벡터DB·임베딩·형태소 분석기 없이 글자 2-gram BM25 로 관련 청크를 고른다(설계 6-2).
"""
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone

from core import card_manager
from core.card_manager import CardError

logger = logging.getLogger("butler_card")

# --- 상수 (설계 4-1, 4-3, 4-7, 6-2) -----------------------------------------
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_DOC_CHARS = 300_000
EXTRACT_TIMEOUT_SEC = 60
CHUNK_CHARS = 1000
CHUNK_OVERLAP = 150
MIN_CHUNK_CHARS = 50
UNIT_CHARS = CHUNK_CHARS - CHUNK_OVERLAP - 2      # 조각 최대 길이: 겹침(150)+구분(2)+조각이 한 청크(1000)에 들어가게
ASK_TOP_K = 6              # 카드 1장 범위
ASK_TOP_K_ALL = 8          # 전체 카드 범위
ASK_DOC_CHARS = 12_000
EXTRACT_INPUT_CHARS = 30_000
DEFAULT_DOC_NAME = "문서.pdf"

CARD_DOCS_DIR = os.path.join(card_manager.DATA_DIR, "card_docs")
WORKER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "card_pdf_worker.py")

_EXTRACT_SEM = threading.BoundedSemaphore(1)    # PDF 추출은 동시에 1건만 (설계 4-3)
_DOC_FILE_RE = re.compile(r"^([0-9a-f]{12})\.json$")
_RRN_RE = re.compile(r"(?<!\d)\d{6}-[1-4]\d{6}(?!\d)")   # 주민등록번호 형태: 6자리-성별(1~4)+6자리 (설계 4-6)


def _upload_tmp_dir():
    """업로드 임시 파일 폴더. CARD_DOCS_DIR 아래(`.upload/`)라 sync 제외 패턴 `data/card_docs/*` 에 포함된다."""
    return os.path.join(CARD_DOCS_DIR, ".upload")


# ---------------------------------------------------------------------------
# 청크 파일 (설계 2-6): data/card_docs/<doc_id>.json — 한 번 쓰면 바꾸지 않는 불변 파일
# ---------------------------------------------------------------------------

def chunk_path(doc_id):
    """doc_id 가 12자리 hex 가 아니면 ValueError — 경로 조작 방어(설계 2-6)."""
    if not isinstance(doc_id, str) or not card_manager.ID_RE.fullmatch(doc_id):
        raise ValueError("invalid doc_id")
    return os.path.join(CARD_DOCS_DIR, doc_id + ".json")


def write_chunks(doc_id, chunks):
    """임시 파일 -> os.replace. chunks: [{"i", "page", "text"}]."""
    path = chunk_path(doc_id)
    os.makedirs(CARD_DOCS_DIR, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "doc_id": doc_id, "chunks": chunks}, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_chunks(doc_id):
    """청크 목록. 파일이 없거나 깨졌으면 None(그 문서는 검색에서 빠지고 text_missing 으로 표시 — 설계 2-6)."""
    try:
        with open(chunk_path(doc_id), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    chunks = data.get("chunks") if isinstance(data, dict) else None
    if not isinstance(chunks, list):
        return None
    out = []
    for c in chunks:
        if isinstance(c, dict) and isinstance(c.get("text"), str) and type(c.get("i")) is int \
                and type(c.get("page")) is int:
            out.append({"i": c["i"], "page": c["page"], "text": c["text"]})
    return out


def chunks_exist(doc_id):
    try:
        return os.path.isfile(chunk_path(doc_id))
    except ValueError:
        return False


def delete_chunks(doc_id):
    try:
        os.remove(chunk_path(doc_id))
    except FileNotFoundError:
        pass


def mtime_kst(path):
    """파일 수정 시각을 KST naive datetime 으로(now_kst() 와 같은 기준이라 직접 비교할 수 있다)."""
    return datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).replace(tzinfo=None) + timedelta(hours=9)


def sweep_orphans(known_doc_ids, now):
    """메타(documents)에 없는 청크 파일 중 수정 시각이 ORPHAN_FILE_HOURS 를 넘은 것만 지운다.
    업로드 진행 중인 파일(메타를 아직 못 넣음)을 지우지 않기 위해서다. 오래된 업로드 임시 파일도 함께 정리한다.
    지운 개수를 돌려준다."""
    if not os.path.isdir(CARD_DOCS_DIR):
        return 0
    limit = timedelta(hours=card_manager.ORPHAN_FILE_HOURS)
    removed = 0
    for name in os.listdir(CARD_DOCS_DIR):
        m = _DOC_FILE_RE.match(name)
        if not m or m.group(1) in known_doc_ids:
            continue
        path = os.path.join(CARD_DOCS_DIR, name)
        try:
            if now - mtime_kst(path) >= limit:
                os.remove(path)
                removed += 1
        except OSError:
            continue
    tmp_dir = _upload_tmp_dir()
    if os.path.isdir(tmp_dir):
        for name in os.listdir(tmp_dir):
            path = os.path.join(tmp_dir, name)
            try:
                if os.path.isfile(path) and now - mtime_kst(path) >= limit:
                    os.remove(path)
                    removed += 1
            except OSError:
                continue
    return removed


# ---------------------------------------------------------------------------
# 파일명 정제·형식 판정 (설계 4-1, 4-4)
# ---------------------------------------------------------------------------

def sanitize_display_name(name):
    """표시용 파일명. 경로로는 절대 쓰지 않는다. 순서: \\ 와 / 양쪽 기준 마지막 조각 -> 제어문자·방향 제어문자(Cf) 제거
    -> 공백 정리 -> 100자(확장자는 살림) -> 비었으면 기본값. 카드번호로 보이는 숫자는 #."""
    if not isinstance(name, str):
        name = ""
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    name = name.strip()
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            name = stem[: 100 - len(ext) - 1].rstrip() + "." + ext
        else:
            name = name[:100]
    if not name:
        return DEFAULT_DOC_NAME
    name = card_manager.CARD_NUMBER_RE.sub(lambda m: re.sub(r"\d", "#", m.group()), name)
    return card_manager.sub_loose_card(name, lambda s: re.sub(r"\d", "#", s))


def file_ext(display_name):
    """정제된 이름의 마지막 '.' 뒤(소문자). x.pdf.exe 는 'exe'. 점이 없으면 ''."""
    return display_name.rsplit(".", 1)[-1].lower() if "." in display_name else ""


def decode_txt(raw):
    """UTF-8(BOM 허용) 또는 CP949 로 읽을 수 있고 NUL 바이트가 없으면 문자열, 아니면 None."""
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp949")
    except UnicodeDecodeError:
        return None


def detect_type(display_name, raw):
    """(file_type, txt 본문 또는 None). 확장자 + 내용 둘 다 확인. 아니면 400 invalid_file_type."""
    ext = file_ext(display_name)
    if ext == "pdf":
        if b"%PDF-" not in raw[:1024]:
            raise CardError("invalid_file_type", 400)
        return "pdf", None
    if ext == "txt":
        text = decode_txt(raw)
        if text is None:
            raise CardError("invalid_file_type", 400)
        return "txt", text
    raise CardError("invalid_file_type", 400)


# ---------------------------------------------------------------------------
# PDF 추출 (별도 프로세스, 설계 4-3)
# ---------------------------------------------------------------------------

def extract_pdf(raw):
    """(page_count, pages, truncated). 실패는 CardError(422 extract_failed, detail=...) / 429 busy."""
    if not _EXTRACT_SEM.acquire(blocking=False):
        raise CardError("busy", 429)
    try:
        tmp_dir = _upload_tmp_dir()
        os.makedirs(tmp_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=tmp_dir, suffix=".pdf")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            # 자원 제한(setrlimit)은 워커 스크립트 맨 위에서 건다 — 스레드 환경에서 preexec_fn 은 교착 위험이 있다
            try:
                proc = subprocess.run(
                    [sys.executable, "-I", WORKER_PATH, path, str(MAX_PDF_PAGES), str(MAX_DOC_CHARS)],
                    capture_output=True, timeout=EXTRACT_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                logger.warning("[Card] PDF 추출 워커 타임아웃")
                raise CardError("extract_failed", 422, detail="failed")
            except OSError as e:
                logger.warning(f"[Card] PDF 추출 워커 실행 실패: {type(e).__name__}")
                raise CardError("extract_failed", 422, detail="failed")
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    finally:
        _EXTRACT_SEM.release()
    if proc.returncode != 0:
        # 워커는 문서 내용이 섞이지 않게 예외 종류만 stderr 에 쓴다 — 그래도 첫 200자만 남긴다
        logger.warning("[Card] PDF 추출 워커 비정상 종료: code=%s %s", proc.returncode,
                       proc.stderr[:200].decode("utf-8", "replace").strip())
        raise CardError("extract_failed", 422, detail="failed")
    try:
        out = json.loads(proc.stdout.decode("utf-8"))
        if not isinstance(out, dict):
            raise ValueError("not an object")
    except ValueError:
        raise CardError("extract_failed", 422, detail="failed")
    if not out.get("ok"):
        err = out.get("error")
        raise CardError("extract_failed", 422, detail=err if err in ("encrypted", "invalid_pdf", "too_many_pages") else "failed")
    pages = out.get("pages")
    if not isinstance(pages, list) or not all(isinstance(p, str) for p in pages) or type(out.get("page_count")) is not int:
        raise CardError("extract_failed", 422, detail="failed")
    return out["page_count"], pages, bool(out.get("truncated"))


# ---------------------------------------------------------------------------
# 마스킹 (설계 4-6)
# ---------------------------------------------------------------------------

def mask_text(text):
    """(마스킹된 텍스트, 가린 곳 수). 주민번호 형태를 먼저(하이픈 13자리가 카드번호 패턴에도 걸리므로), 그 다음 카드번호.
    카드번호는 끝 4자리를 남긴다(어느 카드 이야기인지 알 수 있게)."""
    count = [0]

    def rrn(_m):
        count[0] += 1
        return "[주민번호 가림]"

    def card(m):
        count[0] += 1
        return "[카드번호 가림-" + re.sub(r"\D", "", m.group())[-4:] + "]"

    text = _RRN_RE.sub(rrn, text)
    text = card_manager.CARD_NUMBER_RE.sub(card, text)
    # 우회 보강: 같은 구분 문자(공백 2개·점·슬래시·줄바꿈 등 최대 3자)로 이어진 13자리 이상
    text = card_manager.sub_loose_card(text, lambda s: card(re.match(r"(?s).*", s)))
    return text, count[0]


# ---------------------------------------------------------------------------
# 청크 분할 (설계 4-7)
# ---------------------------------------------------------------------------

def _normalize_page(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _safe_cut(p, cut):
    """강제로 자르는 위치가 마스킹 표시([카드번호 가림-1234] 등) 한가운데면 그 표시 앞으로 당긴다."""
    i = p.rfind("[", 0, cut)
    if i > 0 and "]" not in p[i:cut] and (p.startswith("[카드번호 가림-", i) or p.startswith("[주민번호 가림", i)):
        return i
    return cut


def _split_long(p):
    """UNIT_CHARS 를 넘는 문단을 문장 끝(. 또는 줄바꿈)에서, 그래도 없으면 UNIT_CHARS 에서 자른다.
    조각이 UNIT_CHARS 이하여야 앞 청크 끝 CHUNK_OVERLAP 자를 겹쳐도 한 청크가 CHUNK_CHARS 를 넘지 않는다."""
    out = []
    while len(p) > UNIT_CHARS:
        window = p[:UNIT_CHARS]
        cut = max(window.rfind(". ") + 2 if window.rfind(". ") >= 0 else -1,
                  window.rfind("\n") + 1 if window.rfind("\n") >= 0 else -1)
        if cut < UNIT_CHARS * 0.3:
            cut = _safe_cut(p, UNIT_CHARS)
        out.append(p[:cut].strip())
        p = p[cut:].lstrip()
    if p:
        out.append(p)
    return [x for x in out if x]


def _units(text):
    units = []
    for para in (p.strip() for p in text.split("\n\n")):
        if not para:
            continue
        for u in (_split_long(para) if len(para) > UNIT_CHARS else [para]):
            if units and len(u) < MIN_CHUNK_CHARS and len(units[-1]) + 1 + len(u) <= UNIT_CHARS:
                units[-1] += "\n" + u        # 50자 미만 조각은 앞 조각에 붙인다
            else:
                units.append(u)
    return units


def chunk_page(text):
    """한 페이지 텍스트 -> 청크 문자열 목록. 문단 경계 우선, CHUNK_CHARS 이하, 앞 청크 끝 CHUNK_OVERLAP 자를 겹친다."""
    text = _normalize_page(text)
    if not text:
        return []
    chunks, cur = [], ""
    for u in _units(text):
        if cur and len(cur) + 2 + len(u) > CHUNK_CHARS:
            chunks.append(cur)
            tail = cur[-CHUNK_OVERLAP:]
            m = re.search(r"\s", tail[:40])
            if m:
                tail = tail[m.end():]            # 단어 중간에서 시작하지 않게
            cur = tail if len(tail) + 2 + len(u) <= CHUNK_CHARS else ""
        cur = (cur + "\n\n" + u) if cur else u
    if cur.strip():
        chunks.append(cur)
    if len(chunks) > 1 and len(chunks[-1]) < MIN_CHUNK_CHARS:
        chunks[-2] += "\n" + chunks.pop()
    return chunks


def chunk_pages(pages):
    """페이지 목록(문자열) -> [{"i", "page"(1부터), "text"}]. 청크는 페이지를 넘지 않는다(근거 표시에 페이지 번호를 씀)."""
    out = []
    for page_no, page_text in enumerate(pages, start=1):
        for text in chunk_page(page_text):
            out.append({"i": len(out), "page": page_no, "text": text})
    return out


# ---------------------------------------------------------------------------
# 업로드 한 건 처리 (API 라우트가 부른다)
# ---------------------------------------------------------------------------

def process_upload(card_id, filename, raw, now=None):
    """검증 -> 추출 -> 마스킹 -> 청크 -> 파일 저장 -> 메타 저장. 반환:
    {"document": 공개 문서 dict, "truncated": bool, "masked_count": int}. 실패는 CardError.
    쓰기 순서(설계 2-6): (1) 청크 파일 완성 -> (2) 락 안에서 메타 추가. (2)가 실패하면 (1)을 지운다."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise CardError("missing_file", 400)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise CardError("file_too_large", 413)
    display = sanitize_display_name(filename)
    file_type, txt = detect_type(display, bytes(raw))
    sha = hashlib.sha256(raw).hexdigest()
    card_manager.precheck_document(card_id, sha)       # 카드 활성·상한·중복을 추출 전에 거절(추출은 비싸다)

    if file_type == "pdf":
        page_count, pages, truncated = extract_pdf(bytes(raw))
    else:
        # 마스킹 정규식을 돌리기 전에 먼저 자른다(10MB 텍스트 전체에 정규식을 돌리지 않게). 구분 문자·마스킹 표시로 길이가
        # 달라질 수 있어 여유를 둔다. 실제 상한은 아래 마스킹 뒤 total 검사가 다시 적용한다.
        pre_limit = MAX_DOC_CHARS + 1000
        truncated = len(txt) > pre_limit
        page_count, pages = 1, [txt[:pre_limit]]
    visible = len(re.sub(r"\s", "", "".join(pages)))
    if (file_type == "pdf" and (visible < max(100, page_count * 20))) or visible == 0:
        raise CardError("no_text", 422)

    # 마스킹은 청크로 나누기 전 페이지 텍스트 전체에 한다 (청크 경계에서 번호가 쪼개져 빠져나가지 않게)
    masked_pages, masked_count, total = [], 0, 0
    for p in pages:
        mp, n = mask_text(p)
        masked_count += n
        if total + len(mp) > MAX_DOC_CHARS:
            mp = mp[: max(0, MAX_DOC_CHARS - total)]
            truncated = True
        total += len(mp)
        masked_pages.append(mp)
    chunks = chunk_pages(masked_pages)

    doc_id = card_manager.new_id()
    write_chunks(doc_id, chunks)
    try:
        doc = card_manager.add_document(card_id, {
            "id": doc_id, "display_name": display, "file_type": file_type, "size_bytes": len(raw), "sha256": sha,
            "page_count": page_count, "char_count": total, "chunk_count": len(chunks), "masked_count": masked_count,
        }, now)
    except BaseException:
        try:
            delete_chunks(doc_id)
        except OSError:
            pass
        raise
    return {"document": doc, "truncated": truncated, "masked_count": masked_count}


# ---------------------------------------------------------------------------
# 키워드 검색 — 글자 2-gram BM25 (설계 6-2)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}|[가-힣]+")


def tokenize(text):
    """NFKC·소문자 -> 영숫자 연속열(2자 이상)은 단어 토큰, 한글 연속열은 글자 2-gram(길이 1 이면 1-gram).
    형태소 분석기 없이도 '스타벅스에서' 가 '스타벅스' 와 겹치는 토큰을 가진다."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    tokens = []
    for m in _TOKEN_RE.finditer(text):
        w = m.group()
        if "가" <= w[0] <= "힣":
            tokens.extend([w] if len(w) == 1 else (w[i:i + 2] for i in range(len(w) - 1)))
        else:
            tokens.append(w)
    return tokens


def _category_boost_tokens(question):
    """질문에 카테고리 라벨(·로 나눈 조각 포함)이 있으면 그 라벨의 토큰을 한 번 더 센다."""
    q = unicodedata.normalize("NFKC", question or "").lower()
    extra = []
    for cat in card_manager.BENEFIT_CATEGORIES:
        for part in cat["label"].split("·"):
            part = part.strip()
            if len(part) >= 2 and part.lower() in q:
                extra.extend(tokenize(part))
    return extra


def bm25_scores(query_tokens, chunks, k1=1.2, b=0.75):
    """각 청크의 BM25 점수 목록(chunks 순서). chunks 의 각 항목은 "text" 를 가진 dict."""
    docs = [Counter(tokenize(c["text"])) for c in chunks]
    n = len(docs)
    if n == 0:
        return []
    lengths = [sum(d.values()) for d in docs]
    avgdl = (sum(lengths) / n) or 1.0
    q = Counter(query_tokens)
    df = {tok: sum(1 for d in docs if tok in d) for tok in q}
    out = []
    for d, dl in zip(docs, lengths):
        score = 0.0
        for tok, qtf in q.items():
            f = d.get(tok, 0)
            if not f:
                continue
            idf = math.log(1 + (n - df[tok] + 0.5) / (df[tok] + 0.5))
            score += qtf * idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
        out.append(score)
    return out


def select_chunks(question, chunks, top_k, max_chars=ASK_DOC_CHARS):
    """점수 > 0 인 청크 상위 top_k, 글자 수 합계 max_chars 이하(점수 높은 순). 점수 0 이면 하나도 고르지 않는다."""
    query = tokenize(question) + _category_boost_tokens(question)
    scores = bm25_scores(query, chunks)
    ranked = sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: (-scores[i], i))
    out, used = [], 0
    for i in ranked:
        if len(out) >= top_k:
            break
        size = len(chunks[i]["text"])
        if used + size > max_chars:
            continue
        out.append(chunks[i])
        used += size
    return out


_BENEFIT_KEYWORDS = ["할인", "적립", "캐시백", "포인트", "마일", "실적", "한도", "무이자", "제외", "혜택"]


def build_extract_input(chunks, max_chars=EXTRACT_INPUT_CHARS):
    """문서 혜택 추출용 입력 글(설계 5-4): 청크를 `[p.3 #12] ...` 머리표와 함께 이어 붙인다. max_chars 를 넘으면
    혜택 키워드·카테고리 라벨로 점수를 매겨 상위 청크만 원래 순서대로 넣는다."""
    def block(c):
        return f"[p.{c['page']} #{c['i']}] {c['text']}"
    total = sum(len(block(c)) + 2 for c in chunks)
    if total <= max_chars:
        return "\n\n".join(block(c) for c in chunks)
    labels = [p.strip() for cat in card_manager.BENEFIT_CATEGORIES for p in cat["label"].split("·") if len(p.strip()) >= 2]
    scores = bm25_scores(tokenize(" ".join(_BENEFIT_KEYWORDS + labels)), chunks)
    ranked = sorted(range(len(chunks)), key=lambda i: (-scores[i], i))
    picked, used = [], 0
    for i in ranked:
        size = len(block(chunks[i])) + 2
        if used + size > max_chars:
            continue
        picked.append(i)
        used += size
    return "\n\n".join(block(chunks[i]) for i in sorted(picked))
