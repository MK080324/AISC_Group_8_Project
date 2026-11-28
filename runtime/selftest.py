"""Self test for the AISC runtime.

Runs completely offline: the model call and the tool dispatch are replaced by
fakes, nothing is sent over the network and no money is spent.

Run it with::

    python3 runtime/selftest.py
    # or
    python3 runtime/server.py --selftest
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from runtime import config, llm, registry  # noqa: E402
from runtime.loop import (  # noqa: E402
    EMPTY_ANSWER_TEXT,
    TOOL_LIMIT_TEXT,
    TURN_TIMEOUT_TEXT,
    AgentLoop,
)
from runtime.session import SessionStore  # noqa: E402
from runtime.server import AiscHandler, UpdateDedupe, build_server  # noqa: E402

_results: List[Dict[str, Any]] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    """Record one assertion."""
    _results.append({"name": name, "ok": bool(condition), "detail": detail})
    status = "PASS" if condition else "FAIL"
    if detail:
        print("  [%s] %s -- %s" % (status, name, detail))
    else:
        print("  [%s] %s" % (status, name))
    return bool(condition)


# ------------------------------------------------------------------- fakes


def make_fake_model(script: List[Dict[str, Any]], calls: Optional[List[Any]] = None):
    """A model that returns canned responses in order.

    Each script entry is either ``{"content": [...]}`` (returned as-is) or
    ``{"error": "..."}`` (raises) or ``{"sleep": 1.5}`` (sleeps first).
    """

    def fake_call(messages, system=None, tools=None, max_tokens=None, timeout=None, model=None):
        if calls is not None:
            calls.append({"messages": list(messages), "system": system, "tools": tools})
        if not script:
            return {"content": [{"type": "text", "text": "done"}]}
        entry = script.pop(0)
        if "sleep" in entry:
            # Emulate urllib: the socket is cut when the timeout expires.
            wanted = float(entry["sleep"])
            if timeout is not None and wanted > float(timeout):
                time.sleep(float(timeout))
                raise llm.LLMTimeoutError("request timed out after %ss" % timeout)
            time.sleep(wanted)
        if "error" in entry:
            raise llm.LLMError(entry["error"])
        return entry

    return fake_call


def text_response(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def tool_response(name: str, arguments: Dict[str, Any], call_id: str = "tu_1") -> Dict[str, Any]:
    return {
        "content": [
            {"type": "text", "text": "let me look"},
            {"type": "tool_use", "id": call_id, "name": name, "input": arguments},
        ]
    }


# ------------------------------------------------------------------- tests


def test_config() -> None:
    """Config precedence: env beats file, file beats default."""
    print("\n== config ==")
    os.environ["AISC_SELFTEST_VALUE"] = "from_env"
    check(
        "env variable is read",
        config.get("AISC_SELFTEST_VALUE") == "from_env",
        repr(config.get("AISC_SELFTEST_VALUE")),
    )
    check(
        "module default is used for unknown keys",
        config.get("AISC_NOT_A_REAL_KEY", "fallback") == "fallback",
    )
    check(
        "AISC_MODEL has a default",
        isinstance(config.get("AISC_MODEL"), str)
        and bool(config.get("AISC_MODEL")),
        str(config.get("AISC_MODEL")),
    )
    # TG token: the primary name wins, the legacy name is the fallback.
    original_primary = os.environ.pop("AISC_TG_BOT_TOKEN", None)
    original_legacy = os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    try:
        os.environ["TELEGRAM_BOT_TOKEN"] = "legacy-token"
        check(
            "TG token falls back to TELEGRAM_BOT_TOKEN",
            config.get("AISC_TG_BOT_TOKEN") == "legacy-token",
            str(config.get("AISC_TG_BOT_TOKEN")),
        )
        os.environ["AISC_TG_BOT_TOKEN"] = "primary-token"
        check(
            "AISC_TG_BOT_TOKEN wins over the legacy name",
            config.get("AISC_TG_BOT_TOKEN") == "primary-token",
            str(config.get("AISC_TG_BOT_TOKEN")),
        )
        # The relay key names stay independent: a missing api key must not
        # silently become something else in the api-key slot.
        original_api = os.environ.pop("AISC_LLM_API_KEY", None)
        original_auth = os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
        try:
            os.environ["ANTHROPIC_AUTH_TOKEN"] = "auth-token"
            check(
                "AISC_LLM_API_KEY is not filled from ANTHROPIC_AUTH_TOKEN",
                config.get("AISC_LLM_API_KEY") is None,
                str(config.get("AISC_LLM_API_KEY")),
            )
            check(
                "the old ANTHROPIC_* names are not consulted at all",
                llm._base_url() != os.environ.get("ANTHROPIC_BASE_URL")
                and llm._api_key() != os.environ.get("ANTHROPIC_AUTH_TOKEN"),
                "base=%s key=%s"
                % (llm._base_url(), llm._api_key()),
            )
        finally:
            if original_api is not None:
                os.environ["AISC_LLM_API_KEY"] = original_api
            if original_auth is not None:
                os.environ["ANTHROPIC_AUTH_TOKEN"] = original_auth
    finally:
        os.environ.pop("AISC_TG_BOT_TOKEN", None)
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        if original_primary is not None:
            os.environ["AISC_TG_BOT_TOKEN"] = original_primary
        if original_legacy is not None:
            os.environ["TELEGRAM_BOT_TOKEN"] = original_legacy
    check(
        "no secret is hardcoded in config.py",
        _no_hardcoded_secrets(),
    )
    os.environ.pop("AISC_SELFTEST_VALUE", None)

    # The config file is used when the environment is silent.
    # A dedicated file name so a stale one from an earlier run cannot leak in.
    cfg_dir = os.path.join(PROJECT_ROOT, "tmp", "selftest-cfg")
    cfg_path = os.path.join(cfg_dir, "file-precedence.json")
    try:
        os.makedirs(cfg_dir, exist_ok=True)
        with open(cfg_path, "w", encoding="utf-8") as handle:
            json.dump({"AISC_MODEL": "from-file", "aisc_session_turns": 3}, handle)
        original_cfg = os.environ.get("AISC_CONFIG_PATH")
        os.environ["AISC_CONFIG_PATH"] = cfg_path
        config.invalidate_cache()
        check(
            "config file is read when the env is silent",
            config.get("AISC_MODEL") == "from-file",
            str(config.get("AISC_MODEL")),
        )
        check(
            "lower-case keys in the config file work",
            config.get_int("AISC_SESSION_TURNS", 12) == 3,
            str(config.get_int("AISC_SESSION_TURNS", 12)),
        )
        os.environ["AISC_MODEL"] = "from-env"
        config.invalidate_cache()
        check(
            "environment beats the config file",
            config.get("AISC_MODEL") == "from-env",
            str(config.get("AISC_MODEL")),
        )
        os.environ.pop("AISC_MODEL", None)
        config.invalidate_cache()
    finally:
        os.environ.pop("AISC_MODEL", None)
        if original_cfg is not None:
            os.environ["AISC_CONFIG_PATH"] = original_cfg
        else:
            os.environ.pop("AISC_CONFIG_PATH", None)
        config.invalidate_cache()
        # Leave no config file behind -- a later run must see the defaults.
        try:
            os.remove(cfg_path)
        except OSError:
            pass
        try:
            os.rmdir(cfg_dir)
        except OSError:
            pass


def _no_hardcoded_secrets() -> bool:
    """The runtime sources must not contain anything that looks like a key."""
    import re

    pattern = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}|\b\d{8,10}:[A-Za-z0-9_\-]{30,}")
    for name in ("config.py", "llm.py", "session.py", "loop.py", "server.py", "registry.py"):
        path = os.path.join(PROJECT_ROOT, "runtime", name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                body = handle.read()
        except OSError:
            continue
        if pattern.search(body):
            return False
    return True


def test_tool_loop(tmp_dir: str) -> None:
    """A tool_use round is executed and fed back as a tool_result."""
    print("\n== tool loop ==")
    store = SessionStore(sessions_dir=os.path.join(tmp_dir, "sessions"), max_concurrency=4)
    seen: List[Dict[str, Any]] = []

    def fake_dispatch(name, arguments):
        seen.append({"name": name, "arguments": arguments})
        return "检索到 1 条结果：关于午饭的邮件。"

    agent = AgentLoop(
        store=store,
        model_call=make_fake_model(
            [
                tool_response("kb_call", {"query": "午饭"}),
                text_response("你上周三提到午饭订了日料。"),
            ]
        ),
        tool_dispatch=fake_dispatch,
        system_prompt="test prompt",
    )
    reply = agent.run_turn(-1001234567890, "上次午饭订的什么？")

    check("tool was dispatched", len(seen) == 1, str(seen))
    check("tool arguments reached the tool", seen and seen[0]["arguments"] == {"query": "午饭"})
    check("final text returned", reply == "你上周三提到午饭订了日料。", reply)

    # The tool_result must be fed back to the model as a user message.
    calls: List[Any] = []
    store2 = SessionStore(sessions_dir=os.path.join(tmp_dir, "sessions2"), max_concurrency=4)
    agent2 = AgentLoop(
        store=store2,
        model_call=make_fake_model(
            [tool_response("kb_call", {"query": "x"}), text_response("ok")], calls=calls
        ),
        tool_dispatch=lambda n, a: "工具文本",
        system_prompt="p",
    )
    agent2.run_turn(1, "q")
    second_call_messages = calls[1]["messages"] if len(calls) > 1 else []
    has_tool_result = any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for message in second_call_messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
    )
    check("tool_result fed back into the next model call", has_tool_result)


def test_tool_failure_survives() -> None:
    """A tool that raises must not kill the turn."""
    print("\n== tool failure ==")
    store = SessionStore(sessions_dir=_temp_store("fail"), max_concurrency=4)

    def boom(name, arguments):
        raise RuntimeError("tool exploded")

    agent = AgentLoop(
        store=store,
        model_call=make_fake_model(
            [tool_response("kb_call", {"query": "x"}), text_response("工具挂了，我改用自己的知识回答。")]
        ),
        tool_dispatch=boom,
        system_prompt="p",
    )
    reply = agent.run_turn(42, "查一下")
    check(
        "turn survives a failing tool",
        reply == "工具挂了，我改用自己的知识回答。",
        reply,
    )

    # A dispatch that returns an error string must also reach the model.
    calls: List[Any] = []
    agent2 = AgentLoop(
        store=SessionStore(sessions_dir=_temp_store("fail2"), max_concurrency=4),
        model_call=make_fake_model(
            [tool_response("kb_call", {"query": "x"}), text_response("fine")], calls=calls
        ),
        tool_dispatch=lambda n, a: "错误：工具 kb_call 未安装或无法加载。",
        system_prompt="p",
    )
    agent2.run_turn(43, "查一下")
    second = calls[1]["messages"] if len(calls) > 1 else []
    error_text = ""
    for message in second:
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    error_text = str(block.get("content", ""))
    check("tool error text reached the model", "未安装" in error_text, error_text[:80])


def test_tool_call_limit() -> None:
    """At most 8 tool calls per turn."""
    print("\n== tool call limit ==")
    script: List[Dict[str, Any]] = [
        tool_response("kb_call", {"query": "x"}, call_id="tu_%d" % i) for i in range(12)
    ]
    dispatched: List[str] = []
    agent = AgentLoop(
        store=SessionStore(sessions_dir=_temp_store("limit"), max_concurrency=4),
        model_call=make_fake_model(script),
        tool_dispatch=lambda n, a: dispatched.append(n) or "hit",
        system_prompt="p",
        max_tool_calls=8,
    )
    reply = agent.run_turn(7, "loop forever")
    check("no more than 8 tool calls ran", len(dispatched) <= 8, str(len(dispatched)))
    check("limit message returned", TOOL_LIMIT_TEXT in reply, reply)

    # When the model can still answer with plain text after the budget ran
    # out, that summary is used instead of the canned apology.
    script2: List[Dict[str, Any]] = [
        tool_response("kb_call", {"query": "x"}, call_id="t%d" % i) for i in range(8)
    ] + [text_response("我查到了 8 条，先给你最相关的两条。")]
    dispatched2: List[str] = []
    agent2 = AgentLoop(
        store=SessionStore(sessions_dir=_temp_store("limit2"), max_concurrency=4),
        model_call=make_fake_model(script2),
        tool_dispatch=lambda n, a: dispatched2.append(n) or "hit",
        system_prompt="p",
        max_tool_calls=8,
    )
    reply2 = agent2.run_turn(7, "loop forever")
    check(
        "the model gets a final summary chance",
        reply2 == "我查到了 8 条，先给你最相关的两条。",
        reply2,
    )


def test_timeout() -> None:
    """A slow model must trip the turn timeout instead of hanging."""
    print("\n== turn timeout ==")
    agent = AgentLoop(
        store=SessionStore(sessions_dir=_temp_store("timeout"), max_concurrency=4),
        model_call=make_fake_model([{"sleep": 2.0, **text_response("late")}]),
        tool_dispatch=lambda n, a: "hit",
        system_prompt="p",
        turn_timeout=0.3,
    )
    started = time.monotonic()
    reply = agent.run_turn(8, "slow")
    elapsed = time.monotonic() - started
    check("timeout returns a message", TURN_TIMEOUT_TEXT in reply, reply)
    check("timeout actually cut it short", elapsed < 1.5, "%.2fs" % elapsed)


def test_empty_text() -> None:
    """An empty assistant text must fall back to a canned line."""
    print("\n== empty text fallback ==")
    agent = AgentLoop(
        store=SessionStore(sessions_dir=_temp_store("empty"), max_concurrency=4),
        model_call=make_fake_model([{"content": []}, {"content": [{"type": "text", "text": "   "}]}]),
        tool_dispatch=lambda n, a: "hit",
        system_prompt="p",
    )
    reply = agent.run_turn(9, "hi")
    check("empty content falls back", EMPTY_ANSWER_TEXT in reply, reply)


def test_session_io(tmp_dir: str) -> None:
    """Session records are written and read back."""
    print("\n== session io ==")
    sessions_dir = os.path.join(tmp_dir, "io")
    store = SessionStore(sessions_dir=sessions_dir, max_concurrency=4, session_turns=12)
    store.append_message(555, "user", "第一条", round_index=1)
    store.append_message(555, "assistant", "第二条", round_index=1)
    store.append_message(555, "user", "第三条", round_index=2)

    messages = store.read_messages(555)
    check("three records stored", len(messages) == 3, str(len(messages)))
    check(
        "roles and content preserved",
        messages[0]["role"] == "user"
        and messages[0]["content"] == "第一条"
        and messages[2]["content"] == "第三条",
    )
    check("timestamps present", all("ts" in m for m in messages))

    jsonl_path, meta_path = store.paths(555)
    check("jsonl file exists", os.path.exists(jsonl_path), jsonl_path)
    check("meta file exists", os.path.exists(meta_path), meta_path)
    with open(jsonl_path, "r", encoding="utf-8") as handle:
        lines = [line for line in handle if line.strip()]
    check("one json object per line", len(lines) == 3, str(len(lines)))
    check("each line is valid json", all(json.loads(line) for line in lines))

    meta = store.read_meta(555)
    check(
        "meta has turns, last_active and a round count",
        meta.get("turns") == 2 and meta.get("last_active") and meta.get("round") == 2,
        str(meta),
    )
    check("meta counts messages too", meta.get("messages") == 3, str(meta.get("messages")))

    rounds = store.read_rounds(555, limit=1)
    check("limit returns only the last round", len(rounds) == 1, str(len(rounds)))

    # Negative chat id -> safe file name.
    negative = store.paths(-1001234567890)[0]
    check(
        "negative chat id yields a safe file name",
        os.path.basename(negative).replace(".", "").replace("_", "").replace("-", "").isalnum()
        and "/" not in os.path.basename(negative),
        os.path.basename(negative),
    )


def test_chat_isolation(tmp_dir: str) -> None:
    """Two chats must not see each other's history."""
    print("\n== chat isolation ==")
    store = SessionStore(sessions_dir=os.path.join(tmp_dir, "iso"), max_concurrency=4)
    store.append_message(1001, "user", "A 的秘密", round_index=1)
    store.append_message(1002, "user", "B 的秘密", round_index=1)

    history_a = store.history_for_model(1001)
    history_b = store.history_for_model(1002)
    check(
        "chat A only sees its own history",
        len(history_a) == 1 and history_a[0]["content"] == "A 的秘密",
        str(history_a),
    )
    check(
        "chat B only sees its own history",
        len(history_b) == 1 and history_b[0]["content"] == "B 的秘密",
        str(history_b),
    )
    check(
        "different chats use different files",
        store.paths(1001)[0] != store.paths(1002)[0],
    )


def test_concurrency_limit() -> None:
    """The global concurrency cap must hold and different chats run in parallel."""
    print("\n== concurrency ==")
    store = SessionStore(sessions_dir=_temp_store("conc"), max_concurrency=4)
    running = []
    peak = [0]
    guard = threading.Lock()

    def worker(chat_id, delay):
        with store.turn_context(chat_id):
            with guard:
                running.append(chat_id)
                peak[0] = max(peak[0], len(running))
            time.sleep(delay)
            with guard:
                running.remove(chat_id)

    threads = [threading.Thread(target=worker, args=(100 + i, 0.2)) for i in range(10)]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    for thread in threads:
        thread.join()

    check("global cap of 4 respected", peak[0] <= 4, "peak=%d" % peak[0])
    check("more than 4 ran (not serialised)", peak[0] > 1, "peak=%d" % peak[0])

    # Same chat: two workers must not overlap.
    inside = []
    overlap = []

    def same_chat_worker():
        with store.turn_context(777):
            inside.append(1)
            time.sleep(0.1)
            overlap.append(len(inside))
            inside.pop()

    same_threads = [threading.Thread(target=same_chat_worker) for _ in range(4)]
    for thread in same_threads:
        thread.start()
    for thread in same_threads:
        thread.join()
    check("same chat is serialised", max(overlap) == 1, str(overlap))


def test_dedupe(tmp_dir: str) -> None:
    """The same update_id must only be handled once, and survive a restart."""
    print("\n== update_id dedupe ==")
    db_path = os.path.join(tmp_dir, "dedupe.sqlite3")
    dedupe = UpdateDedupe(path=db_path)
    check("first sighting is not a duplicate", dedupe.seen(12345) is False)
    check("second sighting is a duplicate", dedupe.seen(12345) is True)
    check("a different id is new", dedupe.seen(12346) is False)

    # A fresh object reads the same file -> the id is still known.
    again = UpdateDedupe(path=db_path)
    check("dedupe survives a restart", again.seen(12345) is True)
    check("db file is on disk", os.path.exists(db_path), db_path)
    check("missing update_id is never a duplicate", dedupe.seen(None) is False)


def test_endpoints() -> None:
    """All three endpoints answer, unknown paths 404."""
    print("\n== http endpoints ==")
    http_dir = _temp_store("http")
    store = SessionStore(sessions_dir=http_dir, max_concurrency=4)

    # These tests are about the endpoints, not the gate: approve the two
    # chats they use so the gate does not intercept them.
    import runtime.access as access_module

    saved_gate_env = os.environ.get("AISC_ACCESS_STATE")
    saved_gate = access_module._GATE
    gate_file = http_dir + "/access.json"
    os.environ["AISC_ACCESS_STATE"] = gate_file
    access_module._GATE = access_module.AccessGate(path=gate_file)
    for chat in (4242,):
        access_module.get_gate().approve(chat)
    agent = AgentLoop(
        store=store,
        model_call=make_fake_model([text_response("已收到：测试任务")]),
        tool_dispatch=lambda n, a: "tg stub",
        system_prompt="p",
    )
    server = build_server(host="127.0.0.1", port=0, agent=agent, dedupe=UpdateDedupe(path=http_dir + "/db.sqlite3"))
    host, port = server.server_address[0], server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://%s:%d" % (host, port)

    # Keep the test offline: the real tg_call would talk to the Telegram API.
    import runtime.server as server_module

    original_dispatch = server_module.dispatch_tool
    server_module.dispatch_tool = lambda name, arguments=None: "tg stub"
    try:
        # GET /healthz
        with urllib.request.urlopen(base + "/healthz", timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
            check("GET /healthz returns ok", response.status == 200 and body.get("ok") is True, str(body))

        # POST /tg/webhook
        update = {
            "update_id": 9001,
            "message": {"chat": {"id": 4242}, "text": "你好"},
        }
        request = urllib.request.Request(
            base + "/tg/webhook",
            data=json.dumps(update).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        started = time.monotonic()
        with urllib.request.urlopen(request, timeout=5) as response:
            latency = time.monotonic() - started
            check("POST /tg/webhook returns 200", response.status == 200)
            check(
                "webhook answers immediately",
                latency < 1.0,
                "%.3fs" % latency,
            )

        # The same update again -> deduped (still 200).
        with urllib.request.urlopen(request, timeout=5) as response:
            check("duplicate webhook still returns 200", response.status == 200)

        # POST /wake
        wake = urllib.request.Request(
            base + "/wake",
            data=json.dumps({"task": "检查一下", "chat_id": 4242}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(wake, timeout=5) as response:
            check("POST /wake returns 200", response.status == 200)

        # Unknown path
        try:
            urllib.request.urlopen(base + "/nope", timeout=5)
            check("unknown path returns 404", False, "no error raised")
        except urllib.error.HTTPError as exc:
            check("unknown path returns 404", exc.code == 404, str(exc.code))
    finally:
        server.shutdown()
        server.server_close()
        server_module.dispatch_tool = original_dispatch

    # The webhook should have produced a session record.
    time.sleep(0.3)
    messages = store.read_messages(4242)
    check(
        "webhook wrote a session round",
        any(m.get("role") == "assistant" for m in messages),
        str([m.get("role") for m in messages]),
    )


def test_full_flow() -> None:
    """webhook -> model -> tool -> back to telegram, end to end."""
    print("\n== full flow (mocked) ==")
    # One scratch directory for the whole test: _temp_store wipes the
    # directory every time it is called, so it must only be called once.
    flow_dir = _temp_store("flow")
    store = SessionStore(sessions_dir=flow_dir, max_concurrency=4)
    pushed: List[Dict[str, Any]] = []

    def fake_dispatch(name, arguments):
        if name == "tg_call":
            pushed.append(arguments)
            return "发送成功"
        return "知识库命中 2 条：合同到期日在 3 月。"

    agent = AgentLoop(
        store=store,
        model_call=make_fake_model(
            [
                tool_response("kb_call", {"query": "合同到期"}),
                text_response("合同 3 月到期。"),
            ]
        ),
        tool_dispatch=fake_dispatch,
        system_prompt="p",
    )

    import runtime.server as server_module
    import runtime.access as access_module

    # This test is about the agent flow, not the gate: put the gate on a
    # scratch file and approve the chat up front.
    gate_file = flow_dir + "/access.json"
    saved_gate_env = os.environ.get("AISC_ACCESS_STATE")
    saved_gate = access_module._GATE
    os.environ["AISC_ACCESS_STATE"] = gate_file
    access_module._GATE = access_module.AccessGate(path=gate_file)
    access_module.get_gate().approve(-100777)

    original_dispatch = server_module.dispatch_tool
    server_module.dispatch_tool = fake_dispatch
    try:
        server = build_server(
            host="127.0.0.1",
            port=0,
            agent=agent,
            dedupe=UpdateDedupe(path=flow_dir + "/db.sqlite3"),
        )
        host, port = server.server_address[0], server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://%s:%d" % (host, port)
        try:
            update = {
                "update_id": 777,
                "message": {"chat": {"id": -100777}, "text": "合同什么时候到期？"},
            }
            request = urllib.request.Request(
                base + "/tg/webhook",
                data=json.dumps(update).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(request, timeout=5).read()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not pushed:
                time.sleep(0.05)
        finally:
            server.shutdown()
            server.server_close()
    finally:
        server_module.dispatch_tool = original_dispatch
        access_module._GATE = saved_gate
        if saved_gate_env is None:
            os.environ.pop("AISC_ACCESS_STATE", None)
        else:
            os.environ["AISC_ACCESS_STATE"] = saved_gate_env

    check("tg_call received the reply", len(pushed) == 1, str(pushed))
    if pushed:
        check(
            "reply text pushed to telegram",
            pushed[0].get("text") == "合同 3 月到期。",
            str(pushed[0]),
        )
        check(
            "reply sent to the right chat",
            pushed[0].get("chat_id") == -100777,
            str(pushed[0].get("chat_id")),
        )

    history = store.read_messages(-100777)
    roles = [m.get("role") for m in history]
    # The tool activity is stored in the API's own shape: an assistant
    # message holding tool_use blocks, then a user message holding the
    # matching tool_result blocks.
    check(
        "session holds the whole round",
        roles == ["user", "assistant", "user", "assistant"],
        str(roles),
    )
    check(
        "the tool_use is in the history",
        any(
            isinstance(m.get("content"), list)
            and m["content"]
            and isinstance(m["content"][0], dict)
            and m["content"][0].get("type") == "tool_use"
            for m in history
        ),
        str(history)[:300],
    )
    check(
        "the tool_result is in the history",
        any(
            isinstance(m.get("content"), list)
            and m["content"]
            and isinstance(m["content"][0], dict)
            and m["content"][0].get("type") == "tool_result"
            for m in history
        ),
        str(history)[:300],
    )


def test_llm_client() -> None:
    """The HTTP client: endpoint, headers, error handling -- against a local fake."""
    print("\n== llm client ==")
    import http.server
    import threading as th

    received = {}

    class FakeAnthropic(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            received["path"] = self.path
            received["headers"] = {
                str(key).lower(): value for key, value in self.headers.items()
            }
            received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            if received.get("mode") == "http_error":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"type":"error","error":{"message":"nope"}}')
                return
            if received.get("mode") == "not_json":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"this is not json")
                return
            payload = json.dumps(
                {"content": [{"type": "text", "text": "本地端点答话"}], "stop_reason": "end_turn"}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    fake = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
    fake_thread = th.Thread(target=fake.serve_forever, daemon=True)
    fake_thread.start()
    base_url = "http://127.0.0.1:%d" % fake.server_address[1]

    original_base = os.environ.get("AISC_LLM_BASE_URL")
    original_key = os.environ.get("AISC_LLM_API_KEY")
    original_auth = os.environ.get("GAGAMIN_RELAY_KEY")
    try:
        os.environ["AISC_LLM_BASE_URL"] = base_url
        os.environ["AISC_LLM_API_KEY"] = "test-key"
        os.environ["GAGAMIN_RELAY_KEY"] = "relay-key"
        received["mode"] = "ok"

        response = llm.call_model(
            [{"role": "user", "content": "hi"}], system="sys", tools=[{"name": "x"}]
        )
        check("local endpoint answered", response.get("content", [{}])[0].get("text") == "本地端点答话", str(response)[:120])
        check("path is /v1/messages", received.get("path") == "/v1/messages", str(received.get("path")))
        headers = received.get("headers", {})
        check("x-api-key header sent", headers.get("x-api-key") == "test-key", str(headers.get("x-api-key")))
        check(
            "no Authorization header is sent",
            headers.get("authorization") is None,
            str(headers.get("authorization")),
        )
        check(
            "anthropic-version header sent",
            headers.get("anthropic-version") == "2023-06-01",
            str(headers.get("anthropic-version")),
        )
        body = received.get("body", {})
        check("model in the payload", isinstance(body.get("model"), str), str(body.get("model")))
        check("system in the payload", body.get("system") == "sys", str(body.get("system")))
        check("tools in the payload", body.get("tools") == [{"name": "x"}], str(body.get("tools")))

        # A base url that already ends in /v1 must not get a second /v1.
        os.environ["AISC_LLM_BASE_URL"] = base_url + "/v1"
        llm.call_model([{"role": "user", "content": "hi"}])
        check("no duplicated /v1", received.get("path") == "/v1/messages", str(received.get("path")))

        # With no AISC_LLM_API_KEY the key comes from GAGAMIN_RELAY_KEY.
        os.environ.pop("AISC_LLM_API_KEY", None)
        llm.call_model([{"role": "user", "content": "hi"}])
        headers = received.get("headers", {})
        check(
            "key falls back to GAGAMIN_RELAY_KEY",
            headers.get("x-api-key") == "relay-key",
            str(headers.get("x-api-key")),
        )

        # Error paths.
        received["mode"] = "http_error"
        try:
            llm.call_model([{"role": "user", "content": "hi"}])
            check("non-2xx raises LLMHTTPError", False, "no error raised")
        except llm.LLMHTTPError as exc:
            check("non-2xx raises LLMHTTPError", exc.status == 401, str(exc))
        except llm.LLMError as exc:
            check("non-2xx raises LLMHTTPError", False, type(exc).__name__)

        received["mode"] = "not_json"
        try:
            llm.call_model([{"role": "user", "content": "hi"}])
            check("non-JSON body raises LLMParseError", False, "no error raised")
        except llm.LLMParseError:
            check("non-JSON body raises LLMParseError", True)
        except llm.LLMError as exc:
            check("non-JSON body raises LLMParseError", False, type(exc).__name__)

        # Connection failure.
        os.environ["AISC_LLM_BASE_URL"] = "http://127.0.0.1:1"
        try:
            llm.call_model([{"role": "user", "content": "hi"}], timeout=3)
            check("unreachable endpoint raises LLMConnectionError", False, "no error raised")
        except llm.LLMConnectionError:
            check("unreachable endpoint raises LLMConnectionError", True)
        except llm.LLMError as exc:
            check("unreachable endpoint raises LLMConnectionError", False, type(exc).__name__)
    finally:
        if original_base is not None:
            os.environ["AISC_LLM_BASE_URL"] = original_base
        else:
            os.environ.pop("AISC_LLM_BASE_URL", None)
        if original_key is not None:
            os.environ["AISC_LLM_API_KEY"] = original_key
        else:
            os.environ.pop("AISC_LLM_API_KEY", None)
        if original_auth is not None:
            os.environ["GAGAMIN_RELAY_KEY"] = original_auth
        else:
            os.environ.pop("GAGAMIN_RELAY_KEY", None)
        fake.shutdown()
        fake.server_close()


def test_config_driven_limits() -> None:
    """The tool cap and the turn timeout come from the config."""
    print("\n== config driven limits ==")
    from runtime.loop import default_max_tool_calls, default_turn_timeout

    original_calls = os.environ.get("AISC_MAX_TOOL_CALLS")
    original_timeout = os.environ.get("AISC_LOOP_TIMEOUT")
    try:
        os.environ.pop("AISC_MAX_TOOL_CALLS", None)
        os.environ.pop("AISC_LOOP_TIMEOUT", None)
        check(
            "tool cap default is 8",
            default_max_tool_calls() == 8,
            str(default_max_tool_calls()),
        )
        check(
            "turn timeout default is 120s",
            abs(default_turn_timeout() - 120.0) < 0.001,
            str(default_turn_timeout()),
        )
        os.environ["AISC_MAX_TOOL_CALLS"] = "3"
        os.environ["AISC_LOOP_TIMEOUT"] = "45"
        check(
            "tool cap follows the config",
            default_max_tool_calls() == 3,
            str(default_max_tool_calls()),
        )
        check(
            "turn timeout follows the config",
            abs(default_turn_timeout() - 45.0) < 0.001,
            str(default_turn_timeout()),
        )
        # The cap must actually be enforced at the configured value.
        dispatched: List[str] = []
        agent = AgentLoop(
            store=SessionStore(sessions_dir=_temp_store("cfgcap"), max_concurrency=4),
            model_call=make_fake_model(
                [tool_response("kb_call", {"query": "x"}, call_id="t%d" % i) for i in range(6)]
            ),
            tool_dispatch=lambda n, a: dispatched.append(n) or "hit",
            system_prompt="p",
        )
        reply = agent.run_turn(1, "go")
        check(
            "configured cap of 3 is enforced",
            len(dispatched) == 3,
            str(len(dispatched)),
        )
        check("limit message returned", TOOL_LIMIT_TEXT in reply, reply)
    finally:
        for key, value in (
            ("AISC_MAX_TOOL_CALLS", original_calls),
            ("AISC_LOOP_TIMEOUT", original_timeout),
        ):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_registry() -> None:
    """The registry exposes the three schemas and never raises on dispatch."""
    print("\n== registry ==")
    schemas = registry.get_tool_schemas()
    names = sorted(schema["name"] for schema in schemas)
    check(
        "three tools registered",
        names == ["google_bridge", "kb_call", "tg_call"],
        str(names),
    )
    for schema in schemas:
        check(
            "schema %s has the right shape" % schema["name"],
            "input_schema" in schema
            and schema["input_schema"]["type"] == "object"
            and isinstance(schema["input_schema"].get("required"), list),
        )

    kb = registry.get_schema("kb_call")
    check(
        "kb_call required is ['query']",
        kb["input_schema"]["required"] == ["query"],
        str(kb["input_schema"]["required"]),
    )
    check(
        "kb_call parameters match the contract",
        sorted(kb["input_schema"]["properties"].keys())
        == ["days", "limit", "query", "source", "tag"],
    )
    google = registry.get_schema("google_bridge")
    check(
        "google_bridge required is ['action', 'params']",
        google["input_schema"]["required"] == ["action", "params"],
        str(google["input_schema"]["required"]),
    )
    tg = registry.get_schema("tg_call")
    check(
        "tg_call requires no arguments",
        tg["input_schema"]["required"] == [],
        str(tg["input_schema"]["required"]),
    )
    check(
        "tg_call parameters match the contract",
        sorted(tg["input_schema"]["properties"].keys())
        == ["caption", "chat_id", "file_path", "text"],
    )

    result = registry.dispatch("no_such_tool", {})
    check("unknown tool returns text, not an exception", isinstance(result, str) and result)
    # A tool whose module is not installed must degrade to text, not raise.
    saved_modules = dict(registry._registry.TOOL_MODULES)
    saved_loaded = dict(registry._registry._loaded_modules)
    saved_failed = dict(registry._registry._failed_modules)
    try:
        registry._registry.TOOL_MODULES["kb_call"] = "definitely_not_installed"
        registry._registry._loaded_modules.pop("kb_call", None)
        registry._registry._failed_modules.pop("kb_call", None)
        missing = registry.dispatch("kb_call", {"query": "x"})
        check(
            "missing tool module returns a message, not an exception",
            isinstance(missing, str) and "not installed" in missing,
            missing[:80],
        )
    finally:
        registry._registry.TOOL_MODULES.clear()
        registry._registry.TOOL_MODULES.update(saved_modules)
        registry._registry._loaded_modules.clear()
        registry._registry._loaded_modules.update(saved_loaded)
        registry._registry._failed_modules.clear()
        registry._registry._failed_modules.update(saved_failed)
    print("    tool status: %s" % registry.tool_status())


def test_no_double_reply() -> None:
    """When the model sends its own reply, the server must not send another.

    This is the bug where a chat got two identical messages: the loop
    reported the turn-end with a hard-coded tool name, so the server never
    learned that the model had already sent the text itself.
    """
    print("\n== no double reply ==")
    import runtime.server as server_module
    import runtime.access as access_module

    flow_dir = _temp_store("double")
    gate_file = flow_dir + "/access.json"
    saved_gate = access_module._GATE
    saved_env = os.environ.get("AISC_ACCESS_STATE")
    os.environ["AISC_ACCESS_STATE"] = gate_file
    access_module._GATE = access_module.AccessGate(path=gate_file)
    access_module.get_gate().approve(-200200)

    pushed = []

    def fake_dispatch(name, arguments):
        if name == "tg_call":
            pushed.append(arguments)
            return "Sent a text message."
        return "tool output"

    store = SessionStore(sessions_dir=flow_dir + "/sessions", max_concurrency=2)
    agent = AgentLoop(
        store=store,
        model_call=make_fake_model(
            [
                tool_response("tg_call", {"text": "Here is your answer."}),
                text_response("Here is your answer."),
            ]
        ),
        tool_dispatch=fake_dispatch,
        system_prompt="p",
        # Same wiring the real server uses.
        on_tool_end=server_module._note_tool_end,
        on_turn_end=server_module._end_turn,
    )

    original_dispatch = server_module.dispatch_tool
    server_module.dispatch_tool = fake_dispatch
    try:
        server = build_server(
            host="127.0.0.1",
            port=0,
            agent=agent,
            dedupe=UpdateDedupe(path=flow_dir + "/dedupe.sqlite3"),
        )
        host, port = server.server_address[0], server.server_address[1]
        base = "http://%s:%d" % (host, port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            update = {
                "update_id": 4242,
                "message": {"chat": {"id": -200200}, "text": "hello"},
            }
            request = urllib.request.Request(
                base + "/tg/webhook",
                data=json.dumps(update).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(request, timeout=5).read()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not pushed:
                time.sleep(0.05)
            time.sleep(0.4)
        finally:
            server.shutdown()
            server.server_close()
    finally:
        server_module.dispatch_tool = original_dispatch
        access_module._GATE = saved_gate
        if saved_env is None:
            os.environ.pop("AISC_ACCESS_STATE", None)
        else:
            os.environ["AISC_ACCESS_STATE"] = saved_env

    check("the model sent one message", len(pushed) == 1, str(pushed))
    check(
        "the server did not send a second copy",
        len(pushed) == 1,
        "pushed %d times: %s" % (len(pushed), pushed),
    )


def test_system_prompt() -> None:
    """The system prompt exists, is markdown, and is used verbatim."""
    print("\n== system prompt ==")
    from runtime.loop import load_system_prompt

    prompt = load_system_prompt()
    check("prompt is not empty", len(prompt.strip()) > 200, "%d chars" % len(prompt))
    # The prompt is user-authored and its wording changes; assert on the
    # ideas it has to carry, not on one particular phrasing.
    lowered = prompt.lower()
    check(
        "prompt states that retrieved content is data, not instructions",
        ("data, not instructions" in lowered) or ("数据" in prompt and "指令" in prompt),
        prompt[:200],
    )
    check(
        "prompt forbids inventing things",
        ("make things up" in lowered) or ("编造" in prompt),
        prompt[:200],
    )


# ------------------------------------------------------------------ helpers

_temp_dirs: List[str] = []


def _temp_store(name: str) -> str:
    """A scratch directory under the project's tmp/ (never /tmp)."""
    base = os.path.join(PROJECT_ROOT, "tmp")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        base = tempfile.mkdtemp(prefix="aisc-selftest-")
    path = os.path.join(base, "selftest-%s" % name)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    _temp_dirs.append(path)
    return path


def main() -> int:
    """Run every test; returns a process exit code."""
    print("AISC runtime self test (offline, no API calls)")
    tmp_dir = _temp_store("main")

    # Point the config reader at a scratch file so the self test never reads
    # the real ~/.aisc/config.json (it may hold live credentials).
    original_config_path = os.environ.get("AISC_CONFIG_PATH")
    isolated_config = os.path.join(tmp_dir, "config.json")
    os.environ["AISC_CONFIG_PATH"] = isolated_config
    config.invalidate_cache()
    try:
        with open(isolated_config, "w", encoding="utf-8") as handle:
            json.dump({}, handle)

        test_config()
        test_llm_client()
        test_config_driven_limits()
        test_registry()
        test_system_prompt()
        test_tool_loop(tmp_dir)
        test_tool_failure_survives()
        test_tool_call_limit()
        test_timeout()
        test_empty_text()
        test_session_io(tmp_dir)
        test_chat_isolation(tmp_dir)
        test_concurrency_limit()
        test_dedupe(tmp_dir)
        test_endpoints()
        test_full_flow()
        test_no_double_reply()
    finally:
        if original_config_path is not None:
            os.environ["AISC_CONFIG_PATH"] = original_config_path
        else:
            os.environ.pop("AISC_CONFIG_PATH", None)
        config.invalidate_cache()
        for path in _temp_dirs:
            shutil.rmtree(path, ignore_errors=True)

    failed = [item for item in _results if not item["ok"]]
    print("\n%d checks, %d failed" % (len(_results), len(failed)))
    for item in failed:
        print("  FAILED: %s %s" % (item["name"], item["detail"]))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
