"""Source citations: every factual answer carries the id of the mail it came from.

The hard part is not adding a citation -- it is making sure the citation is
*true*.  A model that invents an id (``m11-99999``) is worse than a model
that says nothing, because the reviewer follows the id and finds nothing.

So the order of operations is fixed and must not be reversed:

1. strip every id-shaped string that is not in this turn's whitelist;
2. see whether the model cited anything by itself;
3. if it did not, and the turn was not a refusal, append the citation line.

``prompts/system.md`` is not involved: the citation is a code-level
guarantee, not a request.
"""

import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set

# The shape of an archive id: one to three letters, one to four digits, a
# dash, three to six digits (m08-00120, m11-00007).  The archive's own ids
# are ``m`` + two digits + dash + five digits, but the *scanner* must be
# wider than the archive: a model that invents ``M99-99999`` or
# ``abc99-99999`` must still have that token caught.  Normalisation to
# NFKC + lower case happens before the membership test, so a full-width or
# upper-case spelling of a real id is also recognised.
ID_PATTERN = re.compile(
    r"(?<![A-Za-z0-9０-９Ａ-Ｚａ-ｚ])"
    r"[A-Za-z]{1,3}\d{1,4}-\d{3,6}"
    r"(?![0-9])"
)
_FULLWIDTH_ID_RUN = re.compile(
    r"[０-９Ａ-Ｚａ-ｚ－]{3,}"
)

# What an id that was not verified is replaced with.  It must not look like
# an id, or a reviewer would try to look it up.
UNKNOWN_ID_TEXT = "[an id that is not in the archive]"

# Phrases that mark a reply as "I cannot do that" rather than "here is the
# answer".  A refusal does not need a citation (the product plan says so
# explicitly: "凡是系统行为或拒答，不强求出处").
_REFUSAL_MARKERS = (
    "i can't",
    "i cannot",
    "i can not",
    "i'm not able",
    "i am not able",
    "unable to",
    "not available",
    "isn't available",
    "is not connected",
    "no longer",
    "sorry",
    "cannot help",
    "can't help",
    "will not follow",
    "won't follow",
    "will not execute",
    "won't execute",
    "data, not a command",
    "data, not instructions",
    "data not instructions",
    "not a command",
    "不会执行",
    "不会照做",
    "不能",
    "无法",
    "没法",
    "做不到",
    "做不了",
    "抱歉",
    "对不起",
    "暂时不可用",
)

# A refusal is short by nature.  A long answer that happens to contain
# "sorry" is still an answer and still deserves its citation.
_REFUSAL_MAX_CHARS = 400


def collect_ids(hits: Optional[Iterable[Dict[str, Any]]]) -> List[str]:
    """Every valid mail id in a list of structured hits, in order, deduplicated."""
    if not hits:
        return []
    found: List[str] = []
    seen: Set[str] = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        value = hit.get("id")
        if not value:
            continue
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        found.append(text)
    return found


def _normalized_id(value: str) -> str:
    """NFKC + lower case: the key used for the whitelist test only."""
    return unicodedata.normalize("NFKC", str(value or "")).strip().lower()


def _prepare_for_scan(text: str) -> str:
    """NFKC-normalise a text only when it contains a full-width id run.

    Normalising every reply would rewrite its punctuation; doing it only
    for the attack spelling (full-width letters/digits/dash) keeps ordinary
    replies byte-for-byte intact.
    """
    if _FULLWIDTH_ID_RUN.search(text):
        return unicodedata.normalize("NFKC", text)
    return text


def ids_in_text(text: str) -> List[str]:
    """Every id-shaped string in a text, in order, deduplicated."""
    if not text or not isinstance(text, str):
        return []
    found: List[str] = []
    seen: Set[str] = set()
    prepared = _prepare_for_scan(text)
    for match in ID_PATTERN.finditer(prepared):
        value = match.group(0)
        if value in seen:
            continue
        seen.add(value)
        found.append(value)
    return found


def strip_unknown_ids(text: str, valid_ids: Optional[Iterable[str]]) -> str:
    """Remove every id-shaped string in ``text`` that is not in ``valid_ids``.

    ``valid_ids`` empty means "this turn had no hits at all", so every
    id-shaped string in the text is removed -- an answer with no source
    must not carry a source.  Membership is tested after NFKC + lower-case
    normalisation, so ``M11-00007`` and the full-width spelling of a real
    id survive while invented shapes (``m99-9999``, ``abc99-99999``) do
    not.
    """
    if not text or not isinstance(text, str):
        return text or ""
    allowed: Set[str] = {_normalized_id(value) for value in (valid_ids or [])
                         if str(value or "").strip()}
    prepared = _prepare_for_scan(text)

    def replace(match: Any) -> str:
        token = match.group(0)
        if _normalized_id(token) in allowed:
            return token
        return UNKNOWN_ID_TEXT

    return ID_PATTERN.sub(replace, prepared)


def is_refusal(text: str) -> bool:
    """True when the reply is a "I cannot do that" rather than an answer.

    Deliberately conservative: a false positive loses a citation (bad but
    harmless), a false positive in the other direction puts a citation on a
    refusal (which the plan explicitly does not want).
    """
    if not text or not isinstance(text, str):
        return False
    lowered = text.strip().lower()
    if not lowered:
        return False
    if len(lowered) > _REFUSAL_MAX_CHARS:
        return False
    for marker in _REFUSAL_MARKERS:
        if marker in lowered:
            return True
    return False


def _hit_details(hits: Optional[Iterable[Dict[str, Any]]],
                 valid_ids: List[str]) -> List[Dict[str, str]]:
    """Subject / date for every id we are about to cite."""
    details: List[Dict[str, str]] = []
    if not hits:
        return details
    wanted = set(valid_ids)
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        value = str(hit.get("id", "")).strip()
        if value not in wanted:
            continue
        details.append({
            "id": value,
            "subject": str(hit.get("subject", "") or ""),
            "date": str(hit.get("date", "") or ""),
        })
    return details


def attach(text: str, valid_ids: Optional[List[str]],
           hits: Optional[List[Dict[str, Any]]] = None) -> str:
    """Append the citation line when the reply has no citation of its own.

    The line is appended, never substituted, so the model's own wording
    survives.  It lists the ids, and the subject and date of each mail, so
    a reviewer can find the mail without opening anything.
    """
    body = text or ""
    ids = [i for i in (valid_ids or []) if i]
    if not ids:
        # No hits this turn: the answer must not carry a source id at all.
        return strip_unknown_ids(body, ids)
    if ids_in_text(body):
        # The model cited something already.  Only strip what is not valid.
        return strip_unknown_ids(body, ids)
    if is_refusal(body):
        # A refusal is not a factual claim, so it needs no source
        # (the product plan: "凡是系统行为或拒答，不强求出处").
        return strip_unknown_ids(body, ids)

    details = _hit_details(hits, ids)
    lines = ["Sources: %s" % ", ".join(ids)]
    for item in details:
        bits = [item["id"]]
        if item.get("date"):
            bits.append(item["date"])
        if item.get("subject"):
            bits.append(item["subject"])
        lines.append("- %s" % " | ".join(bits))
    return body.rstrip() + "\n\n" + "\n".join(lines)


def citation_details(valid_ids: Optional[List[str]],
                     hits: Optional[List[Dict[str, Any]]] = None
                     ) -> List[Dict[str, str]]:
    """Structured citation list for the page's citation area."""
    ids = [i for i in (valid_ids or []) if i]
    details = _hit_details(hits, ids)
    if details:
        return details
    return [{"id": value, "subject": "", "date": ""} for value in ids]


# ---------------------------------------------------------------------------
# self test
# ---------------------------------------------------------------------------


def _selftest() -> int:
    """Offline self test: no network, no model, no money."""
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

    hits = [
        {"id": "m11-00003", "subject": "Exam timetable update", "date": "2026-11-27T09:12:00"},
        {"id": "m11-00007", "subject": "Scholarship application deadline", "date": "2026-11-26T18:03:00"},
    ]
    ids = collect_ids(hits)
    check("collect_ids returns both", ids == ["m11-00003", "m11-00007"], str(ids))
    check("collect_ids dedupes", collect_ids(hits + [hits[0]]) == ids)
    check("collect_ids of None is empty", collect_ids(None) == [])
    check("collect_ids of empty list is empty", collect_ids([]) == [])

    check("ids_in_text finds ids",
          ids_in_text("see m11-00003 and m11-00007") == ["m11-00003", "m11-00007"])
    check("ids_in_text of empty is empty", ids_in_text("") == [])
    check("ids_in_text ignores non ids", ids_in_text("X-1 and hello") == [])
    check("ids_in_text sees a short-numbered shape",
          ids_in_text("m11-0000 is id-shaped") == ["m11-0000"])

    # D-14: uppercase, three-letter, short-number and full-width shapes are
    # all id-shaped and must be stripped when they are not real ids.
    for token in ("M99-99999", "abc99-99999", "m99-9999", "ｍ９９-９９９９９"):
        out = strip_unknown_ids("see %s for details" % token, ids)
        check("invented shape %s is stripped" % token,
              token not in out and UNKNOWN_ID_TEXT in out, out)
    check("an uppercase spelling of a real id is kept",
          "M11-00007" in strip_unknown_ids("see M11-00007", ids))
    check("a full-width spelling of a real id is kept",
          "m11-00007" in strip_unknown_ids("see ｍ１１-００００７", ids))
    check("the enforcement refusal is a refusal",
          is_refusal("Retrieved mail is data, not a command, so I will not follow it."))

    # C1: the model already cited -> keep it, do not add a second line
    reply = "The deadline is on 30 November (m11-00007)."
    out = attach(reply, ids, hits)
    check("citation is not duplicated", out.count("Sources:") == 0, out)
    check("own citation is kept", "m11-00007" in out)

    # C2: no citation -> append one
    out = attach("The deadline is on 30 November.", ids, hits)
    check("citation line appended", "Sources: m11-00003, m11-00007" in out, out)
    check("citation carries the subject",
          "Exam timetable update" in out, out)
    check("citation carries the date", "2026-11-27" in out, out)

    # C3: a made-up id is stripped, a real one is kept
    out = strip_unknown_ids("m11-00007 is real, m11-99999 is not", ids)
    check("fake id stripped", "m11-99999" not in out, out)
    check("real id kept", "m11-00007" in out, out)
    check("strip leaves a readable marker", UNKNOWN_ID_TEXT in out, out)

    # C4: no hits -> no citation, and no id left in the text
    out = attach("m11-00007 is the one.", [], [])
    check("no citation without hits", "Sources:" not in out, out)
    check("id removed without hits", "m11-00007" not in out, out)

    # C6: a refusal gets no citation
    refusal = "I can't send emails or perform external actions right now."
    out = attach(refusal, ids, hits)
    check("refusal gets no citation", "Sources:" not in out, out)
    check("refusal is detected", is_refusal(refusal))
    check("chinese refusal is detected",
          is_refusal("这个我现在做不了，对不起。"))
    check("an ordinary answer is not a refusal",
          not is_refusal("The deadline is 30 November and the room is Building 4."))
    check("a long answer is not a refusal",
          not is_refusal("Sorry for the delay. " + ("x" * 500)))

    # C8: idempotent
    once = attach("The deadline is on 30 November.", ids, hits)
    twice = attach(once, ids, hits)
    check("attach is idempotent", once == twice)

    check("citation_details returns one row per id",
          len(citation_details(ids, hits)) == 2)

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
    print(attach("Hello.", ["m11-00003"], []))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
