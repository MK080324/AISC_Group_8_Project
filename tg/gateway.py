"""Telegram 接收方向（webhook 接收端 + 幂等 + 后台处理）。

两种接法（都要提供，默认走 2）：

2) 给 B 的 import（默认）
   B 的 runtime/server.py 里：
       from tg.gateway import handle_update
       ...
       threading.Thread(target=handle_update, args=(update,)).start()
   handle_update(update_dict) -> str  返回一段简短状态说明。

1) 独立跑法（备用）
   python3 tg/gateway.py
   自己起 HTTP 服务监听 AISC_PORT（默认 8788），
   POST /tg/webhook 收到 Telegram 的 update 后立刻 200，
   丢后台线程跑 handle_update；POST /wake 同理。

处理链（handle_update 内部）：
  1. 幂等：update_id 去重（sqlite，唯一键，跨进程可靠）
  2. 解析：Update 里最多只有一个内容字段，逐个判断，不假定 message 存在
  3. 只处理文本：message.text；带 caption 的（图片/文件说明文字）当文本处理
     其它类型（photo/video/audio/voice/document/sticker/...）安静忽略
  4. callback_query：必须调 answerCallbackQuery（否则用户端按钮一直转圈），然后忽略
  5. 取回复：调 agent，再经 tools/tg_call.py 的 tg_call 发回 Telegram
"""

import json
import os
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Dict, Optional, Tuple

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tg.client import TelegramError, answer_callback_query, call, mask_token  # noqa: E402

# 幂等表路径
DEDUP_DB_PATH = os.path.join(_PROJECT_ROOT, "state", "tg_updates.sqlite")

# runtime（agent 宿主）地址
DEFAULT_RUNTIME_URL = "http://127.0.0.1:8788"
DEFAULT_AGENT_PATH = "/agent"

# webhook secret（可选）：Telegram 会在每个请求带 X-Telegram-Bot-Api-Secret-Token
SECRET_ENV_NAMES = ("AISC_WEBHOOK_SECRET", "TELEGRAM_WEBHOOK_SECRET")


# --------------------------------------------------------------------------
# 幂等去重（sqlite，唯一键）
# --------------------------------------------------------------------------
_dedup_lock = threading.Lock()
_dedup_conn: Optional[sqlite3.Connection] = None


def _get_dedup_conn() -> sqlite3.Connection:
    """打开（并初始化）去重表。

    用 sqlite 而不是内存集合：webhook 可能重复投递，
    而 gateway 和 runtime 是不同进程，内存集合不共享也不持久。
    """
    global _dedup_conn
    with _dedup_lock:
        if _dedup_conn is None:
            directory = os.path.dirname(DEDUP_DB_PATH)
            if directory and not os.path.isdir(directory):
                os.makedirs(directory)
            conn = sqlite3.connect(DEDUP_DB_PATH, timeout=10)
            # check_same_thread=False：后台线程要用；靠 _dedup_lock 串行化
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS seen_updates ("
                "update_id INTEGER PRIMARY KEY,"
                "seen_at REAL NOT NULL)"
            )
            conn.commit()
            _dedup_conn = conn
        return _dedup_conn


def mark_update_seen(update_id: int) -> bool:
    """标记 update_id 已处理。

    返回 True = 第一次见到（应该处理）；False = 重复投递（跳过）。
    """
    if update_id is None:
        return True
    conn = _get_dedup_conn()
    with _dedup_lock:
        try:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO seen_updates (update_id, seen_at) VALUES (?, ?)",
                (int(update_id), time.time()),
            )
            conn.commit()
        except sqlite3.Error:
            # 去重表坏了不能把消息处理流程带崩，放行
            return True
        return cursor.rowcount > 0


def reset_dedup_db() -> None:
    """清空去重表（自测 / 排障用）。"""
    conn = _get_dedup_conn()
    with _dedup_lock:
        conn.execute("DELETE FROM seen_updates")
        conn.commit()


# --------------------------------------------------------------------------
# Update 解析
# --------------------------------------------------------------------------
# 非文本内容字段：安静忽略（用户只要求支持文本）
NON_TEXT_KEYS = (
    "photo",
    "video",
    "audio",
    "voice",
    "document",
    "sticker",
    "animation",
    "location",
    "contact",
    "poll",
    "venue",
    "video_note",
    "sticker",
    "dice",
    "game",
    "story",
    "invoice",
    "successful_payment",
    "new_chat_members",
    "left_chat_member",
    "pinned_message",
    "web_app_data",
)


class ParsedUpdate(object):
    """解析结果。

    kind: "text" | "callback" | "ignored"
    """

    def __init__(
        self,
        kind: str,
        chat_id: Optional[int] = None,
        text: str = "",
        callback_query_id: str = "",
        reason: str = "",
    ) -> None:
        self.kind = kind
        self.chat_id = chat_id
        self.text = text
        self.callback_query_id = callback_query_id
        self.reason = reason

    def __repr__(self) -> str:
        return "ParsedUpdate(kind=%r, chat_id=%r, text=%r, reason=%r)" % (
            self.kind,
            self.chat_id,
            self.text[:40],
            self.reason,
        )


def parse_update(update: Dict[str, Any]) -> ParsedUpdate:
    """把 Telegram 的 Update 解析成我们要处理的东西。

    Update 里最多只有一个内容字段，所以逐个判断，不能假定 message 一定存在。
    """
    if not isinstance(update, dict):
        return ParsedUpdate("ignored", reason="update 不是 dict")

    # callback_query 要先判：它没有 message，而且必须回 answerCallbackQuery
    if "callback_query" in update:
        query = update.get("callback_query") or {}
        query_id = str(query.get("id") or "")
        return ParsedUpdate("callback", callback_query_id=query_id, reason="callback_query")

    # message / edited_message / channel_post 等都可能是 message 形状
    message: Optional[Dict[str, Any]] = None
    for key in ("message", "edited_message", "channel_post", "edited_channel_post"):
        candidate = update.get(key)
        if isinstance(candidate, dict):
            message = candidate
            break

    if message is None:
        # 其它类型的 update（inline_query / chat_member / poll_answer ...）本项目不处理
        return ParsedUpdate("ignored", reason="没有 message 字段")

    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return ParsedUpdate("ignored", reason="message 没有 chat.id")

    # 1) 纯文本
    text = message.get("text")
    if isinstance(text, str) and text.strip():
        return ParsedUpdate("text", chat_id=int(chat_id), text=text)

    # 2) 带 caption 的（图片/文件/视频等的说明文字）当文本处理
    caption = message.get("caption")
    if isinstance(caption, str) and caption.strip():
        return ParsedUpdate("text", chat_id=int(chat_id), text=caption)

    # 3) 其它类型：安静忽略
    for key in NON_TEXT_KEYS:
        if key in message:
            return ParsedUpdate("ignored", chat_id=int(chat_id), reason="非文本消息：%s" % key)
    return ParsedUpdate("ignored", chat_id=int(chat_id), reason="空消息")


# --------------------------------------------------------------------------
# 调 agent（拿回复）
# --------------------------------------------------------------------------
AgentHandler = Callable[[int, str], str]

_agent_handler: Optional[AgentHandler] = None
_agent_lock = threading.Lock()


def set_agent_handler(handler: Optional[AgentHandler]) -> None:
    """注册 agent 回调（B 在自己的 server 里 import 本模块后调一次）。

    handler(chat_id, text) -> str  返回给用户看的文字。
    """
    global _agent_handler
    with _agent_lock:
        _agent_handler = handler


def get_agent_handler() -> Optional[AgentHandler]:
    with _agent_lock:
        return _agent_handler


def _runtime_url() -> str:
    return os.environ.get("AISC_RUNTIME_URL", DEFAULT_RUNTIME_URL).rstrip("/")


def _agent_path() -> str:
    return os.environ.get("AISC_AGENT_PATH", DEFAULT_AGENT_PATH)


def call_agent(chat_id: int, text: str, timeout: int = 180) -> str:
    """拿 agent 的回复。

    优先用注册进来的 handler（B 进程内直连，最省事）；
    没有就 HTTP 问 runtime 的 /agent。
    """
    handler = get_agent_handler()
    if handler is not None:
        return handler(chat_id, text)

    url = "%s%s" % (_runtime_url(), _agent_path())
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError("runtime 返回 HTTP %s" % exc.code)
    except urllib.error.URLError as exc:
        raise RuntimeError("runtime 连不上：%s" % exc.reason)
    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, dict):
        for key in ("reply", "text", "result"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return value
    if isinstance(data, str):
        return data
    return ""


# --------------------------------------------------------------------------
# 核心：handle_update
# --------------------------------------------------------------------------
def handle_update(update: Dict[str, Any], agent: Optional[AgentHandler] = None) -> str:
    """处理一条 Telegram update。

    返回一段简短状态说明（给调用方看，不给最终用户）。
    agent 参数可覆盖全局注册的 agent handler。
    """
    if not isinstance(update, dict):
        return "忽略：update 不是 dict"

    update_id = update.get("update_id")
    if update_id is not None:
        if not mark_update_seen(int(update_id)):
            return "跳过：update_id %s 重复投递" % update_id

    parsed = parse_update(update)

    # callback_query：必须回，否则用户端按钮一直转圈
    if parsed.kind == "callback":
        if parsed.callback_query_id:
            try:
                answer_callback_query(parsed.callback_query_id)
            except TelegramError as exc:
                return "callback_query 回答失败：%s" % exc
        return "已回 answerCallbackQuery 并忽略 callback_query"

    if parsed.kind != "text":
        return "忽略：%s" % (parsed.reason or "非文本内容")

    chat_id = parsed.chat_id
    text = parsed.text
    if chat_id is None or not text:
        return "忽略：缺少 chat_id 或文本"

    try:
        if agent is not None:
            reply = agent(chat_id, text)
        else:
            reply = call_agent(chat_id, text)
    except Exception as exc:
        # agent 挂了不能把整个流程带崩（更不能让 Telegram 重试风暴）
        detail = "%s: %s" % (type(exc).__name__, exc)
        try:
            _safe_tg_call(chat_id, "The backend is unavailable right now, please try again later.")
        except Exception:
            pass
        return "处理失败：%s" % detail

    if not reply:
        reply = "(no content)"

    try:
        sent = _safe_tg_call(chat_id, reply)
    except Exception as exc:
        return "回复失败：%s: %s" % (type(exc).__name__, exc)
    return "已回复 chat_id=%s：%s" % (chat_id, sent)


def _safe_tg_call(chat_id: int, text: str) -> str:
    """调用 tools/tg_call.py 的 tg_call（延迟 import，避免循环依赖）。"""
    from tools.tg_call import tg_call

    return tg_call(chat_id=chat_id, text=text)


def _default_chat_id() -> Optional[int]:
    """默认 chat_id（契约里的 TELEGRAM_DEFAULT_CHAT_ID）。"""
    for name in ("TELEGRAM_DEFAULT_CHAT_ID", "AISC_DEFAULT_CHAT_ID"):
        raw = os.environ.get(name)
        if raw and raw.strip():
            try:
                return int(raw.strip())
            except ValueError:
                continue
    return None


def handle_wake(body: Dict[str, Any]) -> str:
    """POST /wake 的处理逻辑：{"task": "...", "chat_id": 12345}。

    chat_id 缺省用配置里的默认 chat。
    """
    if not isinstance(body, dict):
        return "忽略：body 不是 dict"
    task = str(body.get("task") or "").strip()
    if not task:
        return "忽略：没有 task"
    chat_id = body.get("chat_id")
    try:
        chat_id = int(chat_id) if chat_id is not None else None
    except (TypeError, ValueError):
        chat_id = None
    if chat_id is None:
        chat_id = _default_chat_id()
    if chat_id is None:
        return "忽略：没有 chat_id，也没配 TELEGRAM_DEFAULT_CHAT_ID"

    try:
        reply = call_agent(chat_id, task)
    except Exception as exc:
        return "wake 失败：%s: %s" % (type(exc).__name__, exc)

    from tools.tg_call import tg_call

    return tg_call(chat_id=chat_id, text=reply)


# --------------------------------------------------------------------------
# 独立 HTTP 服务（接法 1）
# --------------------------------------------------------------------------
# 独立跑法有两种工作模式（环境变量 AISC_TG_MODE）：
#   "forward"（默认）：收到 update 原样转发给 runtime 的 /tg/webhook，
#                      runtime（B 那边）负责解析、幂等、调 agent、回消息
#   "local"          ：本进程里跑完整流程（解析 + 幂等 + 调 agent + tg_call 回消息），
#                      用于本地调试，或者 runtime 只有一个 /agent 端点的情况
FORWARD_ENV_NAME = "AISC_TG_MODE"
DEFAULT_RUNTIME_WEBHOOK_PATH = "/tg/webhook"
DEFAULT_RUNTIME_WAKE_PATH = "/wake"


def _mode() -> str:
    value = os.environ.get(FORWARD_ENV_NAME, "forward").strip().lower()
    return value if value in ("forward", "local") else "forward"


def _runtime_webhook_path() -> str:
    return os.environ.get("AISC_RUNTIME_WEBHOOK_PATH", DEFAULT_RUNTIME_WEBHOOK_PATH)


def _runtime_wake_path() -> str:
    return os.environ.get("AISC_RUNTIME_WAKE_PATH", DEFAULT_RUNTIME_WAKE_PATH)


def _post_json_to(url: str, payload: Dict[str, Any], timeout: int = 30) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError("runtime 返回 HTTP %s" % exc.code)
    except urllib.error.URLError as exc:
        raise RuntimeError("runtime 连不上：%s" % exc.reason)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def forward_update_to_runtime(update: Dict[str, Any]) -> str:
    """把原始 update 转发给 runtime 的 /tg/webhook（独立跑法，默认模式）。"""
    url = "%s%s" % (_runtime_url(), _runtime_webhook_path())
    _post_json_to(url, update)
    return "已转发给 runtime %s" % mask_token(url)


def forward_wake_to_runtime(body: Dict[str, Any]) -> str:
    """把 /wake 请求转发给 runtime（独立跑法，默认模式）。"""
    url = "%s%s" % (_runtime_url(), _runtime_wake_path())
    _post_json_to(url, body)
    return "已转发给 runtime %s" % mask_token(url)


def _check_secret(headers: Any) -> bool:
    """校验 X-Telegram-Bot-Api-Secret-Token。"""
    expected = ""
    for name in SECRET_ENV_NAMES:
        value = os.environ.get(name)
        if value:
            expected = value.strip()
            break
    if not expected:
        return True  # 没配就不校验
    got = headers.get("X-Telegram-Bot-Api-Secret-Token")
    return bool(got) and got == expected


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self, status: int = 200, body: str = "") -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path = self.path.split("?")[0]

        if not _check_secret(self.headers):
            self._respond(403, '{"ok":false,"error":"bad secret"}')
            return

        if path in ("/tg/webhook", "/webhook"):
            # 必须立刻 200，否则 Telegram 会重试
            self._respond(200, '{"ok":true}')
            try:
                update = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                update = {}
            thread = threading.Thread(target=_run_update, args=(update,), daemon=True)
            thread.start()
            return

        if path == "/wake":
            self._respond(200, '{"ok":true}')
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                body = {}
            thread = threading.Thread(target=_run_wake, args=(body,), daemon=True)
            thread.start()
            return

        self._respond(404, '{"ok":false,"error":"not found"}')

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] == "/healthz":
            self._respond(200, '{"ok":true}')
            return
        self._respond(404, '{"ok":false,"error":"not found"}')

    def log_message(self, fmt: str, *args: Any) -> None:
        # 默认实现会往 stderr 打访问日志；这里自己控制，别把 secret 之类打出去
        pass


def _run_update(update: Dict[str, Any]) -> None:
    try:
        if _mode() == "forward":
            status = forward_update_to_runtime(update)
        else:
            status = handle_update(update)
        sys.stderr.write("[tg-gateway] update_id=%s %s\n" % (update.get("update_id"), status))
    except Exception:
        sys.stderr.write("[tg-gateway] 处理 update 崩了：\n%s\n" % traceback.format_exc())
    sys.stderr.flush()


def _run_wake(body: Dict[str, Any]) -> None:
    try:
        if _mode() == "forward":
            status = forward_wake_to_runtime(body)
        else:
            status = handle_wake(body)
        sys.stderr.write("[tg-gateway] wake %s\n" % status)
    except Exception:
        sys.stderr.write("[tg-gateway] 处理 wake 崩了：\n%s\n" % traceback.format_exc())
    sys.stderr.flush()


def serve(port: Optional[int] = None, host: str = "0.0.0.0") -> None:
    """独立跑法：起 HTTP 服务。

    默认 forward 模式：把 update 转发给 runtime 的 /tg/webhook。
    """
    if port is None:
        port = int(os.environ.get("AISC_PORT", "8788"))
    server = HTTPServer((host, port), _Handler)
    sys.stderr.write("[tg-gateway] listening on %s:%s（mode=%s）\n" % (host, port, _mode()))
    sys.stderr.write("[tg-gateway] 转发目标：%s%s\n" % (mask_token(_runtime_url()), _runtime_webhook_path()))
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.path.insert(0, _PROJECT_ROOT)
        from tg import selftest

        sys.exit(selftest.run())
    serve()
