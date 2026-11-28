"""Offline tests for the access-code gate.

No network, no model, no Telegram.
"""

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import access, server  # noqa: E402

_FAILURES = []
_TOTAL = [0]


def check(name, condition, detail=""):
    _TOTAL[0] += 1
    if condition:
        print("  [PASS] %s" % name)
    else:
        print("  [FAIL] %s %s" % (name, detail))
        _FAILURES.append(name)


class _Gate(object):
    """Swap the process-wide gate for a scratch file."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="aisc-access-")
        self.path = os.path.join(self.dir, "access.json")
        self.saved = access._GATE

    def __enter__(self):
        access._GATE = access.AccessGate(path=self.path)
        return access.get_gate()

    def __exit__(self, *exc):
        access._GATE = self.saved
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


def test_first_message_asks_for_code():
    print("\n== first message ==")
    with _Gate():
        action, reply, model_text = server._handle_access_gate(101, "what is in my inbox?")
        check("first message is answered with a prompt", action == "reply", action)
        check("the prompt asks for the code",
              reply == access.PROMPT_FOR_CODE, reply)
        check("the model is not called", model_text is None, model_text)

        # The first message is held back, not lost.
        held = access.get_gate().take_pending(101)
        check("the first message is held back", held == "what is in my inbox?", held)


def test_start_is_not_replayed():
    print("\n== /start ==")
    with _Gate():
        action, reply, _ = server._handle_access_gate(150, "/start")
        check("/start is answered with the prompt", reply == access.PROMPT_FOR_CODE, reply)
        action, reply, model_text = server._handle_access_gate(150, access.current_code())
        check("correct code still passes", action == "reply", action)
        check("/start is not replayed to the model", model_text is None, model_text)
        check("a welcome message is sent instead",
              reply == access.WELCOME, reply)


def test_correct_code_lets_the_first_message_through():
    print("\n== correct code ==")
    with _Gate():
        server._handle_access_gate(202, "summarise this week")
        action, reply, model_text = server._handle_access_gate(202, access.current_code())
        check("correct code passes", action == "pass", action)
        check("nothing extra is sent", reply is None, reply)
        check(
            "the model sees the FIRST message, not the code",
            model_text == "summarise this week",
            model_text,
        )
        check("the chat is approved", access.get_gate().is_approved(202))

        # From now on messages go straight through.
        action, reply, model_text = server._handle_access_gate(202, "and yesterday?")
        check("later messages pass straight through", action == "pass", action)
        check("later messages are unchanged",
              model_text == "and yesterday?", model_text)


def test_wrong_code():
    print("\n== wrong code ==")
    with _Gate():
        server._handle_access_gate(303, "hello")
        action, reply, _ = server._handle_access_gate(303, "000000")
        check("a wrong code is rejected", action == "reply", action)
        check("the reply says it was wrong",
              reply == access.WRONG_CODE, reply)
        check("the chat is not approved", not access.get_gate().is_approved(303))

        # The held-back message survives a wrong attempt.
        held = access.get_gate().take_pending(303)
        check("the first message is still held back", held == "hello", held)


def test_three_wrong_codes_ban():
    print("\n== banning ==")
    with _Gate():
        server._handle_access_gate(404, "hello")
        replies = []
        for _ in range(3):
            _, reply, _ = server._handle_access_gate(404, "nope")
            replies.append(reply)
        check("the first two say try again",
              replies[0] == access.WRONG_CODE and replies[1] == access.WRONG_CODE,
              str(replies))
        check("the third bans", replies[2] == access.BANNED, str(replies))
        check("the chat is banned", access.get_gate().is_banned(404))

        # A banned chat is refused even with the right code.
        action, reply, model_text = server._handle_access_gate(
            404, access.current_code()
        )
        check("a banned chat stays banned", action == "reply", action)
        check("a banned chat gets the ban notice", reply == access.BANNED, reply)
        check("a banned chat never reaches the model", model_text is None, model_text)


def test_ban_survives_across_instances():
    print("\n== persistence ==")
    with _Gate() as gate:
        server._handle_access_gate(505, "hello")
        for _ in range(3):
            server._handle_access_gate(505, "nope")
        check("banned in the first instance", gate.is_banned(505))
        again = access.AccessGate(path=gate.path)
        check("still banned from a fresh instance", again.is_banned(505))
        check("the state file is valid json",
              isinstance(json.load(open(gate.path, encoding="utf-8")), dict))


def test_state_file_shape():
    print("\n== state file ==")
    with _Gate() as gate:
        server._handle_access_gate(606, "hi")
        server._handle_access_gate(606, access.current_code())
        data = json.load(open(gate.path, encoding="utf-8"))
        check("approved list recorded", data.get("approved") == ["606"], str(data))
        check("pending cleared after approval", data.get("pending") == {}, str(data))


def test_code_is_in_the_code_not_the_state():
    print("\n== the code itself ==")
    check("the code has a value", bool(access.current_code()))
    check(
        "whitespace around the typed code is ignored",
        access.check_code("  %s  " % access.current_code()),
    )
    check("a wrong value is rejected", not access.check_code("000000"))


def test_reset_clears_the_gate():
    print("\n== factory reset ==")
    from runtime import reset as reset_mod

    with _Gate() as gate:
        server._handle_access_gate(707, "hi")
        server._handle_access_gate(707, access.current_code())
        check("approved before reset", gate.is_approved(707))
        report = reset_mod.factory_reset(root=os.path.dirname(gate.path))
        check("access.json removed",
              "access.json" in report["removed"], str(report))
        check("nobody approved after reset", not gate.is_approved(707))
        saved_env = os.environ.get("AISC_ACCESS_CODE")
        os.environ["AISC_ACCESS_CODE"] = "test-only-code"
        try:
            check("the code itself survives the reset",
                  access.current_code() == "test-only-code")
        finally:
            if saved_env is None:
                os.environ.pop("AISC_ACCESS_CODE", None)
            else:
                os.environ["AISC_ACCESS_CODE"] = saved_env


def main():
    test_first_message_asks_for_code()
    test_start_is_not_replayed()
    test_correct_code_lets_the_first_message_through()
    test_wrong_code()
    test_three_wrong_codes_ban()
    test_ban_survives_across_instances()
    test_state_file_shape()
    test_code_is_in_the_code_not_the_state()
    test_reset_clears_the_gate()
    print("\n%d checks, %d failed" % (_TOTAL[0], len(_FAILURES)))
    if _FAILURES:
        for name in _FAILURES:
            print("  FAILED: %s" % name)
        return 1
    print("SELFTEST OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
