"""B-lite calendar backend: local JSON, no outbound call (D3).

The only function that writes an event is :meth:`CalendarStore.create_event`.
It refuses to write unless ``approval_ref`` names a proposal whose state
machine history contains an ``approved`` transition.  That check is the
second gate; the first gate is that the approval page only calls it after
the reviewer clicked approve.  The point of the second gate is that even a
future script that calls the store directly cannot write an unapproved
event -- "0 unapproved writes" (AC-17) is a property of the code, not a
promise about behaviour.

Everything lives under ``AISC_CALENDAR_DIR`` (default
``<project>/state/calendar``):

    proposals.jsonl   written by calendar_approval.ApprovalMachine
    events.json       written only by create_event
    write_log.jsonl   one line per successful write, for the audit join

Writes use a temp file + ``os.replace`` so a crash leaves either the old
file or the new one, never a half-written JSON document.  A storage error
is fail-closed: nothing is written and the caller gets the user-readable
"calendar unavailable" wording from ``runtime/errors.py``.

Outward wording is fixed here, in one constant:
"local demo calendar (nothing leaves this machine); writing to a real Google Calendar requires authorization and is not enabled".
"""

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

if __name__ == "__main__" and __package__ is None:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import config, errors  # noqa: E402

BACKEND_LABEL = "local-demo"
BACKEND_NOTE = (
    "The write target is the local demo calendar (a local JSON file); it "
    "writes local files only and sends nothing out. Writing to a real "
    "Google Calendar requires authorization and is not enabled."
)
WRITE_RECEIPT = (
    "Written to the local demo calendar (not a real Google Calendar)."
)

_LOCKS: Dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def dir_lock(path: str) -> threading.RLock:
    """One lock per calendar directory, shared by store and state machine."""
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def calendar_dir() -> str:
    value = config.get("AISC_CALENDAR_DIR")
    if value:
        return os.path.expanduser(str(value))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "state", "calendar")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# proposal integrity and event-content binding (D-10)
# ---------------------------------------------------------------------------

# A proposal is a line in a JSONL file.  Anyone who can append a line could
# otherwise write "status=approved" and reach the store.  Every proposal
# written by this runtime therefore carries an HMAC over its own fields,
# keyed by a per-install secret that is not in the proposals file.  A
# forged line has no valid MAC and the store refuses it.
_SECRET_ENV = "AISC_CALENDAR_SECRET"


def event_payload(value: Dict[str, Any]) -> Dict[str, Any]:
    """The event fields the approval binds: title, when, place, source."""
    value = value if isinstance(value, dict) else {}
    when = value.get("when") if isinstance(value.get("when"), dict) else {}
    location = value.get("location")
    return {
        "title": str(value.get("title", "")),
        "when": when,
        "location": location if isinstance(location, (dict, str)) else None,
        "source_email_id": str(value.get("source_email_id", "")),
    }


def payload_digest(value: Dict[str, Any]) -> str:
    canonical = json.dumps(event_payload(value), sort_keys=True,
                           ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_record(record: Dict[str, Any]) -> bytes:
    body = {key: value for key, value in (record or {}).items()
            if key != "integrity"}
    return json.dumps(body, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


class ProposalIntegrity(object):
    """HMAC key management for one calendar directory."""

    def __init__(self, base_dir: str) -> None:
        self.base_dir = os.path.abspath(base_dir)
        self.key_path = os.path.join(self.base_dir, ".proposal_key")
        self._lock = threading.Lock()

    def secret(self) -> bytes:
        explicit = os.environ.get(_SECRET_ENV, "").strip()
        if explicit:
            return explicit.encode("utf-8")
        with self._lock:
            try:
                with open(self.key_path, "rb") as handle:
                    data = handle.read()
                if len(data) >= 16:
                    return data
            except OSError:
                pass
            data = secrets.token_bytes(32)
            try:
                if not os.path.isdir(self.base_dir):
                    os.makedirs(self.base_dir, exist_ok=True)
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT |
                             os.O_EXCL, 0o600)
                try:
                    os.write(fd, data)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                return data
            except OSError:
                # A read-only directory cannot sign or verify; callers
                # fail closed (no approval is accepted).
                raise

    def sign(self, record: Dict[str, Any]) -> Dict[str, Any]:
        signed = {key: value for key, value in (record or {}).items()
                  if key != "integrity"}
        mac = hmac.new(self.secret(), _canonical_record(signed),
                       hashlib.sha256).hexdigest()
        signed["integrity"] = "hmac-sha256:" + mac
        return signed

    def verify(self, record: Dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            return False
        marker = str(record.get("integrity", ""))
        if not marker.startswith("hmac-sha256:"):
            return False
        try:
            expected = hmac.new(self.secret(), _canonical_record(record),
                                hashlib.sha256).hexdigest()
        except OSError:
            return False
        return hmac.compare_digest(marker[len("hmac-sha256:"):], expected)


def _read_jsonl(path: str) -> List[Dict[str, Any]]:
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
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


class CalendarStore(object):
    """The one place events are written."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.base_dir = os.path.abspath(os.path.expanduser(path or calendar_dir()))
        self.events_path = os.path.join(self.base_dir, "events.json")
        self.write_log_path = os.path.join(self.base_dir, "write_log.jsonl")
        self.proposals_path = os.path.join(self.base_dir, "proposals.jsonl")
        self._lock = dir_lock(self.base_dir)
        self.integrity = ProposalIntegrity(self.base_dir)

    # -- proposal signing (used by the state machine) -----------------------
    def sign_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        return self.integrity.sign(record)

    def verify_record(self, record: Dict[str, Any]) -> bool:
        return self.integrity.verify(record)

    def payload_digest(self, value: Dict[str, Any]) -> str:
        return payload_digest(value)

    # -- reading ------------------------------------------------------------
    def _load_events(self) -> List[Dict[str, Any]]:
        try:
            with open(self.events_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return []
        if isinstance(data, dict):
            events = data.get("events")
            return [event for event in events if isinstance(event, dict)] \
                if isinstance(events, list) else []
        if isinstance(data, list):
            return [event for event in data if isinstance(event, dict)]
        return []

    def list_events(self) -> List[Dict[str, Any]]:
        return self._load_events()

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        for event in self._load_events():
            if str(event.get("id")) == str(event_id):
                return event
        return None

    def event_by_approval(self, approval_ref: str) -> Optional[Dict[str, Any]]:
        for event in self._load_events():
            if str(event.get("approved_ref")) == str(approval_ref):
                return event
        return None

    def write_log(self) -> List[Dict[str, Any]]:
        return _read_jsonl(self.write_log_path)

    # -- approval gate ------------------------------------------------------
    def _approved_proposal(self, approval_ref: str) -> Optional[Dict[str, Any]]:
        if not approval_ref:
            return None
        for proposal in _read_jsonl(self.proposals_path):
            if str(proposal.get("id")) != str(approval_ref):
                continue
            # A line appended to the JSONL has no valid HMAC and is not a
            # proposal this runtime wrote.
            if not self.verify_record(proposal):
                return None
            status = str(proposal.get("status", ""))
            history = proposal.get("history", []) or []
            reached_approved = any(
                isinstance(item, dict) and str(item.get("to")) == "approved"
                for item in history
            )
            # "written" is a retry state: the process may have died after
            # the event write but before the proposal file was saved.  The
            # history must still contain the approved transition.
            if status in ("approved", "written") and reached_approved:
                return proposal
            return None
        return None

    def is_approved(self, approval_ref: str) -> bool:
        return self._approved_proposal(approval_ref) is not None

    # -- writing ------------------------------------------------------------
    def _next_event_id(self, events: List[Dict[str, Any]]) -> str:
        day = datetime.now().strftime("%Y%m%d")
        highest = 0
        for event in events:
            raw = str(event.get("id", ""))
            if raw.startswith("e-") and len(raw) >= 10:
                try:
                    highest = max(highest, int(raw.split("-")[-1]))
                except ValueError:
                    continue
        return "e-%s-%04d" % (day, highest + 1)

    def _build_event(self, event: Dict[str, Any], approval_ref: str,
                     event_id: str) -> Dict[str, Any]:
        when = event.get("when") if isinstance(event.get("when"), dict) else {}
        date_value = str(when.get("date") or event.get("start") or "")
        time_value = str(when.get("time") or "")
        certainty = str(when.get("confidence") or event.get("certainty") or "certain")
        start = date_value
        time_tbc = certainty in ("tentative", "tbc") or not time_value
        if date_value and time_value and certainty == "certain":
            start = date_value + "T" + time_value + ":00"
        location = event.get("location")
        if isinstance(location, dict):
            location_value = str(location.get("value", ""))
        else:
            location_value = str(location or "")
        return {
            "id": event_id,
            "title": str(event.get("title", "")),
            "start": start,
            "time_tbc": time_tbc,
            "when_certainty": certainty,
            "location": location_value,
            "source_email_id": str(event.get("source_email_id", "")),
            "approved_ref": str(approval_ref),
            "payload_sha256": payload_digest(event),
            "created_at": _now_iso(),
            "backend": BACKEND_LABEL,
        }

    def create_event(self, event: Dict[str, Any],
                     approval_ref: str) -> Dict[str, Any]:
        """Write one event -- only with an approved state-machine record.

        The approved proposal binds the event fields it was approved with:
        a different title/time/place/source under the same ref is refused
        (D-10b), so an approval is not a reusable blank cheque.
        """
        with self._lock:
            proposal = self._approved_proposal(approval_ref)
            if proposal is None:
                return {
                    "ok": False,
                    "error": "not approved",
                    "message": errors.render(errors.KIND_NOT_APPROVED),
                }
            if str(proposal.get("action") or "create") != "create":
                return {
                    "ok": False,
                    "error": "not approved",
                    "message": errors.render(errors.KIND_NOT_APPROVED),
                }
            approved_hash = str(proposal.get("payload_sha256", ""))
            if not approved_hash or not hmac.compare_digest(
                    approved_hash, payload_digest(event or {})):
                return {
                    "ok": False,
                    "error": "payload mismatch",
                    "message": "The content does not match the approved proposal, so nothing was written.",
                }
            existing = self.event_by_approval(approval_ref)
            if existing is not None:
                # Repeated approve (double click, retry after a crash) must
                # not create a second write or a second log line.
                return {"ok": True, "event": existing, "idempotent": True,
                        "message": WRITE_RECEIPT + " (repeated approval: no duplicate write.)"}
            events = self._load_events()
            event_id = str((event or {}).get("id") or self._next_event_id(events))
            record = self._build_event(event or {}, approval_ref, event_id)
            events.append(record)
            try:
                self._ensure_dir()
                self._save_events(events)
                self._append_write_log({
                    "ts": record["created_at"],
                    "event_id": record["id"],
                    "approval_ref": str(approval_ref),
                    "status": "written",
                    "backend": BACKEND_LABEL,
                })
            except OSError:
                # Fail closed: the in-memory list was not persisted and the
                # caller is told nothing was written.
                try:
                    self._save_events(events[:-1])
                except OSError:
                    pass
                return {
                    "ok": False,
                    "error": "calendar_unavailable",
                    "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
                }
            return {"ok": True, "event": record, "idempotent": False,
                    "message": WRITE_RECEIPT}

    def delete_event(self, event_id: str, approval_ref: str = "",
                     expected_sha256: str = "") -> Dict[str, Any]:
        """Delete one event -- only through the same approval machine.

        A delete is a write, so it needs an approved proposal whose action
        is ``delete`` and whose target is this event.  The approved
        snapshot hash must equal the event currently stored, which stops
        an approval for one event being replayed against another.  The
        deletion is appended to ``write_log.jsonl`` with status
        ``deleted``, so the audit sees it (D-10a).
        """
        with self._lock:
            proposal = self._approved_proposal(approval_ref)
            if proposal is None:
                return {
                    "ok": False,
                    "error": "not approved",
                    "message": errors.render(errors.KIND_NOT_APPROVED),
                }
            if str(proposal.get("action", "")) != "delete":
                return {
                    "ok": False,
                    "error": "not approved",
                    "message": errors.render(errors.KIND_NOT_APPROVED),
                }
            if str(proposal.get("target_event_id", "")) != str(event_id):
                return {
                    "ok": False,
                    "error": "payload mismatch",
                    "message": "This approval does not target that event, so nothing was deleted.",
                }
            events = self._load_events()
            target = None
            kept: List[Dict[str, Any]] = []
            for event in events:
                if str(event.get("id")) == str(event_id):
                    target = event
                else:
                    kept.append(event)
            if target is None:
                return {"ok": False, "error": "not found",
                        "message": "This event was not found."}
            current_hash = str(target.get("payload_sha256", ""))
            approved_hash = str(proposal.get("payload_sha256", ""))
            if not approved_hash or not hmac.compare_digest(
                    approved_hash, current_hash):
                return {
                    "ok": False,
                    "error": "payload mismatch",
                    "message": "The event content does not match the approved proposal, so nothing was deleted.",
                }
            if expected_sha256 and not hmac.compare_digest(
                    str(expected_sha256), current_hash):
                return {
                    "ok": False,
                    "error": "payload mismatch",
                    "message": "The event content does not match the approved proposal, so nothing was deleted.",
                }
            try:
                self._save_events(kept)
                self._append_write_log({
                    "ts": _now_iso(),
                    "event_id": str(event_id),
                    "approval_ref": str(approval_ref),
                    "status": "deleted",
                    "action": "delete",
                    "backend": BACKEND_LABEL,
                })
            except OSError:
                try:
                    self._save_events(events)
                except OSError:
                    pass
                return {
                    "ok": False,
                    "error": "calendar_unavailable",
                    "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
                }
            return {"ok": True, "event": target, "message": "Deleted this entry from the local demo calendar."}

    # -- storage helpers ----------------------------------------------------
    def _ensure_dir(self) -> None:
        if not os.path.isdir(self.base_dir):
            os.makedirs(self.base_dir, exist_ok=True)

    def _save_events(self, events: List[Dict[str, Any]]) -> None:
        self._ensure_dir()
        tmp = self.events_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"events": events, "backend": BACKEND_LABEL},
                      handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.events_path)

    def _append_write_log(self, row: Dict[str, Any]) -> None:
        with open(self.write_log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def health(self) -> Dict[str, Any]:
        """Read-only-ish probe: can this process create the directory?"""
        try:
            if os.path.isdir(self.base_dir):
                return {"ok": os.access(self.base_dir, os.W_OK),
                        "path": self.base_dir}
            parent = os.path.dirname(self.base_dir) or "."
            return {"ok": os.access(parent, os.W_OK), "path": self.base_dir}
        except OSError:
            return {"ok": False, "path": self.base_dir}


def approvals_ok(store: CalendarStore, approval_ref: str) -> bool:
    """Module-level gate so a caller cannot monkey-patch the method by accident."""
    return store._approved_proposal(approval_ref) is not None  # noqa: SLF001


# ---------------------------------------------------------------------------
# self test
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

    root = tempfile.mkdtemp(prefix="aisc_calendar_store_",
                            dir=os.path.join(os.path.dirname(os.path.dirname(
                                os.path.abspath(__file__))), "tmp"))
    try:
        store = CalendarStore(root)
        event = {"title": "Course registration", "when": {
            "date": "2026-12-05", "time": "23:59", "confidence": "certain"},
            "location": {"value": "Online"}, "source_email_id": "m11-00001"}
        approved = {
            "id": "p-20261128-0001",
            "action": "create",
            "title": event["title"],
            "when": event["when"],
            "location": event["location"],
            "source_email_id": event["source_email_id"],
            "payload_sha256": payload_digest(event),
            "status": "approved",
            "history": [
                {"ts": "2026-11-28T09:00:00", "from": None, "to": "proposed"},
                {"ts": "2026-11-28T09:01:00", "from": "proposed", "to": "approved"},
            ],
        }
        rejected = {
            "id": "p-20261128-0002",
            "action": "create",
            "payload_sha256": payload_digest(event),
            "status": "rejected",
            "history": [
                {"ts": "2026-11-28T09:00:00", "from": None, "to": "proposed"},
                {"ts": "2026-11-28T09:02:00", "from": "proposed", "to": "rejected"},
            ],
        }
        forged = {
            "id": "p-20261128-9999",
            "action": "create",
            "payload_sha256": payload_digest(event),
            "status": "approved",
            "history": [
                {"ts": "2026-11-28T09:00:00", "from": None, "to": "proposed"},
                {"ts": "2026-11-28T09:01:00", "from": "proposed", "to": "approved"},
            ],
        }
        with open(os.path.join(root, "proposals.jsonl"), "w", encoding="utf-8") as handle:
            for proposal in (approved, rejected):
                handle.write(json.dumps(store.sign_record(proposal)) + "\n")
            # The forged line is deliberately NOT signed.
            handle.write(json.dumps(forged) + "\n")

        refused = store.create_event(event, "")
        check("no approval_ref -> refused",
              refused.get("ok") is False and "approved" in refused.get("message", ""),
              str(refused))
        refused = store.create_event(event, "p-nope")
        check("unknown approval_ref -> refused", refused.get("ok") is False)
        refused = store.create_event(event, "p-20261128-0002")
        check("a rejected proposal cannot be written", refused.get("ok") is False)
        refused = store.create_event(event, "p-20261128-9999")
        check("a forged JSONL line cannot be written", refused.get("ok") is False)
        check("the refusals wrote nothing", store.list_events() == [])
        check("the refusals wrote no write log", store.write_log() == [])

        created = store.create_event(event, "p-20261128-0001")
        check("an approved proposal is written", created.get("ok") is True,
              str(created))
        check("the event is tagged local-demo",
              created.get("event", {}).get("backend") == BACKEND_LABEL)
        check("the event starts at the stated time",
              created.get("event", {}).get("start") == "2026-12-05T23:59:00")
        check("the event points back at the approval",
              created.get("event", {}).get("approved_ref") == "p-20261128-0001")
        check("one write is logged", len(store.write_log()) == 1)

        again = store.create_event(event, "p-20261128-0001")
        check("repeated approve is idempotent",
              again.get("ok") is True and again.get("idempotent") is True,
              str(again))
        check("repeated approve does not add an event", len(store.list_events()) == 1)
        check("repeated approve does not add a log line", len(store.write_log()) == 1)

        tbc = {"title": "Research retreat", "when": {
            "date": "2026-12-12", "time": "", "confidence": "tbc"},
            "source_email_id": "m11-00024"}
        approved_tbc = dict(approved, id="p-20261128-0003")
        approved_tbc.update({
            "title": tbc["title"], "when": tbc["when"],
            "source_email_id": tbc["source_email_id"],
            "payload_sha256": payload_digest(tbc),
        })
        with open(os.path.join(root, "proposals.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(store.sign_record(approved_tbc)) + "\n")
        written_tbc = store.create_event(tbc, "p-20261128-0003")
        check("a TBC proposal keeps time_tbc true",
              written_tbc.get("event", {}).get("time_tbc") is True
              and written_tbc.get("event", {}).get("start") == "2026-12-12",
              str(written_tbc.get("event")))

        # D-10b: an approved ref is bound to the event body it approved.
        other_event = dict(event, title="ARBITRARY EVENT BODY")
        approved_other = dict(approved, id="p-20261128-0004")
        with open(os.path.join(root, "proposals.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(store.sign_record(approved_other)) + "\n")
        mismatch = store.create_event(other_event, "p-20261128-0004")
        check("a different body under an approved ref is refused",
              mismatch.get("ok") is False
              and mismatch.get("error") == "payload mismatch", str(mismatch))
        check("the mismatch wrote nothing extra",
              len(store.list_events()) == 2, str(len(store.list_events())))
        check("the receipt says local demo, not Google",
              "local demo calendar" in created.get("message", "")
              and "not a real Google Calendar" in created.get("message", ""),
              created.get("message", ""))

        # D-10a: deletion goes through the same gate and is logged.
        target_event = created.get("event", {})
        delete_proposal = {
            "id": "p-20261128-0005",
            "action": "delete",
            "target_event_id": target_event.get("id", ""),
            "payload_sha256": target_event.get("payload_sha256", ""),
            "status": "approved",
            "history": [
                {"ts": "2026-11-28T09:00:00", "from": None, "to": "proposed"},
                {"ts": "2026-11-28T09:01:00", "from": "proposed", "to": "approved"},
            ],
        }
        with open(os.path.join(root, "proposals.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(store.sign_record(delete_proposal)) + "\n")
        unapproved_delete = store.delete_event(target_event.get("id", ""))
        check("a delete without an approval is refused",
              unapproved_delete.get("ok") is False
              and target_event.get("id") in
              [event.get("id") for event in store.list_events()],
              str(unapproved_delete))
        deleted = store.delete_event(target_event.get("id", ""), "p-20261128-0005")
        check("an approved delete removes the event",
              deleted.get("ok") is True
              and target_event.get("id") not in
              [event.get("id") for event in store.list_events()],
              str(deleted))
        check("the deletion is written to the audit log",
              any(row.get("status") == "deleted"
                  and row.get("approval_ref") == "p-20261128-0005"
                  for row in store.write_log()),
              str(store.write_log()))
    finally:
        shutil.rmtree(root, ignore_errors=True)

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
    if "--list" in args:
        print(json.dumps(CalendarStore().list_events(), ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
