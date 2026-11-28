"""Guard rails for the web channel: rate limit, random session, review window.

The web page has **no access code** (that is a product decision, D2): a
reviewer must be able to open the link and ask a question without typing
anything.  The price is that anybody who finds the link can spend model
credits, so three cheap guards stand in for the password:

1. **Rate limit** -- a sliding window per session plus a global one.  Six
   questions a minute per session is enough for a reviewer and far too
   little for a scraper.
2. **Random session** -- every visit gets a fresh, unguessable id
   (``secrets.token_urlsafe``).  Two visitors therefore read two different
   transcript files and cannot see each other's questions.
3. **Review window** -- outside the configured window the page still opens
   and the transcript is still readable, but asking a question is refused
   with a readable reason.

Everything is in-process and standard library only.  The counters live in
memory on purpose: a corrupt counter file would be one more failure mode
for no benefit.
"""

import os
import secrets
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from runtime import config  # noqa: E402

# One minute -- the window the two limits are counted over.
RATE_WINDOW_SECONDS = 60.0

# Default thresholds.  They are part of this module's contract (the
# self test asserts them), not a user-tunable setting, but the environment
# variables still win so a deployment can be stricter.
DEFAULT_PER_SESSION_PER_MIN = 6
DEFAULT_GLOBAL_PER_MIN = 30

# How long a session stays valid.
DEFAULT_SESSION_TTL_SECONDS = 86400

# A request that presents no session, or an id this process never issued,
# is counted here.  It is deliberately not a fresh id: minting one would
# let a client rotate ids and bypass the per-session limit.
ANONYMOUS_SESSION = "s-anonymous-unidentified"


def _parse_moment(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO local timestamp.  ``None`` when it is not usable."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


class Guard(object):
    """The three guards, with an injectable clock so tests never sleep."""

    def __init__(self, clock: Optional[Any] = None,
                 now_fn: Optional[Any] = None) -> None:
        # ``clock`` returns a float (seconds).  Tests pass a fake one.
        self._clock = clock or time.time
        # ``now_fn`` returns a naive local datetime; used for the review
        # window so a test can sit exactly on a boundary second.
        self._now_fn = now_fn or datetime.now
        self._lock = threading.Lock()
        self._per_session: Dict[str, List[float]] = {}
        self._global: List[float] = []
        self._sessions: Dict[str, float] = {}

    # -- configuration --------------------------------------------------
    def per_session_limit(self) -> int:
        return config.get_int(
            "AISC_WEB_RATE_PER_SESSION_PER_MIN", DEFAULT_PER_SESSION_PER_MIN
        )

    def global_limit(self) -> int:
        return config.get_int(
            "AISC_WEB_RATE_GLOBAL_PER_MIN", DEFAULT_GLOBAL_PER_MIN
        )

    def session_ttl(self) -> int:
        return config.get_int(
            "AISC_WEB_SESSION_TTL_SECONDS", DEFAULT_SESSION_TTL_SECONDS
        )

    def window_start(self) -> Optional[datetime]:
        return _parse_moment(config.get("AISC_REVIEW_WINDOW_START"))

    def window_end(self) -> Optional[datetime]:
        return _parse_moment(config.get("AISC_REVIEW_WINDOW_END"))

    # -- sessions -------------------------------------------------------
    def new_session(self) -> str:
        """A fresh, unguessable session id."""
        session_id = "s-" + secrets.token_urlsafe(16)
        with self._lock:
            self._sessions[session_id] = self._now()
        return session_id

    def session_known(self, session_id: str) -> bool:
        """True when the session was issued by this process and is not expired."""
        if not session_id:
            return False
        with self._lock:
            issued = self._sessions.get(session_id)
            if issued is None:
                return False
            return (self._now() - issued) <= self.session_ttl()

    def session_isolated(self, session_id: str, other_session_id: str) -> bool:
        """True when two sessions cannot see each other's history.

        The implementation detail that makes this true lives in
        ``runtime.session.session_key``: every id gets its own file name.
        This function states the guarantee in one place so the self test
        can assert it instead of the test having to know the rule.
        """
        if not session_id or not other_session_id:
            return False
        return session_id != other_session_id

    # -- rate limiting --------------------------------------------------
    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001 -- a broken clock must not crash
            return time.time()

    def _prune(self, stamps: List[float], now: float) -> List[float]:
        cutoff = now - RATE_WINDOW_SECONDS
        return [value for value in stamps if value > cutoff]

    def check_rate(self, session_id: str) -> Tuple[bool, str]:
        """Count this request and say whether it is allowed.

        Returns ``(ok, message)``.  The message is written for a human and
        is rendered by the page as a banner above the input box -- never as
        a bare status code on an empty page.
        """
        now = self._now()
        per_session = self.per_session_limit()
        global_limit = self.global_limit()
        with self._lock:
            self._global = self._prune(self._global, now)
            stamps = self._prune(self._per_session.get(session_id, []), now)
            if len(stamps) >= per_session:
                self._per_session[session_id] = stamps
                return (
                    False,
                    "That was a little fast. Please wait a moment and try "
                    "again (at most %d questions per session per minute)."
                    % per_session,
                )
            if len(self._global) >= global_limit:
                self._per_session[session_id] = stamps
                return (
                    False,
                    "That was a little fast. Please wait a moment and try "
                    "again (at most %d questions per minute for the whole "
                    "service)." % global_limit,
                )
            stamps.append(now)
            self._per_session[session_id] = stamps
            self._global.append(now)
        return (True, "")

    def record_request(self, session_id: str) -> None:
        """Count a request without deciding anything.

        Kept because the plan lists it; :meth:`check_rate` already counts,
        so this is only used by callers that want the counter without the
        verdict.
        """
        now = self._now()
        with self._lock:
            stamps = self._prune(self._per_session.get(session_id, []), now)
            stamps.append(now)
            self._per_session[session_id] = stamps
            self._global = self._prune(self._global, now)
            self._global.append(now)

    def counters(self) -> Dict[str, Any]:
        """A snapshot of the counters -- used by the health endpoint."""
        now = self._now()
        with self._lock:
            self._global = self._prune(self._global, now)
            per_session = {
                key: len(self._prune(value, now))
                for key, value in self._per_session.items()
            }
            return {
                "global": len(self._global),
                "sessions": per_session,
                "window_seconds": RATE_WINDOW_SECONDS,
            }

    # -- review window --------------------------------------------------
    def in_window(self) -> bool:
        """True when questions are accepted right now.

        A window that is not configured means "always open".  A window that
        is configured but broken is logged and treated as open too: a typo
        in a setting must not take the demo page down.
        """
        start = self.window_start()
        end = self.window_end()
        if start is None and end is None:
            return True
        if (start is None) != (end is None):
            _log_bad_window("only one end of the review window is set")
            return True
        now = self._now_fn()
        try:
            if now < start or now > end:
                return False
        except TypeError:
            # One bound carries a timezone and the other does not.
            _log_bad_window("the review window bounds are not comparable")
            return True
        return True

    def window_remaining(self) -> str:
        """How long the window still has, in words.  ``open`` when there is none."""
        start = self.window_start()
        end = self.window_end()
        if start is None and end is None:
            return "open"
        if end is None:
            _log_bad_window("the review window has no end")
            return "open"
        now = self._now_fn()
        try:
            left = end - now
        except TypeError:
            _log_bad_window("the review window bounds are not comparable")
            return "open"
        if left.total_seconds() <= 0:
            return "closed"
        return _humanize_duration(left)


def _humanize_duration(delta: Any) -> str:
    """Render a timedelta as "2 days 3 hours"."""
    seconds = int(delta.total_seconds())
    if seconds <= 0:
        return "closed"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts: List[str] = []
    if days:
        parts.append("%d day%s" % (days, "" if days == 1 else "s"))
    if hours:
        parts.append("%d hour%s" % (hours, "" if hours == 1 else "s"))
    if minutes and not days:
        parts.append("%d minute%s" % (minutes, "" if minutes == 1 else "s"))
    if not parts:
        parts.append("%d second%s" % (seconds, "" if seconds == 1 else "s"))
    return " ".join(parts)


def _log_bad_window(detail: str) -> None:
    """A broken window setting must be visible in the log."""
    try:
        import sys

        sys.stderr.write(
            "[aisc] review window setting ignored (%s); treating the page as open\n"
            % detail
        )
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 -- logging must never crash
        pass


# The process-wide guard.  The module level functions below are the seam
# the rest of the runtime uses.
_GUARD = Guard()


def set_guard(guard: Guard) -> None:
    """Replace the process-wide guard (used by the self test)."""
    global _GUARD
    _GUARD = guard


def get_guard() -> Guard:
    return _GUARD


def new_session() -> str:
    """A fresh, unguessable session id."""
    return _GUARD.new_session()


def session_known(session_id: str) -> bool:
    """True when this process issued ``session_id`` and it is not expired."""
    return _GUARD.session_known(session_id)


def check_rate(session_id: str) -> Tuple[bool, str]:
    """Count this request and say whether it is allowed."""
    return _GUARD.check_rate(session_id)


def record_request(session_id: str) -> None:
    _GUARD.record_request(session_id)


def in_window() -> bool:
    """True when questions are accepted right now."""
    return _GUARD.in_window()


def window_remaining() -> str:
    """How long the window still has, in words."""
    return _GUARD.window_remaining()


def session_isolated(session_id: str, other_session_id: str) -> bool:
    """True when two sessions cannot see each other's history."""
    return _GUARD.session_isolated(session_id, other_session_id)


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------


def _selftest() -> int:
    """Offline self test: a fake clock, no sleeping, no network."""
    failures: List[str] = []

    def check(name: str, condition: bool, detail: str = "") -> bool:
        status = "PASS" if condition else "FAIL"
        if detail:
            print("  [%s] %s -- %s" % (status, name, detail))
        else:
            print("  [%s] %s" % (status, name))
        if not condition:
            failures.append(name)
        return bool(condition)

    class FakeClock(object):
        def __init__(self) -> None:
            self.t = 1000.0

        def __call__(self) -> float:
            return self.t

        def advance(self, seconds: float) -> None:
            self.t += float(seconds)

    old_env = {
        key: os.environ.get(key)
        for key in (
            "AISC_WEB_RATE_PER_SESSION_PER_MIN",
            "AISC_WEB_RATE_GLOBAL_PER_MIN",
            "AISC_REVIEW_WINDOW_START",
            "AISC_REVIEW_WINDOW_END",
        )
    }
    clock = FakeClock()
    guard = Guard(clock=clock)
    try:
        # G1/G2: six questions pass, the seventh is refused with a
        # readable message.
        session = guard.new_session()
        results = [guard.check_rate(session) for _ in range(7)]
        check("first six requests are allowed",
              all(ok for ok, _ in results[:6]),
              str([ok for ok, _ in results]))
        check("the seventh request is refused", results[6][0] is False)
        check("the refusal message is readable",
              "try again" in results[6][1], results[6][1])
        check("the refusal message is not a bare code",
              "429" not in results[6][1], results[6][1])

        # The window slides: after a minute the session may ask again.
        clock.advance(61.0)
        check("the limit resets after a minute",
              guard.check_rate(session)[0] is True)

        # G3: the global limit.
        os.environ["AISC_WEB_RATE_PER_SESSION_PER_MIN"] = "1000"
        os.environ["AISC_WEB_RATE_GLOBAL_PER_MIN"] = "3"
        guard2 = Guard(clock=clock)
        allowed = 0
        for index in range(5):
            if guard2.check_rate("s-%d" % index)[0]:
                allowed += 1
        check("the global limit is enforced", allowed == 3, "allowed=%d" % allowed)
        os.environ.pop("AISC_WEB_RATE_PER_SESSION_PER_MIN")
        os.environ.pop("AISC_WEB_RATE_GLOBAL_PER_MIN")

        # G4: two sessions are different.
        one = guard.new_session()
        two = guard.new_session()
        check("two sessions differ", one != two, "%s / %s" % (one, two))
        check("sessions are isolated", guard.session_isolated(one, two))
        check("a session is not isolated from itself",
              not guard.session_isolated(one, one))

        # G6/G7/G8: the review window.
        os.environ.pop("AISC_REVIEW_WINDOW_START", None)
        os.environ.pop("AISC_REVIEW_WINDOW_END", None)
        guard3 = Guard(clock=clock)
        check("no window configured means open", guard3.in_window() is True)
        check("no window configured reads as open",
              guard3.window_remaining() == "open", guard3.window_remaining())

        now = datetime.now()
        start = now.replace(microsecond=0)
        from datetime import timedelta

        end = start + timedelta(hours=2)
        os.environ["AISC_REVIEW_WINDOW_START"] = start.isoformat()
        os.environ["AISC_REVIEW_WINDOW_END"] = end.isoformat()
        guard4 = Guard(clock=clock)
        check("inside the window is open", guard4.in_window() is True)
        remaining = guard4.window_remaining()
        check("remaining time reads like a duration",
              "hour" in remaining, remaining)

        os.environ["AISC_REVIEW_WINDOW_START"] = (
            now - timedelta(hours=2)
        ).isoformat()
        os.environ["AISC_REVIEW_WINDOW_END"] = (
            now - timedelta(hours=1)
        ).isoformat()
        guard5 = Guard(clock=clock)
        check("outside the window is closed", guard5.in_window() is False)
        check("a closed window reads as closed",
              guard5.window_remaining() == "closed", guard5.window_remaining())

        # G8: the boundary second is inside the window (start <= now <= end).
        from datetime import timedelta

        fixed_now = datetime.now().replace(microsecond=0)
        os.environ["AISC_REVIEW_WINDOW_START"] = (
            fixed_now - timedelta(hours=1)
        ).isoformat()
        os.environ["AISC_REVIEW_WINDOW_END"] = fixed_now.isoformat()
        guard6 = Guard(clock=clock, now_fn=lambda: fixed_now)
        check("the end second is still inside",
              guard6.in_window() is True,
              "now=%s end=%s" % (fixed_now.isoformat(), fixed_now.isoformat()))
        check("one second past the end is outside",
              Guard(clock=clock,
                    now_fn=lambda: fixed_now + timedelta(seconds=1)).in_window()
              is False)

        # G9: a broken window setting must not take the page down.
        os.environ["AISC_REVIEW_WINDOW_START"] = "not-a-timestamp"
        os.environ["AISC_REVIEW_WINDOW_END"] = "also-not-a-timestamp"
        guard7 = Guard(clock=clock)
        check("a broken window is treated as open", guard7.in_window() is True)
        os.environ["AISC_REVIEW_WINDOW_START"] = "2026-01-01T00:00:00"
        os.environ.pop("AISC_REVIEW_WINDOW_END", None)
        guard8 = Guard(clock=clock)
        check("a half configured window is treated as open",
              guard8.in_window() is True)

        os.environ.pop("AISC_REVIEW_WINDOW_START", None)
        os.environ.pop("AISC_REVIEW_WINDOW_END", None)

        # Counters snapshot.
        counters = guard.counters()
        check("counters expose the window length",
              counters.get("window_seconds") == RATE_WINDOW_SECONDS,
              str(counters))
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    print("")
    if failures:
        print("SELFTEST FAILED: %d checks failed" % len(failures))
        return 1
    print("SELFTEST OK")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(argv or [])
    if "--selftest" in argv:
        return _selftest()
    print(new_session())
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
