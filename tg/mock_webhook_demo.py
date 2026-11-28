"""mock webhook 全流程演示（不联网、不烧钱）。

模拟：
  Telegram --POST /tg/webhook--> 我们的 gateway
    -> 立刻 200
    -> 后台线程解析 update -> 调 agent（假的）-> tg_call 发回（假的 HTTP）
  Telegram --POST /wake--> gateway -> 立刻 200 -> 后台跑 task

跑法：python3 tg/mock_webhook_demo.py
"""

import json
import os
import sys
import threading
import time

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

os.environ.setdefault("AISC_TG_BOT_TOKEN", "000000000:PLACEHOLDER_TOKEN_FOR_SELFTEST_NOT_REAL")
# 本地跑完整流程（解析 + 幂等 + agent + tg_call），不转发给 runtime
os.environ["AISC_TG_MODE"] = "local"

from tg import client as tg_client  # noqa: E402
from tg import gateway as tg_gateway  # noqa: E402


class FakeTelegram(object):
    """假的 Telegram API：记录所有调用，不联网。"""

    def __init__(self) -> None:
        self.calls = []

    def __call__(self, req, timeout):
        method = req.get_full_url().rsplit("/", 1)[-1]
        body = req.data
        if isinstance(body, bytes):
            payload = json.loads(body.decode("utf-8"))
        else:
            payload = "<multipart>"
        self.calls.append((method, payload))
        print("    -> Telegram API %s  %s" % (method, json.dumps(payload, ensure_ascii=False)[:160]))
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": len(self.calls), "text": payload.get("text")}}
        return {"ok": True, "result": True}


def fake_agent(chat_id, text):
    print("    -> agent(chat_id=%s, text=%r) 开始思考" % (chat_id, text))
    return "收到你说：%s" % text


def post(url_path, body_dict, port):
    """用真实 HTTP 打自己的 gateway（localhost，不出网）。"""
    import urllib.request

    body = json.dumps(body_dict).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port, url_path),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.time()
    with urllib.request.urlopen(req, timeout=5) as resp:
        payload = resp.read().decode("utf-8")
    return resp.status, payload, time.time() - started


def main():
    import tempfile

    from http.server import HTTPServer

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-demo-")
    tg_gateway.DEDUP_DB_PATH = os.path.join(tmpdir, "dedup.sqlite")

    fake = FakeTelegram()
    tg_client._do_request = fake
    tg_gateway.set_agent_handler(fake_agent)

    port = 18788
    server = HTTPServer(("127.0.0.1", port), tg_gateway._Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)
    print("gateway 起在 127.0.0.1:%d\n" % port)

    try:
        # ---- 1. 普通文本消息 ----
        print("[1] Telegram 发来一条文本消息")
        update = {
            "update_id": 900001,
            "message": {
                "message_id": 1,
                "from": {"id": 555111222, "is_bot": False, "first_name": "Ann"},
                "chat": {"id": 555111222, "type": "private", "first_name": "Ann"},
                "date": 1767225600,
                "text": "今天天气怎么样",
            },
        }
        status, body, elapsed = post("/tg/webhook", update, port)
        print("    <- HTTP %s %s  (%.3fs 立刻返回)" % (status, body, elapsed))
        time.sleep(0.4)

        # ---- 2. 重复投递同一个 update ----
        print("\n[2] Telegram 重复投递同一个 update（模拟 webhook 重试）")
        status, body, elapsed = post("/tg/webhook", update, port)
        print("    <- HTTP %s %s  (%.3fs)" % (status, body, elapsed))
        time.sleep(0.4)

        # ---- 3. 图片消息（带 caption） ----
        print("\n[3] 用户发了一张图，带 caption")
        update_photo = {
            "update_id": 900002,
            "message": {
                "message_id": 2,
                "chat": {"id": 555111222, "type": "private"},
                "photo": [{"file_id": "AAA", "width": 100, "height": 100}],
                "caption": "这张图里是什么",
            },
        }
        status, body, elapsed = post("/tg/webhook", update_photo, port)
        print("    <- HTTP %s %s  (%.3fs)" % (status, body, elapsed))
        time.sleep(0.4)

        # ---- 4. 纯图片，无 caption（应忽略） ----
        print("\n[4] 用户发了一张图，没有 caption（应忽略）")
        update_nocap = {
            "update_id": 900003,
            "message": {
                "message_id": 3,
                "chat": {"id": 555111222, "type": "private"},
                "photo": [{"file_id": "BBB", "width": 100, "height": 100}],
            },
        }
        status, body, elapsed = post("/tg/webhook", update_nocap, port)
        print("    <- HTTP %s %s  (%.3fs)" % (status, body, elapsed))
        time.sleep(0.4)

        # ---- 5. callback_query ----
        print("\n[5] 用户点了内联按钮（callback_query）")
        update_cb = {
            "update_id": 900004,
            "callback_query": {
                "id": "cbq_777",
                "from": {"id": 555111222, "is_bot": False},
                "chat_instance": "abc",
                "data": "yes",
            },
        }
        status, body, elapsed = post("/tg/webhook", update_cb, port)
        print("    <- HTTP %s %s  (%.3fs)" % (status, body, elapsed))
        time.sleep(0.4)

        # ---- 6. /wake ----
        print("\n[6] launchd 定时唤醒 POST /wake")
        status, body, elapsed = post("/wake", {"task": "汇报一下今天的邮件", "chat_id": 555111222}, port)
        print("    <- HTTP %s %s  (%.3fs)" % (status, body, elapsed))
        time.sleep(0.5)

        print("\n---- Telegram API 调用汇总 ----")
        for method, payload in fake.calls:
            print("  %s  %s" % (method, json.dumps(payload, ensure_ascii=False)[:120]))
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
