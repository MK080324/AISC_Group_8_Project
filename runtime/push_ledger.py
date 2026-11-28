"""The push ledger: one JSONL line per push decision.

Why a ledger and not logs
-------------------------
The reviewer is asked to count things (AC-14 digest per tier per day, AC-15
folded sender, AC-16 no promotions instant, AC-09 urgent latency).  A log is
not countable; a ledger is.  Every entry is a decision the scheduler really
made, written once, never back-filled.

Entry shape (technical plan 3.4)::

    id, kind(instant|digest|weekly), tier, source_email_ids, subjects,
    senders/groups[{key,count,email_ids}], generated_at, arrived_at,
    latency_ms, channel(ledger_only|telegram), corrections[], note

Two rules that need explaining:

* **AC-14 counts digests, not instant pushes.**  ``digest_count()`` only
  looks at ``kind in ("digest","weekly")``.  The urgent instant pushes are
  not capped -- AC-09 needs every urgent mail within 5 minutes.
* **A correction does not break the daily cap.**  Every entry keeps
  ``original_tier``; the cap is counted on that, while the page shows the
  corrected tier.  Otherwise a human tapping "important" on the promotions
  weekly would make the next important digest look like a second one.

The ledger is append-only except for corrections, which rewrite the file
atomically (temp file + ``os.replace``) so a crash cannot leave half a line.
"""

import json
import os
import sys
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

if __name__ == "__main__" and __package__ is None:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import config  # noqa: E402

TIERS = ("urgent", "important", "promotions")
KINDS = ("instant", "digest", "weekly")

_LOCKS: Dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: str) -> threading.RLock:
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def push_dir() -> str:
    value = config.get("AISC_PUSH_DIR")
    if value:
        return os.path.expanduser(str(value))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "state", "push")


def ledger_path() -> str:
    return os.path.join(push_dir(), "ledger.jsonl")


def now_iso(moment: Optional[datetime] = None) -> str:
    return (moment or datetime.now()).isoformat(timespec="seconds")


def _percentile(values: List[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = int(round((len(ordered) - 1) * fraction))
    return ordered[max(0, min(index, len(ordered) - 1))]


class PushLedger(object):
    """JSONL ledger with the query helpers the page and the scheduler need."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = os.path.abspath(path or ledger_path())
        self._lock = _lock_for(self.path)

    # -- reading ------------------------------------------------------------
    def _load(self) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        entries.append(entry)
        except OSError:
            return []
        return entries

    def _write_all(self, entries: List[Dict[str, Any]]) -> None:
        directory = os.path.dirname(self.path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    # -- writing ------------------------------------------------------------
    def _next_id(self, entries: List[Dict[str, Any]]) -> str:
        highest = 0
        for entry in entries:
            raw = str(entry.get("id", ""))
            if raw.startswith("push-"):
                try:
                    highest = max(highest, int(raw[5:]))
                except ValueError:
                    continue
        return "push-%06d" % (highest + 1)

    def append(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Append one decision and return the stored record."""
        with self._lock:
            entries = self._load()
            stored = dict(entry or {})
            if not stored.get("id"):
                stored["id"] = self._next_id(entries)
            if not stored.get("generated_at"):
                stored["generated_at"] = now_iso()
            stored.setdefault("corrections", [])
            stored.setdefault("original_tier", stored.get("tier", "important"))
            stored.setdefault("channel", "ledger_only")
            directory = os.path.dirname(self.path)
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(stored, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            return stored

    def correct(self, entry_id: str, new_tier: str,
                actor: str = "reviewer") -> Dict[str, Any]:
        """One-tap tier correction, recorded with before/after/actor/time."""
        if new_tier not in TIERS:
            return {"ok": False, "error": "bad tier",
                    "message": "tier must be urgent / important / promotions."}
        with self._lock:
            entries = self._load()
            for index, entry in enumerate(entries):
                if str(entry.get("id")) != str(entry_id):
                    continue
                old_tier = str(entry.get("tier", ""))
                if old_tier == new_tier:
                    return {"ok": False, "error": "same tier",
                            "message": "This entry already has that tier."}
                entry.setdefault("corrections", []).append({
                    "at": now_iso(),
                    "from": old_tier,
                    "to": new_tier,
                    "actor": actor or "reviewer",
                })
                entry["tier"] = new_tier
                entries[index] = entry
                self._write_all(entries)
                return {"ok": True, "entry": entry}
        return {"ok": False, "error": "not found",
                "message": "This ledger entry was not found."}

    # -- queries ------------------------------------------------------------
    def entries(self, tier: Optional[str] = None,
                limit: int = 200) -> List[Dict[str, Any]]:
        rows = self._load()
        if tier:
            rows = [row for row in rows if str(row.get("tier")) == tier]
        rows = list(reversed(rows))
        if limit is not None and limit >= 0:
            rows = rows[:limit]
        return rows

    def get(self, entry_id: str) -> Optional[Dict[str, Any]]:
        for entry in self._load():
            if str(entry.get("id")) == str(entry_id):
                return entry
        return None

    def digest_count(self, tier: str, day: str) -> int:
        """Digest/weekly entries for a tier on a day (AC-14's exact count)."""
        count = 0
        for entry in self._load():
            if str(entry.get("kind")) not in ("digest", "weekly"):
                continue
            owner = str(entry.get("original_tier") or entry.get("tier") or "")
            if owner != tier:
                continue
            if str(entry.get("generated_at", ""))[:10] == str(day):
                count += 1
        return count

    def summary(self) -> Dict[str, Any]:
        rows = self._load()
        tier_counts = {tier: 0 for tier in TIERS}
        kind_counts = {kind: 0 for kind in KINDS}
        folded_groups = 0
        folded_emails = 0
        suppressed_notifications = 0
        suppressed_total = 0
        backfilled_entries = 0
        live_entries = 0
        correction_count = 0
        recent_corrections: List[Dict[str, Any]] = []
        days = set()
        digests: List[Dict[str, Any]] = []
        mail_dates: List[str] = []
        urgent_latencies: List[float] = []
        urgent_latencies_live: List[float] = []
        for entry in rows:
            tier = str(entry.get("tier"))
            if tier in tier_counts:
                tier_counts[tier] += 1
            kind = str(entry.get("kind"))
            if kind in kind_counts:
                kind_counts[kind] += 1
            if kind in ("digest", "weekly"):
                digests.append({
                    "tier": str(entry.get("original_tier") or tier),
                    "day": str(entry.get("generated_at", ""))[:10],
                    "kind": kind,
                    "id": entry.get("id"),
                })
            for group in entry.get("groups", []) or entry.get("senders", []) or []:
                try:
                    count = int(group.get("count", 0))
                except (TypeError, ValueError):
                    count = 0
                if count > 1:
                    folded_groups += 1
                    folded_emails += count
            if bool(entry.get("backfilled")):
                backfilled_entries += 1
            else:
                live_entries += 1
            # D-11: two different numbers.
            #   suppressed_notifications -- mails in a >1 group that did
            #     not get their own notification (25 in the demo ledger);
            #   suppressed_total -- every notification a per-mail stream
            #     would have produced, including digest aggregation (45).
            for group in entry.get("groups", []) or entry.get("senders", []) or []:
                try:
                    count = int(group.get("count", 0))
                except (TypeError, ValueError):
                    count = 0
                suppressed_notifications += max(0, count - 1)
            suppressed_total += max(
                0, len(entry.get("source_email_ids", []) or []) - 1)
            corrections = entry.get("corrections", []) or []
            correction_count += len(corrections)
            for correction in corrections:
                if len(recent_corrections) < 10:
                    item = dict(correction)
                    item["entry_id"] = entry.get("id")
                    recent_corrections.append(item)
            day = str(entry.get("generated_at", ""))[:10]
            if day:
                days.add(day)
            coverage = entry.get("coverage", {}) or {}
            if coverage.get("mail_date_min"):
                mail_dates.append(str(coverage["mail_date_min"]))
            if coverage.get("mail_date_max"):
                mail_dates.append(str(coverage["mail_date_max"]))
            if kind == "instant" and tier == "urgent":
                try:
                    latency = float(entry.get("latency_ms", 0))
                except (TypeError, ValueError):
                    latency = 0.0
                for _mail_id in entry.get("source_email_ids", []) or []:
                    urgent_latencies.append(latency)
                    if not bool(entry.get("backfilled")):
                        urgent_latencies_live.append(latency)
        digest_counts: Dict[str, Dict[str, int]] = {}
        for item in digests:
            key = "%s@%s" % (item["tier"], item["day"])
            digest_counts[key] = digest_counts.get(key, 0) + 1
        return {
            "entries": len(rows),
            "tier_counts": tier_counts,
            "kind_counts": kind_counts,
            "digest_counts": digest_counts,
            "digest_entries": digests,
            "folded_groups": folded_groups,
            "folded_emails": folded_emails,
            "mails_in_folded_groups": folded_emails,
            "suppressed_notifications": suppressed_notifications,
            "suppressed_total": suppressed_total,
            "backfilled_entries": backfilled_entries,
            "live_entries": live_entries,
            "latency_basis": "first_observed_to_ledger",
            "corrections": correction_count,
            "recent_corrections": recent_corrections,
            "ledger_days": sorted(days),
            "mail_date_min": min(mail_dates) if mail_dates else None,
            "mail_date_max": max(mail_dates) if mail_dates else None,
            "urgent_samples": len(urgent_latencies),
            "urgent_latency_ms_p95": _percentile(urgent_latencies, 0.95),
            "urgent_latency_ms_max": max(urgent_latencies) if urgent_latencies else None,
            "urgent_latency_ms_p95_live": _percentile(urgent_latencies_live, 0.95),
            "urgent_live_samples": len(urgent_latencies_live),
            "path": self.path,
        }

    def reset(self) -> None:
        with self._lock:
            try:
                os.remove(self.path)
            except OSError:
                pass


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

    root = tempfile.mkdtemp(prefix="aisc_ledger_selftest_",
                            dir=os.path.join(os.path.dirname(os.path.dirname(
                                os.path.abspath(__file__))), "tmp"))
    try:
        ledger = PushLedger(os.path.join(root, "ledger.jsonl"))
        first = ledger.append({
            "kind": "instant", "tier": "urgent",
            "source_email_ids": ["m11-00001"],
            "generated_at": "2026-11-28T09:00:00",
            "latency_ms": 1200,
        })
        check("append assigns an id", first.get("id") == "push-000001",
              str(first.get("id")))
        check("append keeps the original tier",
              first.get("original_tier") == "urgent")
        second = ledger.append({
            "kind": "digest", "tier": "important",
            "source_email_ids": ["m11-00002"],
            "generated_at": "2026-11-28T09:01:00",
        })
        check("second id increments", second.get("id") == "push-000002",
              str(second.get("id")))
        check("entries are newest first",
              [row["id"] for row in ledger.entries()] == ["push-000002", "push-000001"])
        check("digest_count counts digest entries",
              ledger.digest_count("important", "2026-11-28") == 1)
        check("digest_count does not count instant entries",
              ledger.digest_count("urgent", "2026-11-28") == 0)

        corrected = ledger.correct("push-000002", "promotions", actor="reviewer")
        check("correction succeeds", bool(corrected.get("ok")), str(corrected))
        stored = ledger.get("push-000002")
        check("correction changes the tier", stored.get("tier") == "promotions")
        check("correction keeps original_tier for the cap",
              stored.get("original_tier") == "important")
        check("correction is logged",
              stored.get("corrections", [{}])[0].get("from") == "important")
        check("the daily cap still counts the original tier",
              ledger.digest_count("important", "2026-11-28") == 1
              and ledger.digest_count("promotions", "2026-11-28") == 0)
        check("bad correction is refused",
              ledger.correct("push-000002", "nonsense").get("ok") is False)
        summary = ledger.summary()
        check("summary counts entries", summary["entries"] == 2)
        check("summary has the urgent latency sample",
              summary["urgent_samples"] == 1, str(summary["urgent_samples"]))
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
    if "--summary" in args:
        print(json.dumps(PushLedger().summary(), ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
