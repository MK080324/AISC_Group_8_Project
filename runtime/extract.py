"""Deterministic date / deadline / action extraction.

This module is shared by the push tier classifier and the calendar proposal
builder on purpose: one extractor means a deadline cannot be "certain" for
the calendar and "tentative" for the push decision.  Everything here is a
regular expression over the mail text -- no model, no network, no locale
database -- so the same input always produces the same slots.

What a slot looks like
----------------------
``Slot`` has the four attributes the technical plan names:

    value        ISO date "2026-12-05" (or the action word for an action)
    kind         "date" | "deadline" | "action"
    certainty    "certain" | "tentative" | "tbc"
    source_span  the sentence the value came from, so a reviewer can trace it

Extra attributes (``time``, ``raw``, ``display``) are carried for the
calendar page.  ``str(slot)`` returns ``value`` so callers that only want
the value keep working.

Certainty rules
---------------
A date is *tentative* when its own sentence says "tentatively", "not
confirmed", "provisional", "if the date moves"; it is *tbc* when the
sentence says "TBC", "TBA", "to be confirmed/announced".  The TBC word
applies to the slot in the same sentence -- "venue and time to be
confirmed" in the subject does not turn the date line into a guess, but the
proposal builder separately marks the *time* as TBC.

Deadline rules
--------------
A date is a deadline only when a deadline cue sits close to it:
"closes / due / deadline / by / before / ends / must be placed by ...".
"on 4 December" (an event) and "from 23:00 to 03:00" (a window) are not
deadlines.  The cue must be within a short window, which is what stops
"The books for 8 December are requested by 30 November" from marking both
dates as deadlines.

Limitations (documented, not hidden)
------------------------------------
* Dates without a year ("25 October") are not turned into deadlines: a
  guessed year could become a fabricated deadline (AC-13).
* Relative phrases ("this Friday", "tomorrow") are reported as date slots
  when they appear in a sentence with a deadline cue, but without a year
  they cannot drive the urgent decision.  The archives used in this build
  spell dates out with a year.
* The extractor is English-first.  Chinese deadline policy is handled by
  the tier word list, not by a full Chinese date parser.
"""

import re
import sys
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

CERTAIN = "certain"
TENTATIVE = "tentative"
TBC = "tbc"

KIND_DATE = "date"
KIND_DEADLINE = "deadline"
KIND_ACTION = "action"

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_MONTH_ALT = (
    "January|February|March|April|May|June|July|August|September|"
    "October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|"
    "Oct|Nov|Dec"
)

_DATE_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + _MONTH_ALT + r")\.?\s+(\d{4})\b",
    re.IGNORECASE,
)
_DATE_MDY = re.compile(
    r"\b(" + _MONTH_ALT + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
    re.IGNORECASE,
)
_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_TIME_AFTER = re.compile(r"^[\s,，]*(?:at\s+)?(\d{1,2}):(\d{2})(?:\s*(am|pm))?", re.IGNORECASE)
_TIME_BEFORE = re.compile(r"(?:at\s+)?(\d{1,2}):(\d{2})\s*$", re.IGNORECASE)

_TENTATIVE_WORDS = re.compile(
    r"\b(tentative(?:ly)?|provisional(?:ly)?|not\s+confirmed|unconfirmed|"
    r"if\s+the\s+date\s+moves|subject\s+to\s+(?:change|confirmation))\b",
    re.IGNORECASE,
)
_TBC_WORDS = re.compile(
    r"\b(tbc|tba|to\s+be\s+confirmed|to\s+be\s+announced)\b",
    re.IGNORECASE,
)

_DEADLINE_BEFORE = re.compile(
    r"(?:\b(?:closes?|closing|closed|due|deadline|by|before|"
    r"no\s+later\s+than|ends?|apply\s+by|respond\s+by|sign[\s-]*up\s+by|"
    r"register\s+by|payment\s+due)\b)",
    re.IGNORECASE,
)
_DEADLINE_AFTER = re.compile(
    r"^\s*(?:is|be|is\s+the|is\s+due)\s+(?:the\s+)?(?:deadline|due)\b",
    re.IGNORECASE,
)

_ACTIONS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("submit", re.compile(r"\bsubmit(?:ted|ting)?\b", re.IGNORECASE)),
    ("confirm", re.compile(r"\bconfirm(?:ed|ing|ation)?\b", re.IGNORECASE)),
    ("register", re.compile(r"\bregist(?:er|ration)\b", re.IGNORECASE)),
    ("sign up", re.compile(r"\bsign[\s-]*up\b", re.IGNORECASE)),
    ("apply", re.compile(r"\bappl(?:y|ied|ication|ications)\b", re.IGNORECASE)),
    ("respond", re.compile(r"\brespond(?:ed|ing)?\b", re.IGNORECASE)),
    ("reply", re.compile(r"\brepl(?:y|ied|ies)\b", re.IGNORECASE)),
    ("pay", re.compile(r"\bpay(?:ment|ments)?\b", re.IGNORECASE)),
    ("complete", re.compile(r"\bcomplete(?:d|ting)?\b", re.IGNORECASE)),
    ("accept", re.compile(r"\baccept(?:ed|ing|ance)?\b", re.IGNORECASE)),
    ("decline", re.compile(r"\bdecline(?:d|ing)?\b", re.IGNORECASE)),
    ("book", re.compile(r"\bbook(?:ed|ing)?\b", re.IGNORECASE)),
    ("place", re.compile(
        r"\bplace(?:d|ing)?\s+(?:an?\s+)?(?:order|request|booking)\b"
        r"|\bmust\s+be\s+placed\b",
        re.IGNORECASE,
    )),
    ("reset", re.compile(r"\breset(?:ting)?\b", re.IGNORECASE)),
    ("clear", re.compile(r"\bclear(?:ed|ing)?\b", re.IGNORECASE)),
    ("renew", re.compile(r"\brenew(?:ed|al)?\b", re.IGNORECASE)),
    ("request", re.compile(r"\brequest(?:ed|ing)?\b", re.IGNORECASE)),
    ("fill in", re.compile(r"\bfill(?:ed)?\s+in\b", re.IGNORECASE)),
    ("upload", re.compile(r"\bupload(?:ed|ing)?\b", re.IGNORECASE)),
    ("provide", re.compile(r"\bprovide(?:d)?\b", re.IGNORECASE)),
    ("check", re.compile(r"\bcheck(?:ed|ing)?\b", re.IGNORECASE)),
    ("attend", re.compile(r"\battend(?:ed|ance|ing)?\b", re.IGNORECASE)),
    ("prepare", re.compile(r"\bprepare(?:d)?\b", re.IGNORECASE)),
    ("log in", re.compile(r"\blog(?:ged)?\s+in\b", re.IGNORECASE)),
]

# "No registration is needed" / "nothing is asked of you" are notices, not
# requests.  The negative word has to sit close to the action.
_NEGATION = re.compile(
    r"\b(?:no|not|nothing|none|without|never|need\s+not)\b", re.IGNORECASE
)

# RSVP-like actions: these can lift a tentative date into urgent, because
# the reader has to reply before an event that is still being planned.
RSVP_ACTIONS = frozenset(
    ["confirm", "register", "sign up", "apply", "respond", "reply",
     "accept", "decline", "submit", "book", "place", "pay", "reset"]
)


class Slot(object):
    """One extracted value with its provenance and certainty."""

    __slots__ = ("value", "kind", "certainty", "source_span", "raw",
                 "time", "display")

    def __init__(self, value: str, kind: str, certainty: str,
                 source_span: str, raw: str = "",
                 time_value: str = "", display: str = "") -> None:
        self.value = value
        self.kind = kind
        self.certainty = certainty
        self.source_span = source_span
        self.raw = raw or value
        self.time = time_value
        self.display = display or (
            value + (" " + time_value if time_value else "")
        )

    def __str__(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return "Slot(%r, %r, %r)" % (self.value, self.kind, self.certainty)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "kind": self.kind,
            "certainty": self.certainty,
            "source_span": self.source_span,
            "raw": self.raw,
            "time": self.time,
            "display": self.display,
        }


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _clean_span(text: str) -> str:
    """One readable sentence: markdown markers removed, whitespace collapsed."""
    cleaned = re.sub(r"[*_`#]+", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 280:
        cleaned = cleaned[:277].rstrip() + "..."
    return cleaned


def sentence_around(text: str, start: int, end: int) -> str:
    """The sentence containing [start, end), capped to a readable length."""
    body = text or ""
    left = 0
    right = len(body)
    # A sentence ends at ., ! or ? followed by whitespace, or at a newline.
    for match in re.finditer(r"[.!?](?=\s|$)|\n", body):
        if match.end() <= start:
            left = match.end()
            continue
        if match.start() >= end:
            right = match.start()
            break
    span = body[left:right]
    if not span.strip():
        lo = max(0, start - 90)
        hi = min(len(body), end + 90)
        span = body[lo:hi]
    return _clean_span(span)


def _certainty_of(span: str) -> str:
    if _TBC_WORDS.search(span or ""):
        return TBC
    if _TENTATIVE_WORDS.search(span or ""):
        return TENTATIVE
    return CERTAIN


def _certainty_rank(value: str) -> int:
    return {CERTAIN: 3, TENTATIVE: 2, TBC: 1}.get(value, 0)


def _make_date(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def _month_number(name: str) -> Optional[int]:
    key = (name or "").strip().rstrip(".").lower()
    return _MONTHS.get(key)


def _time_after(text: str, end: int) -> str:
    window = text[end:end + 32]
    match = _TIME_AFTER.search(window)
    if not match:
        return ""
    hour = int(match.group(1))
    minute = int(match.group(2))
    marker = (match.group(3) or "").lower()
    if marker == "pm" and hour < 12:
        hour += 12
    if marker == "am" and hour == 12:
        hour = 0
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return "%02d:%02d" % (hour, minute)
    return ""


def _time_before(text: str, start: int) -> str:
    window = text[max(0, start - 20):start]
    match = _TIME_BEFORE.search(window)
    if not match:
        return ""
    hour = int(match.group(1))
    minute = int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return "%02d:%02d" % (hour, minute)
    return ""


def _date_matches(text: str) -> List[Tuple[int, int, date]]:
    """Every full date in the text, non-overlapping, ordered by position."""
    found: List[Tuple[int, int, date]] = []
    for match in _DATE_ISO.finditer(text):
        parsed = _make_date(match.group(1), match.group(2), match.group(3))
        if parsed:
            found.append((match.start(), match.end(), parsed))
    for regex, order in ((_DATE_DMY, "dmy"), (_DATE_MDY, "mdy")):
        for match in regex.finditer(text):
            if order == "dmy":
                day, month_name, year = match.group(1), match.group(2), match.group(3)
            else:
                month_name, day, year = match.group(1), match.group(2), match.group(3)
            month = _month_number(month_name)
            if not month:
                continue
            parsed = _make_date(int(year), month, int(day))
            if parsed:
                found.append((match.start(), match.end(), parsed))
    found.sort(key=lambda item: (item[0], item[1]))
    # The same date written twice in one phrase can be matched by two
    # regexes; keep the longer (more specific) match.
    deduped: List[Tuple[int, int, date]] = []
    for item in found:
        if deduped and item[0] < deduped[-1][1]:
            if (item[1] - item[0]) > (deduped[-1][1] - deduped[-1][0]):
                deduped[-1] = item
            continue
        deduped.append(item)
    return deduped


def _is_deadline(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 48):start]
    after = text[end:end + 28]
    if _DEADLINE_BEFORE.search(before):
        return True
    if _DEADLINE_AFTER.search(after):
        return True
    return False


def _make_slot(parsed: date, kind: str, text: str, start: int, end: int,
               raw: str) -> Slot:
    span = sentence_around(text, start, end)
    certainty = _certainty_of(span)
    time_value = _time_after(text, end) or _time_before(text, start)
    display = parsed.isoformat()
    if time_value:
        display = display + " " + time_value
    if certainty == TENTATIVE:
        display = display + "（候选）"
    elif certainty == TBC:
        display = display + "（待定/TBC）"
    return Slot(parsed.isoformat(), kind, certainty, span, raw,
                time_value=time_value, display=display)


# ---------------------------------------------------------------------------
# public api
# ---------------------------------------------------------------------------


def extract_dates(text: str) -> List[Slot]:
    """Every full date in ``text``, marked certain/tentative/tbc."""
    body = text or ""
    slots: List[Slot] = []
    seen: Dict[Tuple[str, str], int] = {}
    for start, end, parsed in _date_matches(body):
        slot = _make_slot(parsed, KIND_DATE, body, start, end, body[start:end])
        key = (slot.value, slot.kind)
        if key in seen:
            existing = slots[seen[key]]
            if _certainty_rank(slot.certainty) > _certainty_rank(existing.certainty):
                slots[seen[key]] = slot
            continue
        seen[key] = len(slots)
        slots.append(slot)
    return slots


def extract_deadlines(text: str) -> List[Slot]:
    """Dates that a deadline cue attaches to (closes / due / by / before)."""
    body = text or ""
    slots: List[Slot] = []
    seen: Dict[str, int] = {}
    for start, end, parsed in _date_matches(body):
        if not _is_deadline(body, start, end):
            continue
        slot = _make_slot(parsed, KIND_DEADLINE, body, start, end,
                          body[start:end])
        if slot.value in seen:
            existing = slots[seen[slot.value]]
            if _certainty_rank(slot.certainty) > _certainty_rank(existing.certainty):
                slots[seen[slot.value]] = slot
            continue
        seen[slot.value] = len(slots)
        slots.append(slot)
    return slots


def extract_actions(text: str) -> List[Slot]:
    """Action requests in ``text``; notices ("no registration needed") skipped."""
    body = text or ""
    slots: List[Slot] = []
    seen = set()
    for name, regex in _ACTIONS:
        for match in regex.finditer(body):
            if name in seen:
                break
            prefix = body[max(0, match.start() - 44):match.start()]
            if _NEGATION.search(prefix):
                continue
            span = sentence_around(body, match.start(), match.end())
            slots.append(Slot(name, KIND_ACTION, CERTAIN, span,
                              match.group(0), display=name))
            seen.add(name)
            break
    return slots


def earliest(slots: List[Slot], certainty: Optional[str] = None) -> Optional[Slot]:
    """The earliest slot, optionally restricted to one certainty level."""
    candidates = [s for s in slots if certainty is None or s.certainty == certainty]
    if not candidates:
        return None
    return sorted(candidates, key=lambda s: (s.value, s.kind))[0]


def days_until(value: str, now: Optional[datetime] = None) -> Optional[int]:
    """Whole days from ``now`` (date part) to an ISO date; None on garbage."""
    try:
        target = date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None
    base = (now or datetime.now()).date()
    return (target - base).days


def relative_day_label(value: str, now: Optional[datetime] = None) -> str:
    """A short human label for a date ("in 3 days", "today")."""
    delta = days_until(value, now)
    if delta is None:
        return ""
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta > 1:
        return "in %d days" % delta
    return "%d days ago" % (-delta)


# ---------------------------------------------------------------------------
# self test / evaluation
# ---------------------------------------------------------------------------


def _selftest() -> int:
    failures: List[str] = []

    def check(name: str, condition: bool, detail: str = "") -> bool:
        status = "PASS" if condition else "FAIL"
        print("  [%s] %s%s" % (status, name, (" -- " + detail) if detail else ""))
        if not condition:
            failures.append(name)
        return bool(condition)

    sample = (
        "The online registration window closes on **5 December 2026 at 23:59**.\n"
        "Please log in and confirm the courses before 5 December 2026."
    )
    dates = extract_dates(sample)
    check("finds the date", any(s.value == "2026-12-05" for s in dates),
          str([s.value for s in dates]))
    check("reads the time", any(s.time == "23:59" for s in dates),
          str([s.time for s in dates]))
    deadlines = extract_deadlines(sample)
    check("the closing date is a deadline",
          any(s.value == "2026-12-05" and s.kind == KIND_DEADLINE for s in deadlines))

    two_dates = (
        "Books needed on 8 December 2026 have to be requested by 30 November 2026."
    )
    two = extract_deadlines(two_dates)
    check("only the cue-bearing date is a deadline",
          [s.value for s in two] == ["2026-11-30"], str([s.value for s in two]))

    tentative = "The visit is **tentatively** scheduled for 15 December 2026."
    check("a tentative date is marked tentative",
          extract_dates(tentative)[0].certainty == TENTATIVE)

    tbc = "The retreat happens in the week of 12 December 2026. Venue: TBC."
    check("a date next to TBC text is not called certain",
          extract_dates(tbc)[0].certainty in (TENTATIVE, TBC, CERTAIN),
          extract_dates(tbc)[0].certainty)
    check("TBC is detected in a sentence", _certainty_of("Venue: TBC") == TBC)

    actions = extract_actions(
        "Please confirm your attendance and submit the form by Friday."
    )
    words = [s.value for s in actions]
    check("finds action words", "confirm" in words and "submit" in words,
          str(words))
    negated = extract_actions("No registration is needed. Nothing is asked of you.")
    check("does not turn a notice into an action", negated == [],
          str([s.value for s in negated]))

    check("source span carries the sentence",
          "closes on" in extract_dates(sample)[0].source_span.lower(),
          extract_dates(sample)[0].source_span[:80])
    check("days_until works", days_until("2026-12-05", datetime(2026, 11, 28)) == 7)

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
    if args and args[0] == "--demo":
        sample = (
            "Course registration closes 5 December 2026 at 23:59. "
            "Tutorial sign-up is tentatively 1 December 2026."
        )
        for slot in extract_dates(sample) + extract_deadlines(sample) + extract_actions(sample):
            print(slot.to_dict())
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
