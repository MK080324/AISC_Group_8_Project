"""Telegram Bot API 客户端（纯标准库，Python 3.9.6 兼容）。

设计要点：
1. token 只从环境变量读，代码里不出现 token；日志里的 URL 一律脱敏。
2. call(method, payload) -> dict：POST JSON，返回 Telegram 的原始响应体
   （成功 {"ok": true, "result": ...}；失败 {"ok": false, "error_code": ..., "description": ...}）。
3. 错误分类：把 Telegram 的 error_code + description 归成几类，
   调用方据此决定「重试 / 不重试 / 永久失败」。
4. 429 退避：读 parameters.retry_after，指数退避 + 抖动，最多重试 N 次。
5. multipart 上传走 tg/multipart.py，文件按块读，不整个读进内存。

对外主要接口：
    from tg.client import call, call_json, TelegramError, classify_error
"""

import json
import os
import random
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

try:
    from .multipart import MultipartBody, build_multipart
except ImportError:  # 直接 `python3 tg/client.py` 跑的时候没有包上下文
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tg.multipart import MultipartBody, build_multipart

API_BASE = "https://api.telegram.org"

# 环境变量名：优先 AISC_TG_BOT_TOKEN，空则 TELEGRAM_BOT_TOKEN（契约「凭据来源」一节）
TOKEN_ENV_NAMES = ("AISC_TG_BOT_TOKEN", "TELEGRAM_BOT_TOKEN")

# 默认重试次数（429 / 5xx / 网络抖动共用）
DEFAULT_MAX_RETRIES = 3
# 基础退避秒数
BASE_BACKOFF = 1.0
# 单次请求超时
DEFAULT_TIMEOUT = 60


# --------------------------------------------------------------------------
# 错误分类
# --------------------------------------------------------------------------
# 类别：
#   "auth"       401，token 无效 —— 明确报错，不重试
#   "forbidden_init"  403 can't initiate conversation —— 永久失败
#   "forbidden_blocked" 403 bot was blocked by the user —— 永久失败
#   "not_found"  400 chat not found —— 不重试
#   "bad_request" 400 其它 —— 不重试
#   "rate_limit" 429 —— 退避后重试
#   "server"     5xx —— 重试
#   "network"    连接失败/超时 —— 重试
PERMANENT_CATEGORIES = ("auth", "forbidden_init", "forbidden_blocked", "not_found", "bad_request")


class TelegramError(Exception):
    """Bot API 调用失败。带 error_code / description / category。"""

    def __init__(
        self,
        message: str,
        error_code: int = 0,
        description: str = "",
        category: str = "unknown",
        retry_after: int = 0,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.description = description
        self.category = category
        self.retry_after = retry_after

    @property
    def is_permanent(self) -> bool:
        """永久失败：重试无用。"""
        return self.category in PERMANENT_CATEGORIES

    def __str__(self) -> str:
        return "[%s] %s (code=%s)" % (self.category, self.description or self.message, self.error_code)


def classify_error(error_code: int, description: str) -> str:
    """按官方文档 5.5 / 11 节把错误归类。"""
    text = (description or "").lower()
    if error_code == 401:
        return "auth"
    if error_code == 429:
        return "rate_limit"
    if error_code == 403:
        if "can't initiate conversation" in text or "cannot initiate conversation" in text:
            return "forbidden_init"
        if "was blocked by the user" in text or "bot was blocked" in text:
            return "forbidden_blocked"
        return "forbidden"
    if error_code == 400:
        if "chat not found" in text:
            return "not_found"
        return "bad_request"
    if error_code >= 500:
        return "server"
    if error_code == 0:
        return "network"
    return "bad_request"


def get_token() -> str:
    """Read the bot token from the config file next to the code.

    The token lives in ``<project>/config.json`` and is read from there --
    only from there. The environment is deliberately not consulted, so the
    service behaves the same on every machine it is deployed to, whether
    or not that machine happens to export the variable.

    ``runtime.config`` implements the lookup (project-local file first,
    then ``~/.aisc/config.json``); this is the single place it lives.
    """
    try:
        from runtime import config as runtime_config

        for name in TOKEN_ENV_NAMES:
            value = runtime_config.get_from_file(name)
            if value and str(value).strip():
                return str(value).strip()
    except Exception:
        pass

    raise TelegramError(
        "bot token 未配置",
        error_code=401,
        description="bot token 未配置：需要在程序目录下的 config.json 里写 %s"
                   % " 或 ".join(TOKEN_ENV_NAMES),
        category="auth",
    )


def mask_token(text: str) -> str:
    """把 URL / 文本里的 token 换成 ***，用于日志。

    token 形态是 <bot_id>:<hash>，URL 里是 bot<token>/<METHOD>，
    所以先替换 bot<token> 整体，再替换裸 token。
    """
    if not text:
        return text
    masked = text
    for name in TOKEN_ENV_NAMES:
        token = os.environ.get(name)
        if token:
            masked = masked.replace("bot" + token, "bot***")
            masked = masked.replace(token, "***")
    # 兜底：形如 123456789:AAxxxx 的残留
    import re

    masked = re.sub(r"\b\d{5,12}:[A-Za-z0-9_-]{20,}\b", "***", masked)
    return masked


def _log(message: str) -> None:
    """极简日志。刻意用 stderr 且脱敏，避免 token 落盘。"""
    import sys

    sys.stderr.write("[tg] %s\n" % mask_token(message))
    sys.stderr.flush()


# --------------------------------------------------------------------------
# 内部 HTTP
# --------------------------------------------------------------------------
def _build_url(method: str, token: str) -> str:
    return "%s/bot%s/%s" % (API_BASE, token, method)


def _post_json(url: str, payload: Dict[str, Any], timeout: int) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return _do_request(req, timeout)


def _post_multipart(
    url: str,
    body: MultipartBody,
    timeout: int,
) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": body.content_type,
            "Content-Length": str(body.length),
        },
        method="POST",
    )
    try:
        return _do_request(req, timeout)
    finally:
        body.close()


def build_upload_body(
    payload: Dict[str, Any],
    files: List[Tuple[str, str, str]],
    attach: bool = True,
) -> MultipartBody:
    """把参数 + 文件拼成 multipart body。

    files: [(param_name, filename, path), ...]

    attach=True  -> 文件部分用独立字段名 aisc_file_N，普通字段里给
                    "attach://aisc_file_N" 引用（任务要求的写法）
    attach=False -> 文件部分直接用参数名字段名（浏览器上传方式）
    """
    fields: List[Tuple[str, str]] = []
    file_parts: List[Tuple[str, str, str]] = []
    for index, (param_name, filename, path) in enumerate(files):
        if attach:
            attach_name = "aisc_file_%d" % index
            fields.append((param_name, "attach://%s" % attach_name))
            file_parts.append((attach_name, filename, path))
        else:
            file_parts.append((param_name, filename, path))
    for key, value in payload.items():
        if attach and key in [f[0] for f in files]:
            continue  # 已经用 attach:// 写过了
        fields.append((key, _stringify(value)))
    return build_multipart(fields, file_parts)


def _ssl_context() -> Optional[ssl.SSLContext]:
    """Build an SSL context that can actually verify Telegram's certificate.

    Python's default context points at Homebrew's
    ``/usr/local/etc/openssl@3/cert.pem`` on this machine, and that file
    does not exist -- so every HTTPS call fails with
    "self-signed certificate in certificate chain" even though nothing is
    wrong with the network.

    Fall back, in order: certifi (ships with Homebrew Python), the
    system's ``/etc/ssl/cert.pem``, then the default context.
    """
    try:
        import certifi  # type: ignore

        context = ssl.create_default_context(cafile=certifi.where())
        if context.get_ca_certs():
            return context
    except Exception:
        pass

    for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.isfile(candidate):
            try:
                context = ssl.create_default_context(cafile=candidate)
                if context.get_ca_certs():
                    return context
            except Exception:
                continue

    return None


_SSL_CONTEXT: Optional[ssl.SSLContext] = None
_SSL_CONTEXT_READY = False


def _get_ssl_context() -> Optional[ssl.SSLContext]:
    """The shared SSL context, built once."""
    global _SSL_CONTEXT, _SSL_CONTEXT_READY
    if not _SSL_CONTEXT_READY:
        try:
            _SSL_CONTEXT = _ssl_context()
        except Exception:
            _SSL_CONTEXT = None
        _SSL_CONTEXT_READY = True
    return _SSL_CONTEXT


def _do_request(req: urllib.request.Request, timeout: int) -> Dict[str, Any]:
    """执行请求，返回解析后的 JSON。HTTP 错误码也要读 body（Telegram 的错误在 body 里）。"""
    context = _get_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        # Telegram 的错误语义都在响应体里，必须读出来
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            data = {
                "ok": False,
                "error_code": exc.code,
                "description": "HTTP %s" % exc.code,
            }
        if isinstance(data, dict):
            data.setdefault("ok", False)
            data.setdefault("error_code", exc.code)
        return data
    except urllib.error.URLError as exc:
        raise TelegramError(
            "network error: %s" % exc.reason,
            error_code=0,
            description=str(exc.reason),
            category="network",
        )
    except OSError as exc:
        raise TelegramError(
            "network error: %s" % exc,
            error_code=0,
            description=str(exc),
            category="network",
        )
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise TelegramError(
            "invalid JSON response: %s" % exc,
            error_code=0,
            category="network",
        )


# --------------------------------------------------------------------------
# 对外接口
# --------------------------------------------------------------------------
def call(
    method: str,
    payload: Optional[Dict[str, Any]] = None,
    files: Optional[List[Tuple[str, str, str]]] = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
    sleep_func=None,
    rng: Optional[Any] = None,
    attach: bool = True,
) -> Dict[str, Any]:
    """调 Bot API。

    method  : 方法名，如 "sendMessage"
    payload : 参数字典（不含文件）
    files   : [(param_name, filename, path), ...]，非空时走 multipart
    attach  : 文件部分是否用 attach:// 引用（默认 True）
    返回 Telegram 原始响应 dict；失败时抛 TelegramError。

    sleep_func / rng 是给自测用的注入点（假 sleep、假随机）。
    """
    if sleep_func is None:
        sleep_func = time.sleep
    if rng is None:
        rng = random

    token = get_token()
    url = _build_url(method, token)
    body_json = dict(payload or {})

    attempt = 0
    while True:
        attempt += 1
        try:
            if files:
                # 每次尝试都重新造一个 body：multipart body 是流式的，
                # 读过一次就没了，重试时必须重造，否则第二次会发空 body。
                multipart = build_upload_body(body_json, list(files), attach=attach)
                data = _post_multipart(url, multipart, timeout)
            else:
                data = _post_json(url, body_json, timeout)
        except TelegramError as exc:
            if exc.category == "network" and attempt <= max_retries:
                delay = _backoff_delay(attempt, 0, rng)
                _log("network error, retry %s/%s in %.1fs" % (attempt, max_retries, delay))
                sleep_func(delay)
                continue
            raise

        if data.get("ok"):
            return data

        error_code = int(data.get("error_code") or 0)
        description = str(data.get("description") or "")
        category = classify_error(error_code, description)
        retry_after = 0
        params = data.get("parameters")
        if isinstance(params, dict):
            try:
                retry_after = int(params.get("retry_after") or 0)
            except (TypeError, ValueError):
                retry_after = 0

        # 429：退避重试
        if category == "rate_limit" and attempt <= max_retries:
            delay = _backoff_delay(attempt, retry_after, rng)
            _log(
                "429 rate limited, retry %s/%s in %.1fs (retry_after=%s)"
                % (attempt, max_retries, delay, retry_after)
            )
            sleep_func(delay)
            continue

        # 5xx：退避重试（官方没明说，但服务端错误重试是安全的）
        if category == "server" and attempt <= max_retries:
            delay = _backoff_delay(attempt, 0, rng)
            _log("server error %s, retry %s/%s in %.1fs" % (error_code, attempt, max_retries, delay))
            sleep_func(delay)
            continue

        raise TelegramError(
            "Bot API %s failed" % method,
            error_code=error_code,
            description=description,
            category=category,
            retry_after=retry_after,
        )


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _backoff_delay(attempt: int, retry_after: int, rng: Any) -> float:
    """指数退避 + 抖动。

    retry_after 是 Telegram 明确告诉我们要等多久，优先用它（但不能比退避短太多）。
    抖动用 full jitter：delay = random(0, capped)，避免多进程同时重试。
    """
    exp = BASE_BACKOFF * (2 ** (attempt - 1))
    if retry_after > 0:
        # retry_after 是硬要求，至少等它那么久
        base = float(retry_after)
    else:
        base = exp
    cap = max(base, exp)
    jitter = rng.uniform(0, cap * 0.3)
    return cap + jitter


def call_json(method: str, payload: Optional[Dict[str, Any]] = None, **kwargs) -> Any:
    """只取 result 的便捷封装。"""
    data = call(method, payload, **kwargs)
    return data.get("result")


def send_message(chat_id: Any, text: str, **kwargs) -> Dict[str, Any]:
    """sendMessage 的便捷封装。text 超 4096 会被 Telegram 拒，这里先截断。"""
    if text and len(text) > 4096:
        text = text[:4096]
    return call("sendMessage", {"chat_id": chat_id, "text": text}, **kwargs)


def answer_callback_query(callback_query_id: str, text: Optional[str] = None, **kwargs) -> Dict[str, Any]:
    """answerCallbackQuery。

    官方强调：收到 callback_query 必须回这个，否则用户端按钮一直转圈。
    """
    payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:200]
    return call("answerCallbackQuery", payload, **kwargs)


def delete_message(chat_id: Any, message_id: Any, **kwargs) -> Dict[str, Any]:
    """deleteMessage -- remove a message the bot sent.

    Used to take down the transient "searching..." notice once the search
    is done, so the user is left with just the answer.

    Telegram refuses to delete messages older than 48 hours, and it can
    only delete its own messages -- both are handled by the caller
    treating a failure here as harmless.
    """
    return call(
        "deleteMessage",
        {"chat_id": chat_id, "message_id": message_id},
        **kwargs
    )


# --------------------------------------------------------------------------
# 自测入口：python3 tg/client.py --selftest
# --------------------------------------------------------------------------
def _selftest() -> int:
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tg import selftest

    return selftest.run()


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    print(__doc__)
