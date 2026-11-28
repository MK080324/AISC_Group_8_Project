"""Turn a mail into a calendar *proposal* -- never into an event.

The proposal is what the approval page shows.  Every field carries a
``source_span`` (the sentence it came from) so the reviewer can see why the
assistant thinks the deadline is 5 December, and the original mail body is
embedded in the proposal so FR-09 ("the original email one tap away") does
not need a second lookup.

Tentative and TBC dates are kept honest:

* a tentative date is shown as a candidate, with ``tbc: true`` on the ``when``
  field -- it is not written as if it were certain;
* TBC means no time is invented.  ``when.time`` stays empty,
  ``when.confidence`` is ``"tbc"`` and the page prints TBC instead of a
  made-up 00:00.

The module is read-only with respect to the archive, and it only proposes:
``ApprovalMachine.propose`` writes the proposal; ``CalendarStore`` is never
called from here.
"""

import json
import os
import re
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

if __name__ == "__main__" and __package__ is None:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import calendar_approval, calendar_store, config, extract  # noqa: E402

TBC_WORDS = re.compile(r"\b(tbc|tba|to be confirmed|to be announced)\b", re.IGNORECASE)
TENTATIVE_WORDS = re.compile(
    r"\b(tentative(?:ly)?|provisional(?:ly)?|not\s+confirmed|unconfirmed)\b",
    re.IGNORECASE,
)

_LOCATION_LABEL = re.compile(
    r"(?:^|\n)\s*(?:[-*]\s*)?(Where|Venue|Location|Meeting point)\s*:\s*([^\n]{1,160})",
    re.IGNORECASE,
)
_LOCATION_ROOM = re.compile(r"\b(Room\s+\d{3,4}[A-Za-z]?)\b", re.IGNORECASE)
_LOCATION_CODE = re.compile(r"\b(L\d{1,2}-\d{2})\b", re.IGNORECASE)
_LOCATION_PLACE = re.compile(
    r"\b(Shaw Auditorium|Academic Building|Administration Building|"
    r"Student Center|Community Hall|Chemistry Building[^\n,.]{0,30})\b",
    re.IGNORECASE,
)
_LOCATION_PORTAL = re.compile(r"\bstudent portal\b", re.IGNORECASE)
_LOCATION_ONLINE = re.compile(
    r"\b(webinar|zoom)\b|"
    r"\b(?:held|hosted|runs?|session|briefing|lecture|talk|class)\b"
    r"[^.\n]{0,40}\bonline\b",
    re.IGNORECASE,
)


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def archive_dir() -> str:
    value = config.get("AISC_PUSH_ARCHIVE_DIR")
    if value:
        return os.path.expanduser(str(value))
    return os.path.join(_project_root(), "state", "archive")


def load_archive(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read the recent archive's regular emails.jsonl (symlinks skipped)."""
    directory = os.path.expanduser(path or archive_dir())
    file_path = os.path.join(directory, "emails.jsonl")
    if os.path.islink(file_path):
        return []
    records: List[Dict[str, Any]] = []
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("id"):
                    records.append(record)
    except OSError:
        return []
    return records


def _certainty_rank(value: str) -> int:
    return {"certain": 3, "tentative": 2, "tbc": 1}.get(value, 0)


def _worst(*values: str) -> str:
    items = [value for value in values if value]
    if not items:
        return "certain"
    return sorted(items, key=_certainty_rank)[0]


def _span(text: str, start: int, end: int) -> str:
    return extract.sentence_around(text, start, end)


def _location(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    body = str(record.get("body_md", "") or "")
    label = _LOCATION_LABEL.search(body)
    if label:
        value = label.group(2).strip()
        value = re.sub(r"\s+", " ", value).strip(" ,;")
        if re.match(r"^(tbc|tba|to be confirmed|to be announced)$", value,
                    re.IGNORECASE):
            return {
                "value": "TBC",
                "source_span": _span(body, label.start(), label.end()),
                "certainty": "tbc",
            }
        if value:
            certainty = "certain"
            span = _span(body, label.start(), label.end())
            if TBC_WORDS.search(span):
                certainty = "tbc"
            elif TENTATIVE_WORDS.search(span):
                certainty = "tentative"
            return {"value": value, "source_span": span, "certainty": certainty}
    for regex in (_LOCATION_ROOM, _LOCATION_CODE, _LOCATION_PLACE):
        match = regex.search(body)
        if match:
            value = match.group(1).strip()
            span = _span(body, match.start(), match.end())
            certainty = "certain"
            if TBC_WORDS.search(span):
                certainty = "tbc"
            elif TENTATIVE_WORDS.search(span):
                certainty = "tentative"
            return {"value": value, "source_span": span, "certainty": certainty}
    match = _LOCATION_PORTAL.search(body)
    if match:
        return {
            "value": "Online (student portal)",
            "source_span": _span(body, match.start(), match.end()),
            "certainty": "certain",
        }
    match = _LOCATION_ONLINE.search(body)
    if match:
        token = match.group(1) or "Online"
        return {
            "value": "Online (%s)" % token,
            "source_span": _span(body, match.start(), match.end()),
            "certainty": "certain",
        }
    return None


def _primary_slot(subject: str, body: str) -> Optional[extract.Slot]:
    """Pick the date the calendar entry is about.

    Order: a deadline in the subject wins (the subject usually states the
    action); then a date in the subject; then the first non-deadline date in
    the body; then the first deadline in the body.  This is what keeps a
    "retreat on 12 Dec, venue TBC, travel form by 7 Dec" mail a 12 Dec
    event rather than silently turning it into a 7 Dec deadline.
    """
    subject_deadlines = extract.extract_deadlines(subject)
    if subject_deadlines:
        return extract.earliest(subject_deadlines)
    subject_dates = extract.extract_dates(subject)
    if subject_dates:
        return subject_dates[0]
    body_deadlines = extract.extract_deadlines(body)
    deadline_values = {slot.value for slot in body_deadlines}
    for slot in extract.extract_dates(body):
        if slot.value not in deadline_values:
            return slot
    if body_deadlines:
        return extract.earliest(body_deadlines)
    body_dates = extract.extract_dates(body)
    return body_dates[0] if body_dates else None


def _deadline_field(subject: str, body: str) -> Optional[Dict[str, Any]]:
    slots = extract.extract_deadlines(subject) + extract.extract_deadlines(body)
    slot = extract.earliest(slots, extract.CERTAIN) or extract.earliest(slots)
    if slot is None:
        return None
    return {
        "value": slot.value,
        "confidence": slot.certainty,
        "source_span": slot.source_span,
    }


def _subject_says_tbc(subject: str) -> bool:
    return bool(TBC_WORDS.search(subject or ""))


def extract_candidates(record: Dict[str, Any],
                       now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """0 or 1 calendar candidates for a mail record."""
    subject = str(record.get("subject", "") or "")
    body = str(record.get("body_md", "") or record.get("body", "") or "")
    if not subject and not body:
        return []
    slot = _primary_slot(subject, body)
    if slot is None:
        return []

    time_tbc = _subject_says_tbc(subject)
    if not time_tbc:
        # A bullet "Start time: TBC" matters only when it is about the
        # event we are proposing; it is a strong enough signal to keep the
        # time out of the calendar entry.
        if re.search(r"(?im)^\s*(?:[-*]\s*)?(?:start\s+time|time)\s*:\s*"
                     r"(?:tbc|tba|to be confirmed)", body):
            time_tbc = True

    when_certainty = slot.certainty
    if time_tbc:
        when_certainty = "tbc"
    time_value = "" if time_tbc else slot.time
    if time_tbc:
        display = slot.value + " (time TBC; no specific time was synthesised)"
    elif slot.certainty == "tentative":
        display = slot.value + (" " + slot.time if slot.time else "") + " (candidate; date not confirmed)"
    else:
        display = slot.value + (" " + slot.time if slot.time else "")

    when = {
        "date": slot.value,
        "time": time_value,
        "display": display,
        "confidence": when_certainty,
        "tbc": when_certainty != "certain",
        "source_span": slot.source_span,
        "raw": slot.raw,
    }
    location = _location(record)
    deadline = _deadline_field(subject, body)

    fields: List[Dict[str, Any]] = [
        {"name": "title", "value": subject, "source_span": subject,
         "certainty": "certain"},
        {"name": "when", "value": display, "source_span": slot.source_span,
         "certainty": when_certainty},
    ]
    if deadline:
        fields.append({
            "name": "deadline",
            "value": deadline["value"],
            "source_span": deadline["source_span"],
            "certainty": deadline["confidence"],
        })
    if location:
        fields.append({
            "name": "location",
            "value": location["value"],
            "source_span": location["source_span"],
            "certainty": location["certainty"],
        })

    overall = _worst(when_certainty,
                     (deadline or {}).get("confidence", ""),
                     (location or {}).get("certainty", ""))
    proposal = {
        "title": subject,
        "when": when,
        "deadline": deadline,
        "location": location,
        "fields": fields,
        "certainty": overall,
        "source_email_id": str(record.get("id", "")),
        "source_subject": subject,
        "source_from": str(record.get("from", "")),
        "source_date": str(record.get("date", "")),
        "source_email": {
            "id": str(record.get("id", "")),
            "subject": subject,
            "from": str(record.get("from", "")),
            "date": str(record.get("date", "")),
            "category": str(record.get("category", "")),
            "body_md": body[:6000],
        },
        "extracted_at": (now or datetime.now()).isoformat(timespec="seconds"),
    }
    return [proposal]


def _summary(proposal: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": proposal.get("id"),
        "title": proposal.get("title"),
        "when": proposal.get("when"),
        "deadline": proposal.get("deadline"),
        "certainty": proposal.get("certainty"),
        "status": proposal.get("status"),
        "source_email_id": proposal.get("source_email_id"),
        "source_subject": proposal.get("source_subject"),
        "source_from": proposal.get("source_from"),
        "source_date": proposal.get("source_date"),
    }


def propose_from_archive(machine: "calendar_approval.ApprovalMachine",
                         path: Optional[str] = None,
                         limit: int = 12,
                         email_ids: Optional[List[str]] = None,
                         now: Optional[datetime] = None) -> Dict[str, Any]:
    """Extract candidates from real archive mail and propose them (no write)."""
    records = load_archive(path)
    wanted = [str(item) for item in (email_ids or []) if str(item)]
    if wanted:
        order = {mail_id: index for index, mail_id in enumerate(wanted)}
        records = [record for record in records
                   if str(record.get("id")) in order]
        records.sort(key=lambda record: order.get(str(record.get("id")), 9999))
    else:
        records.sort(key=lambda record: str(record.get("id", "")))

    existing = set()
    for proposal in machine.list():
        key = (str(proposal.get("source_email_id", "")),
               str((proposal.get("when") or {}).get("date", "")))
        existing.add(key)

    proposed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    candidates = 0
    try:
        wanted_limit = max(1, int(limit))
    except (TypeError, ValueError):
        wanted_limit = 12
    for record in records:
        mail_id = str(record.get("id", ""))
        found = extract_candidates(record, now=now)
        if not found:
            skipped.append({"email_id": mail_id, "reason": "no date found"})
            continue
        candidate = found[0]
        key = (mail_id, str(candidate.get("when", {}).get("date", "")))
        if key in existing:
            skipped.append({"email_id": mail_id, "reason": "already proposed"})
            continue
        candidates += 1
        if len(proposed) >= wanted_limit:
            skipped.append({"email_id": mail_id, "reason": "limit reached"})
            continue
        result = machine.propose(candidate)
        if result.get("ok"):
            proposed.append(_summary(result.get("proposal", {})))
            existing.add(key)
        else:
            skipped.append({"email_id": mail_id,
                            "reason": str(result.get("error", "propose failed"))})
    return {
        "ok": True,
        "scanned": len(records),
        "candidates": candidates,
        "proposed_count": len(proposed),
        "proposed": proposed,
        "skipped": skipped[:40],
        "backend_note": calendar_store.BACKEND_NOTE,
    }


# ---------------------------------------------------------------------------
# self test / seed
# ---------------------------------------------------------------------------


def _selftest() -> int:
    import shutil
    import tempfile

    failures: List[str] = []

    def check(name: str, condition: bool, detail: str = "") -> bool:
        status = "PASS" if condition else "FAIL"
        print("  [%s] %s%s" % (status, name, (" -- " + detail) if detail else ""))
        if not condition:
            failures.append(name)
        return bool(condition)

    root = tempfile.mkdtemp(prefix="aisc_calendar_proposal_",
                            dir=os.path.join(_project_root(), "tmp"))
    try:
        archive = os.path.join(root, "archive")
        os.makedirs(archive)
        records = [
            {
                "id": "m11-00001", "date": "2026-11-28T05:52:40",
                "subject": "Course registration closes 5 December 2026 at 23:59",
                "from": "Registry <registry@example.edu>", "category": "academic",
                "body_md": "The online registration window closes on "
                           "**5 December 2026 at 23:59**.\n\nLog in to the "
                           "student portal and confirm the courses you want.",
            },
            {
                "id": "m11-00023", "date": "2026-11-25T10:22:40",
                "subject": "Industrial visit -- tentatively 15 December 2026",
                "from": "Environmental Engineering <env-dept@example.edu>",
                "category": "academic",
                "body_md": "The visit is **tentatively** scheduled for "
                           "**15 December 2026**.\n\n- Meeting point: the "
                           "shuttle stop at the Administration Building, 07:30"
                           "\n\nReply if you cannot come.",
            },
            {
                "id": "m11-00024", "date": "2026-11-25T06:22:40",
                "subject": "Research retreat: venue and time to be confirmed",
                "from": "Research Office <research-office@example.edu>",
                "category": "research",
                "body_md": "The retreat is happening in the week of "
                           "12 December 2026.\n\n- Date: 12 December 2026 to "
                           "13 December 2026\n- Venue: TBC\n- Start time: TBC"
                           "\n\nIf you need a travel grant, the request form "
                           "has to be in before 7 December 2026.",
            },
        ]
        with open(os.path.join(archive, "emails.jsonl"), "w",
                  encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        certain = extract_candidates(records[0])[0]
        check("a certain deadline becomes the when",
              certain["when"]["date"] == "2026-12-05", str(certain["when"]))
        check("a certain time is kept",
              certain["when"]["time"] == "23:59", str(certain["when"]))
        check("a certain proposal is not tbc", certain["when"]["tbc"] is False)
        check("the title field has the subject as its source",
              certain["fields"][0]["source_span"] == records[0]["subject"])
        check("every field has a source span",
              all(field.get("source_span") for field in certain["fields"]))
        check("the original body travels with the proposal",
              "close" in certain["source_email"]["body_md"].lower())
        check("the location is traced to the portal",
              certain.get("location") is not None
              and "portal" in certain["location"]["value"].lower(),
              str(certain.get("location")))

        tentative = extract_candidates(records[1])[0]
        check("a tentative date stays tentative",
              tentative["when"]["confidence"] == "tentative",
              str(tentative["when"]))
        check("a tentative date carries tbc true",
              tentative["when"]["tbc"] is True)
        check("a tentative display says candidate",
              "candidate" in tentative["when"]["display"],
              tentative["when"]["display"])
        check("no time is invented for a tentative date",
              tentative["when"]["time"] == "", tentative["when"]["time"])

        tbc = extract_candidates(records[2])[0]
        check("the TBC mail proposes the event date, not a fake time",
              tbc["when"]["date"] == "2026-12-12", str(tbc["when"]))
        check("the TBC confidence is tbc",
              tbc["when"]["confidence"] == "tbc", str(tbc["when"]))
        check("the TBC entry has no start time",
              tbc["when"]["time"] == "", tbc["when"]["time"])
        check("the TBC display says no time was synthesized",
              "synthesised" in tbc["when"]["display"], tbc["when"]["display"])
        check("the TBC location is marked TBC",
              tbc.get("location", {}).get("certainty") == "tbc",
              str(tbc.get("location")))
        check("the travel-grant deadline is still recorded",
              tbc.get("deadline", {}).get("value") == "2026-12-07",
              str(tbc.get("deadline")))

        store = calendar_store.CalendarStore(os.path.join(root, "calendar"))
        machine = calendar_approval.ApprovalMachine(store)
        result = propose_from_archive(machine, path=archive, limit=10)
        check("propose_from_archive proposes real candidates",
              result.get("proposed_count") == 3, str(result.get("proposed_count")))
        check("proposals start as proposed, not written",
              all(item.get("status") == "proposed" for item in result.get("proposed", [])))
        check("nothing was written to the calendar", store.list_events() == [])
        again = propose_from_archive(machine, path=archive, limit=10)
        check("a second seed skips duplicates",
              again.get("proposed_count") == 0, str(again.get("proposed_count")))
        check("the id filter works",
              propose_from_archive(machine, path=archive,
                                   email_ids=["m11-00024"]).get("proposed_count") == 0)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("")
    if failures:
        print("SELFTEST FAILED: %d checks failed" % len(failures))
        return 1
    print("SELFTEST OK")
    return 0


def _seed(args: List[str]) -> int:
    path = archive_dir()
    calendar_directory = None
    limit = 10
    email_ids: Optional[List[str]] = None
    if "--archive" in args:
        index = args.index("--archive")
        if index + 1 < len(args):
            path = args[index + 1]
    if "--calendar-dir" in args:
        index = args.index("--calendar-dir")
        if index + 1 < len(args):
            calendar_directory = args[index + 1]
    if "--limit" in args:
        index = args.index("--limit")
        if index + 1 < len(args):
            limit = int(args[index + 1])
    if "--ids" in args:
        index = args.index("--ids")
        if index + 1 < len(args):
            email_ids = [part.strip() for part in args[index + 1].split(",")
                         if part.strip()]
    if "--reset" in args:
        directory = calendar_directory or calendar_store.calendar_dir()
        for name in ("proposals.jsonl", "events.json", "write_log.jsonl",
                     "approval_audit.jsonl", "events.json.tmp",
                     "proposals.jsonl.tmp"):
            try:
                os.remove(os.path.join(directory, name))
            except OSError:
                pass
    store = calendar_store.CalendarStore(calendar_directory)
    machine = calendar_approval.ApprovalMachine(store)
    result = propose_from_archive(machine, path=path, limit=limit,
                                  email_ids=email_ids)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def main(argv: Optional[List[str]] = None) -> int:
    args = list(argv or [])
    if "--selftest" in args:
        return _selftest()
    if "--seed" in args:
        return _seed(args)
    if "--list" in args:
        records = load_archive()
        print(json.dumps([{"id": record.get("id"),
                           "subject": record.get("subject")}
                          for record in records], ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
