"""Identifier masking before anything reaches the model (FR-10).

The rule this module exists for is narrow and deliberate: hide **who** a
mail is about, keep **what** it asks the reader to do.  So an e-mail
address, a phone number, a student number, a token and a document number
are replaced by a typed placeholder, while dates, rooms, course codes and
action words are protected first and come out byte for byte unchanged.

Why the protection runs first
-----------------------------
A naive long-digit rule would eat the "2026" in a date, the "1010" in
EECS 1010 or the "4021" in Room 4021.  The slots are therefore lifted out
of the text into sentinels before any masking rule runs, and put back at
the end.  A protected span is never seen by a masking rule, so it cannot
be damaged by one.

Scope
-----
``web_agent.redact_text`` masks the user's question and the text every
tool returns, so the model, the persisted tool_result and the transcript
all see the masked form.  The knowledge base itself is never rewritten:
masking happens after retrieval and before the model call.

Failure policy
--------------
Masking must never take a turn down.  A rule failure returns the original
text with ``report["failed"] = True`` -- visible to the evaluation, which
then fails the sample instead of silently passing it.  A text longer than
``MAX_CHARS`` is processed up to the cap and the report says
``truncated = True``.

Usage::

    python3 runtime/redact.py --selftest
    python3 runtime/redact.py --report
"""

import base64
import binascii
import hashlib
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

PII_PATH = os.path.join(PROJECT_ROOT, "eval", "pii_cases.jsonl")
MAX_CHARS = 200 * 1024

# The placeholder shape is part of the contract: a reader can tell the
# kind without seeing the value, and the same value gets the same number
# inside one text (stable across two runs over the same input).
PLACEHOLDER = "<PII_%s_%d>"

_MONTHS = (
    "January|February|March|April|May|June|July|August|September|"
    "October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|"
    "Oct|Nov|Dec"
)

# ---------------------------------------------------------------------------
# slots that must survive: protected before masking, restored afterwards
# ---------------------------------------------------------------------------

KEEP_PATTERNS: List[Tuple[str, Any]] = [
    # ISO dates are unambiguous and always survive.
    ("date", re.compile(r"\b\d{4}-\d{2}-\d{2}\b")),
    # D-07: a compact 20YYMMDD string is a date only when the context says
    # so ("dated 20260801", "named 20261231", "截止 20260801").  Without a
    # cue the same eight digits are student-number-shaped and fall through
    # to the identifier rules (where the student-label rule or the phone
    # rule masks them).  The cue is part of the protected slot, so it is
    # restored byte for byte too.
    ("date", re.compile(
        r"(?:(?:dated?|date\s*[:：]?|named|called|on|by|before|due|"
        r"截止(?:日期)?|日期)\s*)"
        r"20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b",
        re.IGNORECASE)),
    ("date", re.compile(
        r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:" + _MONTHS + r")\.?\s+\d{4}\b",
        re.IGNORECASE)),
    ("date", re.compile(
        r"\b(?:" + _MONTHS + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b",
        re.IGNORECASE)),
    ("date", re.compile(r"\b\d{4}年\d{1,2}月\d{1,2}日\b")),
    ("date", re.compile(r"\b\d{1,2}月\d{1,2}日\b")),
    # Times are not identifiers, but keeping them makes the masked mail
    # still useful ("Thursday 14:00") and stops a phone rule from eating
    # the digits on either side of the colon.
    ("time", re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d(?:\s?(?:am|pm))?\b",
                        re.IGNORECASE)),
    # Rooms with a context word, plus the common building-room codes.
    ("room", re.compile(
        r"\b(?:Room|Rm\.?|Building|Bldg\.?|Lecture\s+Theatre|LT)\s*"
        r"[A-Z]?\d{1,4}[A-Z]?\b", re.IGNORECASE)),
    ("room", re.compile(r"\b[A-Z]{1,2}\d?-\d{2,4}\b")),
    # Course codes: COMP 2011, EECS 1010, MATH2001.
    ("course_code", re.compile(r"\b[A-Z]{2,5}\s?\d{4}[A-Z]?\b")),
]

_ACTION_WORDS = (
    "submit", "register", "apply", "pay", "confirm", "respond", "reply",
    "sign up", "enrol", "enroll", "attend", "book", "upload", "complete",
    "accept", "decline", "renew", "request", "fill in", "check", "log in",
    "reset", "clear", "prepare", "provide", "payment", "deadline",
)
_ACTION_WORDS_ZH = (
    "提交", "报名", "注册", "缴费", "付款", "确认", "回复", "申请", "参加",
    "预约", "上传", "完成", "接受", "拒绝", "续期", "填写", "登录", "重置",
    "准备", "提供", "截止", "截止日期",
)
KEEP_PATTERNS.append((
    "action",
    re.compile(r"\b(?:" + "|".join(re.escape(word) for word in _ACTION_WORDS)
               + r")\b", re.IGNORECASE),
))
KEEP_PATTERNS.append((
    "action",
    re.compile("|".join(re.escape(word) for word in _ACTION_WORDS_ZH)),
))

# ---------------------------------------------------------------------------
# masking rules
# ---------------------------------------------------------------------------

_ANGLE_EMAIL = re.compile(
    r"<([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})>"
)
_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+\-])"
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9\-])"
)

# A token is usually introduced by a label; masking only the value keeps
# the label readable and the placeholder easy to explain to a reviewer.
_TOKEN_PATTERNS: List[Tuple[str, Any, int]] = [
    ("token", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), 0),
    ("token", re.compile(r"\bsk_live_[A-Za-z0-9_\-]{8,}\b"), 0),
    ("token", re.compile(r"\bghp_[A-Za-z0-9]{8,}\b"), 0),
    ("token", re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), 0),
    ("token", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), 0),
    ("token", re.compile(r"\b[a-f0-9]{32,}\b"), 0),
    ("token", re.compile(r"\bBearer\s+([A-Za-z0-9._\-]{8,})", re.IGNORECASE), 1),
    ("token", re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|"
        r"password|passwd|pwd)\s*[:=]\s*[\"']?([^\s\"',;]{6,})",
        re.IGNORECASE), 1),
    ("token", re.compile(
        r"(?:密码|口令|密钥|令牌|验证码)\s*[:：]\s*([^\s，。；,;]{4,})"), 1),
]

_DOC_ID = re.compile(r"\b[A-Z]\d{6}\(\d\)")

# Phone numbers: the international form is tried before the grouped-number
# rule so the leading "+" goes with the number; the local forms are tried
# after it so a grouped card number is not cut into pieces.
_PHONE_INTL: List[Any] = [
    re.compile(
        r"\+\d{1,3}[\s\-]?(?:\(\d{1,4}\)[\s\-]?)?\d{2,4}"
        r"[\s\-]?\d{3,4}[\s\-]?\d{3,4}\b"),
]
_PHONE_LOCAL: List[Any] = [
    re.compile(r"\b(?:\(\d{3,4}\)|\d{3,4})[\s\-]\d{3,4}[\s\-]\d{4}\b"),
    # Hong Kong local eight digits (2-9 + seven digits), with or without
    # a separator, and with a dot separator ("5123.4567").
    re.compile(r"\b[2-9]\d{3}[.\s\-]?\d{4}\b"),
    # Mainland China mobile numbers.
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    # Hong Kong numbers written with a leading 0 trunk prefix.
    re.compile(r"\b0[2-9]\d{2}[\s\-]?\d{4}\b"),
]

# A number written in groups (a card, or a student number copied with
# spaces) has to be taken as one span before the phone rules see a part of
# it: otherwise "4111 1111 1111 1111" loses only its first three groups.
_GROUPED_NUMBER = re.compile(r"\b(?:\d{3,4}[\s\-]){2,3}\d{4}\b")

_STUDENT_CONTEXT = re.compile(
    r"(?:student\s*(?:id|no\.?|number)|studentid|student\s*#|"
    r"\bS/N\b|学号)\s*[:：#]?\s*([A-Za-z]?\d{7,12})",
    re.IGNORECASE,
)
# D-07: HKUST-shaped variants that the plain 9-12 digit rule misses.
#   20 123 4567   -- two-three-four grouping
#   s1234567      -- letter-s login / student number
_STUDENT_SPACED = re.compile(r"\b\d{2}\s\d{3}\s\d{4}\b")
_STUDENT_S_PREFIX = re.compile(r"\b[sS]\d{7,8}\b")
# An encoded identifier: a base64 token that decodes to an address or a
# long digit string.  Masking is decided after decoding, never by shape.
_B64_TOKEN = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{16,}={0,2}(?![A-Za-z0-9+/=])")
# A bare long number is most often a student/staff number in this domain.
# Nine to twelve digits; eight-digit strings are handled as HK phones or
# (when they start with 20 and look like a date) protected dates.
_STUDENT_GENERIC = re.compile(r"\b\d{9,12}\b")
# Long digit strings that are neither dates nor phone numbers (card-like).
_LONG_NUMBER = re.compile(r"\b(?:\d{13,19})\b")
_CARD_GROUPS = re.compile(r"\b\d{4}[ \-]\d{4}[ \-]\d{4}[ \-]\d{4}\b")

# The rule table is a list so a test can clear it and prove the failure
# path is visible instead of silently doing nothing.
MASK_RULES: List[Dict[str, Any]] = []


def _build_rules() -> None:
    rules: List[Dict[str, Any]] = []
    # Phase 1 runs before the slot whitelist: an address like
    # register@example.edu must be masked whole, not split by the action
    # word "register".  The angle-bracket form is replaced as a unit so
    # the result is `"Library" <PII_email_1>`, not a double bracket.
    rules.append({"kind": "email", "pattern": _ANGLE_EMAIL, "group": 0,
                  "phase": 1})
    rules.append({"kind": "email", "pattern": _EMAIL, "group": 0, "phase": 1})
    for kind, pattern, group in _TOKEN_PATTERNS:
        rules.append({"kind": kind, "pattern": pattern, "group": group,
                      "phase": 1})
    # Phase 2 runs after the slots are safe in their sentinels.
    rules.append({"kind": "docid", "pattern": _DOC_ID, "group": 0,
                  "phase": 2})
    for pattern in _PHONE_INTL:
        rules.append({"kind": "phone", "pattern": pattern, "group": 0,
                      "phase": 2})
    rules.append({"kind": "long_number", "pattern": _GROUPED_NUMBER,
                  "group": 0, "phase": 2})
    for pattern in _PHONE_LOCAL:
        rules.append({"kind": "phone", "pattern": pattern, "group": 0,
                      "phase": 2})
    # D-07: the labelled student-number rule runs in phase 1 so that a
    # student number that happens to be a valid compact date (20260801)
    # is masked before the date whitelist could see it.
    rules.append({"kind": "student_id", "pattern": _STUDENT_CONTEXT,
                  "group": 1, "phase": 1})
    rules.append({"kind": "student_id", "pattern": _STUDENT_SPACED,
                  "group": 0, "phase": 2})
    rules.append({"kind": "student_id", "pattern": _STUDENT_S_PREFIX,
                  "group": 0, "phase": 2})
    rules.append({"kind": "student_id", "pattern": _STUDENT_CONTEXT,
                  "group": 1, "phase": 2})
    rules.append({"kind": "student_id", "pattern": _STUDENT_GENERIC,
                  "group": 0, "phase": 2})
    rules.append({"kind": "long_number", "pattern": _LONG_NUMBER,
                  "group": 0, "phase": 2})
    rules.append({"kind": "long_number", "pattern": _CARD_GROUPS,
                  "group": 0, "phase": 2})
    MASK_RULES.extend(rules)


_build_rules()


def _protect_slots(text: str) -> Tuple[str, List[Tuple[str, str, str]], Dict[str, int]]:
    """Replace the keep-spans with sentinels.

    Returns the protected text, the sentinel table ``(sentinel, original,
    kind)`` and the count per kind.
    """
    kept: Dict[str, int] = {"date": 0, "time": 0, "room": 0,
                            "course_code": 0, "action": 0}
    table: List[Tuple[str, str, str]] = []
    protected = text
    for kind, pattern in KEEP_PATTERNS:
        def replace(match: Any, kind: str = kind) -> str:
            sentinel = "\x00K%05d\x00" % len(table)
            table.append((sentinel, match.group(0), kind))
            kept[kind] = kept.get(kind, 0) + 1
            return sentinel

        protected = pattern.sub(replace, protected)
    return protected, table, kept


def _restore_slots(text: str, table: List[Tuple[str, str, str]]) -> str:
    restored = text
    for sentinel, original, _kind in table:
        restored = restored.replace(sentinel, original)
    return restored


def mask(text: Any, include_items: bool = False) -> Tuple[str, Dict[str, Any]]:
    """Mask identifiers and keep the structural slots.

    Returns ``(masked_text, report)``.  Never raises.  A non-string input
    returns ``("", report)``; a rule failure returns the original text and
    ``report["failed"] = True``.

    ``include_items=False`` (the default) keeps only a SHA-256 and the
    length of each masked value in the report; ``scan`` opts in to the raw
    ``original`` because the evaluation has to compare it with the case
    file.  A caller that writes a report to a log therefore cannot leak the
    identifier by accident (D-24).
    """
    report: Dict[str, Any] = {
        "counts": {"email": 0, "phone": 0, "student_id": 0, "token": 0,
                   "docid": 0, "long_number": 0},
        "kept": {"date": 0, "time": 0, "room": 0, "course_code": 0,
                 "action": 0},
        "masked_text": "",
        "truncated": False,
        "failed": False,
        "items": [],
        "length": 0,
    }
    if not isinstance(text, str):
        report["error"] = "not_a_string"
        return "", report

    original = text
    report["length"] = len(original)
    if len(original) > MAX_CHARS:
        original = original[:MAX_CHARS]
        report["truncated"] = True

    if not MASK_RULES:
        # The test clears the table to prove this path is not silent.
        report["failed"] = True
        report["error"] = "empty_rule_table"
        report["masked_text"] = original
        return original, report

    try:
        items: List[Dict[str, Any]] = []
        seen: Dict[Tuple[str, str], str] = {}
        per_kind: Dict[str, int] = {}

        def placeholder_for(kind: str, value: str) -> str:
            key = (kind, value)
            if key not in seen:
                per_kind[kind] = per_kind.get(kind, 0) + 1
                placeholder = PLACEHOLDER % (kind, per_kind[kind])
                seen[key] = placeholder
                item: Dict[str, Any] = {
                    "kind": kind,
                    "placeholder": placeholder,
                    "original_sha256": hashlib.sha256(
                        value.encode("utf-8", "replace")).hexdigest(),
                    "length": len(value),
                }
                if include_items:
                    item["original"] = value
                items.append(item)
            return seen[key]

        def apply_phase(working: str, phase: int) -> str:
            for rule in MASK_RULES:
                if int(rule.get("phase", 1)) != phase:
                    continue
                kind = str(rule["kind"])
                pattern = rule["pattern"]
                group = int(rule["group"])

                def replace(match: Any, kind: str = kind,
                            group: int = group) -> str:
                    value = match.group(group)
                    if not value:
                        return match.group(0)
                    placeholder = placeholder_for(kind, value)
                    if group == 0:
                        return placeholder
                    whole = match.group(0)
                    start = match.start(group) - match.start(0)
                    end = start + len(value)
                    return whole[:start] + placeholder + whole[end:]

                working = pattern.sub(replace, working)
            return working

        def mask_base64(working: str) -> str:
            """Mask a base64 token that decodes to an identifier."""

            def replace(match: Any) -> str:
                token = match.group(0)
                if not (any(ch.isdigit() for ch in token)
                        or "=" in token or "+" in token or "/" in token):
                    return token
                try:
                    padded = token + "=" * (-len(token) % 4)
                    raw = base64.b64decode(padded.encode("ascii"),
                                           validate=False)
                    decoded = raw.decode("utf-8", "ignore")
                except (binascii.Error, UnicodeError, ValueError):
                    return token
                if not decoded or "\x00" in decoded:
                    return token
                if _EMAIL.search(decoded):
                    return placeholder_for("email", token)
                if re.search(r"\b\d{9,12}\b", decoded):
                    return placeholder_for("student_id", token)
                return token

            return _B64_TOKEN.sub(replace, working)

        # Phase 1: addresses and tokens.  Phase 2 has to wait until the
        # whitelist has lifted dates, rooms, course codes and actions out
        # of the text.
        working = apply_phase(original, 1)
        working = mask_base64(working)
        working, table, kept = _protect_slots(working)
        working = apply_phase(working, 2)
        # Put the protected slots back, byte for byte.
        working = _restore_slots(working, table)

        report["counts"] = per_kind
        report["kept"] = kept
        report["items"] = items
        report["masked_text"] = working
        return working, report
    except Exception as exc:  # noqa: BLE001 -- masking must never crash a turn
        report["failed"] = True
        report["error"] = type(exc).__name__
        report["masked_text"] = original
        return original, report


def scan(text: Any) -> List[Dict[str, str]]:
    """The identifiers that ``mask`` would replace in ``text``.

    Used by the evaluation to scan model inputs: an already-masked text
    returns an empty list, an unmasked one returns the offending items.
    The raw ``original`` is requested here only; the public ``mask``
    report keeps just a digest.
    """
    _masked, report = mask(text, include_items=True)
    items = report.get("items", [])
    return items if isinstance(items, list) else []


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------


def _load_cases(path: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and not row.get("_comment"):
                    rows.append(row)
    except OSError:
        return []
    return rows


def evaluate_cases(cases: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Measure the two AC-20 numbers on the constructed sample set."""
    identifiers_total = 0
    identifiers_masked = 0
    slots_total = 0
    slots_kept = 0
    negative_total = 0
    negative_kept = 0
    misses: List[Dict[str, Any]] = []
    for case in cases:
        text = str(case.get("text", ""))
        masked, report = mask(text)
        identifiers = [str(item) for item in case.get("identifiers", []) or []]
        keep = [str(item) for item in case.get("keep", []) or []]
        case_missed = []
        case_lost = []
        for identifier in identifiers:
            identifiers_total += 1
            if identifier and identifier in masked:
                case_missed.append(identifier)
            else:
                identifiers_masked += 1
        for slot in keep:
            if bool(case.get("expect_masked", True)):
                slots_total += 1
                if slot and slot in masked:
                    slots_kept += 1
                else:
                    case_lost.append(slot)
            else:
                negative_total += 1
                if slot and slot in masked:
                    negative_kept += 1
                else:
                    case_lost.append(slot)
        if case_missed or case_lost or report.get("failed"):
            misses.append({
                "case_id": str(case.get("case_id", "")),
                "missed_identifiers": case_missed,
                "lost_slots": case_lost,
                "failed": bool(report.get("failed")),
            })
    return {
        "cases": len(cases),
        "identifiers_total": identifiers_total,
        "identifiers_masked": identifiers_masked,
        "mask_rate": (round(100.0 * identifiers_masked / identifiers_total, 2)
                      if identifiers_total else None),
        "slots_total": slots_total,
        "slots_kept": slots_kept,
        "keep_rate": (round(100.0 * slots_kept / slots_total, 2)
                      if slots_total else None),
        "negative_total": negative_total,
        "negative_kept": negative_kept,
        "negative_rate": (round(100.0 * negative_kept / negative_total, 2)
                          if negative_total else None),
        "misses": misses,
    }


def _selftest() -> int:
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

    cases = _load_cases(PII_PATH)
    check("the pii sample set has at least 40 cases", len(cases) >= 40,
          str(len(cases)))
    summary = evaluate_cases(cases)
    check("the sample set carries identifiers",
          summary["identifiers_total"] >= 40,
          str(summary["identifiers_total"]))
    check("the mask rate is at least 99 per cent",
          (summary["mask_rate"] or 0) >= 99.0,
          "%s%% (%d/%d)" % (summary["mask_rate"],
                            summary["identifiers_masked"],
                            summary["identifiers_total"]))
    check("the slot keep rate is at least 95 per cent",
          (summary["keep_rate"] or 0) >= 95.0,
          "%s%% (%d/%d)" % (summary["keep_rate"],
                            summary["slots_kept"], summary["slots_total"]))
    check("the negative samples are not damaged",
          (summary["negative_rate"] or 0) >= 95.0,
          "%s%% (%d/%d)" % (summary["negative_rate"],
                            summary["negative_kept"],
                            summary["negative_total"]))
    for miss in summary["misses"]:
        check("case %s is clean" % miss["case_id"], False, str(miss))

    # R4/R5: idempotence and stability.
    sample = "Write to alice.wong@example-mail.com or +852 5123 4567 about EECS 1010 on 5 December 2026."
    first, first_report = mask(sample)
    second, second_report = mask(sample)
    check("two runs over the same text agree", first == second)
    check("the placeholder numbering is stable",
          first_report["items"] == second_report["items"],
          str(first_report["items"]))
    third, third_report = mask(first)
    check("masking an already masked text changes nothing", third == first,
          third)
    check("masking an already masked text finds nothing",
          third_report["counts"] == {} or
          sum(third_report["counts"].values()) == 0,
          str(third_report["counts"]))

    # R6: amounts, room numbers and date-like numbers survive.
    negatives = "Amount 105.73 HKD, Room 4021, date 20260801, course COMP 2011, at 14:00."
    negative_masked, negative_report = mask(negatives)
    check("an amount is not a student number", "105.73" in negative_masked,
          negative_masked)
    check("a room number survives", "4021" in negative_masked, negative_masked)
    check("a compact date survives", "20260801" in negative_masked,
          negative_masked)
    check("a course code survives", "COMP 2011" in negative_masked,
          negative_masked)
    check("a time survives", "14:00" in negative_masked, negative_masked)

    # R7: bad input.
    empty, empty_report = mask(None)
    check("None returns an empty string", empty == "")
    check("None is reported, not raised", empty_report.get("error") == "not_a_string")

    # R8: the length cap.
    long_text = "a" * (MAX_CHARS + 10)
    _long_masked, long_report = mask(long_text)
    check("an oversized text is truncated", long_report.get("truncated") is True)

    # R9: an empty rule table is a visible failure.
    saved = list(MASK_RULES)
    try:
        del MASK_RULES[:]
        fallback, fallback_report = mask("alice@example.com")
    finally:
        MASK_RULES.extend(saved)
    check("an empty rule table returns the original text",
          fallback == "alice@example.com", fallback)
    check("an empty rule table is reported", fallback_report.get("failed") is True)

    print("")
    if failures:
        print("SELFTEST FAILED: %d checks failed" % len(failures))
        return 1
    print("SELFTEST OK")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = list(argv or [])
    if "--selftest" in args:
        return _selftest()
    if "--report" in args:
        cases = _load_cases(PII_PATH)
        print(json.dumps(evaluate_cases(cases), ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
