"""tg_call —— 发消息 / 发文件给 Telegram（C 独占）。

契约签名：
    tg_call(chat_id: int, text: str = None, file_path: str = None, caption: str = None) -> str

行为：
- text      -> sendMessage
- file_path -> sendDocument（本地文件：图片 / PDF / 任意文件）
  - multipart/form-data 手写上传（tg/multipart.py）
  - 上传成功后缓存返回的 document.file_id；同一文件再发时直接传 file_id，零字节
  - 缓存键 = 绝对路径 + size + mtime（文件变了自动失效）
  - file_id 只对本 bot 有效，所以缓存里额外记一个 bot 指纹（token 的哈希），
    换了 bot / 换了 token 就整份缓存作废，绝不跨 bot 复用
- caption   -> 附件说明，0-1024 字符，超了截断
- 两个都给 -> 先发文件（带 caption），再发 text
- chat_id 缺省 -> 用 TELEGRAM_DEFAULT_CHAT_ID
- 限流节流 -> 同一 chat 每秒最多 1 条，同 chat 的发送排队，间隔 >= 1.1 秒
- 返回一段简短文字说明成功/失败（给模型看）
- 任何返回值和日志里都不许出现 token
"""

import hashlib
import json
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

# 允许 `from tools.tg_call import tg_call` 以及 `import tg_call` 两种用法
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tg.client import TelegramError, call  # noqa: E402

# The shared "which chat is this turn for" holder.
try:
    from runtime import current_chat as _current_chat
except Exception:  # noqa: BLE001 -- the tools dir may be loaded standalone
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from runtime import current_chat as _current_chat

# 默认 chat_id 的环境变量名（契约里的名字）
DEFAULT_CHAT_ENV_NAMES = ("TELEGRAM_DEFAULT_CHAT_ID", "AISC_DEFAULT_CHAT_ID")

# file_id 缓存文件
FILEID_CACHE_PATH = os.path.join(_PROJECT_ROOT, "state", "tg_fileids.json")

# 同一 chat 的最小发送间隔（秒）。官方限制 1 条/秒，取 1.1 留点余量。
MIN_SEND_INTERVAL = 1.1

# 附件说明上限（官方 sendDocument.caption: 0-1024）
CAPTION_LIMIT = 1024


# --------------------------------------------------------------------------
# 节流：同一 chat 的发送排队，间隔 >= MIN_SEND_INTERVAL
# --------------------------------------------------------------------------
class _Throttle(object):
    """按 chat_id 分开的节流器。

    每个 chat 一把锁：同 chat 串行（保证间隔），不同 chat 并行。
    """

    def __init__(self, interval: float = MIN_SEND_INTERVAL) -> None:
        self._interval = interval
        self._guard = threading.Lock()
        self._locks: Dict[Any, threading.Lock] = {}
        self._last: Dict[Any, float] = {}

    def _lock_for(self, chat_id: Any) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[chat_id] = lock
            return lock

    def wait_turn(self, chat_id: Any) -> float:
        """占用 chat_id 的发送时隙，返回实际等待秒数。"""
        lock = self._lock_for(chat_id)
        with lock:
            now = time.monotonic()
            last = self._last.get(chat_id)
            waited = 0.0
            if last is not None:
                gap = self._interval - (now - last)
                if gap > 0:
                    time.sleep(gap)
                    waited = gap
                    now = time.monotonic()
            self._last[chat_id] = now
            return waited


_throttle = _Throttle()


# --------------------------------------------------------------------------
# file_id 缓存
# --------------------------------------------------------------------------
_cache_guard = threading.Lock()


def _bot_fingerprint() -> str:
    """bot 指纹：token 的 sha256 前 16 位。

    只用来判断「file_id 是不是本 bot 的」，不泄露 token 本身。
    """
    from tg.client import get_token

    try:
        token = get_token()
    except TelegramError:
        return "no-token"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _cache_key(path: str) -> str:
    """缓存键 = 绝对路径 + size + mtime。文件变了（大小或修改时间变）自动失效。"""
    st = os.stat(path)
    return "%s|%d|%d" % (os.path.abspath(path), st.st_size, int(st.st_mtime))


def _load_cache() -> Dict[str, Any]:
    try:
        with open(FILEID_CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (IOError, OSError, ValueError):
        return {"bot": "", "files": {}}
    if not isinstance(data, dict):
        return {"bot": "", "files": {}}
    data.setdefault("bot", "")
    data.setdefault("files", {})
    return data


def _save_cache(data: Dict[str, Any]) -> None:
    directory = os.path.dirname(FILEID_CACHE_PATH)
    try:
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        tmp = FILEID_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, FILEID_CACHE_PATH)
    except (IOError, OSError):
        # 缓存写失败不影响发送
        pass


def lookup_file_id(file_path: str) -> Optional[str]:
    """查 file_id 缓存。命中返回 file_id，未命中返回 None。"""
    try:
        key = _cache_key(file_path)
    except OSError:
        return None
    bot = _bot_fingerprint()
    with _cache_guard:
        cache = _load_cache()
        if cache.get("bot") != bot:
            # 换了 bot：旧 file_id 对新 bot 无效，整份丢弃
            return None
        entry = cache.get("files", {}).get(key)
        if isinstance(entry, dict):
            return entry.get("file_id")
        return None


def store_file_id(file_path: str, file_id: str) -> None:
    """上传成功后缓存 file_id。"""
    try:
        key = _cache_key(file_path)
    except OSError:
        return
    bot = _bot_fingerprint()
    with _cache_guard:
        cache = _load_cache()
        if cache.get("bot") != bot:
            cache = {"bot": bot, "files": {}}
        cache.setdefault("files", {})[key] = {"file_id": file_id}
        _save_cache(cache)


def clear_file_id_cache() -> None:
    """清空缓存（自测 / 排障用）。"""
    with _cache_guard:
        _save_cache({"bot": _bot_fingerprint(), "files": {}})


# --------------------------------------------------------------------------
# The chat a turn belongs to
# --------------------------------------------------------------------------
# The model does not have to repeat the chat id: when the agent runs a
# turn for a chat, that chat is where the reply goes. Without this the
# model has to remember to pass chat_id, and when it forgets the message
# goes to chat 0 and Telegram answers "chat not found" -- which burns
# the tool budget while the model retries.
# The chat of the current turn lives in runtime.current_chat: the tool
# modules are loaded by file path, so a thread-local kept in this module
# would not be the same object as the one the agent loop sets.
def set_current_chat(chat_id: Any) -> None:
    """Remember which chat the current turn belongs to."""
    _current_chat.set_current_chat(chat_id)


def clear_current_chat() -> None:
    """Forget the current chat (called when the turn is over)."""
    _current_chat.clear_current_chat()


def current_chat() -> Optional[Any]:
    """The chat of the current turn, if there is one."""
    return _current_chat.current_chat()


# --------------------------------------------------------------------------
# 发送
# --------------------------------------------------------------------------
def _resolve_chat_id(chat_id: Optional[int]) -> Optional[Any]:
    """Which chat to send to.

    Order: the explicit argument, then the chat of the current turn,
    then the configured default.
    """
    if chat_id is not None:
        return chat_id
    turn_chat = current_chat()
    if turn_chat is not None:
        return turn_chat
    for name in DEFAULT_CHAT_ENV_NAMES:
        raw = os.environ.get(name)
        if raw and raw.strip():
            try:
                return int(raw.strip())
            except ValueError:
                continue
    return None


def _truncate_caption(caption: str) -> str:
    if len(caption) <= CAPTION_LIMIT:
        return caption
    return caption[:CAPTION_LIMIT]


def _send_text(chat_id: int, text: str) -> str:
    """sendMessage。返回简短说明。"""
    if not text:
        return "Send failed: the text is empty."
    if len(text) > 4096:
        # sendMessage 上限 4096 字符，截断并说明
        text = text[:4096]
    data = call("sendMessage", {"chat_id": chat_id, "text": text})
    message_id = ""
    result = data.get("result")
    if isinstance(result, dict):
        message_id = " message_id=%s" % result.get("message_id")
    return "Sent a text message (chat_id=%s%s)." % (chat_id, message_id)


def _send_document(chat_id: int, file_path: str, caption: Optional[str]) -> str:
    """sendDocument。优先用 file_id 缓存命中（零字节），否则 multipart 上传。"""
    if not os.path.isfile(file_path):
        return "Send failed: the file does not exist: %s" % file_path
    size = os.path.getsize(file_path)
    if size == 0:
        return "Send failed: the file is empty: %s" % file_path

    filename = os.path.basename(file_path)

    cached = lookup_file_id(file_path)
    if cached:
        # file_id 命中：普通 JSON 调用即可，零字节
        payload: Dict[str, Any] = {"chat_id": chat_id, "document": cached}
        if caption:
            payload["caption"] = _truncate_caption(caption)
        call("sendDocument", payload)
        return "Sent a file (file_id reused, zero-byte upload): %s (%d bytes)" % (filename, size)

    payload = {"chat_id": chat_id}
    if caption:
        payload["caption"] = _truncate_caption(caption)
    files = [("document", filename, file_path)]

    try:
        # 首选 attach:// 引用写法（文件部分用独立字段名，参数里给引用）
        data = call("sendDocument", payload, files=files, attach=True)
    except TelegramError as exc:
        if exc.category not in ("bad_request", "not_found"):
            raise
        # 兜底：浏览器上传方式（文件部分直接用参数名 "document" 当字段名）
        data = call("sendDocument", payload, files=files, attach=False)

    result = data.get("result")
    file_id = ""
    if isinstance(result, dict):
        doc = result.get("document")
        if isinstance(doc, dict):
            file_id = doc.get("file_id") or ""
    if file_id:
        store_file_id(file_path, file_id)
    return "Sent a file: %s (%d bytes%s)" % (
        filename,
        size,
        ", file_id cached" if file_id else "",
    )


def send_notice(chat_id: Optional[int] = None, text: str = "") -> Optional[int]:
    """Send a short notice and return the message id, so it can be taken down.

    Used for the transient "searching..." message: it is sent before the
    search runs and deleted once the answer is on its way, so the user is
    left with just the answer.

    Returns None when the notice could not be sent -- the caller then
    simply does not delete anything.
    """
    resolved = _resolve_chat_id(chat_id)
    if resolved is None or not text:
        return None
    try:
        data = call("sendMessage", {"chat_id": resolved, "text": text[:4096]})
    except Exception:
        return None
    result = data.get("result")
    if isinstance(result, dict):
        message_id = result.get("message_id")
        if isinstance(message_id, int):
            return message_id
    return None


def delete_notice(chat_id: Optional[int] = None, message_id: Optional[int] = None) -> bool:
    """Delete a message the bot sent. Returns True when it worked.

    A failure is not an error worth shouting about: the message stays in
    the chat, which is harmless.
    """
    resolved = _resolve_chat_id(chat_id)
    if resolved is None or message_id is None:
        return False
    try:
        data = call("deleteMessage", {"chat_id": resolved, "message_id": message_id})
    except Exception:
        return False
    return bool(data.get("ok"))


def tg_call(
    chat_id: Optional[int] = None,
    text: Optional[str] = None,
    file_path: Optional[str] = None,
    caption: Optional[str] = None,
) -> str:
    """发消息 / 发文件。返回一段简短文字说明成功或失败。"""
    resolved = _resolve_chat_id(chat_id)
    if resolved is None:
        return "Send failed: no chat_id was given and TELEGRAM_DEFAULT_CHAT_ID is not set."
    if not text and not file_path:
        return "Send failed: both text and file_path are empty, nothing to send."

    parts: List[str] = []
    # 契约：两个都给 -> 先发文件（带 caption），再发 text
    # 节流放在每次实际发送之前：发文件和发文字都算一条消息，
    # 官方限制是「同一 chat 每秒 1 条」，所以两个都要各占一个时隙。
    if file_path:
        try:
            _throttle.wait_turn(resolved)
            parts.append(_send_document(resolved, file_path, caption))
        except TelegramError as exc:
            parts.append("发送文件失败：%s" % exc)
            if exc.is_permanent:
                return " ".join(parts) + "（永久错误，不再重试）"
    if text:
        try:
            _throttle.wait_turn(resolved)
            parts.append(_send_text(resolved, text))
        except TelegramError as exc:
            parts.append("发送文字失败：%s" % exc)
            if exc.is_permanent:
                return " ".join(parts) + "（永久错误，不再重试）"
    return " ".join(parts)


def main(argv: Optional[List[str]] = None) -> int:
    """命令行小工具：python3 tools/tg_call.py <chat_id> <text>"""
    args = list(argv if argv is not None else sys.argv[1:])
    if not args:
        print("usage: tg_call.py [chat_id] <text>")
        return 2
    if len(args) >= 2:
        try:
            chat_id = int(args[0])
            text = " ".join(args[1:])
        except ValueError:
            chat_id = None
            text = " ".join(args)
    else:
        chat_id = None
        text = args[0]
    print(tg_call(chat_id=chat_id, text=text))
    return 0


if __name__ == "__main__":
    sys.exit(main())
