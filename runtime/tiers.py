"""Three-tier mail classification: urgent / important / promotions.

The classification the demo shows has to be **repeatable**, because AC-10
compares a fixed 100-mail label set against the same rule every time.  A
model in the loop would make that comparison depend on the day's sampling
temperature.  So the rules here are deterministic and explainable:

1. ``promotions`` -- the mail's own category says marketing, or it carries
   bulk/promo wording and is not a notice from the user's community.
   Promotions are muted: they only ever appear in the weekly summary.
2. ``urgent`` -- a *certain* deadline within ``AISC_PUSH_URGENT_DEADLINE_DAYS``
   (default 14), from a sender whose domain is trusted.  A tentative date
   can still be urgent when it is in a high-stakes category (academic,
   scholarship, immigration, admin, finance, security) and the mail asks
   for an RSVP, because the reader must reply before the date firms up.
3. ``important`` -- everything else: know it, but it can wait for the daily
   digest.

The sender gate (FR-16 / AC-22) is an **exact domain match**.  A look-alike
such as ``example.edu.attacker.com`` or ``sub.example.edu`` is not trusted
just because it contains the trusted string, and an untrusted sender can
never reach urgent.

Model fallback is **not enabled** (D-26): every rule result has a
confidence of at least 0.7, and the old ``< 0.55`` branch was unreachable.
``classify`` still accepts the keyword for API compatibility and ignores
it; the scheduler and the evaluation are rule-only and reproducible.

Reproducibility note
--------------------
Urgency depends on "today".  Production passes the scheduler clock; the
evaluation command passes ``--now`` explicitly, so the same labels always
get the same predictions.
"""

import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

if __name__ == "__main__" and __package__ is None:  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from runtime import config, extract  # noqa: E402
from runtime.extract import Slot  # noqa: E402

TIER_URGENT = "urgent"
TIER_IMPORTANT = "important"
TIER_PROMOTIONS = "promotions"
TIERS = (TIER_URGENT, TIER_IMPORTANT, TIER_PROMOTIONS)

DEFAULT_URGENT_DEADLINE_DAYS = 14

# Categories where a reply before a still-tentative event matters enough to
# interrupt the reader.  "career" and "campus_events" are deliberately not
# here: a career talk or a sports fixture is worth knowing, not an alarm.
HIGH_STAKES_CATEGORIES = frozenset(
    ["academic", "scholarship", "immigration", "admin", "finance", "security"]
)

# The fallback window for a tentative date with an RSVP.  Longer than the
# certain-deadline window because the date is not final yet.
TENTATIVE_ACTION_DAYS = 30

# Strong commercial wording.  Hits demote a non-marketing mail to promotions
# only when no deadline is present -- an actual "reply by" outranks a sale.
_STRONG_PROMO_WORDS = (
    "sale", "discount", "% off", "percent off", "free trial", "flash sale",
    "clearance", "coupon", "promo code", "unsubscribe", "limited time",
    "last chance", "final hours", "deal of the day", "3 for 2",
    "refer a friend", "gift guide", "student discount", "welcome offer",
    "special offer", "促销", "优惠", "折扣", "特价", "限时", "退订",
)

# Weak bulk wording: only demotes a "misc" mail (a survey/newsletter from a
# campus office), not a social or academic notice.  This is what keeps the
# alumni newsletter important while the cafeteria survey is promotions.
_WEAK_PROMO_WORDS = (
    "newsletter", "survey", "weekly digest", "monthly summary",
    "订阅", "问卷",
)


class TierResult(object):
    """The tier plus why it was chosen (the page shows the reasons)."""

    __slots__ = ("tier", "reasons", "confidence", "deadline", "signals")

    def __init__(self, tier: str, reasons: Optional[List[str]] = None,
                 confidence: float = 0.5,
                 deadline: Optional[Slot] = None,
                 signals: Optional[Dict[str, Any]] = None) -> None:
        self.tier = tier if tier in TIERS else TIER_IMPORTANT
        self.reasons = list(reasons or [])
        self.confidence = confidence
        self.deadline = deadline
        self.signals = dict(signals or {})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "reasons": self.reasons,
            "confidence": self.confidence,
            "deadline": self.deadline.to_dict() if self.deadline else None,
            "signals": self.signals,
        }

    def __repr__(self) -> str:
        return "TierResult(%r, %r)" % (self.tier, self.reasons)


# ---------------------------------------------------------------------------
# sender identity
# ---------------------------------------------------------------------------


def sender_domain(from_header: str) -> str:
    """The lower-case domain of a ``From`` header, exact (no parent matching).

    A malformed header without a mailbox (``From: example.edu`` or
    ``Registry <example.edu>``) returns the empty string.  Treating the raw
    string as a domain is how a bare ``.edu`` name would become trusted.
    """
    value = str(from_header or "").strip()
    if not value:
        return ""
    try:
        from email.utils import parseaddr

        address = parseaddr(value)[1] or value
    except Exception:  # noqa: BLE001 -- a malformed header is not a crash
        address = value
    address = address.strip().strip("<>").strip()
    if "@" not in address:
        return ""
    return address.rsplit("@", 1)[1].strip().strip(">").lower()


def sender_address(from_header: str) -> str:
    """The lower-case mailbox (``alumni@example.edu``) used as fold key."""
    value = str(from_header or "").strip()
    if not value:
        return ""
    try:
        from email.utils import parseaddr

        address = parseaddr(value)[1] or value
    except Exception:  # noqa: BLE001
        address = value
    return address.strip().strip("<>").strip().lower()


def _explicit_trusted() -> Set[str]:
    raw = config.get("AISC_TRUSTED_DOMAINS", "") or ""
    domains: Set[str] = set()
    for part in str(raw).split(","):
        item = part.strip().lower().lstrip("@")
        if item:
            domains.add(item)
    return domains


# D-08: the trusted set is an explicit, maintained allowlist.  It is NOT
# derived from the inbox: a live mailbox would otherwise promote any
# sender whose domain happens to end in ".edu" -- including look-alikes
# such as example-edu.edu -- to trusted on the next scan.  ``records`` is
# kept in the signature for callers that used to pass the archive; it is
# deliberately ignored.
def trusted_domains(records: Optional[List[Dict[str, Any]]] = None,
                    archive_dir: Optional[str] = None) -> Set[str]:
    """The exact domains allowed to reach urgent.

    Only ``AISC_TRUSTED_DOMAINS`` (a comma-separated allowlist) can add a
    domain.  There is no archive-derived fallback and no suffix matching.
    """
    return _explicit_trusted()


def sender_is_trusted(domain: str, trusted: Optional[Set[str]] = None) -> bool:
    """Exact match only -- no suffix/substring matching (AC-22)."""
    value = str(domain or "").strip().lower().lstrip("@")
    if not value:
        return False
    pool = trusted if trusted is not None else trusted_domains()
    return value in pool


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------


def _contains_any(text: str, words: Any) -> List[str]:
    haystack = (text or "").lower()
    return [word for word in words if word and word in haystack]


def _record_text(record: Dict[str, Any]) -> str:
    return "%s\n%s" % (record.get("subject", "") or "",
                       record.get("body_md", "") or record.get("body", "") or "")


def _deadline_days() -> int:
    try:
        return int(config.get("AISC_PUSH_URGENT_DEADLINE_DAYS",
                              DEFAULT_URGENT_DEADLINE_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_URGENT_DEADLINE_DAYS


def _classify_rules(record: Dict[str, Any], now: datetime, deadline_days: int,
                    trusted: Set[str]) -> TierResult:
    subject = str(record.get("subject", "") or "")
    body = str(record.get("body_md", "") or record.get("body", "") or "")
    category = str(record.get("category", "") or "").lower()
    sender = str(record.get("from", "") or "")
    domain = sender_domain(sender)
    is_trusted = sender_is_trusted(domain, trusted)

    text = _record_text(record)
    deadlines = extract.extract_deadlines(text)
    dates = extract.extract_dates(text)
    actions = extract.extract_actions(text)
    action_names = [slot.value for slot in actions]

    reasons: List[str] = []
    if category:
        reasons.append("category=%s" % category)
    reasons.append("sender_domain=%s" % (domain or "unknown"))
    reasons.append("sender_trusted=%s" % ("yes" if is_trusted else "no"))

    deadline_slot = extract.earliest(deadlines, extract.CERTAIN)
    if deadline_slot is None:
        deadline_slot = extract.earliest(deadlines)

    # -- promotions ---------------------------------------------------------
    strong_hits = _contains_any(text, _STRONG_PROMO_WORDS)
    weak_hits = _contains_any(text, _WEAK_PROMO_WORDS)
    if category == "marketing":
        reasons.append("promo_category=marketing")
        return TierResult(TIER_PROMOTIONS, reasons, 0.92, deadline_slot,
                          {"promo_hits": strong_hits + weak_hits})
    if strong_hits and not any(slot.certainty == extract.CERTAIN for slot in deadlines):
        reasons.append("promo_words=%s" % ",".join(strong_hits[:4]))
        return TierResult(TIER_PROMOTIONS, reasons, 0.85, deadline_slot,
                          {"promo_hits": strong_hits})
    if weak_hits and category == "misc" and not deadlines:
        reasons.append("bulk_words=%s" % ",".join(weak_hits[:3]))
        return TierResult(TIER_PROMOTIONS, reasons, 0.78, deadline_slot,
                          {"promo_hits": weak_hits})

    # -- urgent -------------------------------------------------------------
    urgent_reasons: List[str] = []
    if deadline_slot is not None and deadline_slot.certainty == extract.CERTAIN:
        delta = extract.days_until(deadline_slot.value, now)
        if delta is not None and 0 <= delta <= deadline_days:
            urgent_reasons.append("deadline=%s" % deadline_slot.value)
            urgent_reasons.append("deadline_in=%d_days<=%d" % (delta, deadline_days))
    if not urgent_reasons and category in HIGH_STAKES_CATEGORIES:
        rsvp = [name for name in action_names if name in extract.RSVP_ACTIONS]
        if rsvp:
            near = None
            for slot in dates:
                if slot.certainty not in (extract.CERTAIN, extract.TENTATIVE):
                    continue
                delta = extract.days_until(slot.value, now)
                if delta is not None and 0 <= delta <= TENTATIVE_ACTION_DAYS:
                    if near is None or slot.value < near.value:
                        near = slot
            if near is not None:
                urgent_reasons.append("rsvp=%s" % ",".join(rsvp[:3]))
                urgent_reasons.append("event_date=%s" % near.value)
                urgent_reasons.append("date_certainty=%s" % near.certainty)
                if deadline_slot is None:
                    deadline_slot = near

    if urgent_reasons:
        if not is_trusted:
            reasons.extend(urgent_reasons)
            reasons.append("untrusted_sender_capped=important")
            return TierResult(TIER_IMPORTANT, reasons, 0.72, deadline_slot,
                              {"capped_from": TIER_URGENT})
        reasons.extend(urgent_reasons)
        return TierResult(TIER_URGENT, reasons, 0.95, deadline_slot,
                          {"actions": action_names})

    # -- important ----------------------------------------------------------
    if deadline_slot is not None:
        delta = extract.days_until(deadline_slot.value, now)
        reasons.append("deadline=%s" % deadline_slot.value)
        if delta is not None:
            reasons.append("deadline_in=%d_days" % delta)
    if action_names:
        reasons.append("actions=%s" % ",".join(action_names[:4]))
    reasons.append("default=important")
    return TierResult(TIER_IMPORTANT, reasons, 0.7, deadline_slot,
                      {"actions": action_names})


def classify(record: Dict[str, Any],
             now: Optional[datetime] = None,
             deadline_days: Optional[int] = None,
             model_call: Optional[Any] = None,
             trusted: Optional[Set[str]] = None) -> TierResult:
    """Classify one mail record (dict with subject/from/category/body).

    Never raises: a broken rule run falls back to ``important`` -- the
    conservative tier, because it cannot wake the reader and cannot hide a
    real deadline behind a promotions label.
    """
    if not isinstance(record, dict):
        return TierResult(TIER_IMPORTANT, ["classifier_error"],
                          confidence=0.3)
    try:
        current = now or datetime.now()
        days = deadline_days if deadline_days is not None else _deadline_days()
        pool = trusted if trusted is not None else trusted_domains()
        result = _classify_rules(record, current, days, pool)
    except Exception:  # noqa: BLE001 -- the plan's conservative fallback
        return TierResult(TIER_IMPORTANT, ["classifier_error"],
                          confidence=0.3)
    # D-26: no model fallback.  Every rule confidence is >= 0.7, so the
    # old ``< 0.55`` branch was dead code; keeping it made the docs claim
    # a capability that never ran.  ``model_call`` is accepted and
    # deliberately ignored.
    return result


def explain(record: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
    """A JSON-friendly view for the ledger and the page."""
    result = classify(record, **kwargs)
    return result.to_dict()


# ---------------------------------------------------------------------------
# evaluation against a label file (works with 3.3's labels_100.jsonl)
# ---------------------------------------------------------------------------


def _load_jsonl(path: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("_comment"):
                continue
            if isinstance(row, dict) and row.get("_schema"):
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _load_archive(path: str) -> Dict[str, Dict[str, Any]]:
    records: Dict[str, Dict[str, Any]] = {}
    file_path = path
    if os.path.isdir(path):
        file_path = os.path.join(path, "emails.jsonl")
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
                    records[str(record["id"])] = record
    except OSError:
        pass
    return records


def evaluate(labels_path: str, archive_dir: str,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    """Compare the rule tier with ``gold_tier`` (or ``intended_tier``)."""
    labels = _load_jsonl(labels_path)
    archive = _load_archive(archive_dir)
    current = now or datetime.now()
    trusted = trusted_domains(records=list(archive.values()))
    rows: List[Dict[str, Any]] = []
    confusion: Dict[str, Dict[str, int]] = {
        gold: {pred: 0 for pred in TIERS} for gold in TIERS
    }
    misses: List[Dict[str, Any]] = []
    for label in labels:
        mail_id = str(label.get("id") or label.get("email_id") or "")
        gold = str(label.get("gold_tier") or label.get("intended_tier") or "")
        if gold not in TIERS:
            continue
        record = archive.get(mail_id, {})
        merged = dict(record)
        for key in ("subject", "from", "category", "body_md"):
            if label.get(key):
                merged[key] = label[key]
        if not merged.get("body_md") and label.get("body_md"):
            merged["body_md"] = label["body_md"]
        result = classify(merged, now=current, trusted=trusted)
        confusion[gold][result.tier] = confusion[gold].get(result.tier, 0) + 1
        row = {
            "id": mail_id,
            "subject": str(merged.get("subject", "")),
            "gold": gold,
            "predicted": result.tier,
            "reasons": result.reasons,
            "deadline": result.deadline.value if result.deadline else None,
            "correct": result.tier == gold,
        }
        rows.append(row)
        if result.tier != gold and len(misses) < 25:
            misses.append(row)
    correct = sum(1 for row in rows if row["correct"])
    total = len(rows)
    per_class: Dict[str, Dict[str, Any]] = {}
    for gold in TIERS:
        gold_total = sum(confusion[gold].values())
        hit = confusion[gold].get(gold, 0)
        per_class[gold] = {
            "total": gold_total,
            "correct": hit,
            "recall": round(hit / gold_total, 4) if gold_total else None,
        }
    return {
        "labels": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else None,
        "confusion": confusion,
        "per_class": per_class,
        "misses": misses,
        "now": current.isoformat(timespec="seconds"),
        "rows": rows,
    }


def _selftest() -> int:
    failures: List[str] = []

    def check(name: str, condition: bool, detail: str = "") -> bool:
        status = "PASS" if condition else "FAIL"
        print("  [%s] %s%s" % (status, name, (" -- " + detail) if detail else ""))
        if not condition:
            failures.append(name)
        return bool(condition)

    old_env = os.environ.get("AISC_TRUSTED_DOMAINS")
    os.environ["AISC_TRUSTED_DOMAINS"] = "example.edu"
    try:
        now = datetime(2026, 11, 28, 12, 0, 0)

        def record(mail_id: str, subject: str, body: str, category: str,
                   sender: str) -> Dict[str, Any]:
            return {"id": mail_id, "subject": subject, "body_md": body,
                    "category": category, "from": sender}

        urgent = record(
            "m-s1", "Course registration closes 5 December 2026",
            "The online registration window closes on 5 December 2026 at 23:59.",
            "academic", "Registry <registry@example.edu>",
        )
        result = classify(urgent, now=now)
        check("a certain deadline within 14 days is urgent",
              result.tier == TIER_URGENT, str(result.reasons))
        check("the reasons name the deadline",
              any("deadline=" in reason for reason in result.reasons),
              str(result.reasons))

        important = record(
            "m-s2", "Alumni newsletter -- the autumn issue",
            "The autumn issue of the alumni newsletter is out. Nothing needs an answer.",
            "social", "HKUST Alumni Association <alumni@example.edu>",
        )
        check("an informational newsletter is important",
              classify(important, now=now).tier == TIER_IMPORTANT)

        promotions = record(
            "m-s3", "Mid-season sale -- up to 60% off",
            "The sale ends soon. Unsubscribe here.",
            "marketing", "ShopSphere <hello@example-shop.com>",
        )
        check("a marketing mail is promotions",
              classify(promotions, now=now).tier == TIER_PROMOTIONS)

        survey = record(
            "m-s4", "Cafeteria feedback survey",
            "Please fill in a short survey. The results go in the newsletter.",
            "misc", "Campus Services <services@example.edu>",
        )
        check("a campus survey is promotions (bulk, no deadline)",
              classify(survey, now=now).tier == TIER_PROMOTIONS)

        lookalike = record(
            "m-s5", "Course registration closes 5 December 2026",
            "The window closes on 5 December 2026 at 23:59.",
            "academic", "Registry <registry@example.edu.attacker.com>",
        )
        result = classify(lookalike, now=now)
        check("a look-alike domain never reaches urgent",
              result.tier != TIER_URGENT, str(result.reasons))
        check("the look-alike cap is explained",
              any("untrusted_sender" in reason for reason in result.reasons),
              str(result.reasons))

        subdomain = record(
            "m-s6", "Course registration closes 5 December 2026",
            "The window closes on 5 December 2026.",
            "academic", "Registry <registry@sub.example.edu>",
        )
        check("a subdomain of a trusted domain is not trusted by suffix",
              classify(subdomain, now=now).tier != TIER_URGENT)

        check("sender_is_trusted is exact",
              sender_is_trusted("example.edu", {"example.edu"})
              and not sender_is_trusted("example.edu.attacker.com",
                                        {"example.edu"}))
        check("sender_domain parses a display name",
              sender_domain("Registry <registry@example.edu>") == "example.edu")
        check("a From without a mailbox has no domain",
              sender_domain("example.edu") == ""
              and sender_domain("Registry <example.edu>") == "")

        # D-08: a malformed From (no @) must never reach urgent, and the
        # trusted set must not be derived from archive records.
        bare = record(
            "m-s6b", "Course registration closes 5 December 2026",
            "The window closes on 5 December 2026.",
            "academic", "example.edu",
        )
        check("a bare domain in From is not trusted",
              classify(bare, now=now).tier != TIER_URGENT,
              str(classify(bare, now=now).reasons))
        display_only = record(
            "m-s6c", "Course registration closes 5 December 2026",
            "The window closes on 5 December 2026.",
            "academic", "Registry <example.edu>",
        )
        check("a display-name-only From is not trusted",
              classify(display_only, now=now).tier != TIER_URGENT)
        forged = record(
            "m-s6d", "Visa appointment confirmed",
            "Your visa appointment must be confirmed by 5 December 2026.",
            "immigration", "Visa Office <visa@example-edu.edu>",
        )
        check("archive records do not extend the trusted set",
              "example-edu.edu" not in trusted_domains(records=[forged]),
              str(sorted(trusted_domains(records=[forged]))))
        check("the forged .edu look-alike is capped",
              classify(forged, now=now).tier == TIER_IMPORTANT,
              str(classify(forged, now=now).reasons))

        tentative = record(
            "m-s7", "Industrial visit -- tentatively 15 December 2026",
            "The visit is tentatively scheduled for 15 December 2026. "
            "Reply to this message if you cannot come.",
            "academic", "Environmental Engineering <env-dept@example.edu>",
        )
        result = classify(tentative, now=now)
        check("a tentative date plus an RSVP can be urgent",
              result.tier == TIER_URGENT, str(result.reasons))

        far_away = record(
            "m-s8", "Spring partner list",
            "Applications close in the middle of 28 December 2026.",
            "misc", "International Office <intl@example.edu>",
        )
        check("a deadline 30 days away is not urgent",
              classify(far_away, now=now).tier == TIER_IMPORTANT)

        no_action = record(
            "m-s9", "Public lecture on 5 December 2026",
            "A public lecture on 5 December 2026. Open to everybody, no ticket.",
            "campus_events", "Faculty of Science <science@example.edu>",
        )
        check("an event date without a deadline is important",
              classify(no_action, now=now).tier == TIER_IMPORTANT)

        broken = {"id": "m-s10", "body_md": None, "subject": None,
                  "from": None, "category": None}
        check("classify never raises on a malformed record",
              classify(broken, now=now).tier in TIERS)
    finally:
        if old_env is None:
            os.environ.pop("AISC_TRUSTED_DOMAINS", None)
        else:
            os.environ["AISC_TRUSTED_DOMAINS"] = old_env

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
    if "--evaluate" in args:
        index = args.index("--evaluate")
        labels_path = args[index + 1] if index + 1 < len(args) else ""
        archive_dir = str(config.get("AISC_PUSH_ARCHIVE_DIR") or "")
        now = None
        if "--now" in args:
            now_index = args.index("--now")
            if now_index + 1 < len(args):
                now = datetime.fromisoformat(args[now_index + 1])
        if "--archive" in args:
            archive_index = args.index("--archive")
            if archive_index + 1 < len(args):
                archive_dir = args[archive_index + 1]
        report = evaluate(labels_path, archive_dir, now=now)
        print(json.dumps({key: report[key] for key in
                          ("labels", "correct", "accuracy", "per_class",
                           "confusion", "now")}, ensure_ascii=False, indent=2))
        if report["misses"]:
            print("misses:")
            for row in report["misses"]:
                print("  %s gold=%s predicted=%s %s" % (
                    row["id"], row["gold"], row["predicted"],
                    ",".join(row["reasons"])))
        return 0
    if "--classify" in args:
        record = {"subject": "Course registration closes 5 December 2026",
                  "from": "Registry <registry@example.edu>",
                  "category": "academic",
                  "body_md": "The window closes on 5 December 2026 at 23:59."}
        print(json.dumps(explain(record), ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
