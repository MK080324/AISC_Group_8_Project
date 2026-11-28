"""Offline tests for the /proactive reminder feature.

No network, no model, no Telegram. Everything here is a fake.
"""

import json
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import proactive, server  # noqa: E402

_FAILURES = []
_TOTAL = [0]


def check(name, condition, detail=""):
    _TOTAL[0] += 1
    if condition:
        print("  [PASS] %s" % name)
    else:
        print("  [FAIL] %s %s" % (name, detail))
        _FAILURES.append(name)


def _tmp_state():
    directory = tempfile.mkdtemp(prefix="aisc-proactive-")
    return os.path.join(directory, "proactive.json"), directory


class FakeAgent(object):
    """Records the turns it was asked to run."""

    def __init__(self, fail_on=None):
        self.turns = []
        self.fail_on = fail_on or set()

    def run_turn(self, chat_id, text):
        if chat_id in self.fail_on:
            raise RuntimeError("boom")
        self.turns.append((chat_id, text))
        return "ok"


def test_store_toggle():
    print("\n== proactive store ==")
    path, directory = _tmp_state()
    try:
        store = proactive.ProactiveStore(path=path)
        check("starts disabled", store.is_enabled(111) is False)
        check("toggle on", store.toggle(111) is True)
        check("reads back as on", store.is_enabled(111) is True)
        check("toggle off", store.toggle(111) is False)
        check("reads back as off", store.is_enabled(111) is False)

        # Per-user isolation: A on, B untouched.
        store.toggle(111)
        check("user A on", store.is_enabled(111) is True)
        check("user B unaffected", store.is_enabled(222) is False)
        check("enabled_chats lists only A", store.enabled_chats() == [111])

        # Persistence across store instances (i.e. across restarts).
        store2 = proactive.ProactiveStore(path=path)
        check("survives a restart", store2.is_enabled(111) is True)

        # The file on disk is valid JSON with the expected shape.
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        check("state file is json", isinstance(raw, dict))
        check("state file records enabled", raw["111"]["enabled"] is True)

        # A broken file must not raise.
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        store3 = proactive.ProactiveStore(path=path)
        check("broken state file survives", store3.is_enabled(111) is False)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_command_toggle():
    print("\n== /proactive command ==")
    path, directory = _tmp_state()
    original = proactive.get_store()
    try:
        proactive._STORE = proactive.ProactiveStore(path=path)

        reply = server._handle_proactive_command(333, "/proactive")
        check("command recognised", reply is not None)
        check("turns it on", proactive.get_store().is_enabled(333) is True)
        check("reply says on", "are on" in (reply or ""), reply or "")

        reply = server._handle_proactive_command(333, "/proactive")
        check("second call turns it off", proactive.get_store().is_enabled(333) is False)
        check("reply says off", "are off" in (reply or ""), reply or "")

        # Not the command -> None so the caller falls through to the agent.
        check("other text ignored", server._handle_proactive_command(333, "你好") is None)
        check("empty text ignored", server._handle_proactive_command(333, "") is None)
        check(
            "similar text ignored",
            server._handle_proactive_command(333, "/proactive remind me") is None,
        )

        # The toggle is per user.
        server._handle_proactive_command(444, "/proactive")
        check("user 444 on", proactive.get_store().is_enabled(444) is True)
        check("user 333 still off", proactive.get_store().is_enabled(333) is False)
    finally:
        proactive._STORE = original
        shutil.rmtree(directory, ignore_errors=True)


def test_reminder_tick():
    print("\n== reminder tick ==")
    path, directory = _tmp_state()
    try:
        store = proactive.ProactiveStore(path=path)
        store.set_enabled(111, True)
        store.set_enabled(222, True)
        store.set_enabled(333, False)

        agent = FakeAgent()
        thread = proactive.ReminderThread(agent=agent, store=store, interval=999)
        done = thread.tick()
        check("only enabled chats ran", sorted(done) == [111, 222])
        check("two turns recorded", len(agent.turns) == 2)
        check(
            "task text is the summary prompt",
            all(text == proactive.DEFAULT_TASK for _, text in agent.turns),
        )
        check(
            "task mentions the time window",
            "past 1 day" in proactive.DEFAULT_TASK,
        )

        # One chat failing must not stop the others.
        agent2 = FakeAgent(fail_on={111})
        thread2 = proactive.ReminderThread(agent=agent2, store=store, interval=999)
        done2 = thread2.tick()
        check("failure isolated to that chat", sorted(done2) == [222])
        check("the other chat still ran", len(agent2.turns) == 1)

        # Nothing enabled -> nothing happens.
        store.set_enabled(111, False)
        store.set_enabled(222, False)
        agent3 = FakeAgent()
        thread3 = proactive.ReminderThread(agent=agent3, store=store, interval=999)
        check("no chats, no turns", thread3.tick() == [])
        check("agent untouched", agent3.turns == [])
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_thread_lifecycle():
    print("\n== reminder thread ==")
    path, directory = _tmp_state()
    try:
        store = proactive.ProactiveStore(path=path)
        store.set_enabled(111, True)
        agent = FakeAgent()
        thread = proactive.ReminderThread(
            agent=agent, store=store, interval=1, stop_event=threading.Event()
        )
        thread.start()
        check("thread is alive", thread.thread is not None and thread.thread.is_alive())
        thread.stop()
        thread.thread.join(timeout=5)
        check("thread stops cleanly", not thread.thread.is_alive())
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def main():
    test_store_toggle()
    test_command_toggle()
    test_reminder_tick()
    test_thread_lifecycle()
    print("\n%d checks, %d failed" % (_TOTAL[0], len(_FAILURES)))
    if _FAILURES:
        for name in _FAILURES:
            print("  FAILED: %s" % name)
        return 1
    print("SELFTEST OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
