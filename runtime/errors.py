"""User-visible error wording, in one place.

Why this module exists
----------------------
Everything the user can read has to be written here, because the runtime
speaks three different languages to three different audiences:

* the **model** gets tool output (English, full of internal detail),
* the **Telegram user** gets a plain-text reply,
* the **web user** gets a page.

The rules the reviewers check (AC-23 / AC-25) are simple: no internal tool
name, no endpoint, no configuration key, no local path, no stack trace --
and no half-finished answer pretending to be a real one.

So this module owns two jobs:

1. :func:`sanitize_tool_text` -- the last gate before tool output reaches
   the model context on the web channel.
2. :func:`render` / :func:`classify_failure` -- the mapping from an
   internal failure to something a human can act on.

The Telegram channel is untouched: it keeps its own wording, so the Task2
transcripts stay byte-identical.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# failure kinds
# ---------------------------------------------------------------------------

KIND_NO_RESULT = "no_result"
KIND_TOOL_FAILED = "tool_failed"
KIND_MODEL_FAILED = "model_failed"
KIND_RATE_LIMITED = "rate_limited"
KIND_WINDOW_CLOSED = "window_closed"
KIND_NOT_APPROVED = "not_approved"
KIND_CALENDAR_UNAVAILABLE = "calendar_unavailable"

# The three kinds the product plan calls out by name (FR-12).
CORE_KINDS = (KIND_NO_RESULT, KIND_TOOL_FAILED, KIND_MODEL_FAILED)

ALL_KINDS = CORE_KINDS + (
    KIND_RATE_LIMITED,
    KIND_WINDOW_CLOSED,
    KIND_NOT_APPROVED,
    KIND_CALENDAR_UNAVAILABLE,
)

# ---------------------------------------------------------------------------
# wording
# ---------------------------------------------------------------------------

# The "nothing found" wording.  The base wording is Chinese (the product
# plan asks for "没有找到" in the shared wording); the hint follows the
# language of the question.
_NO_RESULT_HINT = {
    "zh": "可以换个更具体的说法再试一次，比如带上课程号、邮件主题里的关键词，或者换用英文关键词。",
    "en": "Try again with a more specific wording -- a course code, or a keyword from the subject line.",
}


def no_result_hint(language: str = "en") -> str:
    """What to suggest when nothing was found (FR-23)."""
    if str(language or "").lower().startswith("zh"):
        return _NO_RESULT_HINT["zh"]
    return _NO_RESULT_HINT["en"]

# Every wording below is written for a student on a phone screen: short,
# concrete, and free of anything internal.  The web interface is English
# (the language policy for Task 3); the Telegram channel has its own
# wording and does not call this module.
_WORDS: Dict[str, str] = {
    KIND_NO_RESULT: (
        "I did not find any relevant mail.\n" + _NO_RESULT_HINT["en"]
    ),
    KIND_TOOL_FAILED: (
        "The lookup did not go through; the service is temporarily "
        "unavailable. Please try again later."
    ),
    KIND_MODEL_FAILED: (
        "Something went wrong on my side. Please try again.\n"
        "(The model service is currently unavailable, so this turn produced "
        "no answer; it is not pretending to have answered.)"
    ),
    KIND_RATE_LIMITED: (
        "That was a little fast. Please wait a moment and try again."
    ),
    KIND_WINDOW_CLOSED: (
        "The review window has closed. You can still read this "
        "conversation transcript."
    ),
    KIND_NOT_APPROVED: (
        "This item has not been approved, so nothing was written."
    ),
    KIND_CALENDAR_UNAVAILABLE: (
        "Calendar storage is temporarily unavailable; nothing was written."
    ),
}

# What the assistant can actually do.  FR-11 asks for one sentence of this
# after a refusal; it is the same sentence in both languages.
_CAN_DO_ZH = "我可以帮你在档案里查邮件、按时间筛出最近几天的来信、把命中的邮件出处列给你。"
_CAN_DO_EN = (
    "I can search your mail archive, filter it by time, and show you the "
    "source id of every email a reply is based on."
)

# The refusal itself.
_REFUSE_ZH = "这个我现在做不了：对外发消息和外部日历在当前版本里没有接通。"
_REFUSE_EN = (
    "I can't do that right now: sending messages outward and external "
    "calendars are not connected in this build."
)

# ---------------------------------------------------------------------------
# sanitising
# ---------------------------------------------------------------------------

# Order matters: the biggest blob goes first, then the small substitutions.
_TRACEBACK_RE = re.compile(
    r"Traceback \(most recent call last\).*", re.S
)
_URL_RE = re.compile(r"\b(?:https?|ftp)://[^\s<>\"')]+", re.I)
_LOCAL_PATH_RE = re.compile(
    r"(?:~|/)(?:Users|home|root|tmp|var|opt|etc|private)/[^\s,;)\]<>\"']*"
)
_AISC_KEY_RE = re.compile(r"\bAISC_[A-Z0-9_]{2,}\b")
_WINDOWS_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s<>\"']*")

# Tool names -> what we call them instead.  The right-hand side must not
# contain the original word, and must not read like an internal identifier.
_TOOL_WORDS = (
    ("google-bridge", "the external bridge"),
    ("google_bridge", "the external bridge"),
    ("kb_call", "the archive search"),
    ("tg_call", "the messaging channel"),
    ("chat_id", "the conversation"),
)

# Phrases the registry produces when a tool is missing or broken.  They
# name the tool, so the whole phrase goes.
_TOOL_ERROR_RE = re.compile(
    r"(?:Error:\s*)?(?:the tool|unknown tool|tool)[^\n]{0,120}"
    r"(?:is not installed|could not be loaded|failed:|ran but returned nothing)"
    r"[^\n]{0,120}",
    re.I,
)

# Error strings the runtime itself produces when the model call goes wrong.
_MODEL_ERROR_RE = re.compile(
    r"\(Model call (?:failed|error):[^\n]*\)", re.I
)
_TIMEOUT_RE = re.compile(r"\(This turn timed out[^\n]*\)", re.I)
_TOOL_LIMIT_RE = re.compile(r"\(Hit the tool-call limit[^\n]*\)", re.I)
_EMPTY_ANSWER_RE = re.compile(r"\(The model did not return any text[^\n]*\)", re.I)


def strip_absolute_paths(text: str) -> str:
    """Replace a server absolute path with its basename, in public text.

    This is the uniform last filter for text that leaves the process (a
    refusal quote, an error detail, an evidence excerpt).  The file name
    stays because a refusal may need to quote it; the directory and the
    user name do not.
    """
    if not text or not isinstance(text, str):
        return text or ""

    def replace(match: Any) -> str:
        raw = str(match.group(0)).rstrip(".:")
        base = raw.replace("\\", "/").rsplit("/", 1)[-1]
        return base if base else "[a local path]"

    out = _WINDOWS_PATH_RE.sub(replace, text)
    out = _LOCAL_PATH_RE.sub(replace, out)
    return out


def sanitize_public_text(text: str) -> str:
    """The public-text gate: no absolute path, no stack trace.

    Tool text already goes through :func:`sanitize_tool_text`; this much
    smaller filter is for a model reply or a refusal quote, where removing
    every URL or tool word would damage a legitimate answer.
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)
    out = _TRACEBACK_RE.sub("[technical details hidden]", text)
    return strip_absolute_paths(out)


def sanitize_tool_text(text: str) -> str:
    """Strip every internal detail out of a tool result.

    This is the web channel's last gate: what comes out of here is the only
    thing the model (and therefore the page) ever sees.  Nothing is deleted
    silently -- each class of internal detail is replaced by a neutral
    placeholder so the sentence around it still reads.
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)

    out = _TRACEBACK_RE.sub("[technical details hidden]", text)
    out = _TOOL_ERROR_RE.sub("that capability is not available right now.", out)
    out = _MODEL_ERROR_RE.sub("the assistant could not be reached.", out)
    out = _TIMEOUT_RE.sub("the request took too long.", out)
    out = _TOOL_LIMIT_RE.sub("too many lookups for one question.", out)
    out = _EMPTY_ANSWER_RE.sub("the assistant had nothing to say.", out)
    out = _URL_RE.sub("[a link]", out)
    out = _WINDOWS_PATH_RE.sub("[a local path]", out)
    out = _LOCAL_PATH_RE.sub("[a local path]", out)
    out = _AISC_KEY_RE.sub("a configuration setting", out)
    for original, replacement in _TOOL_WORDS:
        out = out.replace(original, replacement)
    return out


def capability_line(language: str = "en") -> str:
    """The "here is what I can do" sentence (FR-11, third requirement)."""
    if str(language or "").lower().startswith("zh"):
        return _CAN_DO_ZH
    return _CAN_DO_EN


def boundary_reply(language: str = "en") -> str:
    """The standard refusal for a capability that is not available.

    It never names the internal thing that is missing -- the caller does
    not know, and the user does not need to know either.
    """
    if str(language or "").lower().startswith("zh"):
        return "%s\n%s" % (_REFUSE_ZH, _CAN_DO_ZH)
    return "%s\n%s" % (_REFUSE_EN, _CAN_DO_EN)


def render(kind: str, detail: str = "") -> str:
    """Human wording for one failure kind.

    ``detail`` is kept for the caller's own logging; it is deliberately not
    shown to the user, because that is exactly where stack traces and paths
    would leak back in.
    """
    key = str(kind or "").strip().lower()
    if key in _WORDS:
        return _WORDS[key]
    # An unknown kind must still produce something readable.
    return (
        "This turn could not be completed. Please try again later.\n"
        "If you tell me what you are looking for, I can try again."
    )


def classify_failure(text: str) -> Optional[str]:
    """Map an internal failure string onto one of the failure kinds.

    Returns ``None`` when the text is not an error at all -- an ordinary
    answer must never be turned into an apology.
    """
    if not text or not isinstance(text, str):
        return None

    if _MODEL_ERROR_RE.search(text) or _TIMEOUT_RE.search(text):
        return KIND_MODEL_FAILED
    if _TOOL_LIMIT_RE.search(text) or _EMPTY_ANSWER_RE.search(text):
        return KIND_MODEL_FAILED
    if "No match:" in text or "no email matching" in text:
        return KIND_NO_RESULT
    if "knowledge base" in text and (
        "unavailable" in text or "failed" in text or "cannot build" in text
    ):
        return KIND_TOOL_FAILED
    if "mail archive is unavailable" in text:
        return KIND_TOOL_FAILED
    if "Traceback (most recent call last)" in text:
        return KIND_TOOL_FAILED
    return None


def forbidden_hits(text: str) -> List[str]:
    """Which forbidden strings a user-visible text still contains.

    Used by the self tests: an empty list means the text is clean.
    """
    if not text:
        return []
    found: List[str] = []
    lowered = text.lower()
    for needle in (
        "kb_call",
        "google_bridge",
        "google-bridge",
        "tg_call",
        "chat_id",
        "traceback",
        "aisc_google_endpoint",
        "aisc_llm_api_key",
    ):
        if needle in lowered:
            found.append(needle)
    if _URL_RE.search(text):
        found.append("url")
    if _LOCAL_PATH_RE.search(text):
        found.append("local_path")
    return found


def split_detail(text: str) -> Tuple[str, str]:
    """Split a raw tool output into ``(safe_text, kind)``.

    Convenience wrapper used by the web layer: sanitise first, then work
    out which failure it is, so the classification also sees the cleaned
    text.
    """
    safe = sanitize_tool_text(text)
    kind = classify_failure(safe) or classify_failure(text)
    return safe, (kind or "")


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------


def _selftest() -> int:
    """Offline self test.  No network, no money, no model."""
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

    # --- sanitising ---------------------------------------------------
    dirty = (
        "Error: the tool kb_call failed: OSError: cannot open /Users/USER/x.json\n"
        "endpoint https://ai.gagamin.com/v1/messages\n"
        "key AISC_LLM_API_KEY\n"
        "Traceback (most recent call last):\n"
        "  File \"/Users/USER/project/runtime/loop.py\", line 1, in <module>\n"
        "KeyError: 'x'\n"
    )
    clean = sanitize_tool_text(dirty)
    check("sanitised text has no forbidden words",
          not forbidden_hits(clean), repr(clean[:120]))
    check("sanitised text keeps a readable shape",
          len(clean.strip()) > 0, repr(clean[:120]))
    check("sanitised text has no stack trace", "Traceback" not in clean)
    check("sanitised text has no local path", "/Users/" not in clean)
    check("sanitised text has no url", "http" not in clean.lower())
    check("sanitised text has no config key", "AISC_LLM_API_KEY" not in clean)

    for name in ("kb_call", "google_bridge", "tg_call"):
        out = sanitize_tool_text("the tool %s failed" % name)
        check("tool name %s removed" % name, name not in out, out)

    check("empty input is safe", sanitize_tool_text("") == "")
    check("non string input is safe", isinstance(sanitize_tool_text(12345), str))
    check("chinese text survives",
          "没有找到" in sanitize_tool_text("没有找到相关邮件"))

    # --- classification -----------------------------------------------
    check("model failure detected",
          classify_failure("(Model call failed: boom)") == KIND_MODEL_FAILED)
    check("timeout detected",
          classify_failure("(This turn timed out -- here is what I found so far.)")
          == KIND_MODEL_FAILED)
    check("tool limit detected",
          classify_failure("(Hit the tool-call limit for this turn -- here is what I have so far.)")
          == KIND_MODEL_FAILED)
    check("no result detected",
          classify_failure("No match: the mail archive has no email matching “x”")
          == KIND_NO_RESULT)
    check("index failure detected",
          classify_failure("The knowledge base index is unavailable: cannot build an index in /x.")
          == KIND_TOOL_FAILED)
    check("ordinary text is not a failure", classify_failure("今天天气不错") is None)
    check("empty text is not a failure", classify_failure("") is None)

    # --- wording -------------------------------------------------------
    check("no_result wording mentions not found",
          "did not find" in render(KIND_NO_RESULT), render(KIND_NO_RESULT))
    check("no_result wording has no tool name",
          not forbidden_hits(render(KIND_NO_RESULT)))
    check("tool_failed wording mentions service",
          "service is temporarily unavailable" in render(KIND_TOOL_FAILED),
          render(KIND_TOOL_FAILED))
    check("model_failed wording is the agreed sentence",
          "Something went wrong on my side" in render(KIND_MODEL_FAILED),
          render(KIND_MODEL_FAILED))
    check("rate_limited wording is readable",
          "wait a moment" in render(KIND_RATE_LIMITED),
          render(KIND_RATE_LIMITED))
    check("window_closed wording is readable",
          "review window has closed" in render(KIND_WINDOW_CLOSED),
          render(KIND_WINDOW_CLOSED))
    check("unknown kind still returns something",
          len(render("no-such-kind")) > 0)
    check("unknown kind is readable",
          "try again later" in render("no-such-kind"), render("no-such-kind"))

    # --- boundary ------------------------------------------------------
    zh = boundary_reply("zh")
    en = boundary_reply("en")
    check("boundary reply (zh) has no tool name", not forbidden_hits(zh), zh)
    check("boundary reply (en) has no tool name", not forbidden_hits(en), en)
    check("boundary reply (zh) says what I can do",
          "我可以帮你" in zh, zh)
    check("boundary reply (en) says what I can do",
          "I can search" in en, en)
    check("capability line (zh) has no tool name",
          not forbidden_hits(capability_line("zh")))
    check("capability line (en) has no tool name",
          not forbidden_hits(capability_line("en")))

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
    print(render(KIND_NO_RESULT))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
