"""自测入口：不联网、不烧钱。

跑法：
    python3 tg/selftest.py
    python3 tg/client.py --selftest
    python3 tg/gateway.py --selftest

全部靠 mock：把 tg.client._do_request 换成假的 HTTP 层，
假 sleep，假随机数，临时 sqlite / 临时缓存文件。
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tg import client as tg_client  # noqa: E402
from tg import gateway as tg_gateway  # noqa: E402
from tg.multipart import build_multipart  # noqa: E402


# --------------------------------------------------------------------------
# 迷你测试框架
# --------------------------------------------------------------------------
class Failure(Exception):
    pass


_results: List[Tuple[str, bool, str]] = []
_TESTS: List[Any] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        raise Failure(message)


def test(func: Any) -> Any:
    """装饰器：把测试函数登记起来，run() 时才执行并记录结果。"""

    def wrapper() -> None:
        name = func.__name__
        try:
            func()
            _results.append((name, True, ""))
        except Exception as exc:
            _results.append((name, False, "%s: %s" % (type(exc).__name__, exc)))

    wrapper.__name__ = func.__name__
    _TESTS.append(wrapper)
    return wrapper


# --------------------------------------------------------------------------
# 假 HTTP 层
# --------------------------------------------------------------------------
def _read_body(data: Any) -> bytes:
    """把请求体读成 bytes。multipart 是流式对象，只能读一次。"""
    if isinstance(data, bytes):
        return data
    chunks = []
    while True:
        chunk = data.read(8192)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


class FakeHttp(object):
    """替换 tg.client._do_request。

    responses: 依次返回的响应 dict；用完后重复最后一个。
    requests: 记录收到的 urllib Request。
    """

    def __init__(self, responses: List[Dict[str, Any]]) -> None:
        self.responses = list(responses)
        self.requests: List[Any] = []
        self.bodies: List[bytes] = []
        self.calls = 0

    def __call__(self, req: Any, timeout: int) -> Dict[str, Any]:
        self.calls += 1
        self.requests.append(req)
        # 请求体在这里就读掉，模拟真实发送（multipart 是流式的，读完就没了）
        self.bodies.append(_read_body(req.data))
        if len(self.responses) == 1:
            return self.responses[0]
        index = min(self.calls - 1, len(self.responses) - 1)
        return self.responses[index]

    def last_body(self) -> bytes:
        """最后一个请求的 body。"""
        return self.bodies[-1]

    def body_at(self, index: int) -> bytes:
        """第 index 个请求的 body。"""
        return self.bodies[index]


class FakeSleep(object):
    """记录所有 sleep 时长，不真等。"""
    def __init__(self) -> None:
        self.calls: List[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class FakeRandom(object):
    def __init__(self, value: float = 0.5) -> None:
        self.value = value

    def uniform(self, low: float, high: float) -> float:
        return low + (high - low) * self.value


def _with_fake_http(fake: FakeHttp, func: Any) -> Any:
    original = tg_client._do_request
    tg_client._do_request = fake
    try:
        return func()
    finally:
        tg_client._do_request = original


# --------------------------------------------------------------------------
# 1. multipart body
# --------------------------------------------------------------------------
@test
def test_multipart_body_layout() -> None:
    """multipart body：boundary、字段名、文件内容、Content-Length 都要对。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        path = os.path.join(tmpdir, "hello.txt")
        content = b"hello multipart world"
        with open(path, "wb") as fh:
            fh.write(content)

        body = build_multipart(
            [("chat_id", "12345"), ("caption", "说明文字")],
            [("aisc_file_0", "hello.txt", path)],
            boundary="TESTBOUNDARY",
        )
        check(body.content_type == "multipart/form-data; boundary=TESTBOUNDARY", "content_type 不对")
        raw = body.read()
        text = raw.decode("utf-8")

        check("TESTBOUNDARY" in text, "boundary 不在 body 里")
        check('name="chat_id"' in text, "chat_id 字段名不对")
        check("12345" in text, "chat_id 值不对")
        check('name="caption"' in text, "caption 字段名不对")
        check("说明文字" in text, "caption 值不对")
        check('name="aisc_file_0"' in text, "文件字段名不对")
        check('filename="hello.txt"' in text, "filename 不对")
        check(content.decode("utf-8") in text, "文件内容不在 body 里")
        check(text.rstrip().endswith("--TESTBOUNDARY--"), "结尾 boundary 不对")
        check(len(raw) == body.length, "实际长度 %s != 声明长度 %s" % (len(raw), body.length))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_multipart_streams_in_chunks() -> None:
    """大文件按块读：单次 read 不超过 CHUNK_SIZE，且总量正确。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        path = os.path.join(tmpdir, "big.bin")
        payload = os.urandom(200 * 1024)  # 200 KB
        with open(path, "wb") as fh:
            fh.write(payload)

        body = build_multipart([], [("f", "big.bin", path)])
        total = b""
        biggest = 0
        while True:
            chunk = body.read(4096)
            if not chunk:
                break
            biggest = max(biggest, len(chunk))
            total += chunk
        check(len(total) == body.length, "流式读出的长度 %s != %s" % (len(total), body.length))
        check(biggest <= 8192, "单次 read 块太大：%s" % biggest)
        check(payload in total, "文件内容不完整")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_attach_reference_in_body() -> None:
    """attach:// 引用写法：参数字段值是 attach://X，文件部分字段名是 X。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        path = os.path.join(tmpdir, "a.pdf")
        with open(path, "wb") as fh:
            fh.write(b"%PDF-1.4 fake")
        body = tg_client.build_upload_body(
            {"chat_id": 1, "document": "ignored"},
            [("document", "a.pdf", path)],
            attach=True,
        )
        text = body.read().decode("utf-8")
        check("attach://aisc_file_0" in text, "没有 attach:// 引用")
        check('name="aisc_file_0"' in text, "文件部分字段名不对")
        check("ignored" not in text, "payload 里的旧 document 值不该出现")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 2. file_id 缓存
# --------------------------------------------------------------------------
def _with_cache_path(path: str, func: Any) -> Any:
    from tools import tg_call

    original = tg_call.FILEID_CACHE_PATH
    tg_call.FILEID_CACHE_PATH = path
    try:
        return func()
    finally:
        tg_call.FILEID_CACHE_PATH = original


@test
def test_fileid_cache_hit_and_invalidate() -> None:
    """file_id 缓存：命中 -> 文件变了 -> 失效。"""
    from tools import tg_call

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        cache_path = os.path.join(tmpdir, "fileids.json")
        doc_path = os.path.join(tmpdir, "doc.txt")
        with open(doc_path, "w", encoding="utf-8") as fh:
            fh.write("v1")

        def scenario() -> None:
            check(tg_call.lookup_file_id(doc_path) is None, "一开始不该命中")
            tg_call.store_file_id(doc_path, "FILE_ID_AAA")
            check(tg_call.lookup_file_id(doc_path) == "FILE_ID_AAA", "写入后应该命中")

            # 文件内容变了（size 变）-> 缓存失效
            with open(doc_path, "w", encoding="utf-8") as fh:
                fh.write("v2-longer")
            check(tg_call.lookup_file_id(doc_path) is None, "文件变了应该失效")

            # size 一样但 mtime 变 -> 也失效
            tg_call.store_file_id(doc_path, "FILE_ID_BBB")
            check(tg_call.lookup_file_id(doc_path) == "FILE_ID_BBB", "重新写入后应命中")
            os.utime(doc_path, (0, 0))
            check(tg_call.lookup_file_id(doc_path) is None, "mtime 变了应该失效")

        _with_cache_path(cache_path, scenario)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_fileid_cache_not_shared_across_bot() -> None:
    """file_id 只对本 bot 有效：token 变了整份缓存作废。"""
    from tools import tg_call

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    old_cfg = os.environ.get("AISC_CONFIG_PATH")
    cfg_path = os.path.join(tmpdir, "config.json")
    os.environ["AISC_CONFIG_PATH"] = cfg_path
    try:
        cache_path = os.path.join(tmpdir, "fileids.json")
        doc_path = os.path.join(tmpdir, "doc.txt")
        with open(doc_path, "w", encoding="utf-8") as fh:
            fh.write("data")

        def write_config(token: str) -> None:
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write('{"AISC_TG_BOT_TOKEN": "%s"}' % token)

        def scenario() -> None:
            write_config("111111:THISBOTTOKENTHISBOTTOKEN123")
            tg_call.store_file_id(doc_path, "FILE_ID_XXX")
            check(tg_call.lookup_file_id(doc_path) == "FILE_ID_XXX", "同一 bot 应该命中")
            # 换 bot（换 token）-> 指纹变了 -> 旧 file_id 不能用
            write_config("999999:OTHERBOTTOKENOTHERBOTTOKEN")
            check(tg_call.lookup_file_id(doc_path) is None, "换 bot 后不该复用旧 file_id")

        _with_cache_path(cache_path, scenario)
    finally:
        if old_cfg is None:
            os.environ.pop("AISC_CONFIG_PATH", None)
        else:
            os.environ["AISC_CONFIG_PATH"] = old_cfg
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 3. 429 退避
# --------------------------------------------------------------------------
@test
def test_429_backoff_uses_retry_after() -> None:
    """429：读 parameters.retry_after 退避重试，最多 N 次。"""
    fake = FakeHttp([
        {"ok": False, "error_code": 429, "description": "Too Many Requests",
         "parameters": {"retry_after": 3}},
        {"ok": True, "result": {"message_id": 7}},
    ])
    sleeper = FakeSleep()
    rng = FakeRandom(0.0)

    def scenario() -> Any:
        return tg_client.call(
            "sendMessage", {"chat_id": 1, "text": "hi"},
            sleep_func=sleeper, rng=rng, max_retries=3,
        )

    data = _with_fake_http(fake, scenario)
    check(fake.calls == 2, "应该重试一次，实际调用 %s 次" % fake.calls)
    check(len(sleeper.calls) == 1, "应该 sleep 一次，实际 %s 次" % len(sleeper.calls))
    check(sleeper.calls[0] >= 3.0, "退避时间应 >= retry_after(3)，实际 %s" % sleeper.calls[0])
    check(data.get("ok") is True, "重试后应该成功")


@test
def test_429_gives_up_after_max_retries() -> None:
    """429 一直来：重试到上限就抛错。"""
    fake = FakeHttp([
        {"ok": False, "error_code": 429, "description": "Too Many Requests",
         "parameters": {"retry_after": 1}},
    ])
    sleeper = FakeSleep()
    rng = FakeRandom(0.0)

    def scenario() -> Any:
        return tg_client.call(
            "sendMessage", {"chat_id": 1, "text": "hi"},
            sleep_func=sleeper, rng=rng, max_retries=2,
        )

    raised = None
    try:
        _with_fake_http(fake, scenario)
    except tg_client.TelegramError as exc:
        raised = exc
    check(raised is not None, "应该抛 TelegramError")
    check(fake.calls == 3, "初始 1 次 + 重试 2 次，实际 %s 次" % fake.calls)
    check(raised.category == "rate_limit", "category 应为 rate_limit，实际 %s" % raised.category)


# --------------------------------------------------------------------------
# 4. 错误分类
# --------------------------------------------------------------------------
def _classify_case(error_code: int, description: str, expected: str) -> None:
    fake = FakeHttp([{"ok": False, "error_code": error_code, "description": description}])
    sleeper = FakeSleep()
    rng = FakeRandom(0.0)

    def scenario() -> Any:
        return tg_client.call(
            "sendMessage", {"chat_id": 1, "text": "hi"},
            sleep_func=sleeper, rng=rng, max_retries=3,
        )

    raised = None
    try:
        _with_fake_http(fake, scenario)
    except tg_client.TelegramError as exc:
        raised = exc
    check(raised is not None, "%s 应该抛错" % expected)
    check(raised.category == expected, "分类错误：%s 实际 %s" % (description, raised.category))
    check(fake.calls == 1, "永久错误不该重试，实际调用 %s 次" % fake.calls)
    check(raised.is_permanent, "%s 应算永久失败" % expected)


@test
def test_403_cannot_initiate_is_permanent() -> None:
    """403 can't initiate conversation -> 永久失败，不重试。"""
    _classify_case(403, "Forbidden: bot can't initiate conversation with a user", "forbidden_init")


@test
def test_403_blocked_by_user_is_permanent() -> None:
    """403 bot was blocked by the user -> 永久失败。"""
    _classify_case(403, "Forbidden: bot was blocked by the user", "forbidden_blocked")


@test
def test_400_chat_not_found_no_retry() -> None:
    """400 chat not found -> 不重试。"""
    _classify_case(400, "Bad Request: chat not found", "not_found")


@test
def test_401_is_auth_error() -> None:
    """401 -> token 无效，明确报错。"""
    _classify_case(401, "Unauthorized", "auth")


@test
def test_400_other_is_bad_request() -> None:
    """400 其它 -> bad_request，不重试。"""
    _classify_case(400, "Bad Request: message text is empty", "bad_request")


@test
def test_500_is_server_retried() -> None:
    """5xx -> 重试。"""
    fake = FakeHttp([
        {"ok": False, "error_code": 500, "description": "Internal Server Error"},
        {"ok": True, "result": {}},
    ])
    sleeper = FakeSleep()

    def scenario() -> Any:
        return tg_client.call("sendMessage", {"chat_id": 1, "text": "x"},
                              sleep_func=sleeper, rng=FakeRandom(0.0), max_retries=2)

    _with_fake_http(fake, scenario)
    check(fake.calls == 2, "5xx 应该重试一次，实际 %s 次" % fake.calls)


@test
def test_token_never_in_log_or_exception() -> None:
    """异常信息里不能出现完整 token。"""
    token = "000000000:PLACEHOLDER_TOKEN_FOR_SELFTEST_NOT_REAL"
    saved = os.environ.get("AISC_TG_BOT_TOKEN")
    os.environ["AISC_TG_BOT_TOKEN"] = token
    try:
        fake = FakeHttp([{"ok": False, "error_code": 401, "description": "Unauthorized"}])

        def scenario() -> Any:
            return tg_client.call("sendMessage", {"chat_id": 1, "text": "x"},
                                  sleep_func=FakeSleep(), max_retries=0)

        raised = None
        try:
            _with_fake_http(fake, scenario)
        except tg_client.TelegramError as exc:
            raised = exc
        check(raised is not None, "应该抛错")
        check(token not in str(raised), "异常里出现了 token")
        check(token not in raised.description, "description 里出现了 token")
        masked = tg_client.mask_token("https://api.telegram.org/bot%s/getMe" % token)
        check(token not in masked, "mask_token 没脱敏")
        check("bot***" in masked, "mask_token 输出不对：%s" % masked)
    finally:
        if saved is None:
            os.environ.pop("AISC_TG_BOT_TOKEN", None)
        else:
            os.environ["AISC_TG_BOT_TOKEN"] = saved


@test
def test_token_env_fallback_names() -> None:
    """The token comes from the config file beside the code, not the environment.

    Two rules are checked:
      * the environment is ignored entirely -- a token exported in the
        shell must NOT be picked up;
      * inside the config file, AISC_TG_BOT_TOKEN wins over the legacy
        TELEGRAM_BOT_TOKEN name.
    """
    import shutil
    import tempfile

    saved_a = os.environ.pop("AISC_TG_BOT_TOKEN", None)
    saved_b = os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    tmp_dir = tempfile.mkdtemp(prefix="aisc_tg_token_")
    cfg_path = os.path.join(tmp_dir, "config.json")
    saved_cfg_path = os.environ.get("AISC_CONFIG_PATH")
    os.environ["AISC_CONFIG_PATH"] = cfg_path
    try:
        # Nothing in the config file -> a clear error, not a crash.
        raised = None
        try:
            tg_client.get_token()
        except tg_client.TelegramError as exc:
            raised = exc
        check(raised is not None, "no token in the config file raises")
        check(raised is not None and "config.json" in raised.description,
              "error mentions config.json: %s"
              % (raised.description if raised else ""))

        # The environment must be ignored even when it holds a token.
        os.environ["TELEGRAM_BOT_TOKEN"] = "111:BBBBBBBBBBBBBBBBBBBBBBBBBBBB"
        os.environ["AISC_TG_BOT_TOKEN"] = "222:CCCCCCCCCCCCCCCCCCCCCCCCCCCC"
        with open(cfg_path, "w", encoding="utf-8") as handle:
            handle.write('{"AISC_TG_BOT_TOKEN": "333:DDDDDDDDDDDDDDDDDDDDDDDDDDDD"}')
        check(tg_client.get_token() == "333:DDDDDDDDDDDDDDDDDDDDDDDDDDDD",
              "environment is ignored: %s" % tg_client.get_token())

        # The legacy name inside the file still works.
        with open(cfg_path, "w", encoding="utf-8") as handle:
            handle.write('{"TELEGRAM_BOT_TOKEN": "444:EEEEEEEEEEEEEEEEEEEEEEEEEEEE"}')
        check(tg_client.get_token() == "444:EEEEEEEEEEEEEEEEEEEEEEEEEEEE",
              "legacy name in the file works: %s" % tg_client.get_token())

        # The primary name wins inside the file.
        with open(cfg_path, "w", encoding="utf-8") as handle:
            handle.write('{"AISC_TG_BOT_TOKEN": "555:FFFFFFFFFFFFFFFFFFFFFFFF",'
                         ' "TELEGRAM_BOT_TOKEN": "444:EEEEEEEEEEEEEEEEEEEEEEEEEEEE"}')
        check(tg_client.get_token() == "555:FFFFFFFFFFFFFFFFFFFFFFFF",
              "primary name wins in the file: %s" % tg_client.get_token())
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        os.environ.pop("AISC_TG_BOT_TOKEN", None)
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        if saved_a:
            os.environ["AISC_TG_BOT_TOKEN"] = saved_a
        if saved_b:
            os.environ["TELEGRAM_BOT_TOKEN"] = saved_b
        if saved_cfg_path:
            os.environ["AISC_CONFIG_PATH"] = saved_cfg_path
        else:
            os.environ.pop("AISC_CONFIG_PATH", None)


# --------------------------------------------------------------------------
# 5. gateway 的 update 解析
# --------------------------------------------------------------------------
@test
def test_parse_message_only() -> None:
    """只有 message：取 chat_id 和 text。"""
    update = {
        "update_id": 100,
        "message": {
            "message_id": 42,
            "from": {"id": 555, "is_bot": False, "first_name": "Ann"},
            "chat": {"id": 555111222, "type": "private", "first_name": "Ann"},
            "date": 1767225600,
            "text": "你好",
        },
    }
    parsed = tg_gateway.parse_update(update)
    check(parsed.kind == "text", "kind 应为 text，实际 %s" % parsed.kind)
    check(parsed.chat_id == 555111222, "chat_id 不对")
    check(parsed.text == "你好", "text 不对")


@test
def test_parse_caption_counts_as_text() -> None:
    """图片/文件带 caption -> 当文本处理。"""
    update = {
        "update_id": 101,
        "message": {
            "message_id": 43,
            "chat": {"id": 999, "type": "private"},
            "photo": [{"file_id": "abc", "width": 10, "height": 10}],
            "caption": "这是说明文字",
        },
    }
    parsed = tg_gateway.parse_update(update)
    check(parsed.kind == "text", "caption 应算文本")
    check(parsed.text == "这是说明文字", "caption 文本不对")


@test
def test_parse_callback_query_only() -> None:
    """只有 callback_query：不能假定 message 存在。"""
    update = {
        "update_id": 102,
        "callback_query": {
            "id": "cbq_1",
            "from": {"id": 555, "is_bot": False},
            "chat_instance": "x",
            "data": "yes",
        },
    }
    parsed = tg_gateway.parse_update(update)
    check(parsed.kind == "callback", "kind 应为 callback")
    check(parsed.callback_query_id == "cbq_1", "callback_query_id 不对")


@test
def test_parse_empty_update() -> None:
    """空 update：安静忽略。"""
    parsed = tg_gateway.parse_update({})
    check(parsed.kind == "ignored", "空 update 应忽略")
    check(tg_gateway.parse_update({"update_id": 1}).kind == "ignored", "只有 update_id 应忽略")


@test
def test_parse_non_text_messages_ignored() -> None:
    """photo/video/audio/voice/document/sticker/... 一律忽略，不回复。"""
    kinds = ["photo", "video", "audio", "voice", "document", "sticker",
             "animation", "location", "contact", "poll", "venue"]
    for kind in kinds:
        update = {
            "update_id": 200,
            "message": {
                "message_id": 1,
                "chat": {"id": 555, "type": "private"},
                kind: "something",
            },
        }
        parsed = tg_gateway.parse_update(update)
        check(parsed.kind == "ignored", "%s 应被忽略" % kind)
        check(kind in parsed.reason, "忽略原因里应说明是 %s，实际 %s" % (kind, parsed.reason))


@test
def test_parse_other_update_types_ignored() -> None:
    """inline_query / chat_member 之类也忽略。"""
    for key in ["inline_query", "my_chat_member", "poll_answer", "chosen_inline_result"]:
        parsed = tg_gateway.parse_update({"update_id": 300, key: {"id": "x"}})
        check(parsed.kind == "ignored", "%s 应被忽略" % key)


# --------------------------------------------------------------------------
# 6. 幂等去重
# --------------------------------------------------------------------------
@test
def test_dedup_marks_update_once() -> None:
    """同一 update_id 重复投递 -> 第二次被拦掉。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    original = tg_gateway.DEDUP_DB_PATH
    tg_gateway.DEDUP_DB_PATH = os.path.join(tmpdir, "dedup.sqlite")
    try:
        check(tg_gateway.mark_update_seen(555) is True, "第一次应该是新的")
        check(tg_gateway.mark_update_seen(555) is False, "重复的应该被拦")
        check(tg_gateway.mark_update_seen(556) is True, "不同的 update_id 应该放行")
        # 重新打开（模拟进程重启）后仍然记得
        tg_gateway._dedup_conn = None
        check(tg_gateway.mark_update_seen(555) is False, "重启后重复的仍应被拦")
    finally:
        tg_gateway._dedup_conn = None
        tg_gateway.DEDUP_DB_PATH = original
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_handle_update_dedup_skips_repeat() -> None:
    """handle_update：重复 update_id 不会调 agent，也不会发消息。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    original = tg_gateway.DEDUP_DB_PATH
    tg_gateway.DEDUP_DB_PATH = os.path.join(tmpdir, "dedup.sqlite")
    calls = []
    sent = []

    def fake_agent(chat_id: int, text: str) -> str:
        calls.append((chat_id, text))
        return "回复"

    def fake_tg_call(chat_id: Optional[int] = None, text: Optional[str] = None, **kwargs: Any) -> str:
        sent.append((chat_id, text))
        return "已发送"

    try:
        from tools import tg_call as tg_call_module

        original_tg_call = tg_call_module.tg_call
        tg_call_module.tg_call = fake_tg_call
        try:
            update = {
                "update_id": 4242,
                "message": {
                    "message_id": 1,
                    "chat": {"id": 777, "type": "private"},
                    "text": "重复测试",
                },
            }
            status1 = tg_gateway.handle_update(update, agent=fake_agent)
            status2 = tg_gateway.handle_update(update, agent=fake_agent)
            check("已回复" in status1, "第一次应回复：%s" % status1)
            check("跳过" in status2 or "重复" in status2, "第二次应被跳过：%s" % status2)
            check(len(calls) == 1, "agent 只该被调 1 次，实际 %s" % len(calls))
            check(len(sent) == 1, "只该发 1 条，实际 %s" % len(sent))
        finally:
            tg_call_module.tg_call = original_tg_call
    finally:
        tg_gateway._dedup_conn = None
        tg_gateway.DEDUP_DB_PATH = original
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_handle_update_ignores_non_text() -> None:
    """非文本消息：不调 agent，也不发消息。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    original = tg_gateway.DEDUP_DB_PATH
    tg_gateway.DEDUP_DB_PATH = os.path.join(tmpdir, "dedup.sqlite")
    calls = []
    sent = []
    try:
        from tools import tg_call as tg_call_module

        original_tg_call = tg_call_module.tg_call
        tg_call_module.tg_call = lambda **kwargs: sent.append(kwargs) or "sent"
        try:
            update = {
                "update_id": 4243,
                "message": {
                    "message_id": 1,
                    "chat": {"id": 777, "type": "private"},
                    "photo": [{"file_id": "x"}],
                },
            }
            status = tg_gateway.handle_update(update, agent=lambda c, t: calls.append((c, t)) or "x")
            check("忽略" in status, "应忽略：%s" % status)
            check(len(calls) == 0, "不该调 agent")
            check(len(sent) == 0, "不该发消息")
        finally:
            tg_call_module.tg_call = original_tg_call
    finally:
        tg_gateway._dedup_conn = None
        tg_gateway.DEDUP_DB_PATH = original
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_handle_update_answers_callback_query() -> None:
    """callback_query 必须调 answerCallbackQuery，然后忽略。"""
    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    original = tg_gateway.DEDUP_DB_PATH
    tg_gateway.DEDUP_DB_PATH = os.path.join(tmpdir, "dedup.sqlite")
    fake = FakeHttp([{"ok": True, "result": True}])
    try:
        update = {"update_id": 4244, "callback_query": {"id": "cbq_x", "data": "d"}}
        status = _with_fake_http(fake, lambda: tg_gateway.handle_update(update))
        check("answerCallbackQuery" in status, "应回 answerCallbackQuery：%s" % status)
        check(fake.calls == 1, "应调 1 次 API，实际 %s" % fake.calls)
        req = fake.requests[0]
        check(req.get_method() == "POST", "应发 POST")
        payload = json.loads(req.data.decode("utf-8"))
        check(payload.get("callback_query_id") == "cbq_x", "callback_query_id 不对")
    finally:
        tg_gateway._dedup_conn = None
        tg_gateway.DEDUP_DB_PATH = original
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 7. 节流
# --------------------------------------------------------------------------
@test
def test_throttle_same_chat_spaced_out() -> None:
    """同一 chat 的两次发送间隔 >= 1.1 秒；不同 chat 不互相阻塞。"""
    from tools import tg_call as tg_call_module

    class FakeClock(object):
        def __init__(self) -> None:
            self.now = 1000.0
            self.sleeps: List[float] = []

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    clock = FakeClock()
    original_time = tg_call_module.time
    tg_call_module.time = clock
    try:
        throttle = tg_call_module._Throttle(interval=1.1)
        throttle.wait_turn(1)
        first_sleeps = len(clock.sleeps)
        throttle.wait_turn(1)
        check(len(clock.sleeps) == first_sleeps + 1, "第二次应等待")
        check(clock.sleeps[-1] >= 1.0, "等待应 >= 1 秒，实际 %s" % clock.sleeps[-1])

        # 不同 chat：不需要等（第一个 chat 已经等过了时间）
        clock.sleeps = []
        throttle.wait_turn(2)
        check(len(clock.sleeps) == 0, "不同 chat 不该等待")
    finally:
        tg_call_module.time = original_time


# --------------------------------------------------------------------------
# 8. tg_call 的发送行为
# --------------------------------------------------------------------------
@test
def test_tg_call_sends_file_then_text() -> None:
    """给了 file_path 和 text：先发文件（带 caption），再发 text。"""
    from tools import tg_call as tg_call_module

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        cache_path = os.path.join(tmpdir, "fileids.json")
        doc_path = os.path.join(tmpdir, "report.pdf")
        with open(doc_path, "wb") as fh:
            fh.write(b"%PDF-1.4 fake pdf")

        fake = FakeHttp([
            {"ok": True, "result": {"message_id": 1, "document": {"file_id": "FID_1"}}},
            {"ok": True, "result": {"message_id": 2}},
        ])

        original_tg_call = tg_call_module.tg_call
        original_time = tg_call_module.time
        tg_call_module.time = type("T", (), {"monotonic": staticmethod(lambda: 0.0),
                                             "sleep": staticmethod(lambda s: None)})
        try:
            def scenario() -> Any:
                result = tg_call_module.tg_call(chat_id=42, text="说明", file_path=doc_path,
                                                caption="附件说明")
                # file_id 应该被缓存（缓存路径此时还指向临时文件）
                check(tg_call_module.lookup_file_id(doc_path) == "FID_1", "the file_id was not cached")
                return result

            result = _with_cache_path(cache_path, lambda: _with_fake_http(fake, scenario))
            check("Sent a file" in result, "the file should have been sent: %s" % result)
            check("Sent a text message" in result, "the text should have been sent: %s" % result)
            check(fake.calls == 2, "应发 2 次（文件 + 文字），实际 %s" % fake.calls)

            # 第一次是 multipart 上传文件（body 里要有文件内容和 caption）
            body_text = fake.body_at(0).decode("utf-8")
            check("attach://aisc_file_0" in body_text, "multipart 里应有 attach:// 引用")
            check("附件说明" in body_text, "multipart 里应有 caption")
            check("%PDF-1.4 fake pdf" in body_text, "multipart 里应有文件内容")

            # 第二次是 JSON sendMessage
            second = fake.requests[1]
            payload = json.loads(second.data.decode("utf-8"))
            check(payload.get("chat_id") == 42, "chat_id 不对")
            check(payload.get("text") == "说明", "text 不对")
        finally:
            tg_call_module.tg_call = original_tg_call
            tg_call_module.time = original_time
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_tg_call_uses_fileid_on_second_send() -> None:
    """第二次发同一个文件：走 file_id，零字节上传。"""
    from tools import tg_call as tg_call_module

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        cache_path = os.path.join(tmpdir, "fileids.json")
        doc_path = os.path.join(tmpdir, "note.txt")
        with open(doc_path, "w", encoding="utf-8") as fh:
            fh.write("hello")

        fake = FakeHttp([{"ok": True, "result": {"message_id": 1, "document": {"file_id": "FID_2"}}}])
        original_time = tg_call_module.time
        tg_call_module.time = type("T", (), {"monotonic": staticmethod(lambda: 0.0),
                                             "sleep": staticmethod(lambda s: None)})
        try:
            def scenario() -> Any:
                return tg_call_module.tg_call(chat_id=42, file_path=doc_path)

            _with_cache_path(cache_path, lambda: _with_fake_http(fake, scenario))
            check(fake.calls == 1, "第一次应上传一次")
            first_body = fake.last_body().decode("utf-8")
            check("attach://" in first_body, "第一次应是 multipart 上传")
            check("hello" in first_body, "第一次应带上文件内容")

            fake2 = FakeHttp([{"ok": True, "result": {"message_id": 2, "document": {"file_id": "FID_2"}}}])
            def scenario2() -> Any:
                return tg_call_module.tg_call(chat_id=42, file_path=doc_path)

            result = _with_cache_path(cache_path, lambda: _with_fake_http(fake2, scenario2))
            check("file_id reused" in result, "the second send should reuse the file_id: %s" % result)
            body = fake2.last_body().decode("utf-8")
            check("FID_2" in body, "第二次应传 file_id")
            check("attach://" not in body, "第二次不该再上传文件")
        finally:
            tg_call_module.time = original_time
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_tg_call_caption_truncated() -> None:
    """caption 超 1024 字符要截断。"""
    from tools import tg_call as tg_call_module

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        cache_path = os.path.join(tmpdir, "fileids.json")
        doc_path = os.path.join(tmpdir, "c.txt")
        with open(doc_path, "w", encoding="utf-8") as fh:
            fh.write("x")
        fake = FakeHttp([{"ok": True, "result": {"message_id": 1, "document": {"file_id": "F"}}}])
        original_time = tg_call_module.time
        tg_call_module.time = type("T", (), {"monotonic": staticmethod(lambda: 0.0),
                                             "sleep": staticmethod(lambda s: None)})
        try:
            long_caption = "啊" * 2000

            def scenario() -> Any:
                return tg_call_module.tg_call(chat_id=42, file_path=doc_path, caption=long_caption)

            _with_cache_path(cache_path, lambda: _with_fake_http(fake, scenario))
            body = fake.last_body().decode("utf-8")
            check(body.count("啊") <= 1024, "caption 没截断，出现 %s 次" % body.count("啊"))
        finally:
            tg_call_module.time = original_time
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 8. 独立跑法的 forward 模式
# --------------------------------------------------------------------------
@test
def test_forward_mode_forwards_update_to_runtime() -> None:
    """独立跑法（forward）：update 原样转发给 runtime 的 /tg/webhook。"""
    import urllib.request
    from http.server import BaseHTTPRequestHandler

    received = []

    class FakeRuntime(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            received.append(json.loads(raw.decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt, *args):
            pass

    from http.server import HTTPServer

    server = HTTPServer(("127.0.0.1", 0), FakeRuntime)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    old_url = os.environ.get("AISC_RUNTIME_URL")
    old_mode = os.environ.get("AISC_TG_MODE")
    try:
        os.environ["AISC_RUNTIME_URL"] = "http://127.0.0.1:%d" % port
        os.environ["AISC_TG_MODE"] = "forward"
        update = {"update_id": 4245, "message": {"chat": {"id": 1}, "text": "转发测试"}}
        status = tg_gateway.forward_update_to_runtime(update)
        check("已转发" in status, "应转发：%s" % status)
        check(len(received) == 1, "runtime 应收到 1 个请求")
        check(received[0].get("update_id") == 4245, "转发内容不对")
    finally:
        server.shutdown()
        if old_url is None:
            os.environ.pop("AISC_RUNTIME_URL", None)
        else:
            os.environ["AISC_RUNTIME_URL"] = old_url
        if old_mode is None:
            os.environ.pop("AISC_TG_MODE", None)
        else:
            os.environ["AISC_TG_MODE"] = old_mode


@test
def test_setup_webhook_secret_validation() -> None:
    """secret_token 必须是 1-256 位，只含 A-Za-z0-9_-。"""
    from tg import setup_webhook

    check(setup_webhook.validate_secret("abc-123_XYZ") is True, "合法 secret 被拒了")
    check(setup_webhook.validate_secret("") is True, "空 secret 应放行（表示不设）")
    check(setup_webhook.validate_secret("a" * 256) is True, "256 位应合法")
    check(setup_webhook.validate_secret("a" * 257) is False, "257 位应非法")
    check(setup_webhook.validate_secret("has space") is False, "空格应非法")
    check(setup_webhook.validate_secret("bad!char") is False, "感叹号应非法")
    check(setup_webhook.validate_secret("中文") is False, "中文应非法")


@test
def test_setup_webhook_offset_persistence() -> None:
    """long polling 的 offset 必须持久化。"""
    from tg import setup_webhook

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    original = setup_webhook.OFFSET_PATH
    setup_webhook.OFFSET_PATH = os.path.join(tmpdir, "offset.json")
    try:
        check(setup_webhook.load_offset() == 0, "初始 offset 应为 0")
        setup_webhook.save_offset(12345)
        check(setup_webhook.load_offset() == 12345, "offset 没存上")
        # 重新 import 语义（模拟进程重启）：文件在就该读得到
        check(os.path.exists(setup_webhook.OFFSET_PATH), "offset 文件没落盘")
    finally:
        setup_webhook.OFFSET_PATH = original
        shutil.rmtree(tmpdir, ignore_errors=True)


@test
def test_multipart_retry_rebuilds_body() -> None:
    """网络错误重试时 multipart body 必须重造（流式 body 读一次就没了）。"""
    from tg import client as client_mod

    tmpdir = tempfile.mkdtemp(prefix="aisc-tg-selftest-")
    try:
        path = os.path.join(tmpdir, "r.txt")
        with open(path, "wb") as fh:
            fh.write(b"RETRY-BODY-CONTENT")

        calls = []

        def flaky(req, timeout):
            calls.append(_read_body(req.data))
            if len(calls) == 1:
                raise client_mod.TelegramError("network error", category="network")
            return {"ok": True, "result": {"message_id": 1}}

        original = client_mod._do_request
        client_mod._do_request = flaky
        try:
            data = client_mod.call(
                "sendDocument", {"chat_id": 1},
                files=[("document", "r.txt", path)],
                sleep_func=FakeSleep(), rng=FakeRandom(0.0), max_retries=2,
            )
        finally:
            client_mod._do_request = original

        check(data.get("ok") is True, "重试后应成功")
        check(len(calls) == 2, "应尝试 2 次，实际 %s" % len(calls))
        check(b"RETRY-BODY-CONTENT" in calls[0], "第一次 body 应有文件内容")
        check(b"RETRY-BODY-CONTENT" in calls[1], "第二次 body 应重新带上文件内容")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# runner
# --------------------------------------------------------------------------
def run() -> int:
    # ``get_token`` reads the config file on purpose (the environment is
    # ignored by the product code).  A fresh clone has no config.json, so
    # the self-test writes a throw-away config with a placeholder token and
    # points AISC_CONFIG_PATH at it.  No real credential is involved.
    saved_token = os.environ.get("AISC_TG_BOT_TOKEN")
    saved_cfg_path = os.environ.get("AISC_CONFIG_PATH")
    cfg_dir = tempfile.mkdtemp(prefix="aisc-tg-selftest-config-")
    cfg_path = os.path.join(cfg_dir, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as handle:
        handle.write('{"AISC_TG_BOT_TOKEN": '
                     '"000000000:PLACEHOLDER_TOKEN_FOR_SELFTEST_NOT_REAL"}')
    os.environ["AISC_CONFIG_PATH"] = cfg_path
    os.environ["AISC_TG_BOT_TOKEN"] = "000000000:PLACEHOLDER_TOKEN_FOR_SELFTEST_NOT_REAL"

    try:
        print("=== AISC telegram 自测 ===")
        for wrapper in _TESTS:
            wrapper()

        passed = 0
        failed = 0
        for name, ok, message in _results:
            if ok:
                passed += 1
                print("  PASS  %s" % name)
            else:
                failed += 1
                print("  FAIL  %s  ->  %s" % (name, message))
        print("=== %s passed, %s failed ===" % (passed, failed))
        return 0 if failed == 0 else 1
    finally:
        shutil.rmtree(cfg_dir, ignore_errors=True)
        if saved_token is None:
            os.environ.pop("AISC_TG_BOT_TOKEN", None)
        else:
            os.environ["AISC_TG_BOT_TOKEN"] = saved_token
        if saved_cfg_path is None:
            os.environ.pop("AISC_CONFIG_PATH", None)
        else:
            os.environ["AISC_CONFIG_PATH"] = saved_cfg_path


if __name__ == "__main__":
    sys.exit(run())
