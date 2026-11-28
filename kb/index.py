"""Index builder for the email knowledge base.

Reads the archive (email_dataset) READ-ONLY and produces a searchable index
under the runtime's own state directory.

Why this layout
---------------
The archive can be hundreds of MB to a few GB, so:
  * we never hold all bodies in memory — the builder streams one JSONL line
    at a time and keeps only token ids;
  * we never copy bodies into the index — the index stores the *byte offset*
    of each record inside the source file, so a snippet can be fetched later
    with a seek + one line read;
  * postings are sharded by token hash so a query only loads the shards it
    actually needs, and the whole postings set does not have to be resident.

Index files (under state/kb_index/ by default):
  manifest.json     build metadata: sources, scanned byte offsets, doc count
  docs.jsonl        one JSON object per email: metadata + source location
  postings-NNN.jsonl  sharded inverted index: token -> [(doc, tf, field)]

Incremental update
------------------
The archive is append-only in practice. For each source file we remember how
many bytes we already scanned plus a checksum of that prefix. On rebuild:
  * file grew and the prefix checksum still matches  -> scan only the tail,
    append new docs and postings (fast path);
  * anything else (file shrank, prefix changed)      -> full rebuild.
"""

import hashlib
import json
import os
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

from . import tokenize as tk

INDEX_VERSION = 1
# Bump when the tokenizer or the token layout changes: an index built with a
# different tokenizer would silently mis-rank, so it must be rebuilt.
TOKENIZER_VERSION = 2
SHARD_COUNT = 16
PREFIX_CHECK_BYTES = 65536

# Field weights: where a token appears matters more than how often.
FIELD_BODY = 1
FIELD_META = 2
FIELD_SUBJECT = 3
FIELD_WEIGHT = {FIELD_BODY: 1.0, FIELD_META: 2.0, FIELD_SUBJECT: 3.0}



# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

def runtime_root() -> str:
    """Directory of the aisc runtime (the parent of this package)."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def archive_dir() -> str:
    """Location of the read-only email archive.

    Derived from AISC_ARCHIVE_DIR; never hardcoded to a machine path.
    """
    env = os.environ.get("AISC_ARCHIVE_DIR")
    if env:
        return os.path.expanduser(env)
    return os.path.join(os.path.expanduser("~"), "innovative", "email_dataset")


def index_dir() -> str:
    """Where the index lives. AISC_KB_INDEX_DIR wins, else <runtime>/state/kb_index."""
    env = os.environ.get("AISC_KB_INDEX_DIR")
    if env:
        return os.path.expanduser(env)
    # Same state directory the rest of the runtime uses: outside the
    # project, so the sync between machines does not overwrite it.
    try:
        from runtime.state import ensure_state_dir

        return os.path.join(ensure_state_dir(), "kb_index")
    except Exception:
        return os.path.join(runtime_root(), "state", "kb_index")


# --------------------------------------------------------------------------
# archive scanning
# --------------------------------------------------------------------------

def find_sources(root: str) -> List[str]:
    """All .jsonl files in the archive, sorted for deterministic builds."""
    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # skip hidden / build scratch dirs, they hold generators not data
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "_build")
        for name in sorted(filenames):
            if name.startswith(".") or not name.endswith(".jsonl"):
                continue
            found.append(os.path.join(dirpath, name))
    return sorted(found)


def shard_for(token: str) -> int:
    """Which postings shard a token belongs to."""
    return _shard_for(token)


def _shard_for(token: str) -> int:
    return zlib.crc32(token.encode("utf-8")) % SHARD_COUNT


def _doc_tokens(doc: Dict[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    """Return (subject_tokens, meta_tokens, body_tokens) as unique token lists."""
    subject = tk.token_set(doc.get("subject", ""))
    meta = tk.token_set(" ".join([
        doc.get("from", ""),
        doc.get("to", ""),
        doc.get("cc", ""),
        doc.get("category", ""),
        doc.get("category_zh", ""),
        doc.get("source", ""),
        doc.get("id", ""),
    ]))
    body = tk.token_set(doc.get("body_md", ""))
    return sorted(subject), sorted(meta), sorted(body)


# --------------------------------------------------------------------------
# builder
# --------------------------------------------------------------------------

class IndexBuilder:
    def __init__(self, archive: str, out_dir: str) -> None:
        self.archive = archive
        self.out_dir = out_dir
        self.manifest_path = os.path.join(out_dir, "manifest.json")
        self.docs_path = os.path.join(out_dir, "docs.jsonl")
        self.postings_dir = os.path.join(out_dir, "postings")

    # -- manifest ---------------------------------------------------------
    def load_manifest(self) -> Dict[str, Any]:
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (IOError, OSError, ValueError):
            return {}
        if data.get("version") != INDEX_VERSION:
            return {}
        if data.get("tokenizer_version") != TOKENIZER_VERSION:
            # tokenization changed -> the postings are no longer trustworthy
            return {}
        return data

    def save_manifest(self, manifest: Dict[str, Any]) -> None:
        manifest["updated_at"] = int(time.time())
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)

    # -- postings ---------------------------------------------------------
    def _shard_path(self, shard: int) -> str:
        return os.path.join(self.postings_dir, "postings-%03d.jsonl" % shard)

    def _load_shard(self, shard: int) -> Dict[str, List[List[int]]]:
        """Load one postings shard, merging duplicate token lines (last wins)."""
        path = self._shard_path(shard)
        table: Dict[str, List[List[int]]] = {}
        try:
            handle = open(path, "r", encoding="utf-8")
        except (IOError, OSError):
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
        return table

    def _write_shard(self, shard: int, table: Dict[str, List[List[int]]]) -> None:
        path = self._shard_path(shard)
        with open(path, "w", encoding="utf-8") as handle:
            for token in sorted(table):
                handle.write(json.dumps({"t": token, "p": table[token]},
                                        ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")

    # -- scan -------------------------------------------------------------
    def _scan_file(self, path: str, start_offset: int, doc_base: int,
                   sink) -> Tuple[int, int, str, int]:
        """Scan one source file from start_offset.

        Returns (bytes_scanned_total, docs_added, prefix_checksum, doc_count_total)
        where prefix_checksum is the checksum of the first PREFIX_CHECK_BYTES
        of the file (used to detect non-append changes cheaply).
        """
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(start_offset)
            offset = start_offset
            docs_added = 0
            prefix_hash = ""
            if start_offset == 0:
                handle.seek(0)
                prefix = handle.read(PREFIX_CHECK_BYTES)
                prefix_hash = hashlib.sha256(prefix).hexdigest()
                handle.seek(0)
            while True:
                line = handle.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    # partial last line: do not consume it, wait for more data
                    break
                text = line.decode("utf-8", "replace").strip()
                # the record's body must be read back from the same offset later,
                # so remember where the line STARTS, not where it ends
                line_start = offset
                offset += len(line)
                if not text:
                    continue
                try:
                    doc = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(doc, dict):
                    continue
                record, tokens = self._prepare_doc(doc, path, line_start, len(line))
                sink(record, tokens)
                docs_added += 1
            return offset, docs_added, prefix_hash, doc_base + docs_added

    def _prepare_doc(self, doc: Dict[str, Any], path: str, offset: int,
                     length: int) -> Tuple[Dict[str, Any], Dict[str, List[int]]]:
        subject_tokens, meta_tokens, body_tokens = _doc_tokens(doc)
        record = {
            "id": doc.get("id", ""),
            "date": doc.get("date", ""),
            "subject": doc.get("subject", ""),
            "from": doc.get("from", ""),
            "to": doc.get("to", ""),
            "cc": doc.get("cc", ""),
            "category": doc.get("category", ""),
            "category_zh": doc.get("category_zh", ""),
            "source": doc.get("source", ""),
            "has_attachment": bool(doc.get("has_attachment", False)),
            "file": os.path.relpath(path, self.archive),
            "offset": offset,
            "length": length,
        }
        counts: Dict[str, List[int]] = {}
        for token in subject_tokens:
            counts[token] = [1, FIELD_SUBJECT]
        for token in meta_tokens:
            if token in counts:
                counts[token][1] = max(counts[token][1], FIELD_META)
            else:
                counts[token] = [1, FIELD_META]
        for token in body_tokens:
            if token in counts:
                counts[token][1] = max(counts[token][1], FIELD_BODY)
                counts[token][0] += 1
            else:
                counts[token] = [1, FIELD_BODY]
        return record, counts

    # -- public API -------------------------------------------------------
    def build(self, force: bool = False) -> Dict[str, Any]:
        """Build or incrementally update the index. Returns a stats dict."""
        os.makedirs(self.postings_dir, exist_ok=True)
        manifest = {} if force else self.load_manifest()
        sources = manifest.get("sources", {})
        # no usable manifest (missing / old version / tokenizer changed) means
        # we cannot trust the existing postings -> start from scratch
        full_rebuild = force or not manifest

        # decide per-file mode: scan from 0 (full) or resume from a byte offset
        plan: List[Tuple[str, str, int]] = []  # (path, key, start_offset)
        for path in find_sources(self.archive):
            key = os.path.relpath(path, self.archive)
            stat = os.stat(path)
            info = sources.get(key)
            start = 0
            if info and not full_rebuild:
                prefix_ok = self._prefix_matches(path, info.get("prefix_sha", ""))
                scanned = int(info.get("scanned_bytes", 0))
                if prefix_ok and stat.st_size >= scanned:
                    # append-only fast path: keep what we have, read the tail
                    start = scanned
                else:
                    # the file changed in place -> everything must be rescanned
                    full_rebuild = True
            plan.append((path, key, start))

        if full_rebuild:
            # wipe shards and docs
            self._reset()
            # every source must be scanned from the beginning
            plan = [(path, key, 0) for path, key, _ in plan]

        # load existing docs (append mode) or start fresh
        doc_records: List[Dict[str, Any]] = []
        if not full_rebuild:
            doc_records = self._load_docs()

        postings: Dict[int, Dict[str, List[List[int]]]] = {}
        docs_added = 0

        def sink(record: Dict[str, Any], counts: Dict[str, List[int]]) -> None:
            doc_index = len(doc_records)
            doc_records.append(record)
            for token, (tf, field) in counts.items():
                shard = _shard_for(token)
                table = postings.get(shard)
                if table is None:
                    table = self._load_shard(shard)
                    postings[shard] = table
                entry = table.get(token)
                if entry is None:
                    table[token] = [[doc_index, tf, field]]
                else:
                    entry.append([doc_index, tf, field])

        new_sources: Dict[str, Any] = {}
        for path, key, start in plan:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
            old = sources.get(key, {})
            if size == start and start > 0:
                # nothing new since the last build
                new_sources[key] = {
                    "scanned_bytes": start,
                    "prefix_sha": old.get("prefix_sha", ""),
                    "doc_count": old.get("doc_count", 0),
                    "size": size,
                }
                continue
            scanned, added, prefix_hash, _ = self._scan_file(path, start, len(doc_records), sink)
            docs_added += added
            new_sources[key] = {
                "scanned_bytes": scanned,
                # on an append-only update the head of the file did not move,
                # so keep the old prefix checksum to stay eligible for the fast path
                "prefix_sha": prefix_hash or old.get("prefix_sha", ""),
                "doc_count": int(old.get("doc_count", 0)) + added,
                "size": size,
            }

        # persist
        with open(self.docs_path, "w", encoding="utf-8") as handle:
            for record in doc_records:
                handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
        for shard, table in postings.items():
            self._write_shard(shard, table)

        manifest = {
            "version": INDEX_VERSION,
            "tokenizer_version": TOKENIZER_VERSION,
            "archive": self.archive,
            "sources": new_sources,
            "doc_count": len(doc_records),
            "docs_added": docs_added,
        }
        self.save_manifest(manifest)
        return manifest

    def _reset(self) -> None:
        if os.path.isdir(self.postings_dir):
            for name in os.listdir(self.postings_dir):
                if name.startswith("postings-"):
                    try:
                        os.remove(os.path.join(self.postings_dir, name))
                    except OSError:
                        pass
        try:
            if os.path.exists(self.docs_path):
                os.remove(self.docs_path)
        except OSError:
            pass

    def _load_docs(self) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        try:
            handle = open(self.docs_path, "r", encoding="utf-8")
        except (IOError, OSError):
            return records
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue
        return records

    def _prefix_matches(self, path: str, expected: str) -> bool:
        if not expected:
            return False
        try:
            with open(path, "rb") as handle:
                prefix = handle.read(PREFIX_CHECK_BYTES)
        except (IOError, OSError):
            return False
        return hashlib.sha256(prefix).hexdigest() == expected
