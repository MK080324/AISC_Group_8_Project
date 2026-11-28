"""Offline tests for the factory reset and the tool-activity storage.

No network, no model, no Telegram.
"""

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import loop as loop_mod  # noqa: E402
from runtime import reset as reset_mod  # noqa: E402
from runtime.session import SessionStore  # noqa: E402

_FAILURES = []
_TOTAL = [0]


def check(name, condition, detail=""):
    _TOTAL[0] += 1
    if condition:
        print("  [PASS] %s" % name)
    else:
        print("  [FAIL] %s %s" % (name, detail))
        _FAILURES.append(name)


def _text_response(text):
    return {"content": [{"type": "text", "text": text}]}


def _tool_response(tool_id, name, arguments):
    return {
        "content": [
            {"type": "tool_use", "id": tool_id, "name": name, "input": arguments}
        ]
    }


def test_factory_reset():
    print("\n== factory reset ==")
    root = tempfile.mkdtemp(prefix="aisc-reset-")
    try:
        sessions = os.path.join(root, "sessions")
        os.makedirs(sessions)
        chat_file = os.path.join(sessions, "111.jsonl")
        with open(chat_file, "w", encoding="utf-8") as handle:
            handle.write('{"role":"user","content":"hi"}\n')
        meta_file = os.path.join(sessions, "111.meta.json")
        with open(meta_file, "w", encoding="utf-8") as handle:
            handle.write("{}")

        proactive = os.path.join(root, "proactive.json")
        with open(proactive, "w", encoding="utf-8") as handle:
            json.dump({"111": {"enabled": True}}, handle)

        dedupe = os.path.join(root, "updates.sqlite3")
        with open(dedupe, "w", encoding="utf-8") as handle:
            handle.write("x")

        index = os.path.join(root, "kb_index")
        os.makedirs(index)

        report = reset_mod.factory_reset(root=root)
        check("session file gone", not os.path.exists(chat_file))
        check("session meta gone", not os.path.exists(meta_file))
        check("proactive file gone", not os.path.exists(proactive))
        check("dedupe table gone", not os.path.exists(dedupe))
        check("kb index kept", os.path.isdir(index))
        check("report lists removals", len(report["removed"]) >= 3, str(report))

        # Running it again on an empty state must not blow up.
        report2 = reset_mod.factory_reset(root=root)
        check("second run is harmless", report2["removed"] == [], str(report2))

        # A missing state directory is fine too.
        missing = os.path.join(root, "does-not-exist")
        report3 = reset_mod.factory_reset(root=missing)
        check("missing state dir is fine", report3["removed"] == [], str(report3))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_tool_activity_is_stored():
    print("\n== tool activity is stored ==")
    root = tempfile.mkdtemp(prefix="aisc-toolstore-")
    try:
        store = SessionStore(sessions_dir=root, max_concurrency=2)

        # The model asks for a tool, then answers.
        responses = [
            _tool_response("tu_1", "kb_call", {"query": "invoice"}),
            _text_response("有 2 封 invoice 邮件。"),
        ]
        calls = {"n": 0}

        def model_call(messages, **kwargs):
            index = min(calls["n"], len(responses) - 1)
            calls["n"] += 1
            return responses[index]

        agent = loop_mod.AgentLoop(
            store=store,
            model_call=model_call,
            tool_dispatch=lambda name, args: "命中 2 条 invoice 邮件",
            system_prompt="p",
        )
        reply = agent.run_turn(555, "最近有 invoice 吗？")

        check("final reply returned", "invoice" in reply, reply)

        records = store.read_messages(555)
        roles = [r.get("role") for r in records]
        check("user message stored", "user" in roles, str(roles))
        check("assistant answer stored", "assistant" in roles, str(roles))

        # The tool activity is in there, in the API's own shape.
        tool_use_record = None
        tool_result_record = None
        for record in records:
            content = record.get("content")
            if isinstance(content, list) and content:
                block = content[0]
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_use_record = record
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tool_result_record = record

        check("tool_use stored", tool_use_record is not None)
        check("tool_result stored", tool_result_record is not None)

        if tool_use_record:
            block = tool_use_record["content"][0]
            check("tool_use has the name", block.get("name") == "kb_call", str(block))
            check("tool_use has the input", block.get("input") == {"query": "invoice"},
                  str(block))
            check("tool_use has an id", bool(block.get("id")), str(block))
        if tool_result_record:
            block = tool_result_record["content"][0]
            check("tool_result has the tool output",
                  "命中 2 条" in str(block.get("content")), str(block))
            check("tool_result points at the tool_use",
                  bool(block.get("tool_use_id")), str(block))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_tool_activity_is_fed_back():
    print("\n== tool activity is fed back to the model ==")
    root = tempfile.mkdtemp(prefix="aisc-toolfed-")
    try:
        store = SessionStore(sessions_dir=root, max_concurrency=2)
        agent = loop_mod.AgentLoop(
            store=store,
            model_call=lambda m, **k: _text_response("ok"),
            tool_dispatch=lambda name, args: "tool output",
            system_prompt="p",
        )
        # First turn: the model uses a tool.
        responses = [_tool_response("tu_1", "kb_call", {"query": "invoice"}),
                     _text_response("done")]
        calls = {"n": 0}

        def model_call(messages, **kwargs):
            index = min(calls["n"], len(responses) - 1)
            calls["n"] += 1
            return responses[index]

        agent.model_call = model_call
        agent.run_turn(777, "查一下")

        # Second turn: the history handed to the model must contain the
        # tool_use and the tool_result.
        seen = {}

        def capturing_model(messages, **kwargs):
            seen["messages"] = list(messages)
            return _text_response("第二次")

        agent.model_call = capturing_model
        agent.run_turn(777, "再查一下")

        messages = seen.get("messages", [])
        kinds = []
        for message in messages:
            content = message.get("content")
            if isinstance(content, list) and content:
                for block in content:
                    if isinstance(block, dict):
                        kinds.append(block.get("type"))

        check("history contains a tool_use", "tool_use" in kinds, str(kinds))
        check("history contains a tool_result", "tool_result" in kinds, str(kinds))
        check("history still contains the user message",
              any(m.get("role") == "user" and isinstance(m.get("content"), str)
                  for m in messages), str(messages)[:200])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_searching_notice():
    print("\n== searching notice ==")
    root = tempfile.mkdtemp(prefix="aisc-notice-")
    try:
        store = SessionStore(sessions_dir=root, max_concurrency=2)
        notices = []
        ends = []

        responses = [
            _tool_response("tu_1", "kb_call", {"query": "invoice"}),
            _tool_response("tu_2", "kb_call", {"query": "receipt"}),
            _text_response("done"),
        ]
        calls = {"n": 0}

        def model_call(messages, **kwargs):
            index = min(calls["n"], len(responses) - 1)
            calls["n"] += 1
            return responses[index]

        agent = loop_mod.AgentLoop(
            store=store,
            model_call=model_call,
            tool_dispatch=lambda name, args: "out",
            system_prompt="p",
            on_tool_start=lambda chat_id, tool_name: (
                notices.append((chat_id, tool_name)),
                tool_name == "kb_call",
            )[1],
            on_turn_end=lambda chat_id: ends.append(chat_id),
        )
        agent.run_turn(888, "查两样东西")

        check("notice sent", len(notices) >= 1, str(notices))
        check("one notice per turn, not per lookup", len(notices) == 1, str(notices))
        check("notice carries the chat id", notices and notices[0][0] == 888, str(notices))
        check(
            "the notice names the tool that ran",
            all(name == "kb_call" for _, name in notices),
            str(notices),
        )
        check(
            "the notice comes down once the turn is answered",
            len(ends) == 1,
            str(ends),
        )

        # A turn with no tool call sends no notice.
        notices2 = []
        agent2 = loop_mod.AgentLoop(
            store=store,
            model_call=lambda m, **k: _text_response("直接回答"),
            tool_dispatch=lambda name, args: "out",
            system_prompt="p",
            on_tool_start=lambda chat_id, tool_name: (
                notices2.append((chat_id, tool_name)), False
            )[1],
        )
        agent2.run_turn(889, "不用查")
        check("no notice without a tool call", notices2 == [], str(notices2))

        # A tool that does not search must not produce a notice.
        notices3 = []
        agent4 = loop_mod.AgentLoop(
            store=store,
            model_call=model_call,
            tool_dispatch=lambda name, args: "out",
            system_prompt="p",
            on_tool_start=lambda chat_id, tool_name: (
                notices3.append((chat_id, tool_name)),
                tool_name == "kb_call",
            )[1],
        )
        agent4.run_turn(891, "just send")
        check(
            "a tool that does not search produces no notice",
            all(name != "tg_call" for _, name in notices3)
            and all(name == "kb_call" for _, name in notices3),
            str(notices3),
        )

        # A broken notice must not break the turn.
        def boom(chat_id, tool_name):
            raise RuntimeError("notice failed")

        agent3 = loop_mod.AgentLoop(
            store=store,
            model_call=model_call,
            tool_dispatch=lambda name, args: "out",
            system_prompt="p",
            on_tool_start=boom,
        )
        reply = agent3.run_turn(890, "查一下")
        check("a failing notice does not break the turn", bool(reply), reply)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_chat_id_defaults_to_the_current_turn():
    print("\n== tg_call chat_id defaults to the current turn ==")
    root = tempfile.mkdtemp(prefix="aisc-chatid-")
    try:
        from tools import tg_call as tg_call_module

        store = SessionStore(sessions_dir=root, max_concurrency=2)
        sent = []

        def fake_dispatch(name, arguments):
            # Record what the tool would actually send -- the chat id is
            # resolved inside the tool, not by the model.
            if name == "tg_call":
                resolved = tg_call_module._resolve_chat_id(
                    (arguments or {}).get("chat_id")
                )
                sent.append((name, resolved))
                return "Sent a text message (chat_id=%s)." % resolved
            return "tool output"

        responses = [
            _tool_response("tu_1", "tg_call", {"text": "hello"}),
            _text_response("done"),
        ]
        calls = {"n": 0}

        def model_call(messages, **kwargs):
            index = min(calls["n"], len(responses) - 1)
            calls["n"] += 1
            return responses[index]

        agent = loop_mod.AgentLoop(
            store=store,
            model_call=model_call,
            tool_dispatch=fake_dispatch,
            system_prompt="p",
        )
        agent.run_turn(4242, "say hello")

        tg_calls = [chat for name, chat in sent if name == "tg_call"]
        check("the model did call tg_call", len(tg_calls) >= 1, str(sent))

        # The model did not pass chat_id. The tool must have filled it in
        # with the chat of the turn -- otherwise the message goes to chat 0
        # and Telegram answers "chat not found".
        if tg_calls:
            check(
                "chat_id was filled in from the turn",
                tg_calls[0] == 4242,
                str(tg_calls[0]),
            )

        # After the turn the hint is gone again.
        check(
            "the turn hint is cleared afterwards",
            tg_call_module.current_chat() is None,
            str(tg_call_module.current_chat()),
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    test_factory_reset()
    test_tool_activity_is_stored()
    test_tool_activity_is_fed_back()
    test_searching_notice()
    test_chat_id_defaults_to_the_current_turn()
    print("\n%d checks, %d failed" % (_TOTAL[0], len(_FAILURES)))
    if _FAILURES:
        for name in _FAILURES:
            print("  FAILED: %s" % name)
        return 1
    print("SELFTEST OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
