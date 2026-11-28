"""Event-driven push scheduler: archive increment -> tier -> fold -> ledger.

Offline there is no mailbox push event, so the event source is the archive
itself: every tick checks the recent-archive files for bytes appended since
the last tick, and the moment a record becomes visible is the "it can be
searched now" timestamp.  The watcher mirrors the prefix-checksum increment
logic of ``kb/index.py`` (read the tail when the prefix is unchanged, start
over when the file was rewritten).  It deliberately does not modify the
knowledge base index -- that index is pinned by the Task2 regression.

The poll interval is 30 seconds.  The 5-minute urgent promise therefore has
a 10x margin even before any processing time: the worst case is one poll
interval plus a few milliseconds to write the ledger entry.

Folding
-------
Within one tick, mails from the same sender address fold into one
notification.  The entry keeps a ``groups`` list with the sender key, the
count and every folded mail id, so "which mails went into this alert" is
answerable from the ledger alone (AC-15).  Important mails fold again when
the daily digest is flushed; promotions fold into the weekly entry.  The
ledger is the only source of the page -- nothing here writes a pretty entry
that did not happen.

Delivery
--------
No notifier is configured in this build, so every entry is written with
``channel="ledger_only"`` and a note saying so.  A notifier seam exists; a
failing notifier also leaves the ledger entry in place, because the evidence
chain must not break when Telegram is down.
"""

import json
import os
import sys
import threading
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

if __name__ == "__main__" and __package__ is None:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import config, tiers  # noqa: E402
from runtime.push_ledger import PushLedger, now_iso, push_dir  # noqa: E402

DEFAULT_POLL_SECONDS = 30
PREFIX_CHECK_BYTES = 65536


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def archive_dir() -> str:
    value = config.get("AISC_PUSH_ARCHIVE_DIR")
    if value:
        return os.path.expanduser(str(value))
    return os.path.join(_project_root(), "state", "archive")


def _parse_iso(value: str, fallback: datetime) -> datetime:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return fallback


def _message_for(kind: str, tier: str, subjects: List[str],
                 source_ids: List[str], groups: List[Dict[str, Any]],
                 deadlines: List[str]) -> str:
    head = {"instant": "instant alert", "digest": "daily digest", "weekly": "weekly summary"}.get(kind, "push")
    lines = ["[%s / %s] %d mail(s)" % (head, tier, len(source_ids))]
    for name in subjects[:6]:
        lines.append("- " + name)
    if deadlines:
        lines.append("Deadline: " + ", ".join(sorted(set(deadlines))[:4]))
    if any(int(group.get("count", 0)) > 1 for group in groups):
        folded = ["%s x%d" % (group.get("key", ""), int(group.get("count", 0)))
                  for group in groups if int(group.get("count", 0)) > 1]
        lines.append("Same-sender fold: " + "; ".join(folded))
    lines.append("Source mail ids: " + ", ".join(source_ids))
    return "\n".join(lines)


class ArchiveWatcher(object):
    """Incremental JSONL watcher over a recent-archive directory."""

    def __init__(self, path: Optional[str] = None,
                 state_path: Optional[str] = None,
                 clock: Optional[Callable[[], datetime]] = None,
                 include_symlinks: bool = False) -> None:
        self.path = os.path.expanduser(path or archive_dir())
        self.state_path = os.path.abspath(
            state_path or os.path.join(push_dir(), "watcher.json")
        )
        self.clock = clock or datetime.now
        # The recent archive contains "baseline.jsonl" as a symlink to the
        # read-only 800-mail corpus.  Watching the symlink would relabel the
        # old corpus as new mail, so links are skipped by default; the
        # recent mails live in the regular emails.jsonl file.
        self.include_symlinks = include_symlinks

    def files(self) -> List[str]:
        found: List[str] = []
        if not os.path.isdir(self.path):
            return found
        for dirpath, dirnames, filenames in os.walk(self.path):
            dirnames[:] = sorted(d for d in dirnames
                                 if not d.startswith(".") and d != "_build")
            for name in sorted(filenames):
                if name.startswith(".") or not name.endswith(".jsonl"):
                    continue
                full = os.path.join(dirpath, name)
                if os.path.islink(full) and not self.include_symlinks:
                    continue
                found.append(full)
        return sorted(found)

    def _load_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"files": {}}

    def _save_state(self, state: Dict[str, Any]) -> None:
        directory = os.path.dirname(self.state_path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.state_path)

    @staticmethod
    def _prefix_sha(path: str, limit: int = PREFIX_CHECK_BYTES) -> str:
        import hashlib

        digest = hashlib.sha256()
        remaining = max(0, int(limit))
        try:
            with open(path, "rb") as handle:
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    digest.update(chunk)
                    remaining -= len(chunk)
        except OSError:
            return ""
        return digest.hexdigest()

    def scan(self) -> List[Dict[str, Any]]:
        """Records appended since the previous scan (first scan: all)."""
        state = self._load_state()
        file_state = state.get("files")
        if not isinstance(file_state, dict):
            file_state = {}
        arrived = now_iso(self.clock())
        records: List[Dict[str, Any]] = []
        changed = False
        for path in self.files():
            try:
                stat = os.stat(path)
            except OSError:
                continue
            info = file_state.get(path) if isinstance(file_state.get(path), dict) else {}
            first_seen = not info
            try:
                offset = int(info.get("offset", 0))
            except (TypeError, ValueError):
                offset = 0
            prefix = self._prefix_sha(
                path, min(offset, PREFIX_CHECK_BYTES) if offset else PREFIX_CHECK_BYTES
            )
            if offset < 0 or offset > stat.st_size or info.get("prefix_sha") != prefix:
                # The file shrank or its beginning changed: start over and
                # let the id-based dedupe drop anything already seen.
                offset = 0
            try:
                with open(path, "rb") as handle:
                    handle.seek(offset)
                    data = handle.read()
            except OSError:
                continue
            if data:
                pieces = data.split(b"\n")
                last = pieces[-1]
                complete = pieces[:-1]
                consumed = len(data) - len(last)
                for raw in complete:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or not record.get("id"):
                        continue
                    record = dict(record)
                    record["_source_file"] = path
                    record["_arrived_at"] = arrived
                    # D-04: `arrived` is when this process first observed
                    # the record, not when the mail reached the mailbox.
                    # On the first scan of a file every record is a
                    # cold-start backfill and is marked as such; a record
                    # appended before a later incremental scan is a live
                    # arrival and carries backfilled=False.
                    record["_backfilled"] = first_seen
                    records.append(record)
                new_offset = offset + consumed
            else:
                new_offset = offset
            new_info = {
                "offset": new_offset,
                "size": stat.st_size,
                "prefix_sha": self._prefix_sha(
                    path, min(new_offset, PREFIX_CHECK_BYTES)
                ),
            }
            if new_info != info:
                file_state[path] = new_info
                changed = True
        if changed:
            state["files"] = file_state
            self._save_state(state)
        return records

    def reset(self) -> None:
        try:
            os.remove(self.state_path)
        except OSError:
            pass


class PushScheduler(object):
    """Classify new mail, fold by sender, route by tier, write the ledger."""

    def __init__(self, ledger: PushLedger, watcher: ArchiveWatcher,
                 notifier: Optional[Callable[[str], Any]] = None,
                 clock: Optional[Callable[[], datetime]] = None,
                 deadline_days: Optional[int] = None,
                 max_instant_per_day: Optional[int] = None) -> None:
        self.ledger = ledger
        self.watcher = watcher
        self.notifier = notifier
        self.clock = clock or datetime.now
        self.deadline_days = deadline_days
        if max_instant_per_day is None:
            max_instant_per_day = config.get_int("AISC_PUSH_MAX_INSTANT_PER_DAY", 0)
        self.max_instant_per_day = max_instant_per_day
        self._pending: Dict[str, List[Dict[str, Any]]] = {
            "important": [],
            "promotions": [],
        }
        self._seen = set()
        for entry in ledger.entries(limit=None):
            for mail_id in entry.get("source_email_ids", []) or []:
                self._seen.add(str(mail_id))

    # -- helpers ------------------------------------------------------------
    def _now(self) -> datetime:
        return self.clock()

    def _today(self, moment: datetime) -> str:
        return moment.date().isoformat()

    @staticmethod
    def _group(metas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        grouped: Dict[str, Dict[str, Any]] = {}
        for meta in metas:
            record = meta["record"]
            key = tiers.sender_address(str(record.get("from", "")))
            if not key:
                key = tiers.sender_domain(str(record.get("from", ""))) or "unknown"
            group = grouped.get(key)
            if group is None:
                group = {
                    "key": key,
                    "from": str(record.get("from", "")),
                    "count": 0,
                    "email_ids": [],
                    "subjects": [],
                }
                grouped[key] = group
            group["count"] += 1
            group["email_ids"].append(str(record.get("id")))
            group["subjects"].append(str(record.get("subject", "")))
        return sorted(grouped.values(), key=lambda item: (-item["count"], item["key"]))

    @staticmethod
    def _coverage(metas: List[Dict[str, Any]]) -> Dict[str, Any]:
        dates = [str(meta["record"].get("date", "")) for meta in metas
                 if meta["record"].get("date")]
        if not dates:
            return {}
        return {"mail_date_min": min(dates), "mail_date_max": max(dates)}

    @staticmethod
    def _latency_ms(arrived_at: str, now: datetime) -> int:
        arrived = _parse_iso(arrived_at, now)
        return max(0, int((now - arrived).total_seconds() * 1000))

    def _deliver(self, text: str) -> Dict[str, Any]:
        """Try the notifier; never let its failure hide the ledger entry."""
        if self.notifier is None:
            return {"channel": "ledger_only",
                    "note": "No outbound channel configured; the ledger is the evidence chain and page C is reviewable entry by entry."}
        try:
            result = self.notifier(text)
            if result:
                return {"channel": "telegram", "note": ""}
            return {"channel": "ledger_only",
                    "note": "The outbound channel returned a failure; the ledger entry was still written, so the evidence chain on page C is intact."}
        except Exception as exc:  # noqa: BLE001 -- ledger first, delivery second
            return {"channel": "ledger_only",
                    "note": "The outbound channel raised %s; the ledger entry was still written." % type(exc).__name__}

    def _instant_today(self, day: str) -> int:
        count = 0
        for entry in self.ledger.entries(limit=None):
            if (str(entry.get("kind")) == "instant"
                    and str(entry.get("tier")) == "urgent"
                    and str(entry.get("generated_at", ""))[:10] == day):
                count += 1
        return count

    def _reasons(self, metas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        rows = []
        for meta in metas:
            result = meta["result"]
            rows.append({
                "email_id": str(meta["record"].get("id", "")),
                "tier": result.tier,
                "reasons": result.reasons,
                "confidence": result.confidence,
                "deadline": result.deadline.value if result.deadline else None,
            })
        return rows

    # -- main entry points --------------------------------------------------
    def on_new_mail(self, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Classify a batch; urgent goes out now, the rest waits for a digest."""
        if not records:
            return []
        now = self._now()
        generated_at = now_iso(now)
        deadline_days = self.deadline_days
        trusted = tiers.trusted_domains()
        urgent_metas: List[Dict[str, Any]] = []
        new_entries: List[Dict[str, Any]] = []
        classifications: List[Dict[str, Any]] = []
        for record in records:
            mail_id = str(record.get("id", ""))
            if not mail_id or mail_id in self._seen:
                continue
            result = tiers.classify(record, now=now, deadline_days=deadline_days,
                                    trusted=trusted)
            self._seen.add(mail_id)
            meta = {
                "record": record,
                "result": result,
                "arrived_at": str(record.get("_arrived_at") or generated_at),
                # D-04: True means the record was already in the file when
                # this watcher first looked, so arrived_at is an observation
                # time, not an arrival time.
                "backfilled": bool(record.get("_backfilled", True)),
            }
            classifications.append(meta)
            if result.tier == tiers.TIER_URGENT:
                urgent_metas.append(meta)
            elif result.tier == tiers.TIER_IMPORTANT:
                self._pending["important"].append(meta)
            else:
                self._pending["promotions"].append(meta)

        if not urgent_metas:
            return new_entries

        groups = self._group(urgent_metas)
        by_key: Dict[str, List[Dict[str, Any]]] = {}
        for meta in urgent_metas:
            key = tiers.sender_address(str(meta["record"].get("from", "")))
            by_key.setdefault(key, []).append(meta)
        cap = int(self.max_instant_per_day or 0)
        instant_today = self._instant_today(self._today(now))
        for group in groups:
            metas = by_key.get(group["key"], [])
            if cap > 0 and instant_today >= cap:
                # A cap is configured and reached: the urgent mail waits in
                # the important digest rather than disappearing.
                self._pending["important"].extend(metas)
                continue
            arrived_at = min((meta["arrived_at"] for meta in metas),
                             default=generated_at)
            latency = self._latency_ms(arrived_at, now)
            backfilled = any(bool(meta.get("backfilled", True)) for meta in metas)
            subjects = [str(meta["record"].get("subject", "")) for meta in metas]
            source_ids = [str(meta["record"].get("id", "")) for meta in metas]
            deadlines = [meta["result"].deadline.value for meta in metas
                         if meta["result"].deadline]
            # D-03: the fold line describes *this* notification's group,
            # never the other groups in the same tick.
            delivery = self._deliver(_message_for(
                "instant", "urgent", subjects, source_ids, [group], deadlines))
            entry = {
                "kind": "instant",
                "tier": "urgent",
                "source_email_ids": source_ids,
                "subjects": subjects,
                "groups": [group],
                "senders": [group],
                "generated_at": generated_at,
                "arrived_at": arrived_at,
                "observed_at": arrived_at,
                "latency_ms": latency,
                "latency_basis": "first_observed_to_ledger",
                "backfilled": backfilled,
                "backfilled_mail_count": sum(
                    1 for meta in metas if meta.get("backfilled", True)),
                "channel": delivery["channel"],
                "note": ("urgent is pushed immediately; same-sender mail is folded within one tick."
                         + (delivery["note"] or "")),
                "message": _message_for(
                    "instant", "urgent", subjects, source_ids, [group], deadlines),
                "coverage": self._coverage(metas),
                "reasons": self._reasons(metas),
                "original_tier": "urgent",
                "corrections": [],
            }
            stored = self.ledger.append(entry)
            new_entries.append(stored)
            instant_today += 1
        return new_entries

    def flush_digest(self, tier: str, force: bool = False) -> Optional[Dict[str, Any]]:
        """Send the pending digest for a tier; at most once per tier per day."""
        if tier not in self._pending:
            return None
        now = self._now()
        day = self._today(now)
        if self.ledger.digest_count(tier, day) >= 1:
            return {"skipped": True, "reason": "digest already sent today",
                    "tier": tier, "day": day}
        if not force:
            digest_hour = config.get_int("AISC_PUSH_DIGEST_HOUR", 9)
            weekly_dow = config.get_int("AISC_PUSH_WEEKLY_DOW", 1)
            weekly_hour = config.get_int("AISC_PUSH_WEEKLY_HOUR", 9)
            if tier == "important" and now.hour < digest_hour:
                return {"skipped": True, "reason": "before digest hour",
                        "tier": tier, "day": day}
            if tier == "promotions" and (
                    now.weekday() != weekly_dow or now.hour < weekly_hour):
                return {"skipped": True, "reason": "before weekly window",
                        "tier": tier, "day": day}
        metas = self._pending[tier]
        if not metas:
            return None
        kind = "weekly" if tier == "promotions" else "digest"
        groups = self._group(metas)
        source_ids = [str(meta["record"].get("id", "")) for meta in metas]
        subjects = [str(meta["record"].get("subject", "")) for meta in metas]
        deadlines = [meta["result"].deadline.value for meta in metas
                     if meta["result"].deadline]
        arrived_at = min(meta["arrived_at"] for meta in metas)
        latency = max(self._latency_ms(meta["arrived_at"], now) for meta in metas)
        backfilled = any(bool(meta.get("backfilled", True)) for meta in metas)
        delivery = self._deliver(_message_for(
            kind, tier, subjects, source_ids, groups, deadlines))
        entry = {
            "kind": kind,
            "tier": tier,
            "source_email_ids": source_ids,
            "subjects": subjects,
            "groups": groups,
            "senders": groups,
            "generated_at": now_iso(now),
            "arrived_at": arrived_at,
            "observed_at": arrived_at,
            "latency_ms": latency,
            "latency_basis": "first_observed_to_ledger",
            "backfilled": backfilled,
            "backfilled_mail_count": sum(
                1 for meta in metas if meta.get("backfilled", True)),
            "channel": delivery["channel"],
            "note": ("%s summary: same-sender folding. %s" % (
                "weekly" if kind == "weekly" else "daily", delivery["note"] or "")).strip(),
            "message": _message_for(kind, tier, subjects, source_ids,
                                    groups, deadlines),
            "coverage": self._coverage(metas),
            "reasons": self._reasons(metas),
            "original_tier": tier,
            "corrections": [],
        }
        stored = self.ledger.append(entry)
        self._pending[tier] = []
        return stored

    def tick(self) -> Dict[str, Any]:
        """One poll: scan the archive, classify new mail, flush what is due."""
        records = self.watcher.scan()
        entries = self.on_new_mail(records) if records else []
        now = self._now()
        flushed: List[Dict[str, Any]] = []
        digest_hour = config.get_int("AISC_PUSH_DIGEST_HOUR", 9)
        weekly_dow = config.get_int("AISC_PUSH_WEEKLY_DOW", 1)
        weekly_hour = config.get_int("AISC_PUSH_WEEKLY_HOUR", 9)
        if now.hour >= digest_hour:
            entry = self.flush_digest("important")
            if entry and not entry.get("skipped"):
                flushed.append(entry)
        if now.weekday() == weekly_dow and now.hour >= weekly_hour:
            entry = self.flush_digest("promotions")
            if entry and not entry.get("skipped"):
                flushed.append(entry)
        return {
            "new_mail": len(records),
            "entries": entries,
            "flushed": flushed,
            "pending": {key: len(value) for key, value in self._pending.items()},
            "at": now_iso(now),
        }

    def pending(self) -> Dict[str, int]:
        return {key: len(value) for key, value in self._pending.items()}


class PushService(threading.Thread):
    """Polling thread used by ``runtime/server.py`` when the flag is on."""

    def __init__(self, scheduler: PushScheduler, interval: int) -> None:
        threading.Thread.__init__(self, name="aisc-push-scheduler", daemon=True)
        self.scheduler = scheduler
        self.interval = max(1, int(interval))
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.scheduler.tick()
            except Exception:  # noqa: BLE001 -- one bad tick must not kill the service
                pass
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()


def start_push_service() -> Optional[PushService]:
    """Build and start the polling thread; None when disabled."""
    if not config.get_bool("AISC_PUSH_ENABLED", False):
        return None
    ledger = PushLedger()
    watcher = ArchiveWatcher()
    scheduler = PushScheduler(ledger, watcher)
    interval = config.get_int("AISC_PUSH_POLL_SECONDS", DEFAULT_POLL_SECONDS)
    service = PushService(scheduler, interval)
    service.start()
    return service


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_entries(entries: List[Dict[str, Any]]) -> None:
    for entry in entries:
        groups = entry.get("groups") or []
        folds = ", ".join("%s x%d" % (group.get("key"), group.get("count"))
                          for group in groups if int(group.get("count", 0)) > 1)
        print("  %-12s %-8s %-10s ids=%d latency=%sms%s" % (
            entry.get("id", ""), entry.get("kind", ""), entry.get("tier", ""),
            len(entry.get("source_email_ids", []) or []),
            entry.get("latency_ms", 0),
            (" folded=[" + folds + "]") if folds else ""))


def _run_archive(args: List[str]) -> int:
    import shutil

    path = archive_dir()
    push_directory = push_dir()
    reset = "--reset" in args
    if "--archive" in args:
        index = args.index("--archive")
        if index + 1 < len(args):
            path = args[index + 1]
    if "--push-dir" in args:
        index = args.index("--push-dir")
        if index + 1 < len(args):
            push_directory = args[index + 1]
    if reset:
        ledger_file = os.path.join(push_directory, "ledger.jsonl")
        watcher_file = os.path.join(push_directory, "watcher.json")
        for target in (ledger_file, watcher_file):
            try:
                os.remove(target)
            except OSError:
                pass
    ledger = PushLedger(os.path.join(push_directory, "ledger.jsonl"))
    watcher = ArchiveWatcher(
        path=path,
        state_path=os.path.join(push_directory, "watcher.json"),
    )
    scheduler = PushScheduler(ledger, watcher)
    now = datetime.now()
    records = watcher.scan()
    entries = scheduler.on_new_mail(records)
    digest = scheduler.flush_digest("important", force=True)
    weekly = scheduler.flush_digest("promotions", force=True)
    flushed = [entry for entry in (digest, weekly) if entry and not entry.get("skipped")]
    summary = ledger.summary()
    print(json.dumps({
        "archive": path,
        "push_dir": push_directory,
        "run_at": now_iso(now),
        "scanned_new_records": len(records),
        "instant_entries": len(entries),
        "digest_entries": len(flushed),
        "pending": scheduler.pending(),
        "ledger": summary,
    }, ensure_ascii=False, indent=2))
    print("entries written this run:")
    _print_entries(entries + flushed)
    if not entries and not flushed:
        print("  (no new mail; the watcher state already covers the archive)")
    return 0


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

    root = tempfile.mkdtemp(prefix="aisc_push_selftest_",
                            dir=os.path.join(_project_root(), "tmp"))
    old_env = {key: os.environ.get(key)
               for key in ("AISC_TRUSTED_DOMAINS", "AISC_PUSH_ARCHIVE_DIR")}
    os.environ["AISC_TRUSTED_DOMAINS"] = "example.edu"
    archive = os.path.join(root, "archive")
    os.makedirs(archive)
    os.environ["AISC_PUSH_ARCHIVE_DIR"] = archive

    class Clock(object):
        def __init__(self) -> None:
            self.now = datetime(2026, 11, 28, 10, 0, 0)

    clock = Clock()

    def write_records(path: str, records: List[Dict[str, Any]],
                      append: bool = False) -> None:
        mode = "a" if append else "w"
        with open(path, mode, encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def mail(mail_id: str, subject: str, body: str, category: str,
             sender: str, date: str = "2026-11-28T09:00:00") -> Dict[str, Any]:
        return {
            "id": mail_id, "date": date, "subject": subject, "from": sender,
            "to": "student@example.edu", "cc": "", "category": category,
            "category_zh": "", "source": "gmail", "has_attachment": False,
            "body_md": body, "attachments": [],
        }

    try:
        emails = os.path.join(archive, "emails.jsonl")
        write_records(emails, [
            mail("m-t1", "Course registration closes 1 December 2026",
                 "The window closes on 1 December 2026.", "academic",
                 "Bulk Office <bulk@example.edu>"),
            mail("m-t2", "Scholarship form due 2 December 2026",
                 "Submit the form before 2 December 2026.", "scholarship",
                 "Bulk Office <bulk@example.edu>"),
            mail("m-t3", "Visa appointment by 3 December 2026",
                 "Book the appointment before 3 December 2026.", "immigration",
                 "Bulk Office <bulk@example.edu>"),
            mail("m-t4", "Graduate coffee morning",
                 "The coffee morning is this Friday. No registration is needed.",
                 "social", "Graduate School <grad@example.edu>"),
            mail("m-t5", "Mid-season sale -- 60% off",
                 "The sale is on. Unsubscribe here.", "marketing",
                 "ShopSphere <hello@example-shop.com>"),
        ])
        # A symlink to old mail must be ignored: it is the 800-mail baseline.
        try:
            os.symlink(emails, os.path.join(archive, "baseline.jsonl"))
        except OSError:
            pass

        ledger = PushLedger(os.path.join(root, "push", "ledger.jsonl"))
        watcher = ArchiveWatcher(
            path=archive, state_path=os.path.join(root, "push", "watcher.json"),
            clock=lambda: clock.now,
        )
        scheduler = PushScheduler(ledger, watcher, clock=lambda: clock.now)
        records = watcher.scan()
        check("the watcher skips the baseline symlink",
              len(records) == 5 and {r["id"] for r in records}
              == {"m-t1", "m-t2", "m-t3", "m-t4", "m-t5"},
              str([r["id"] for r in records]))
        entries = scheduler.on_new_mail(records)
        check("the 3 same-sender urgent mails collapse into 1 notification",
              len(entries) == 1, "entries=%d" % len(entries))
        check("the folded group says count 3",
              len(entries) == 1 and entries[0]["groups"][0]["count"] == 3,
              str(entries[0].get("groups") if entries else None))
        check("all 3 source ids are on the one entry",
              len(entries) == 1 and len(entries[0]["source_email_ids"]) == 3,
              str(entries[0].get("source_email_ids") if entries else None))
        check("the urgent entry is kind=instant",
              entries and entries[0]["kind"] == "instant")
        check("the urgent entry is marked as a cold-start backfill",
              bool(entries) and entries[0].get("backfilled") is True
              and entries[0].get("latency_basis") == "first_observed_to_ledger",
              str(entries[0].get("backfilled") if entries else None))
        check("important waits for the digest",
              scheduler.pending()["important"] == 1,
              str(scheduler.pending()))
        check("promotions wait for the weekly summary",
              scheduler.pending()["promotions"] == 1,
              str(scheduler.pending()))

        digest = scheduler.flush_digest("important", force=True)
        check("the important digest is written",
              bool(digest) and digest.get("kind") == "digest",
              str(digest and digest.get("kind")))
        weekly = scheduler.flush_digest("promotions", force=True)
        check("promotions become a weekly entry",
              bool(weekly) and weekly.get("kind") == "weekly",
              str(weekly and weekly.get("kind")))
        all_entries = ledger.entries(limit=None)
        check("promotions never produce an instant entry",
              all(not (entry["tier"] == "promotions" and entry["kind"] == "instant")
                  for entry in all_entries))
        check("the daily digest exists once",
              ledger.digest_count("important", "2026-11-28") == 1)
        again = scheduler.flush_digest("important", force=True)
        check("a second flush on the same day is refused",
              bool(again) and again.get("skipped") is True,
              str(again))
        check("the refused flush wrote nothing",
              len(ledger.entries(limit=None)) == 3,
              str(len(ledger.entries(limit=None))))

        check("a second scan finds no new mail", watcher.scan() == [])
        check("a duplicate batch is deduped",
              scheduler.on_new_mail(records) == [])

        clock.now = datetime(2026, 11, 28, 10, 0, 20)
        write_records(emails, [
            mail("m-t6", "Exam timetable changed -- confirm by 4 December 2026",
                 "Confirm before 4 December 2026.", "academic",
                 "Exams Office <exams@example.edu>",
                 date="2026-11-28T10:00:10"),
        ], append=True)
        new_records = watcher.scan()
        check("an appended line is the next event", len(new_records) == 1,
              str([r["id"] for r in new_records]))
        # The watcher stamps arrival at scan time; the push happens a little
        # later (delivery/processing).  20 seconds is the measured latency.
        clock.now = datetime(2026, 11, 28, 10, 0, 40)
        new_entries = scheduler.on_new_mail(new_records)
        check("the new urgent mail is pushed",
              len(new_entries) == 1 and new_entries[0]["tier"] == "urgent")
        check("its latency is measured (20s)",
              new_entries and new_entries[0]["latency_ms"] == 20000,
              str(new_entries[0].get("latency_ms") if new_entries else None))
        check("its latency is under 5 minutes",
              new_entries and new_entries[0]["latency_ms"] <= 300000)
        check("the live-arrival entry is not marked as a backfill",
              bool(new_entries)
              and new_entries[0].get("backfilled") is False,
              str(new_entries[0].get("backfilled") if new_entries else None))

        # D-03: two sender groups in one tick.  Each notification's fold
        # line must describe only its own group.
        write_records(os.path.join(archive, "more.jsonl"), [
            mail("m-u1", "Fee payment closes 4 December 2026",
                 "Pay before 4 December 2026.", "finance",
                 "Bursar <bursar@example.edu>"),
            mail("m-u2", "Fee reminder again",
                 "Pay before 4 December 2026.", "finance",
                 "Bursar <bursar@example.edu>"),
            mail("m-u3", "Lab safety training on 3 December 2026",
                 "Complete the training before 3 December 2026.", "security",
                 "Safety Office <safety@example.edu>"),
        ])
        more = scheduler.on_new_mail(watcher.scan())
        check("two sender groups produce two notifications", len(more) == 2,
              "entries=%d" % len(more))
        by_sender = {entry["groups"][0]["key"]: entry for entry in more}
        bursar_entry = by_sender.get("bursar@example.edu", {})
        safety_entry = by_sender.get("safety@example.edu", {})
        check("the bursar message folds only bursar",
              "bursar@example.edu x2" in bursar_entry.get("message", "")
              and "safety@example.edu" not in bursar_entry.get("message", ""),
              bursar_entry.get("message", "")[:200])
        check("the safety message folds no other sender",
              "Same-sender fold" not in safety_entry.get("message", "")
              and "bursar@example.edu" not in safety_entry.get("message", ""),
              safety_entry.get("message", "")[:200])
        summary = ledger.summary()
        check("the summary counts digest caps",
              summary["digest_counts"].get("important@2026-11-28") == 1,
              str(summary["digest_counts"]))
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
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
    if "--run-archive" in args:
        return _run_archive(args)
    if "--once" in args:
        ledger = PushLedger()
        watcher = ArchiveWatcher()
        scheduler = PushScheduler(ledger, watcher)
        print(json.dumps(scheduler.tick(), ensure_ascii=False, indent=2, default=str))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
