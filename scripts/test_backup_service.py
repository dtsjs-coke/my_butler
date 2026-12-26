"""
암호화 자동 백업·복구 검증. 네트워크는 전부 가짜이고 임시 폴더만 사용합니다.

실행:  python scripts/test_backup_service.py
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import tempfile
import threading
import traceback
from datetime import datetime, timedelta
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
import restore_backup as rb  # noqa: E402
from core import backup_service as bs  # noqa: E402
from core.vwap.crypto import VwapCrypto  # noqa: E402

TMP = tempfile.mkdtemp(prefix="backup_test_")
ROOT = os.path.join(TMP, "project")
bs.PROJECT_ROOT = ROOT
bs.STATE_FILE = os.path.join(ROOT, "data", "backup_state.json")
check = h.check

PASSPHRASE = "test-passphrase-do-not-log"
TOKEN = "test-token-do-not-log"
URL = "https://script.google.com/macros/s/AKfycbTestDeploymentId/exec"
ENV = {"BACKUP_PASSPHRASE": PASSPHRASE, "BACKUP_UPLOAD_URL": URL, "BACKUP_UPLOAD_TOKEN": TOKEN}
SECRETS = (PASSPHRASE, TOKEN, URL, "AKfycbTestDeploymentId")
PLAIN_MARK = "PLAINTEXT-MARKER-1234567890"
SERVER_NAME = "butler_20260101_040000.bkp"

LOG = io.StringIO()
MESSAGES = []


def write(relative, content):
    path = os.path.join(ROOT, *relative.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def seed():
    write("data/cars.json", ('{"memo": "%s"}' % PLAIN_MARK).encode())
    write("data/broken.json", b"{broken")
    write("data/bars/a.csv", b"1,2")
    write("core/agent_state/agent_config.json", b"{}")
    for name in ("data/news.json", "data/replay_cache/x.json", "data/a.tmp", "data/vwap_secret.key",
                 "data/.env", "data/old.bkp", ".env"):
        write(name, b"secret")


def reset_state():
    if os.path.exists(bs.STATE_FILE):
        os.remove(bs.STATE_FILE)
    MESSAGES.clear()


class Response:
    def __init__(self, status=200, data=None, headers=None):
        self.status_code = status
        self.data = data
        self.headers = headers or {}

    def json(self):
        if self.data is None:
            raise requests.exceptions.JSONDecodeError("not json", "<html>", 0)
        return self.data


class Server:
    """Apps Script 흉내: POST 를 받고 302 로 결과 주소를 알려 줍니다."""

    def __init__(self, result=None, location="https://script.googleusercontent.com/macros/echo?x=1", fail=0):
        self.posts, self.gets = [], []
        self.result, self.location, self.fail = result, location, fail

    def post(self, url, json=None, **kw):
        self.posts.append((url, json, kw))
        if len(self.posts) <= self.fail:
            raise requests.ConnectionError(f"cannot reach {url} token={json['token']}")
        return Response(302, headers={"Location": self.location})

    def get(self, url, **kw):
        self.gets.append((url, kw))
        payload = self.posts[-1][1]
        blob = base64.b64decode(payload["data"])
        ok = {"ok": True, "name": SERVER_NAME, "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}
        return Response(200, self.result(ok) if self.result else ok)


def run(server, env=ENV, **kw):
    kw.setdefault("sleep", lambda s: None)
    with mock.patch.dict(os.environ, env), mock.patch.object(bs.requests, "post", server.post), \
            mock.patch.object(bs.requests, "get", server.get), contextlib.redirect_stdout(LOG):
        return bs.run_backup(**kw)


def raises(fn):
    try:
        fn()
    except bs.BackupError:
        return True
    return False


def test_crypto_and_restore():
    print("\n1. 암호화 → 복구")
    blob, broken = bs.make_backup(PASSPHRASE)
    check("깨진 JSON 이름을 알리고 백업은 계속", broken == ["data/broken.json"], broken)
    check("암호화 파일에 평문 없음", blob.startswith(bs.MAGIC) and PLAIN_MARK.encode() not in blob
          and b"\x1f\x8b\x08" != blob[:3])
    path = os.path.join(TMP, "a.bkp")
    with open(path, "wb") as f:
        f.write(blob)
    out = os.path.join(TMP, "restored")
    count = rb.restore(path, out, PASSPHRASE)
    files = sorted(os.path.relpath(os.path.join(r, n), out).replace(os.sep, "/") for r, _, ns in os.walk(out) for n in ns)
    check("대상만 담김(비밀 키·.env·캐시·임시 파일 제외)", files == ["core/agent_state/agent_config.json", "data/bars/a.csv",
          "data/broken.json", "data/cars.json"] and count == 4, files)
    check("내용 왕복 일치", PLAIN_MARK in open(os.path.join(out, "data", "cars.json"), encoding="utf-8").read())
    check("틀린 암호 거부", raises(lambda: rb.restore(path, os.path.join(TMP, "w"), "wrong")))
    for label, position in (("본문", -1), ("salt", len(bs.MAGIC)), ("버전", len(bs.MAGIC) - 1)):
        bad = bytearray(blob)
        bad[position] ^= 1
        check(f"변조 거부: {label}", raises(lambda: bs.decrypt_bytes(bytes(bad), PASSPHRASE)))
    check("비어 있지 않은 폴더 거부", raises(lambda: rb.restore(path, out, PASSPHRASE)))
    with mock.patch.object(rb, "PROJECT_ROOT", ROOT):
        check("운영 폴더 거부", raises(lambda: rb.restore(path, os.path.join(ROOT, "data"), PASSPHRASE))
              and raises(lambda: rb.restore(path, os.path.join(ROOT, "data", "new"), PASSPHRASE)))

    for i, name in enumerate(("data/../../evil", "/etc/evil", "data\\..\\evil", "C:/evil", "other/x", "LINK")):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            ok = tarfile.TarInfo("data/ok.json")
            tar.addfile(ok, io.BytesIO(b""))
            info = tarfile.TarInfo(name)
            if name == "LINK":
                info.name, info.type, info.linkname = "data/link", tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(info, io.BytesIO(b""))
        bad_path = os.path.join(TMP, f"bad{i}.bkp")
        with open(bad_path, "wb") as f:
            f.write(bs.encrypt_bytes(archive.getvalue(), PASSPHRASE))
        dest = os.path.join(TMP, f"bad_out{i}")
        check(f"위험한 경로 거부, 아무 것도 안 씀: {name}", raises(lambda: rb.restore(bad_path, dest, PASSPHRASE))
              and not os.path.exists(dest))


def test_upload():
    print("\n2. 업로드")
    reset_state()
    server = Server()
    made = []
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(*a, **k):
        made.append(real_mkdtemp(*a, **k))
        return made[-1]

    with mock.patch.object(bs.tempfile, "mkdtemp", mkdtemp):
        result = run(server)
    url, payload, kw = server.posts[0]
    blob = base64.b64decode(payload["data"])
    check("성공", result == "success" and len(server.posts) == 1, result)
    check("JSON {token,sha256,data} (이름은 보내지 않음)", url == URL and set(payload) == {"token", "sha256", "data"}
          and payload["sha256"] == hashlib.sha256(blob).hexdigest(), list(payload))
    check("보낸 것은 암호문(평문 없음)", blob.startswith(bs.MAGIC) and PLAIN_MARK.encode() not in blob
          and PLAIN_MARK in str(bs.decrypt_bytes(blob, PASSPHRASE) and tarfile.open(
              fileobj=io.BytesIO(bs.decrypt_bytes(blob, PASSPHRASE))).extractfile("data/cars.json").read()))
    check("자동 리다이렉트 끔, 10초/60초", kw["allow_redirects"] is False and kw["timeout"] == (10, 60)
          and server.gets[0][1]["allow_redirects"] is False)
    check("임시 폴더 삭제", made and not any(os.path.exists(p) for p in made), made)
    state = bs.load_state()
    check("상태 기록", state["last_name"] == SERVER_NAME and state["last_size"] == len(blob) and state["last_success_at"] and state["last_error"] is None, state)
    check("첫 성공·깨진 파일 알림 각 1회", len(MESSAGES) == 2 and "처음" in MESSAGES[0] and "data/broken.json" in MESSAGES[1], MESSAGES)
    run(Server())
    check("다음 성공 때는 다시 알리지 않음", len(MESSAGES) == 2, MESSAGES)

    for label, result_fn in (("해시 불일치", lambda ok: dict(ok, sha256="0" * 64)),
                             ("크기 불일치", lambda ok: dict(ok, size=ok["size"] - 1)),
                             ("거부 응답", lambda ok: {"ok": False, "error": "unauthorized"})):
        reset_state()
        server, waits = Server(result_fn), []
        result = run(server, sleep=waits.append)
        check(f"{label} → 실패, 10분 간격 3번", result == "failed" and len(server.posts) == 3 and waits == [600, 600]
              and bs.load_state().get("last_success_at") is None and bs.load_state()["last_error"], (result, waits))
    run(Server(lambda ok: {"ok": False}))
    check("실패 알림은 하루 1번", len(MESSAGES) == 1, MESSAGES)

    reset_state()
    server = Server(fail=2)
    check("3번째에 성공", run(server) == "success" and len(server.posts) == 3)

    for location in ("https://evil.example/x", "http://script.googleusercontent.com/x", "https://docs.google.com/x"):
        reset_state()
        server = Server(location=location)
        check(f"리다이렉트 거부: {location}", run(server, attempts=1) == "failed" and not server.gets)
    for url in ("http://script.google.com/macros/s/a/exec", "https://evil.example/macros/s/a/exec",
                "https://script.google.com/macros/s/a/dev", URL + "?x=1", URL + "\nx"):
        reset_state()
        server = Server()
        check(f"허용되지 않은 업로드 주소: {url!r}", run(server, env=dict(ENV, BACKUP_UPLOAD_URL=url)) == "failed"
              and not server.posts)

    reset_state()
    with mock.patch.object(bs, "MAX_UPLOAD_BYTES", 10):
        server = Server()
        check("20MB 상한 초과는 올리지 않음", run(server) == "failed" and not server.posts)

    kept, gone = "data/trade_accounts/results/r_0123456789ab.json", "data/trade_accounts/trash/p_00000000-1790000000/ledger.jsonl"
    write(kept, b'{"noise": "%s"}' % os.urandom(60_000).hex().encode())
    write(gone, b"{}")
    write("data/trade_accounts/real/ledger.jsonl", b"{}")
    names = [relative for relative, _ in bs.collect_files()]
    check("지운 가상 계좌는 백업하지 않음", gone not in names and kept in names and "data/trade_accounts/real/ledger.jsonl" in names, names)
    reset_state()
    with mock.patch.object(bs, "MAX_UPLOAD_BYTES", 30_000):
        server = Server()
        done = run(server)
    inside = []
    if done == "success":
        with tarfile.open(fileobj=io.BytesIO(bs.decrypt_bytes(base64.b64decode(server.posts[-1][1]["data"]), PASSPHRASE))) as tar:
            inside = tar.getnames()
    check("저장한 백테스트 결과 때문에 상한을 넘으면 그것만 빼고 올림", done == "success" and kept not in inside and "data/cars.json" in inside
          and "data/trade_accounts/real/ledger.jsonl" in inside, inside)
    left = bs.get_status()["results_left_out"]
    run(Server())
    check("뺐다는 것을 상태로 알리고, 다 올리면 지움", left is True and bs.get_status()["results_left_out"] is False, left)
    shutil.rmtree(os.path.join(ROOT, "data", "trade_accounts"))


def test_skip_and_secrets():
    print("\n3. 설정 없음·비밀값")
    reset_state()
    mark = LOG.tell()
    server = Server()
    for missing in ENV:
        env = dict(ENV, **{missing: ""})
        assert run(server, env=env) == "skipped"
    check("하나라도 없으면 건너뜀, 로그는 하루 1번", not server.posts and LOG.getvalue()[mark:].count("건너뜁니다") == 1
          and not MESSAGES, LOG.getvalue()[mark:])

    reset_state()
    run(Server(fail=3))
    run(Server(lambda ok: {"ok": False, "error": TOKEN}), attempts=1)
    with mock.patch.object(bs, "make_backup", side_effect=RuntimeError(PASSPHRASE + URL)):
        run(Server())
    everything = LOG.getvalue() + "".join(MESSAGES) + open(bs.STATE_FILE, encoding="utf-8").read()
    check("로그·알림·상태에 주소·토큰·암호 없음", MESSAGES and not any(s in everything for s in SECRETS),
          [s for s in SECRETS if s in everything])


def test_response_and_disk():
    print("\n3-2. 응답 형식 · 저장 실패")
    reset_state()
    server = Server()
    server.get = lambda url, **kw: Response(200, None)
    run(server, attempts=1)
    error = bs.load_state()["last_error"]
    check("P2: JSON 이 아닌 응답은 배포 설정 안내", "스크립트 배포 설정을 확인" in error, error)

    for bad in (None, "x.bkp", "butler_20260101_040000.bkp\n", 1):
        reset_state()
        result = run(Server(lambda ok, bad=bad: dict(ok, name=bad)), attempts=1)
        check(f"서버가 보낸 이름 형식 검사: {bad!r}", result == "failed" and "last_name" not in bs.load_state())

    for label, server, word in (("성공", Server(), "처음"), ("실패", Server(lambda ok: {"ok": False}), "실패")):
        reset_state()
        with mock.patch.object(bs.os, "replace", side_effect=OSError("disk full")):
            try:
                result = run(server, attempts=1)
            except OSError as e:
                result = e
        check(f"상태 저장이 안 돼도 알림은 가고 예외 없음({label})", result in ("success", "failed")
              and any(word in m for m in MESSAGES), (result, MESSAGES))


def test_restore_stops_bots():
    print("\n3-3. 복구 때 봇 가동 표시 끄기")
    config = {"virtual_1_is_running": True, "real_is_running": True, "virtual_2_is_running": False, "real_symbol": "A"}
    write("data/vwap_config.json", json.dumps(config).encode())
    path = os.path.join(TMP, "bots.bkp")
    with open(path, "wb") as f:
        f.write(bs.make_backup(PASSPHRASE)[0])
    out = os.path.join(TMP, "restored_bots")
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        rb.restore(path, out, PASSPHRASE)
    with open(os.path.join(out, "data", "vwap_config.json"), encoding="utf-8") as f:
        restored = json.load(f)
    check("모든 *_is_running false, 다른 값 유지, 화면에 알림",
          restored == dict(config, virtual_1_is_running=False, real_is_running=False)
          and "real_is_running" in printed.getvalue(), (restored, printed.getvalue()))
    os.remove(os.path.join(ROOT, "data", "vwap_config.json"))


def test_schedule():
    print("\n4. 예약")
    now = datetime(2026, 1, 10, 12, 0)
    fmt = bs.TIME_FORMAT
    check("다음 04:00", bs.next_daily_run(now) == datetime(2026, 1, 11, 4, 0)
          and bs.next_daily_run(datetime(2026, 1, 10, 3, 59)) == datetime(2026, 1, 10, 4, 0)
          and bs.next_daily_run(datetime(2026, 1, 10, 4, 0)) == datetime(2026, 1, 11, 4, 0))
    soon = now + timedelta(minutes=10)
    check("오늘 04:00 뒤 성공 없음 → 10분 뒤", bs.first_run_at(now, (now - timedelta(hours=27)).strftime(fmt)) == soon
          and bs.first_run_at(now, None) == soon)
    check("P5: 전날 04:00 성공, 05:00 시작 → 05:10",
          bs.first_run_at(datetime(2026, 1, 10, 5, 0), "2026-01-09 04:00:00") == datetime(2026, 1, 10, 5, 10))
    check("04:00 전에 켜지면 오늘 04:00",
          bs.first_run_at(datetime(2026, 1, 10, 3, 0), None) == datetime(2026, 1, 10, 4, 0))
    check("최근 성공 → 다음 04:00", bs.first_run_at(now, (now - timedelta(hours=8)).strftime(fmt)) == datetime(2026, 1, 11, 4, 0))
    with mock.patch.object(bs.threading, "Thread") as thread, mock.patch.object(bs, "_scheduler_started", False), \
            mock.patch.object(bs, "_notifier", None):
        bs.start_backup_service(mock.Mock())
        bs.start_backup_service(mock.Mock())
    check("예약 스레드는 하나만", thread.call_count == 1 and thread.call_args.kwargs["daemon"] is True)


def test_api():
    print("\n5. API")
    reset_state()
    anon = fa.app.test_client()
    with mock.patch.object(bs, "start_manual_backup") as start:
        codes = [anon.get("/api/backup/status").status_code, anon.post("/api/backup/run").status_code]
    check("비로그인 401, 실행 안 됨", codes == [401, 401] and start.call_count == 0, codes)
    client = fa.app.test_client()
    client.set_cookie("vwap_session", VwapCrypto.generate_session_token("admin"))
    with mock.patch.dict(os.environ, ENV):
        r = client.get("/api/backup/status")
    body = r.get_json()
    check("상태 조회, 비밀값 없음", r.status_code == 200 and body["configured"] is True and body["running"] is False
          and not any(s in r.get_data(as_text=True) for s in SECRETS), body)

    release, entered = threading.Event(), threading.Event()

    def slow(passphrase):
        entered.set()
        release.wait(10)
        raise bs.BackupError("테스트")

    with mock.patch.dict(os.environ, ENV), mock.patch.object(bs, "make_backup", slow), contextlib.redirect_stdout(LOG):
        first = client.post("/api/backup/run")
        entered.wait(10)
        second = client.post("/api/backup/run")
        busy = bs.run_backup()
        release.set()
        for t in threading.enumerate():
            if t.name == "backup-manual":
                t.join(10)
    check("동시에 하나만(202 → 409)", (first.status_code, second.status_code, busy) == (202, 409, "busy"),
          (first.status_code, second.status_code, busy))
    check("끝나면 잠금 해제", bs.get_status()["running"] is False and bs.get_status()["last_error"] == "테스트")


def main():
    bs._notifier = lambda message: MESSAGES.append(message) or True
    seed()
    for fn in (test_crypto_and_restore, test_upload, test_skip_and_secrets, test_response_and_disk,
               test_restore_stops_bots, test_schedule, test_api):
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
