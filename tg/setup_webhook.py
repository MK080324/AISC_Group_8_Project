"""setWebhook / deleteWebhook / getWebhookInfo / long polling 脚本。

用法：
    python3 tg/setup_webhook.py              # 设 webhook（读环境变量）
    python3 tg/setup_webhook.py --delete     # 删 webhook（切 long polling 前必须先删）
    python3 tg/setup_webhook.py --poll       # 本地调试：getUpdates 长轮询
    python3 tg/setup_webhook.py --info       # 只看当前 webhook 状态

环境变量：
    AISC_TG_BOT_TOKEN（或 TELEGRAM_BOT_TOKEN）  必填
    AISC_WEBHOOK_URL    例如 https://tgtest.gagamin.com/tg/webhook
    AISC_WEBHOOK_SECRET 1-256 位，A-Za-z0-9_-，Telegram 会在请求里带回
                        X-Telegram-Bot-Api-Secret-Token 头

注意：
- webhook 和 getUpdates 互斥。切到 long polling 前必须先 --delete。
- 日志里绝不打印完整 URL（URL 里含 token）。
"""

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tg.client import TelegramError, call, get_token, mask_token  # noqa: E402

# webhook URL 变量的候选名
URL_ENV_NAMES = ("AISC_WEBHOOK_URL", "TELEGRAM_WEBHOOK_URL")
# secret 变量的候选名
SECRET_ENV_NAMES = ("AISC_WEBHOOK_SECRET", "TELEGRAM_WEBHOOK_SECRET")

# long polling 的 offset 持久化文件（跨进程，重启不重复也不漏）
OFFSET_PATH = os.path.join(_PROJECT_ROOT, "state", "tg_offset.json")

# 只订阅 message（契约与需求：本项目只处理文本）
ALLOWED_UPDATES = ["message"]

# secret_token 合法字符集：A-Za-z0-9_-
SECRET_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _read_env(names: Any) -> str:
    for name in names:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return ""


def validate_secret(secret: str) -> bool:
    """官方要求：1-256 位，只允许 A-Z a-z 0-9 _ -。"""
    if not secret:
        return True  # 不设也行
    if len(secret) > 256:
        return False
    for char in secret:
        if char not in SECRET_CHARS:
            return False
    return True


# --------------------------------------------------------------------------
# offset 持久化
# --------------------------------------------------------------------------
def load_offset() -> int:
    """读上次处理到的 update_id + 1。

    必须持久化：offset 丢了会重复消费；offset 错（太大）会漏消息。
    """
    try:
        with open(OFFSET_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        value = int(data.get("offset") or 0)
        return value if value > 0 else 0
    except (IOError, OSError, ValueError, AttributeError):
        return 0


def save_offset(offset: int) -> None:
    directory = os.path.dirname(OFFSET_PATH)
    try:
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        tmp = OFFSET_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"offset": int(offset), "saved_at": time.time()}, fh)
        os.replace(tmp, OFFSET_PATH)
    except (IOError, OSError):
        pass


# --------------------------------------------------------------------------
# 各命令
# --------------------------------------------------------------------------
def show_info() -> int:
    """getWebhookInfo。打印时不含 token。"""
    data = call("getWebhookInfo", {})
    result = data.get("result") or {}
    # getWebhookInfo 的 result 里没有 token，但保险起见整体脱敏
    print("getWebhookInfo:")
    print(mask_token(json.dumps(result, ensure_ascii=False, indent=2)))
    return 0


def set_webhook(url: Optional[str] = None, drop_pending: bool = False) -> int:
    """setWebhook。"""
    target = url or _read_env(URL_ENV_NAMES)
    if not target:
        print("错误：没有 webhook URL。设置环境变量 AISC_WEBHOOK_URL 或用 --url 传入。")
        return 2
    secret = _read_env(SECRET_ENV_NAMES)
    if not validate_secret(secret):
        print("错误：AISC_WEBHOOK_SECRET 非法（必须是 1-256 位，只含 A-Za-z0-9_-）。")
        return 2

    payload: Dict[str, Any] = {
        "url": target,
        "allowed_updates": ALLOWED_UPDATES,
    }
    if secret:
        payload["secret_token"] = secret
    if drop_pending:
        payload["drop_pending_updates"] = True

    data = call("setWebhook", payload)
    # 只打印脱敏后的 URL
    print("setWebhook ok（url=%s，secret=%s，allowed_updates=%s）" % (
        mask_token(target),
        "已设置" if secret else "未设置",
        ALLOWED_UPDATES,
    ))
    if not data.get("ok"):
        return 1
    show_info()
    return 0


def delete_webhook(drop_pending: bool = True) -> int:
    """deleteWebhook。切 long polling 前必须先删。"""
    payload: Dict[str, Any] = {}
    if drop_pending:
        payload["drop_pending_updates"] = True
    call("deleteWebhook", payload)
    print("deleteWebhook ok。")
    show_info()
    return 0


def run_poll(timeout: int = 50, limit: int = 100) -> int:
    """long polling（getUpdates）。

    offset 必须持久化，且每次响应后按 update_id + 1 重算。
    """
    # 设了 webhook 就调不了 getUpdates，先检查并提示
    try:
        info = call("getWebhookInfo", {}).get("result") or {}
        if info.get("url"):
            print("警告：当前已经设了 webhook（%s），getUpdates 会失效。" % mask_token(info["url"]))
            print("      请先运行 --delete 再用 --poll。")
    except TelegramError:
        pass

    offset = load_offset()
    print("long polling 启动，offset=%s（timeout=%s）" % (offset, timeout))
    from tg.gateway import handle_update

    while True:
        try:
            data = call(
                "getUpdates",
                {"offset": offset, "timeout": timeout, "limit": limit,
                 "allowed_updates": ALLOWED_UPDATES},
            )
        except TelegramError as exc:
            print("getUpdates 失败：%s（5 秒后重试）" % exc)
            time.sleep(5)
            continue

        updates = data.get("result") or []
        if not updates:
            continue
        for update in updates:
            update_id = update.get("update_id")
            try:
                status = handle_update(update)
                print("update_id=%s %s" % (update_id, status))
            except Exception as exc:
                print("update_id=%s 处理出错：%s: %s" % (update_id, type(exc).__name__, exc))
            finally:
                # 每次响应后重算 offset：必须是最后一条 update_id + 1
                if isinstance(update_id, int):
                    offset = update_id + 1
                    save_offset(offset)


# The slash-command menu. Telegram shows these above the input box once
# the "/" is typed -- the list is kept by Telegram, so it only has to be
# set once (the same call sets it again any time it drifts).
BOT_COMMANDS = [
    {"command": "start", "description": "Start talking to the bot"},
    {"command": "proactive", "description": "Toggle the 2-minute inbox digest"},
    {"command": "help", "description": "What this bot can do"},
]


def set_commands() -> int:
    """setMyCommands -- put the commands into Telegram's "/" menu."""
    data = call("setMyCommands", {"commands": BOT_COMMANDS})
    if not data.get("ok"):
        print("setMyCommands failed: %s" % data.get("description", data))
        return 1
    print("setMyCommands ok: %s"
          % ", ".join("/" + c["command"] for c in BOT_COMMANDS))

    current = call("getMyCommands", {})
    result = current.get("result")
    if isinstance(result, list):
        print("current menu:")
        for item in result:
            if isinstance(item, dict):
                print("  /%s -- %s" % (item.get("command"), item.get("description")))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    try:
        get_token()
    except TelegramError as exc:
        print("错误：%s" % exc)
        return 2

    url = None
    if "--url" in args:
        index = args.index("--url")
        if index + 1 < len(args):
            url = args[index + 1]

    try:
        if "--delete" in args:
            return delete_webhook()
        if "--info" in args:
            return show_info()
        if "--commands" in args:
            return set_commands()
        if "--poll" in args:
            return run_poll()
        return set_webhook(url=url, drop_pending="--drop-pending" in args)
    except TelegramError as exc:
        print("失败：%s" % exc)
        if exc.category == "auth":
            print("      token 无效或已被吊销，去 BotFather 用 /token 重新生成。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
