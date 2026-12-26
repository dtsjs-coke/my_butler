"""
data/ 와 core/agent_state/ 를 압축·암호화해 Google Drive 로 올리는 자동 백업 (ADR-0019).

- 올리기만 합니다. Drive 를 읽거나 지우는 기능은 이쪽에 없습니다.
- 암호화한 파일만 전송합니다(AES-256-GCM, 키는 BACKUP_PASSPHRASE 에서 scrypt 로 생성).
- 업로드 주소·토큰·암호는 로그, 메시지, 상태 파일에 넣지 않습니다.
설정 방법: docs/backup_guide.md
"""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKUP_DIRS = ("data", "core/agent_state")
STATE_FILE = os.path.join(PROJECT_ROOT, "data", "backup_state.json")

EXCLUDED_NAMES = {"news.json", "vwap_secret.key", "backup_state.json"}
EXCLUDED_DIRS = {"replay_cache", "trade_cache", "trash", "__pycache__"}
RESULTS_PREFIX = "data/trade_accounts/results/"      # 저장한 백테스트 결과. 상한을 넘을 때만 뺍니다(다시 계산할 수 있음)
EXCLUDED_SUFFIXES = (".tmp", ".key", ".pem", ".bkp")

MAGIC = b"BUTLERBK\x01"            # 끝 1바이트가 형식 버전
SALT_LEN, NONCE_LEN = 16, 12
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # Apps Script 쪽 상한과 같게

UPLOAD_URL_RE = re.compile(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec")
REDIRECT_HOSTS = {"script.google.com", "script.googleusercontent.com"}
TIMEOUT = (10, 60)
MAX_REDIRECTS = 3
ATTEMPTS = 3
RETRY_WAIT_SEC = 10 * 60

KST = timezone(timedelta(hours=9))
DAILY_HOUR = 4
STARTUP_DELAY = timedelta(minutes=10)
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

_run_lock = threading.Lock()     # 백업은 한 번에 하나만
_state_lock = threading.Lock()
_notifier = None                 # callable(str) -> 전송 성공 여부
_scheduler_started = False


class BackupError(Exception):
    """사용자에게 보여 줘도 되는 문구만 담습니다(비밀값 금지)."""


def now_kst():
    return datetime.now(KST).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 설정 · 상태
# ---------------------------------------------------------------------------

def get_settings():
    """세 값이 모두 있으면 dict, 하나라도 없으면 None."""
    values = {
        "passphrase": os.getenv("BACKUP_PASSPHRASE", "").strip(),
        "url": os.getenv("BACKUP_UPLOAD_URL", "").strip(),
        "token": os.getenv("BACKUP_UPLOAD_TOKEN", "").strip(),
    }
    return values if all(values.values()) else None


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def update_state(**changes):
    """상태 저장. 저장에 실패해도(디스크 가득 참 등) 예외를 내지 않습니다."""
    with _state_lock:
        state = load_state()
        state.update(changes)
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            tmp_path = STATE_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=4)
            os.replace(tmp_path, STATE_FILE)
        except OSError as e:
            print(f"[Backup] 상태 저장 실패: {type(e).__name__}")


def get_status():
    state = load_state()
    return {
        "configured": get_settings() is not None,
        "running": _run_lock.locked(),
        "last_success_at": state.get("last_success_at"),
        "last_size": state.get("last_size"),
        "last_name": state.get("last_name"),
        "last_error":state.get("last_error"),
        "last_error_at": state.get("last_error_at"),
        "broken_files": state.get("broken_files") or [],
        "results_left_out": bool(state.get("results_left_out")),
    }


# ---------------------------------------------------------------------------
# 압축 · 암호화
# ---------------------------------------------------------------------------

def _is_excluded(name):
    return name in EXCLUDED_NAMES or name.startswith(".env") or name.endswith(EXCLUDED_SUFFIXES)


def collect_files():
    """(압축 안 경로, 실제 경로) 목록."""
    found = []
    for top in BACKUP_DIRS:
        base = os.path.join(PROJECT_ROOT, *top.split("/"))
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
            for name in sorted(files):
                path = os.path.join(root, name)
                if _is_excluded(name) or os.path.islink(path):
                    continue
                relative = os.path.relpath(path, PROJECT_ROOT).replace(os.sep, "/")
                found.append((relative, path))
    return found


def build_archive(archive_path, results=True):
    """tar.gz 를 만들고 (파일 수, 읽지 못했거나 깨진 파일 이름) 을 돌려줍니다. results=False 면 저장한 백테스트 결과를 뺍니다."""
    count, broken = 0, []
    with tarfile.open(archive_path, "w:gz") as tar:
        for relative, path in collect_files():
            if not results and relative.startswith(RESULTS_PREFIX):
                continue
            try:
                with open(path, "rb") as f:  # 한 번에 읽어 쓰는 중인 파일도 크기가 어긋나지 않게
                    content = f.read()
            except FileNotFoundError:
                continue
            except OSError:
                broken.append(relative)
                continue
            info = tarfile.TarInfo(relative)
            info.size = len(content)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(content))
            count += 1
    if not count:
        raise BackupError("백업할 파일이 없습니다.")

    # 다시 열어 읽히는지 확인
    with tarfile.open(archive_path, "r:gz") as tar:
        for member in tar.getmembers():
            content = tar.extractfile(member).read()
            if member.name.endswith(".json"):
                try:
                    json.loads(content.decode("utf-8-sig"))
                except (ValueError, RecursionError):
                    broken.append(member.name)
    return count, broken


def _derive_key(passphrase, salt):
    return Scrypt(salt=salt, length=32, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P).derive(passphrase.encode("utf-8"))


def encrypt_bytes(plain, passphrase):
    salt, nonce = os.urandom(SALT_LEN), os.urandom(NONCE_LEN)
    header = MAGIC + salt + nonce  # 머리도 위조 검사에 포함
    return header + AESGCM(_derive_key(passphrase, salt)).encrypt(nonce, plain, header)


def decrypt_bytes(blob, passphrase):
    header_len = len(MAGIC) + SALT_LEN + NONCE_LEN
    if len(blob) <= header_len or not blob.startswith(MAGIC):
        raise BackupError("Butler 백업 파일이 아니거나 지원하지 않는 형식입니다.")
    salt = blob[len(MAGIC):len(MAGIC) + SALT_LEN]
    nonce = blob[len(MAGIC) + SALT_LEN:header_len]
    try:
        return AESGCM(_derive_key(passphrase, salt)).decrypt(nonce, blob[header_len:], blob[:header_len])
    except InvalidTag:
        raise BackupError("암호가 틀렸거나 파일이 손상되었습니다.") from None


def make_backup(passphrase, results=True):
    """(암호화된 바이트, 깨진 파일 목록). 평문 압축 파일은 임시 폴더에서 바로 지웁니다."""
    tmp_dir = tempfile.mkdtemp(prefix="butler_backup_")
    try:
        archive_path = os.path.join(tmp_dir, "backup.tar.gz")
        _, broken = build_archive(archive_path, results)
        with open(archive_path, "rb") as f:
            plain = f.read()
        return encrypt_bytes(plain, passphrase), broken
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 업로드
# ---------------------------------------------------------------------------

def _allowed_redirect(url):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
            and parts.hostname in REDIRECT_HOSTS)


def upload(blob, settings):
    """한 번 올립니다. 서버가 확인한 크기·sha256 이 같아야 성공. 반환: 서버가 정한 파일 이름."""
    if not UPLOAD_URL_RE.fullmatch(settings["url"]):
        raise BackupError("업로드 주소 형식이 올바르지 않습니다(https://script.google.com/macros/s/.../exec).")
    digest = hashlib.sha256(blob).hexdigest()
    payload = {"token": settings["token"], "sha256": digest,
               "data": base64.b64encode(blob).decode("ascii")}
    try:
        response = requests.post(settings["url"], json=payload, allow_redirects=False, timeout=TIMEOUT)
        url = settings["url"]
        for _ in range(MAX_REDIRECTS):
            if response.status_code not in (301, 302, 303):
                break
            url = urljoin(url, response.headers.get("Location", ""))
            if not _allowed_redirect(url):
                raise BackupError("업로드 응답이 허용되지 않은 주소로 이동했습니다.")
            response = requests.get(url, allow_redirects=False, timeout=TIMEOUT)
        if response.status_code != 200:
            raise BackupError(f"업로드에 실패했습니다(HTTP {response.status_code}).")
        try:
            result = response.json()
        except ValueError:  # requests 의 JSONDecodeError 는 RequestException 이기도 해서 여기서 먼저 처리
            raise BackupError("업로드 응답을 읽지 못했습니다. 스크립트 배포 설정을 확인해 주세요.") from None
    except requests.RequestException as e:
        # 예외 문구에는 주소가 섞이므로 종류만
        raise BackupError(f"업로드 중 연결 오류({type(e).__name__}).") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        reason = result.get("error") if isinstance(result, dict) else None
        # 서버가 보낸 문자열은 정해진 짧은 코드만 표시
        code = reason if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,40}", reason) else "unknown"
        raise BackupError(f"Drive 저장이 거부되었습니다({code}).")
    if result.get("size") != len(blob) or result.get("sha256") != digest:
        raise BackupError("올린 파일의 크기나 해시가 일치하지 않습니다.")
    name = result.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"butler_[0-9]{8}_[0-9]{6}\.bkp", name):
        raise BackupError("업로드 응답의 파일 이름이 올바르지 않습니다. 스크립트 배포 설정을 확인해 주세요.")
    return name


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------

def _notify(message):
    if _notifier is None:
        return False
    try:
        return bool(_notifier(message))
    except Exception as e:  # noqa: BLE001
        print(f"[Backup] notify failed: {type(e).__name__}")
        return False


def _record_skip():
    today = now_kst().strftime("%Y-%m-%d")
    if load_state().get("last_skip_log_date") != today:
        print("[Backup] 설정(BACKUP_PASSPHRASE, BACKUP_UPLOAD_URL, BACKUP_UPLOAD_TOKEN)이 없어 건너뜁니다.")
        update_state(last_skip_log_date=today)


def _record_failure(message):
    now = now_kst()
    print(f"[Backup] 실패: {message}")
    today = now.strftime("%Y-%m-%d")
    changes = {"last_error": message, "last_error_at": now.strftime(TIME_FORMAT)}
    # 알림을 먼저 보내고 저장 (저장이 안 되는 상황에서도 알림은 가게)
    if load_state().get("last_failure_notified_date") != today:
        if _notify(f"⚠️ **자동 백업 실패**: {message}"):
            changes["last_failure_notified_date"] = today
    update_state(**changes)


def _record_success(size, name, broken, results=True):
    now = now_kst()
    print(f"[Backup] 완료: {size:,} bytes")
    state = load_state()
    changes = {"last_success_at": now.strftime(TIME_FORMAT), "last_size": size, "last_name": name,
               "last_error": None, "last_error_at": None, "broken_files": broken, "results_left_out": not results}
    if not state.get("first_success_notified"):
        if _notify(f"✅ **자동 백업이 처음으로 성공했습니다** ({size:,} bytes). 암호는 S9 밖에도 보관해 주세요."):
            changes["first_success_notified"] = True
    if broken:
        names = ", ".join(broken[:10])
        print(f"[Backup] 읽을 수 없는 파일: {names}")
        today = now.strftime("%Y-%m-%d")
        if state.get("last_broken_notified_date") != today:
            if _notify(f"⚠️ 백업은 했지만 깨진 파일이 있습니다: {names}"):
                changes["last_broken_notified_date"] = today
    update_state(**changes)


def _run_locked(attempts, sleep):
    settings = get_settings()
    if settings is None:
        _record_skip()
        return "skipped"
    try:
        if not UPLOAD_URL_RE.fullmatch(settings["url"]):
            raise BackupError("업로드 주소 형식이 올바르지 않습니다(https://script.google.com/macros/s/.../exec).")
        results, (blob, broken) = True, make_backup(settings["passphrase"])
        if len(blob) > MAX_UPLOAD_BYTES:
            print("[Backup] 20MB 를 넘어 저장한 백테스트 결과를 빼고 다시 만듭니다.")
            results, (blob, broken) = False, make_backup(settings["passphrase"], results=False)
        if len(blob) > MAX_UPLOAD_BYTES:
            raise BackupError("백업 파일이 20MB 를 넘어 올릴 수 없습니다.")
        for attempt in range(1, attempts + 1):
            # 앞 시도가 저장됐는데 응답만 잃으면 같은 내용이 두 번 저장될 수 있음
            try:
                name = upload(blob, settings)
                break
            except BackupError as e:
                if attempt == attempts:
                    raise
                print(f"[Backup] {attempt}번째 시도 실패, 10분 뒤 다시: {e}")
                sleep(RETRY_WAIT_SEC)
        _record_success(len(blob), name, broken, results)
        return "success"
    except BackupError as e:
        _record_failure(str(e))
    except Exception as e:  # noqa: BLE001
        _record_failure(f"예상하지 못한 오류({type(e).__name__})")
    return "failed"


def run_backup(attempts=ATTEMPTS, sleep=time.sleep):
    """"success" / "failed" / "skipped" / "busy"."""
    if not _run_lock.acquire(blocking=False):
        return "busy"
    try:
        return _run_locked(attempts, sleep)
    finally:
        _run_lock.release()


def start_manual_backup():
    """지금 한 번(재시도 없음) 별도 스레드에서. 이미 실행 중이면 False."""
    if not _run_lock.acquire(blocking=False):
        return False

    def work():
        try:
            _run_locked(1, time.sleep)
        finally:
            _run_lock.release()

    try:
        threading.Thread(target=work, name="backup-manual", daemon=True).start()
    except RuntimeError:
        _run_lock.release()
        raise
    return True


# ---------------------------------------------------------------------------
# 예약
# ---------------------------------------------------------------------------

def next_daily_run(now):
    target = now.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def first_run_at(now, last_success_at):
    """시작 직후의 다음 실행 시각. 오늘 04:00 이 지났는데 그 뒤의 성공 기록이 없으면 10분 뒤."""
    try:
        last = datetime.strptime(last_success_at, TIME_FORMAT)
    except (TypeError, ValueError):
        last = None
    today_run = now.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    if now >= today_run and (last is None or last < today_run):
        return now + STARTUP_DELAY
    return next_daily_run(now)


def _scheduler_loop():
    due = first_run_at(now_kst(), load_state().get("last_success_at"))
    while True:
        try:
            if now_kst() >= due:
                run_backup()
                due = next_daily_run(now_kst())
        except Exception as e:  # noqa: BLE001  예약 스레드는 죽지 않게
            print(f"[Backup] scheduler error: {type(e).__name__}")
            due = next_daily_run(now_kst())
        time.sleep(60)


def _discord_notifier(client):
    def send(message):
        from config.constants import STATUS_CHANNEL_ID
        channel = client.get_channel(STATUS_CHANNEL_ID) if STATUS_CHANNEL_ID else None
        if channel is None:
            return False
        asyncio.run_coroutine_threadsafe(channel.send(message), client.loop).result(timeout=30)
        return True
    return send


def start_backup_service(client):
    """butler_pro.on_ready 에서 한 번 호출."""
    global _notifier, _scheduler_started
    _notifier = _discord_notifier(client)
    if _scheduler_started:
        return
    _scheduler_started = True
    threading.Thread(target=_scheduler_loop, name="backup-scheduler", daemon=True).start()
