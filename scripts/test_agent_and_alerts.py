"""
자가 진단 에이전트 · 일반 대화 모델 설정 · 구독 만료 알림 검증. 네트워크 없이 임시 폴더에서 실행합니다.

실행:  python scripts/test_agent_and_alerts.py
"""
import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
from datetime import date, timedelta
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (PROJECT_ROOT, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dotenv  # noqa: E402
dotenv.load_dotenv = lambda *a, **k: False  # 테스트는 .env 를 읽지 않음

import test_vwap_reliability as h  # noqa: E402  (운영 data/ 해시)

NET_ATTEMPTS = []
_connect = socket.socket.connect


def _guarded_connect(self, address, *a, **k):
    if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1") and address[1] != 5000:
        return _connect(self, address, *a, **k)
    NET_ATTEMPTS.append(address)
    raise OSError("테스트: 네트워크 금지")


socket.socket.connect = _guarded_connect

import config.config_manager as conf  # noqa: E402
TMP = tempfile.mkdtemp(prefix="agent_alert_test_")
conf.MODEL_FILE = os.path.join(TMP, "model_config.json")

import butler_agent as ba  # noqa: E402
import core.agent_manager as am  # noqa: E402
import core.ai.service as ai  # noqa: E402
import core.subscription.service as sub  # noqa: E402

am.AGENT_CONFIG_PATH = os.path.join(TMP, "agent_config.json")
sub.SUBSCRIPTIONS_FILE = os.path.join(TMP, "subscriptions.yaml")
sub.USERS_FILE = os.path.join(TMP, "users.yaml")
check = h.check


def test_agent():
    print("\n1. 자가 진단")
    log = os.path.join(TMP, "butler-error.log")
    sent, prompts = [], []

    async def fake_ask(prompt):
        prompts.append(prompt)
        return "원인 진단"

    def append(text, mode="ab"):
        with open(log, mode) as f:
            f.write(text.encode("utf-8"))

    with mock.patch.object(ba, "LOG_PATH", log), mock.patch.object(ba, "ask_gemini", fake_ask), \
            mock.patch.object(ba.ButlerAgent, "send_discord", lambda self, content, channel_id=None: sent.append(content) or True):
        append("old line\n")
        agent = ba.ButlerAgent()
        run = lambda: asyncio.run(agent.analyze_logs())  # noqa: E731

        append("10:00:01 ValueError: bad thing 1\n")
        run()
        check("오류 → 진단 보고 1회", len(sent) == 1 and len(prompts) == 1)
        check("보고 문구: 자동 수정 없음, 승인 유도 없음", "자동 수정은 하지 않습니다" in sent[0] and "PC 에서 수정하세요" in sent[0]
              and "승인" not in sent[0], sent[0])
        append("10:05:09 ValueError: bad thing 2\n")
        run()
        check("같은 오류 반복은 다시 보고하지 않음", len(sent) == 1)
        with mock.patch.object(ba.time, "monotonic", return_value=ba.time.monotonic() + ba.REPORT_REPEAT_SEC + 1):
            append("16:05:09 ValueError: bad thing 3\n")
            run()
        check("6시간이 지나면 다시 보고", len(sent) == 2)

        append("KeyError: new\n", mode="wb")
        run()
        check("로그가 작아지면(회전) 처음부터 읽음", len(sent) == 3 and "KeyError: new" in prompts[-1], prompts[-1][-100:])

        start = agent.last_log_size
        append("x" * (200 * 1024) + "\n")
        run()
        check("한 번에 최대 64KB 만 읽음", agent.last_log_size - start == ba.LOG_READ_LIMIT, agent.last_log_size - start)

    for label, send_ok, answer in (("전송 실패", False, "원인"), ("AI 응답 없음", True, ai.AI_NO_RESPONSE)):
        reports = []

        async def reply(prompt, answer=answer):
            return answer

        with mock.patch.object(ba, "LOG_PATH", log), mock.patch.object(ba, "ask_gemini", reply), \
                mock.patch.object(ba.ButlerAgent, "send_discord",
                                  lambda self, content, channel_id=None: reports.append(content) or send_ok):
            agent = ba.ButlerAgent()
            append("OSError: again\n")
            asyncio.run(agent.analyze_logs())
        check(f"{label} → 보고함으로 기록하지 않음", agent.reported_errors == {}
              and len(reports) == (0 if answer == ai.AI_NO_RESPONSE else 1), (agent.reported_errors, reports))

    before = am.load_agent_config()
    with mock.patch.object(conf.json, "dump", side_effect=OSError("disk")):
        try:
            am.save_agent_config({"pending_actions": []})
        except OSError:
            pass
    check("에이전트 설정 저장 실패해도 기존 파일 유지", am.load_agent_config() == before)

    for i in range(60):
        am.add_pending_action("SELF_HEALING", str(i))
    actions = am.load_agent_config()["pending_actions"]
    check("pending_actions 는 최근 50개", len(actions) == 50 and actions[-1]["details"] == "59" and actions[0]["details"] == "10")

    config = am.load_agent_config()
    config["pending_actions"][-1]["status"] = "approved"
    am.save_agent_config(config)
    sent.clear()
    with mock.patch.object(subprocess, "run") as run_cmd, mock.patch.object(subprocess, "Popen") as popen, \
            mock.patch.object(ba.ButlerAgent, "send_discord", lambda self, *a, **k: sent.append(a)):
        asyncio.run(ba.ButlerAgent().process_pending_actions())
    check("남아 있던 approved 항목: 재시작·완료 알림 없음", run_cmd.call_count == 0 and popen.call_count == 0 and not sent
          and am.load_agent_config()["pending_actions"][-1]["status"] == "acknowledged")
    action_id = am.load_agent_config()["pending_actions"][-1]["id"]
    check("!승인 은 확인 처리 상태만 바꿈", am.resolve_action(action_id)["status"] == "acknowledged")


def test_resend():
    print("\n1-2. 진단 재전송")
    log = os.path.join(TMP, "resend.log")
    open(log, "wb").close()
    sent, prompts, online = [], [], [False]

    async def fake_ask(prompt):
        prompts.append(prompt)
        return "원인"

    def send(self, content, channel_id=None):
        sent.append(content)
        return online[0]

    def append(text):
        with open(log, "ab") as f:
            f.write(text.encode("utf-8"))

    with mock.patch.object(ba, "LOG_PATH", log), mock.patch.object(ba, "ask_gemini", fake_ask), \
            mock.patch.object(ba.ButlerAgent, "send_discord", send):
        agent = ba.ButlerAgent()
        run = lambda: asyncio.run(agent.analyze_logs())  # noqa: E731
        append("ValueError: once\n")
        run()
        append("ValueError: once\n")
        run()
        check("대기 중인 같은 오류는 AI 를 다시 부르지 않음", len(prompts) == 1 and len(agent.unsent) == 1)
        online[0] = True
        run()
        check("새 로그가 없어도 다시 보내고 기록", len(sent) == 3 and sent[-1] == sent[0] and not agent.unsent
              and len(agent.reported_errors) == 1 and len(prompts) == 1, (len(sent), agent.unsent))

        online[0] = False
        sent.clear()
        append("KeyError: lost\n")
        for _ in range(10):
            run()
        check("재전송은 최대 5번", len(sent) == 1 + ba.RESEND_MAX_TRIES and not agent.unsent, len(sent))

        with mock.patch.object(ba, "RESEND_MAX_TRIES", 1000):  # 만료 없이 쌓아 보관 상한만 확인
            for i in range(ba.RESEND_MAX_ITEMS + 3):
                append(f"Error kind {chr(65 + i)}\n")
                run()
        check("보관은 최대 10건", len(agent.unsent) == ba.RESEND_MAX_ITEMS, len(agent.unsent))


def test_model():
    print("\n2. 모델 설정 즉시 적용")
    urls = []

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self):
            return {"candidates": [{"content": {"parts": [{"text": '{"intent": "CHAT"}'}]}}]}

    class Session(Response):
        def post(self, url, **kw):
            urls.append(url)
            return Response()

    with mock.patch.object(ai.aiohttp, "ClientSession", Session):
        for model in ("model-a", "model-b"):
            conf.save_model_name(model)
            asyncio.run(ai.ask_gemini("hi"))
            asyncio.run(ai.analyze_intent("hi"))
    check("저장한 모델이 다음 호출부터 바로 쓰임",
          [u.split("/models/")[1].split(":")[0] for u in urls] == ["model-a"] * 2 + ["model-b"] * 2, len(urls))


class Response200:
    status_code = 200


def make_service(discord_ok=True):
    channel = mock.Mock()
    channel.send = mock.AsyncMock(side_effect=None if discord_ok else RuntimeError("x"))
    client = mock.Mock()
    client.get_channel.return_value = channel
    return sub.SubscriptionService(telegram_token="t", discord_client=client, chat_channel_id=1), channel


def seed(items):
    sub.save_yaml(sub.USERS_FILE, {"users": [{"id": "u", "telegram_chat_id": "1"}]})
    sub.save_yaml(sub.SUBSCRIPTIONS_FILE, {"subscriptions": {"u": items}})


def item(name, days, sent=None):
    return {"name": name, "price": 1, "end_date": (date.today() + timedelta(days=days)).isoformat(),
            "notify_sent": list(sent or [])}


def saved():
    return sub.load_yaml(sub.SUBSCRIPTIONS_FILE)["subscriptions"]["u"]


def test_subscription():
    print("\n3. 구독 만료 알림")
    seed([item("a", 7)])
    service, channel = make_service(discord_ok=False)
    with mock.patch.object(sub.requests, "post", side_effect=OSError("x")):
        asyncio.run(service.send_notifications_async())
    check("둘 다 실패 → 기록 안 함(다음 주기 재시도)", saved()[0]["notify_sent"] == [] and channel.send.await_count == 1)
    bad = mock.Mock(status_code=403)
    with mock.patch.object(sub.requests, "post", return_value=bad):
        asyncio.run(service.send_notifications_async())
    check("텔레그램 HTTP 오류는 실패", saved()[0]["notify_sent"] == [])

    threads = []

    def post(*a, **k):
        threads.append(threading.current_thread())
        return Response200()

    with mock.patch.object(sub.requests, "post", post):
        asyncio.run(service.send_notifications_async())
    check("텔레그램만 성공해도 기록, 별도 스레드에서 전송", saved()[0]["notify_sent"] == [30, 7]
          and threads and threads[0] is not threading.main_thread(), saved())

    seed([item("a", 7)])
    service, channel = make_service()
    with mock.patch.object(sub.requests, "post", side_effect=OSError("x")):
        asyncio.run(service.send_notifications_async())
        asyncio.run(service.send_notifications_async())
    check("디스코드만 성공해도 기록, 중복 없음", saved()[0]["notify_sent"] == [30, 7] and channel.send.await_count == 1)

    seed([item("late", 5), item("one", 1, ["30d", "7d"]), item("today_done", 0, ["0d"]), item("expired", -2, [30, 7, 1]),
          item("old1", -40), item("old2", -200, ["30d"]), item("old3", -4, [30]), item("future", 45),
          item("yesterday_done", -1, [30, 7, 1, 0])])
    notes = service.check_notifications()
    names = [n["message"].split("'")[1] for n in notes]
    check("지난 기준은 가장 급한 것 하나만, 만료 3일 넘은 항목은 알리지 않음", names == ["late", "one", "expired"], names)
    check("문구: 남은 일수·만료 지남", "5일 남았습니다" in notes[0]["message"] and "2일 전에 만료" in notes[2]["message"])
    with mock.patch.object(sub.requests, "post", return_value=Response200()):
        asyncio.run(service.send_notifications_async())
    data = {x["name"]: x["notify_sent"] for x in saved()}
    check("지나간 기준도 함께 보냄 처리, 문자열 형식 유지", data["late"] == [30, 7] and data["one"] == ["30d", "7d", 1]
          and data["expired"] == [30, 7, 1, 0] and data["old1"] == [], data)
    check("다시 실행하면 보낼 것 없음", service.check_notifications() == [])

    seed([item("a", 7)])

    async def add_while_sending(message):
        current = saved() + [item("new", 100)]
        sub.save_yaml(sub.SUBSCRIPTIONS_FILE, {"subscriptions": {"u": current}})

    channel.send = mock.AsyncMock(side_effect=add_while_sending)
    with mock.patch.object(sub.requests, "post", return_value=Response200()):
        asyncio.run(service.send_notifications_async())
    check("전송 중에 바뀐 내용을 덮어쓰지 않음", [x["name"] for x in saved()] == ["a", "new"], saved())

    before = open(sub.SUBSCRIPTIONS_FILE, "rb").read()
    with mock.patch.object(sub.os, "replace", side_effect=OSError("disk")):
        try:
            sub.save_yaml(sub.SUBSCRIPTIONS_FILE, {"subscriptions": {}})
        except OSError:
            pass
    check("저장 실패해도 기존 YAML 유지, 임시 파일 없음", open(sub.SUBSCRIPTIONS_FILE, "rb").read() == before
          and not [n for n in os.listdir(TMP) if n.endswith(".tmp")])


def main():
    for fn in (test_agent, test_resend, test_model, test_subscription):
        try:
            fn()
        except Exception:
            h.RESULTS.append((fn.__name__ + " (예외)", False))
            traceback.print_exc()
    print("\n4. 안전")
    check("외부 네트워크 연결 시도 0회", not NET_ATTEMPTS, NET_ATTEMPTS[:3])
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(h.TMP_DIR, ignore_errors=True)
    check("운영 data/ 파일 변경 없음", h._hash_dir(h.REAL_DATA_DIR) == h.REAL_DATA_HASH_BEFORE)
    passed = sum(1 for _, ok in h.RESULTS if ok)
    print(f"\n 결과: {passed}/{len(h.RESULTS)} 통과")
    sys.exit(0 if passed == len(h.RESULTS) else 1)


if __name__ == "__main__":
    main()
