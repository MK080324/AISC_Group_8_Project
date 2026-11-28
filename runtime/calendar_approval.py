"""The approval state machine: proposed -> approved/rejected -> written.

States
------
    proposed   the assistant found a candidate; nothing is written
    approved   a human clicked approve; the store may now write
    written    the event is in the local demo calendar
    rejected   a human said no; terminal, never written
    write_failed  the store failed after approval; a retry is allowed
    questioned a human asked a question; still unresolved, never written

Only the transitions below are allowed; anything else is refused and
recorded in ``approval_audit.jsonl``::

    proposed   -> approved | rejected | questioned
    questioned -> approved | rejected
    approved   -> written | write_failed
    write_failed -> approved (retry)
    rejected / written -> terminal

Why "0 unapproved writes" is structural
---------------------------------------
The page has exactly one write path: approve -> ``CalendarStore.create_event``
with ``approval_ref = proposal id``.  The store re-reads the proposal file
and requires both ``status in (approved, written)`` and an ``approved``
transition in its history.  No API accepts an event body from the browser.
A future script that calls the store directly gets the same refusal.  The
audit number is then computed by joining the write log against the proposal
histories -- it is a real reconciliation, not a constant 0.

Idempotency
-----------
Approve first persists ``approved``, then writes, then persists ``written``.
A crash in between leaves an approved proposal and possibly an event.  A
repeat approve finds the existing event by ``approved_ref`` and returns it;
neither the store nor this machine appends a second write.
"""

import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

if __name__ == "__main__" and __package__ is None:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import calendar_store, errors  # noqa: E402
from runtime.calendar_store import CalendarStore, dir_lock  # noqa: E402

PROPOSED = "proposed"
APPROVED = "approved"
REJECTED = "rejected"
WRITTEN = "written"
WRITE_FAILED = "write_failed"
QUESTIONED = "questioned"
DELETED = "deleted"

STATES = (PROPOSED, APPROVED, REJECTED, WRITTEN, WRITE_FAILED, QUESTIONED,
          DELETED)

LEGAL_TRANSITIONS = {
    PROPOSED: (APPROVED, REJECTED, QUESTIONED),
    QUESTIONED: (APPROVED, REJECTED),
    APPROVED: (WRITTEN, WRITE_FAILED, DELETED),
    WRITE_FAILED: (APPROVED,),
    REJECTED: (),
    WRITTEN: (),
    DELETED: (),
}

STATUS_NOTE = {
    PROPOSED: "Pending approval: nothing has been written to any calendar.",
    APPROVED: "Approved: writing to the local demo calendar.",
    REJECTED: "Rejected: nothing was written.",
    WRITTEN: "Written to the local demo calendar (not a real Google Calendar).",
    WRITE_FAILED: "Write failed: no calendar entry was produced; approval can be retried.",
    QUESTIONED: "Questioned: still pending approval; nothing was written.",
    DELETED: "Deleted this entry from the local demo calendar (approved and audited).",
}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _history_item(from_state: Optional[str], to_state: str, actor: str,
                  note: str = "", **extra: Any) -> Dict[str, Any]:
    item = {
        "ts": _now_iso(),
        "from": from_state,
        "to": to_state,
        "actor": actor or "reviewer",
    }
    if note:
        item["note"] = note
    item.update(extra)
    return item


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


def _write_jsonl_atomic(path: str, rows: List[Dict[str, Any]]) -> None:
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def event_from_proposal(proposal: Dict[str, Any]) -> Dict[str, Any]:
    """The event body: only fields the proposal already has."""
    when = proposal.get("when") if isinstance(proposal.get("when"), dict) else {}
    return {
        "title": str(proposal.get("title", "")),
        "when": when,
        "location": proposal.get("location"),
        "source_email_id": str(proposal.get("source_email_id", "")),
    }


class ApprovalMachine(object):
    """Proposal store + state machine + audit."""

    def __init__(self, store: CalendarStore, path: Optional[str] = None) -> None:
        self.store = store
        self.path = os.path.abspath(
            path or os.path.join(store.base_dir, "proposals.jsonl")
        )
        self.audit_path = os.path.join(store.base_dir, "approval_audit.jsonl")
        self._lock = dir_lock(store.base_dir)

    # -- storage ------------------------------------------------------------
    def _load(self) -> List[Dict[str, Any]]:
        return _read_jsonl(self.path)

    def _save(self, rows: List[Dict[str, Any]]) -> None:
        _write_jsonl_atomic(self.path, rows)

    def _save_safe(self, rows: List[Dict[str, Any]]) -> bool:
        """Persist, or report the storage failure without raising (D-17)."""
        try:
            self._save(rows)
            return True
        except OSError:
            return False

    def _storage_unavailable(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "error": "calendar_unavailable",
            "message": errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
        }

    def _next_id(self, rows: List[Dict[str, Any]]) -> str:
        day = datetime.now().strftime("%Y%m%d")
        prefix = "p-%s-" % day
        highest = 0
        for row in rows:
            raw = str(row.get("id", ""))
            if raw.startswith(prefix):
                try:
                    highest = max(highest, int(raw[len(prefix):]))
                except ValueError:
                    continue
        return "%s%04d" % (prefix, highest + 1)

    def _record_attempt(self, proposal_id: str, action: str,
                        from_state: str, result: str, actor: str) -> None:
        row = {
            "ts": _now_iso(),
            "proposal_id": proposal_id,
            "action": action,
            "from": from_state,
            "result": result,
            "actor": actor or "reviewer",
        }
        try:
            with open(self.audit_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                handle.flush()
        except OSError:
            pass

    def _invalid(self, proposal: Dict[str, Any], action: str, actor: str,
                 target: str) -> Dict[str, Any]:
        state = str(proposal.get("status", "unknown"))
        self._record_attempt(str(proposal.get("id", "")), action, state,
                             "invalid transition to %s" % target, actor)
        return {
            "ok": False,
            "error": "invalid transition",
            "from": state,
            "to": target,
            "proposal": proposal,
            "message": "This proposal is currently \"%s\"; it cannot be %s; nothing was written."
                       % (state, "approved" if action == "approve" else "rejected"),
        }

    # -- queries ------------------------------------------------------------
    def get(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        for proposal in self._load():
            if str(proposal.get("id")) == str(proposal_id):
                return proposal
        return None

    def list(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self._load()
        if status:
            rows = [row for row in rows if str(row.get("status")) == status]
        rows = list(reversed(rows))
        return rows

    # -- transitions --------------------------------------------------------
    def propose(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            rows = self._load()
            record = dict(proposal or {})
            if not record.get("id"):
                record["id"] = self._next_id(rows)
            record.setdefault("title", "")
            record.setdefault("when", {})
            record.setdefault("fields", [])
            record.setdefault("source_email_id", "")
            record.setdefault("source_subject", "")
            record.setdefault("source_from", "")
            record.setdefault("source_date", "")
            record.setdefault("action", "create")
            record["status"] = PROPOSED
            record["created_at"] = _now_iso()
            record["history"] = [_history_item(None, PROPOSED, "system")]
            if str(record["action"]) == "delete":
                snapshot = record.get("event_snapshot")
                if not isinstance(snapshot, dict):
                    snapshot = {}
                # request_delete copies the target event's stored hash; the
                # hash is what binds the approval to that exact body.  A
                # caller that supplies none gets one computed from the
                # snapshot, which the store will only accept if it matches
                # the event actually present.
                if not str(record.get("payload_sha256", "")).strip():
                    record["payload_sha256"] = self.store.payload_digest(snapshot)
            else:
                snapshot = event_from_proposal(record)
                record["payload_sha256"] = self.store.payload_digest(snapshot)
            signed = self.store.sign_record(record)
            rows.append(signed)
            if not self._save_safe(rows):
                return self._storage_unavailable()
            return {"ok": True, "proposal": signed,
                    "message": STATUS_NOTE[PROPOSED]}

    def request_delete(self, event_id: str, reason: str = "",
                       actor: str = "reviewer") -> Dict[str, Any]:
        """Create a delete proposal for one existing event.

        The proposal records the event id and a hash of the event body at
        request time.  Approving it runs the same state machine as a
        create; the store refuses if the event has changed since.
        """
        event = self.store.get_event(event_id)
        if event is None:
            return {"ok": False, "error": "not found",
                    "message": "This event was not found."}
        snapshot = {
            "title": event.get("title", ""),
            "when": {"date": str(event.get("start", "")).split("T")[0],
                     "time": "", "confidence": str(event.get(
                         "when_certainty", "certain"))},
            "location": event.get("location", ""),
            "source_email_id": event.get("source_email_id", ""),
        }
        proposal = {
            "action": "delete",
            "target_event_id": str(event.get("id", "")),
            "payload_sha256": str(event.get("payload_sha256", "")),
            "event_snapshot": snapshot,
            "title": "Delete event: %s" % str(event.get("title", "")),
            "when": snapshot["when"],
            "location": snapshot["location"],
            "source_email_id": snapshot["source_email_id"],
            "delete_reason": str(reason or ""),
        }
        return self.propose(proposal)

    def approve(self, proposal_id: str, actor: str = "reviewer") -> Dict[str, Any]:
        with self._lock:
            rows = self._load()
            index = None
            for position, row in enumerate(rows):
                if str(row.get("id")) == str(proposal_id):
                    index = position
                    break
            if index is None:
                return {"ok": False, "error": "not found",
                        "message": "This proposal was not found."}
            proposal = rows[index]
            state = str(proposal.get("status", ""))

            if state == WRITTEN:
                event = self.store.event_by_approval(str(proposal.get("id")))
                self._record_attempt(proposal_id, "approve", state,
                                     "idempotent", actor)
                return {
                    "ok": True,
                    "idempotent": True,
                    "proposal": proposal,
                    "event": event,
                    "message": "This proposal has already been written; no duplicate write was made.",
                }
            if state == DELETED:
                self._record_attempt(proposal_id, "approve", state,
                                     "idempotent", actor)
                return {"ok": True, "idempotent": True,
                        "proposal": proposal,
                        "message": "This proposal has already been deleted; no duplicate delete was made."}
            if state not in (PROPOSED, QUESTIONED, APPROVED, WRITE_FAILED):
                return self._invalid(proposal, "approve", actor, APPROVED)
            if state != APPROVED:
                history = proposal.setdefault("history", [])
                history.append(_history_item(state, APPROVED, actor))
                proposal["status"] = APPROVED
                proposal["approved_at"] = _now_iso()
                # Re-sign after the mutation: the HMAC covers status and
                # history, so an unsigned edit would be refused by the
                # store as a forged line.
                rows[index] = self.store.sign_record(proposal)
                # Persist approval BEFORE the store call: the store reads
                # this file and must see the approved transition.
                if not self._save_safe(rows):
                    return self._storage_unavailable()

            is_delete = str(proposal.get("action", "create")) == "delete"
            if is_delete:
                event_result = self.store.delete_event(
                    str(proposal.get("target_event_id", "")),
                    approval_ref=str(proposal.get("id")),
                    expected_sha256=str(proposal.get("payload_sha256", "")),
                )
            else:
                event_result = self.store.create_event(
                    event_from_proposal(proposal),
                    approval_ref=str(proposal.get("id")),
                )
            rows = self._load()
            for position, row in enumerate(rows):
                if str(row.get("id")) == str(proposal_id):
                    index = position
                    proposal = row
                    break
            history = proposal.setdefault("history", [])
            if event_result.get("ok"):
                if is_delete:
                    history.append(_history_item(
                        APPROVED, DELETED, actor,
                        event_id=str(proposal.get("target_event_id", "")),
                    ))
                    proposal["status"] = DELETED
                    proposal["deleted_at"] = _now_iso()
                    rows[index] = self.store.sign_record(proposal)
                    if not self._save_safe(rows):
                        return self._storage_unavailable()
                    self._record_attempt(proposal_id, "approve", APPROVED,
                                         "deleted", actor)
                    return {
                        "ok": True,
                        "idempotent": False,
                        "proposal": proposal,
                        "event": event_result.get("event") or {},
                        "message": event_result.get("message")
                                   or STATUS_NOTE[DELETED],
                    }
                event = event_result.get("event") or {}
                history.append(_history_item(
                    APPROVED, WRITTEN, actor,
                    event_id=str(event.get("id", "")),
                ))
                proposal["status"] = WRITTEN
                proposal["event_id"] = str(event.get("id", ""))
                proposal["written_at"] = _now_iso()
                rows[index] = self.store.sign_record(proposal)
                if not self._save_safe(rows):
                    return self._storage_unavailable()
                self._record_attempt(proposal_id, "approve", APPROVED,
                                     "written", actor)
                return {
                    "ok": True,
                    "idempotent": bool(event_result.get("idempotent")),
                    "proposal": proposal,
                    "event": event,
                    "message": event_result.get("message") or calendar_store.WRITE_RECEIPT,
                }
            history.append(_history_item(
                APPROVED, WRITE_FAILED, actor,
                note=str(event_result.get("error", "")),
            ))
            proposal["status"] = WRITE_FAILED
            proposal["write_error"] = str(event_result.get("error", ""))
            rows[index] = self.store.sign_record(proposal)
            if not self._save_safe(rows):
                return self._storage_unavailable()
            self._record_attempt(proposal_id, "approve", APPROVED,
                                 "write_failed", actor)
            return {
                "ok": False,
                "error": "write failed",
                "proposal": proposal,
                "message": event_result.get("message")
                           or errors.render(errors.KIND_CALENDAR_UNAVAILABLE),
            }

    def reject(self, proposal_id: str, reason: str = "",
               actor: str = "reviewer") -> Dict[str, Any]:
        with self._lock:
            rows = self._load()
            for index, proposal in enumerate(rows):
                if str(proposal.get("id")) != str(proposal_id):
                    continue
                state = str(proposal.get("status", ""))
                if state not in (PROPOSED, QUESTIONED):
                    return self._invalid(proposal, "reject", actor, REJECTED)
                proposal.setdefault("history", []).append(
                    _history_item(state, REJECTED, actor, note=reason or "")
                )
                proposal["status"] = REJECTED
                proposal["rejected_at"] = _now_iso()
                if reason:
                    proposal["reject_reason"] = reason
                rows[index] = self.store.sign_record(proposal)
                if not self._save_safe(rows):
                    return self._storage_unavailable()
                self._record_attempt(proposal_id, "reject", state,
                                     "rejected", actor)
                return {"ok": True, "proposal": proposal,
                        "message": STATUS_NOTE[REJECTED]}
        return {"ok": False, "error": "not found",
                "message": "This proposal was not found."}

    def ask(self, proposal_id: str, question: str,
            actor: str = "reviewer") -> Dict[str, Any]:
        question = str(question or "").strip()
        if not question:
            return {"ok": False, "error": "empty question",
                    "message": "Please write a short follow-up question."}
        with self._lock:
            rows = self._load()
            for index, proposal in enumerate(rows):
                if str(proposal.get("id")) != str(proposal_id):
                    continue
                state = str(proposal.get("status", ""))
                if state not in (PROPOSED, QUESTIONED):
                    self._record_attempt(proposal_id, "ask", state,
                                         "invalid transition", actor)
                    return {
                        "ok": False, "error": "invalid transition",
                        "proposal": proposal,
                        "message": "This proposal is currently \"%s\"; it cannot be questioned again; nothing was written."
                                   % state,
                    }
                proposal.setdefault("questions", []).append({
                    "ts": _now_iso(),
                    "question": question,
                    "actor": actor or "reviewer",
                })
                proposal.setdefault("history", []).append(
                    _history_item(state, QUESTIONED, actor, note=question)
                )
                proposal["status"] = QUESTIONED
                rows[index] = self.store.sign_record(proposal)
                if not self._save_safe(rows):
                    return self._storage_unavailable()
                self._record_attempt(proposal_id, "ask", state, "questioned", actor)
                return {
                    "ok": True,
                    "proposal": proposal,
                    "message": "Your follow-up was recorded; the proposal is still pending approval and nothing was written.",
                }
        return {"ok": False, "error": "not found",
                "message": "This proposal was not found."}

    # -- audit --------------------------------------------------------------
    def audit(self) -> Dict[str, Any]:
        proposals = self._load()
        writes = self.store.write_log()
        events = self.store.list_events()
        states = {state: 0 for state in STATES}
        approved_ids = set()
        verified_proposals = 0
        for proposal in proposals:
            if not self.store.verify_record(proposal):
                # A line that was appended by hand is not a proposal.
                continue
            verified_proposals += 1
            state = str(proposal.get("status", ""))
            if state in states:
                states[state] += 1
            history = proposal.get("history", []) or []
            if any(isinstance(item, dict) and str(item.get("to")) == APPROVED
                   for item in history):
                approved_ids.add(str(proposal.get("id", "")))

        unapproved_writes = 0
        unapproved_ids: List[str] = []
        for write in writes:
            ref = str(write.get("approval_ref", ""))
            if ref not in approved_ids:
                unapproved_writes += 1
                if len(unapproved_ids) < 20:
                    unapproved_ids.append(str(write.get("event_id", "")))
        unlogged_events = 0
        deletions = 0
        for write in writes:
            if str(write.get("status", "")) == "deleted":
                deletions += 1
        for event in events:
            ref = str(event.get("approved_ref", ""))
            if ref not in approved_ids:
                # An event that no approved proposal owns is also counted as
                # an unapproved write: it is exactly the failure AC-17 names.
                unapproved_writes += 1
                if len(unapproved_ids) < 20:
                    unapproved_ids.append(str(event.get("id", "")))
            write_refs = {str(item.get("event_id", "")) for item in writes}
            if str(event.get("id", "")) not in write_refs:
                unlogged_events += 1
        invalid_transitions = 0
        for row in _read_jsonl(self.audit_path):
            if "invalid transition" in str(row.get("result", "")):
                invalid_transitions += 1
        return {
            "writes": len(writes),
            "deletions": deletions,
            "unapproved_writes": unapproved_writes,
            "unapproved_event_ids": unapproved_ids,
            "unlogged_events": unlogged_events,
            "states": states,
            "proposals": verified_proposals,
            "events": len(events),
            "invalid_transitions": invalid_transitions,
            "all_writes_have_approved_ref": unapproved_writes == 0,
            "all_events_logged": unlogged_events == 0,
            "backend_note": calendar_store.BACKEND_NOTE,
        }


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

    root = tempfile.mkdtemp(prefix="aisc_calendar_approval_",
                            dir=os.path.join(os.path.dirname(os.path.dirname(
                                os.path.abspath(__file__))), "tmp"))
    try:
        store = CalendarStore(root)
        machine = ApprovalMachine(store)

        def candidate(title: str, date_value: str, certainty: str = "certain",
                      time_value: str = "23:59") -> Dict[str, Any]:
            return {
                "title": title,
                "when": {"date": date_value, "time": time_value,
                         "confidence": certainty},
                "deadline": {"value": date_value, "confidence": certainty,
                             "source_span": "the closing sentence"},
                "location": {"value": "Online", "source_span": "the portal"},
                "fields": [
                    {"name": "title", "value": title,
                     "source_span": "subject", "certainty": "certain"},
                    {"name": "when", "value": date_value,
                     "source_span": "the closing sentence",
                     "certainty": certainty},
                ],
                "source_email_id": "m11-00001",
                "source_subject": title,
                "source_from": "Registry <registry@example.edu>",
                "source_date": "2026-11-28T05:52:40",
                "source_email": {"id": "m11-00001", "subject": title,
                                 "body_md": "The window closes on 5 December 2026."},
            }

        result = machine.propose(candidate("Course registration", "2026-12-05"))
        proposal = result.get("proposal", {})
        pid = proposal.get("id", "")
        check("propose creates a proposed record",
              bool(pid) and proposal.get("status") == PROPOSED, str(pid))
        check("propose records the first history entry",
              proposal.get("history", [{}])[0].get("to") == PROPOSED)
        check("nothing is written at propose time",
              store.list_events() == [] and store.write_log() == [])

        approved = machine.approve(pid)
        check("approve writes the event", approved.get("ok") is True,
              str(approved))
        check("the proposal is written",
              machine.get(pid).get("status") == WRITTEN)
        check("the event exists", len(store.list_events()) == 1)
        check("one write log line", len(store.write_log()) == 1)
        audit = machine.audit()
        check("audit counts one write", audit.get("writes") == 1, str(audit))
        check("audit says 0 unapproved writes",
              audit.get("unapproved_writes") == 0, str(audit))

        repeated = machine.approve(pid)
        check("repeated approve is idempotent",
              repeated.get("ok") is True and repeated.get("idempotent") is True)
        check("repeated approve does not add an event",
              len(store.list_events()) == 1)
        check("repeated approve does not add a log line",
              len(store.write_log()) == 1)

        second = machine.propose(candidate("Hostel allocation", "2026-12-03"))
        second_id = second.get("proposal", {}).get("id", "")
        rejected = machine.reject(second_id, reason="not mine")
        check("reject works", rejected.get("ok") is True)
        refused = machine.approve(second_id)
        check("approve after reject is refused",
              refused.get("ok") is False
              and refused.get("error") == "invalid transition", str(refused))
        check("the rejected proposal still has no event",
              len(store.list_events()) == 1)
        check("the rejected proposal is still rejected",
              machine.get(second_id).get("status") == REJECTED)

        direct = store.create_event(
            {"title": "Sneaky event", "when": {"date": "2026-12-09"}},
            approval_ref="",
        )
        check("direct store write without a ref is refused",
              direct.get("ok") is False)
        third = machine.propose(candidate("Tentative visit", "2026-12-15",
                                          certainty="tentative", time_value=""))
        third_id = third.get("proposal", {}).get("id", "")
        direct2 = store.create_event(
            {"title": "Not approved yet", "when": {"date": "2026-12-15"}},
            approval_ref=third_id,
        )
        check("direct store write on a merely proposed record is refused",
              direct2.get("ok") is False)
        check("the direct attempts added no event", len(store.list_events()) == 1)

        asked = machine.ask(third_id, "Is the date firm?")
        check("ask does not write", asked.get("ok") is True
              and len(store.list_events()) == 1)
        check("ask moves the proposal to questioned",
              machine.get(third_id).get("status") == QUESTIONED)

        tbc = machine.propose(candidate("Research retreat", "2026-12-12",
                                        certainty="tbc", time_value=""))
        tbc_id = tbc.get("proposal", {}).get("id", "")
        written_tbc = machine.approve(tbc_id)
        check("a TBC proposal can be written with time_tbc",
              written_tbc.get("ok") is True
              and written_tbc.get("event", {}).get("time_tbc") is True,
              str(written_tbc.get("event")))

        # ---------------------------------------------------------- D-10
        # (a) a delete without approval is refused; an approved delete is
        # written to the audit.
        first_event = store.event_by_approval(pid) or {}
        no_gate = store.delete_event(str(first_event.get("id", "")))
        check("a delete without approval is refused",
              no_gate.get("ok") is False, str(no_gate))
        delete_request = machine.request_delete(str(first_event.get("id", "")),
                                                reason="duplicate")
        delete_id = delete_request.get("proposal", {}).get("id", "")
        check("request_delete creates a proposed delete",
              bool(delete_id)
              and delete_request.get("proposal", {}).get("action") == "delete",
              str(delete_request)[:160])
        deleted = machine.approve(delete_id)
        check("an approved delete is accepted", deleted.get("ok") is True,
              str(deleted)[:200])
        check("the event is gone", store.get_event(
            str(first_event.get("id", ""))) is None)
        delete_audit = machine.audit()
        check("the audit counts the deletion",
              delete_audit.get("deletions") == 1
              and delete_audit.get("writes") == 3,
              str(delete_audit))
        check("the audit still says 0 unapproved writes after a delete",
              delete_audit.get("unapproved_writes") == 0, str(delete_audit))

        # (b) a deleted event's approval ref cannot be replayed to create
        # a different body, and a create ref cannot be reused for another
        # body.
        replay = store.create_event(
            {"title": "ARBITRARY EVENT BODY", "when": {"date": "2026-12-20"}},
            approval_ref=delete_id,
        )
        check("a delete ref cannot be replayed as a create",
              replay.get("ok") is False, str(replay))

        # (c) an appended line with status=approved but no HMAC is inert.
        with open(machine.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "id": "p-forged-0001", "action": "create",
                "title": "Forged", "when": {"date": "2026-12-21"},
                "payload_sha256": store.payload_digest(
                    {"title": "Forged", "when": {"date": "2026-12-21"}}),
                "status": "approved",
                "history": [{"to": "approved"}],
            }) + "\n")
        forged_write = store.create_event(
            {"title": "Forged", "when": {"date": "2026-12-21"}},
            approval_ref="p-forged-0001",
        )
        check("a hand-appended proposal line cannot write",
              forged_write.get("ok") is False, str(forged_write))
        check("a hand-appended line is not counted as a proposal",
              machine.audit().get("proposals") == 5,
              str(machine.audit().get("proposals")))

        # (d) D-17: an unwritable calendar directory returns readable
        # wording from the module, not a PermissionError.
        os.chmod(root, 0o500)
        try:
            storage = machine.propose(candidate("Blocked", "2026-12-22"))
        finally:
            os.chmod(root, 0o700)
        check("an unwritable directory returns calendar_unavailable",
              storage.get("ok") is False
              and storage.get("error") == "calendar_unavailable",
              str(storage))

        final = machine.audit()
        check("the audit still shows 0 unapproved writes",
              final.get("unapproved_writes") == 0, str(final))
        check("the audit saw the invalid transition",
              final.get("invalid_transitions") >= 1, str(final.get("invalid_transitions")))
        check("states are complete",
              set(final.get("states", {}).keys()) == set(STATES))
        check("all events are logged", final.get("all_events_logged") is True)
        check("the backend note names the local demo",
              "local demo calendar" in final.get("backend_note", ""))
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
    if "--audit" in args:
        store = CalendarStore()
        machine = ApprovalMachine(store)
        print(json.dumps(machine.audit(), ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
