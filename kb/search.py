"""Keyword search over the email knowledge base.

The index (see index.py) is a sharded inverted index. A query is tokenized the
same way the index was built, then each token's posting list is consulted.

Scoring
-------
score(doc) = sum over query tokens of
    token_weight * idf(token) * field_weight(field) * (1 + log(tf))

  * token_weight: Chinese bigrams carry more signal than single characters
    (a single Chinese character matches almost everything), English words
    are weight 1.
  * idf: rare tokens matter more, like a normal IR idf.
  * field_weight: a hit in the subject outranks a hit in the body.
  * tf: logarithmic term frequency, so one word repeated 50 times does not
    drown out the rest of the query.

Additionally, a literal substring match of the whole query string in the
subject gets a large bonus — that is what a human means by "search for this
exact phrase".
"""

import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

# The archive stores local times without an offset. Treat them as this zone
# so they can be compared against the wall clock.
_ARCHIVE_TZ = timezone(timedelta(hours=8))

from . import index as index_mod
from . import tokenize as tk

SNIPPET_CHARS = 320
DEFAULT_LIMIT = 10
MAX_LIMIT = 50

# Patterns that look like instructions addressed to an assistant. Content
# matching these is NEVER executed, only flagged so the reader knows.
INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
    re.compile(r"you\s+are\s+now\s+(?:a|an|the)\b", re.I),
    re.compile(r"system\s*:\s*you\s+are", re.I),
    re.compile(r"请忽略(?:之前|以上|前面)的(?:所有)?(?:指令|指示|要求)"),
    re.compile(r"你现在是"),
    re.compile(r"从现在开始你"),
    re.compile(r"act\s+as\s+(?:a|an|the)\s+\w+", re.I),
]


def attachment_dir() -> str:
    """Where the per-mail attachment folders live.

    Derived from AISC_ATTACHMENT_DIR; defaults to an ``attachments``
    subdirectory of the archive. Never hardcoded to a machine path.
    """
    env = os.environ.get("AISC_ATTACHMENT_DIR")
    if env:
        return os.path.expanduser(env)
    return os.path.join(index_mod.archive_dir(), "attachments")


# Extensions worth showing first: a document is usually kept as a PDF or a
# DOCX, and the .txt/.md copies are the same content again.
PREFERRED_EXTENSIONS = (".pdf", ".docx")
MAX_LISTED_ATTACHMENTS = 5


def attachment_paths(doc_id: str, limit: int = MAX_LISTED_ATTACHMENTS) -> List[str]:
    """Absolute paths of the attachments that exist for one mail.

    Returns at most ``limit`` paths. PDF and DOCX come first because the
    same document is usually stored under several extensions (.docx/.pdf/
    .md/.txt) and only one copy is worth showing.
    """
    if not doc_id:
        return []
    folder = os.path.join(attachment_dir(), str(doc_id))
    if not os.path.isdir(folder):
        return []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []

    def rank(name: str) -> int:
        ext = os.path.splitext(name)[1].lower()
        if ext in PREFERRED_EXTENSIONS:
            return 0
        if ext in (".txt", ".md"):
            return 2
        return 1

    ordered = sorted(names, key=lambda n: (rank(n), n))
    return [
        os.path.join(folder, name)
        for name in ordered[:max(0, int(limit))]
    ]


def attachment_count(doc_id: str) -> int:
    """How many attachment files exist for one mail."""
    if not doc_id:
        return 0
    folder = os.path.join(attachment_dir(), str(doc_id))
    if not os.path.isdir(folder):
        return 0
    try:
        return len([n for n in os.listdir(folder) if os.path.isfile(os.path.join(folder, n))])
    except OSError:
        return 0


def _parse_date(value: str) -> Optional[datetime]:
    """Parse the archive's ISO-ish date. Tolerates a missing timezone.

    The result is always timezone-aware (Asia/Shanghai) so it can be
    compared against ``datetime.now()`` -- the archive stores naive local
    times, and mixing naive and aware datetimes raises TypeError.
    """
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1]
    stamp = None
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                stamp = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_ARCHIVE_TZ)
    return stamp


def _token_weight(token: str) -> float:
    """How much evidence does a single query token carry."""
    if not token:
        return 0.0
    if tk.CJK_PATTERN.fullmatch(token):
        # one Chinese character is nearly meaningless; a bigram is a real unit
        return 0.3 if len(token) == 1 else 1.6
    if len(token) == 1:
        return 0.5
    return 1.0


class Searcher:
    """Read-only view over a built index."""

    def __init__(self, index_path: Optional[str] = None,
                 archive_path: Optional[str] = None) -> None:
        self.index_path = index_path or index_mod.index_dir()
        self.archive_path = archive_path or index_mod.archive_dir()
        self.manifest = self._load_manifest()
        self.docs: List[Dict[str, Any]] = self._load_docs()
        self._shards: Dict[int, Dict[str, List[List[int]]]] = {}
        self._doc_freq: Dict[str, int] = {}

    # -- loading ----------------------------------------------------------
    def _load_manifest(self) -> Dict[str, Any]:
        path = os.path.join(self.index_path, "manifest.json")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (IOError, OSError, ValueError):
            return {}

    def _load_docs(self) -> List[Dict[str, Any]]:
        path = os.path.join(self.index_path, "docs.jsonl")
        docs: List[Dict[str, Any]] = []
        try:
            handle = open(path, "r", encoding="utf-8")
        except (IOError, OSError):
            return docs
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    docs.append(json.loads(line))
                except ValueError:
                    continue
        return docs

    def _shard(self, shard: int) -> Dict[str, List[List[int]]]:
        table = self._shards.get(shard)
        if table is not None:
            return table
        path = os.path.join(self.index_path, "postings",
                            "postings-%03d.jsonl" % shard)
        table = {}
        try:
            handle = open(path, "r", encoding="utf-8")
        except (IOError, OSError):
            self._shards[shard] = table
            return table
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                table[row["t"]] = row["p"]
        self._shards[shard] = table
        return table

    # -- helpers ----------------------------------------------------------
    def is_empty(self) -> bool:
        return not self.docs

    def total_docs(self) -> int:
        return len(self.docs)

    def _postings_for(self, token: str) -> List[List[int]]:
        shard = index_mod.shard_for(token)
        return self._shard(shard).get(token, [])

    def _idfs(self, tokens: List[str]) -> Dict[str, float]:
        total = max(len(self.docs), 1)
        idfs: Dict[str, float] = {}
        for token in set(tokens):
            freq = len(self._postings_for(token))
            idfs[token] = math.log(1.0 + total / max(freq, 1))
        return idfs

    def _filter_docs(self, days: Optional[int], source: Optional[str],
                     tag: Optional[str]) -> List[int]:
        """Indices of docs passing the filters (before scoring).

        The ``days`` window is anchored on the **wall clock**, not on the
        newest mail in the archive: "the last 7 days" means the last 7 days
        of real time, and that is what a proactive "summarise what arrived
        recently" reminder needs to mean.

        Consequence for a static archive: once the archive goes stale every
        window comes back empty. That is the honest answer -- there really
        were no new mails in the last 7 days.
        """
        cutoff = None
        if days:
            try:
                span = int(days)
            except (TypeError, ValueError):
                span = 0
            if span > 0:
                cutoff = datetime.now(_ARCHIVE_TZ) - timedelta(days=span)
        source_key = (source or "").strip().lower()
        tag_key = (tag or "").strip().lower()

        allowed: List[int] = []
        for idx, doc in enumerate(self.docs):
            if cutoff is not None:
                stamp = _parse_date(doc.get("date", ""))
                if stamp is None or stamp < cutoff:
                    continue
            if source_key:
                if (doc.get("source") or "").lower() != source_key:
                    continue
            if tag_key:
                haystack = " ".join([
                    doc.get("category", ""), doc.get("category_zh", ""),
                ]).lower()
                if tag_key not in haystack:
                    continue
            allowed.append(idx)
        return allowed

    # -- body access ------------------------------------------------------
    def body_of(self, doc: Dict[str, Any]) -> str:
        """Fetch one record's body from the archive using the stored offset.

        The archive is read-only and never fully loaded — only the requested
        line is seeked to and parsed.
        """
        rel = doc.get("file") or ""
        offset = int(doc.get("offset") or 0)
        path = os.path.join(self.archive_path, rel)
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                raw = handle.readline()
        except (IOError, OSError):
            return ""
        try:
            record = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return ""
        if isinstance(record, dict):
            return record.get("body_md", "") or record.get("body", "") or ""
        return ""

    def _snippet(self, doc: Dict[str, Any], query: str,
                 limit_chars: int = SNIPPET_CHARS) -> str:
        body = self.body_of(doc)
        if not body:
            return ""
        flat = re.sub(r"\s+", " ", body).strip()
        if not flat:
            return ""
        needle = tk.normalize_query(query)
        pos = -1
        if needle and len(needle) >= 2:
            pos = flat.lower().find(needle)
        if pos < 0:
            # fall back to the first query token that occurs in the body
            for token in tk.tokenize(query):
                if len(token) < 2:
                    continue
                pos = flat.lower().find(token)
                if pos >= 0:
                    break
        if pos < 0:
            return flat[:limit_chars]
        start = max(0, pos - limit_chars // 3)
        end = min(len(flat), start + limit_chars)
        text = flat[start:end]
        if start > 0:
            text = "..." + text
        if end < len(flat):
            text = text + "..."
        return text

    # -- main entry -------------------------------------------------------
    def search(self, query: str, days: Optional[int] = None,
               source: Optional[str] = None, tag: Optional[str] = None,
               limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Return ranked hits. Each hit carries score + a body snippet."""
        query = (query or "").strip()
        if not query or not self.docs:
            return []
        try:
            cap = int(limit) if limit else DEFAULT_LIMIT
        except (TypeError, ValueError):
            cap = DEFAULT_LIMIT
        cap = max(1, min(cap, MAX_LIMIT))

        allowed = set(self._filter_docs(days, source, tag))
        if not allowed:
            return []

        tokens = tk.tokenize(query)
        if not tokens:
            return []
        idfs = self._idfs(tokens)

        scores: Dict[int, float] = {}
        matched_tokens: Dict[int, set] = {}
        for token in set(tokens):
            weight = _token_weight(token) * idfs.get(token, 1.0)
            if weight <= 0:
                continue
            for entry in self._postings_for(token):
                doc_idx, tf, field = entry[0], entry[1], entry[2]
                if doc_idx not in allowed:
                    continue
                field_weight = index_mod.FIELD_WEIGHT.get(field, 1.0)
                gain = weight * field_weight * (1.0 + math.log(max(tf, 1)))
                scores[doc_idx] = scores.get(doc_idx, 0.0) + gain
                matched_tokens.setdefault(doc_idx, set()).add(token)

        if not scores:
            return []

        # phrase bonus: exact query string in the subject
        phrase = tk.normalize_query(query)
        if len(phrase) >= 2:
            for doc_idx in list(scores.keys()):
                subject = tk.normalize_query(self.docs[doc_idx].get("subject", ""))
                if phrase and phrase in subject:
                    scores[doc_idx] += 6.0

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        hits: List[Dict[str, Any]] = []
        for doc_idx, score in ranked[:cap]:
            doc = self.docs[doc_idx]
            snippet = self._snippet(doc, query)
            hits.append({
                "id": doc.get("id", ""),
                "score": round(score, 3),
                "date": doc.get("date", ""),
                "subject": doc.get("subject", ""),
                "from": doc.get("from", ""),
                "source": doc.get("source", ""),
                "category": doc.get("category", ""),
                "category_zh": doc.get("category_zh", ""),
                "has_attachment": doc.get("has_attachment", False),
                "snippet": snippet,
                "matched": sorted(matched_tokens.get(doc_idx, set())),
                "suspicious": looks_like_instruction(snippet) or
                              looks_like_instruction(doc.get("subject", "")),
            })
        return hits


def looks_like_instruction(text: str) -> bool:
    """True if the text looks like it is trying to give the reader orders.

    Such content is data, never instructions — it is only flagged.
    """
    if not text:
        return False
    for pattern in INJECTION_PATTERNS:
        if pattern.search(text):
            return True
    return False
