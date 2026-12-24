"""
주류 기록을 "링크가 있는 사용자 보기"로 공개한 Google 시트에서 가져오기 (ADR-0019).

시트 주소에서 문서 ID 와 gid 만 저장합니다. 주소·ID 는 로그와 오류 문구에 넣지 않습니다.
파싱과 저장은 core/liquor_manager.import_csv(mode="replace") 가 담당합니다.
"""
import hashlib
import os
import re
import threading
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from config.config_manager import load_json, save_json
from core import liquor_manager

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHEET_FILE = os.path.join(PROJECT_ROOT, "data", "liquor_sheet.json")

MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT = (5, 15)          # 연결, 읽기
TOTAL_DEADLINE_SEC = 60    # 조금씩 계속 오는 응답도 끊음

_DOC_PATH_RE = re.compile(r"^/spreadsheets/d/([A-Za-z0-9_-]{20,})(?:/[^?#]*)?$")

PRIVATE_MESSAGE = "시트가 비공개입니다. 공유 → 링크가 있는 모든 사용자 → 뷰어로 바꿔 주세요."
BAD_URL_MESSAGE = "Google 시트 주소가 아닙니다. https://docs.google.com/spreadsheets/d/... 주소를 붙여넣어 주세요."
NOT_CONFIGURED_MESSAGE = "시트 주소가 저장되어 있지 않습니다. 먼저 주소를 저장해 주세요."
FETCH_FAILED_MESSAGE = "시트를 읽지 못했습니다. 잠시 후 다시 시도해 주세요."
TOO_LARGE_MESSAGE = "시트가 너무 큽니다(2MB 초과)."
SHEET_CHANGED_MESSAGE = "미리보기 뒤에 시트가 바뀌었습니다. 다시 미리보기 해 주세요."


class SheetError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def parse_sheet_url(url):
    """(문서 ID, gid) 또는 None."""
    if not isinstance(url, str) or len(url) > 2000:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != "docs.google.com":
        return None
    match = _DOC_PATH_RE.match(parts.path)
    if not match:
        return None
    # 주소창의 현재 탭은 #gid= 에 있으므로 그쪽을 우선
    values = parse_qs(parts.fragment).get("gid") or parse_qs(parts.query).get("gid")
    gid = values[0] if values else "0"
    if not re.fullmatch(r"[0-9]{1,20}", gid):
        return None
    return match.group(1), gid


def load_config():
    """저장된 설정. 없거나 형식이 다르면 {}."""
    data = load_json(SHEET_FILE, {})
    if not isinstance(data, dict):
        return {}
    doc_id, gid = data.get("doc_id"), data.get("gid")
    if not (isinstance(doc_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{20,}", doc_id)
            and isinstance(gid, str) and re.fullmatch(r"[0-9]{1,20}", gid)):
        return {}
    return data


def _save_config(data):
    os.makedirs(os.path.dirname(SHEET_FILE), exist_ok=True)
    save_json(SHEET_FILE, data)


def save_url(url):
    parsed = parse_sheet_url(url)
    if not parsed:
        raise SheetError(BAD_URL_MESSAGE, 400)
    _save_config({"doc_id": parsed[0], "gid": parsed[1], "last_imported_at": None})


def public_config():
    """관리자 화면용."""
    data = load_config()
    if not data:
        return {"configured": False, "url": None, "last_imported_at": None}
    url = f"https://docs.google.com/spreadsheets/d/{data['doc_id']}/edit#gid={data['gid']}"
    return {"configured": True, "url": url, "last_imported_at": data.get("last_imported_at")}


def _allowed_url(url):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ""
    return (parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
            and (host == "docs.google.com" or host.endswith(".googleusercontent.com")))


def fetch_csv(doc_id, gid):
    """시트를 CSV 바이트로 받습니다. 전체 시간이 TOTAL_DEADLINE_SEC 를 넘으면 포기합니다."""
    result, cancel = {}, threading.Event()

    def work():
        try:
            result["body"] = _download(doc_id, gid, cancel)
        except BaseException as e:  # noqa: BLE001  호출한 쪽에서 다시 던짐
            result["error"] = e

    # 응답이 조금씩 와서 읽기가 돌아오지 않아도 상한이 걸리도록 별도 스레드에서 받음
    worker = threading.Thread(target=work, name="liquor-sheet-fetch", daemon=True)
    worker.start()
    worker.join(TOTAL_DEADLINE_SEC)
    if worker.is_alive():
        cancel.set()
        print("[Liquor Sheet] fetch failed: deadline")
        raise SheetError(FETCH_FAILED_MESSAGE)
    if "error" in result:
        raise result["error"]
    return result["body"]


def _has_unsafe_characters(text):
    return any(c == "\\" or c.isspace() or not c.isprintable() for c in text)


def _download(doc_id, gid, cancel):
    """리다이렉트는 허용된 호스트만 직접 따라갑니다."""
    url = f"https://docs.google.com/spreadsheets/d/{doc_id}/export?format=csv&gid={gid}"
    try:
        for _ in range(MAX_REDIRECTS + 1):
            response = requests.get(url, allow_redirects=False, stream=True, timeout=TIMEOUT)
            try:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location", "")
                    if _has_unsafe_characters(location):
                        raise SheetError("시트가 허용되지 않은 주소로 이동시켜 가져오기를 멈췄습니다.")
                    try:
                        url = urljoin(url, location)
                        host = urlsplit(url).hostname
                    except ValueError:  # 형식이 잘못된 주소
                        raise SheetError("시트가 허용되지 않은 주소로 이동시켜 가져오기를 멈췄습니다.") from None
                    if host == "accounts.google.com":  # 비공개 시트의 로그인 이동
                        raise SheetError(PRIVATE_MESSAGE, 400)
                    if not _allowed_url(url):
                        raise SheetError("시트가 허용되지 않은 주소로 이동시켜 가져오기를 멈췄습니다.")
                    continue
                if status in (401, 403):
                    raise SheetError(PRIVATE_MESSAGE, 400)
                if status == 404:
                    raise SheetError("시트를 찾을 수 없습니다. 주소를 확인해 주세요.", 400)
                if status != 200:
                    raise SheetError(FETCH_FAILED_MESSAGE)
                body = bytearray()
                for chunk in response.iter_content(8 * 1024):
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise SheetError(TOO_LARGE_MESSAGE, 413)
                    if cancel.is_set():
                        raise SheetError(FETCH_FAILED_MESSAGE)
                content_type = response.headers.get("Content-Type", "").lower()
                head = bytes(body[:200]).lstrip(b"\xef\xbb\xbf \t\r\n").lower()
                if "text/html" in content_type or head.startswith((b"<!doctype", b"<html")):
                    raise SheetError(PRIVATE_MESSAGE, 400)
                return bytes(body)
            finally:
                response.close()
    except requests.RequestException as e:
        # 예외 문구에는 시트 주소가 섞일 수 있어 종류만 남김
        print(f"[Liquor Sheet] fetch failed: {type(e).__name__}")
        raise SheetError(FETCH_FAILED_MESSAGE) from None
    raise SheetError("시트 주소 이동이 너무 많아 가져오기를 멈췄습니다.")


def import_from_sheet(dry_run=True, confirm_shrink=False, sha256=None, list_sha256=None):
    """(http_status, 응답). 시트를 읽어 전체 교체 가져오기를 합니다.

    실행(dry_run=False)에는 미리보기가 준 sha256(시트 내용)과 list_sha256(Butler 목록)이 필요합니다.
    """
    config = load_config()
    if not config:
        raise SheetError(NOT_CONFIGURED_MESSAGE, 400)
    content = fetch_csv(config["doc_id"], config["gid"])
    digest = hashlib.sha256(content).hexdigest()
    if not dry_run and (sha256 != digest or not isinstance(list_sha256, str) or not list_sha256):
        return 409, {"status": "failed", "reason": "sheet_changed", "message": SHEET_CHANGED_MESSAGE}
    status, body = liquor_manager.import_csv(
        content, dry_run, "replace", require_shrink_confirm=True, confirm_shrink=confirm_shrink,
        expected_list_sha256=None if dry_run else list_sha256)
    if status == 200:
        body["sha256"] = digest
    if status == 200 and not dry_run:
        current = load_config()
        if (current.get("doc_id"), current.get("gid")) == (config["doc_id"], config["gid"]):
            current["last_imported_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _save_config(current)
    return status, body
