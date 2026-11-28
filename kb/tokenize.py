"""Tokenizer for the email knowledge base.

Pure stdlib, Python 3.9 compatible.

Design notes (why):
- The archive bodies are mostly English, but the query side must handle Chinese.
  Chinese has no spaces, so we approximate "substring" semantics with
  character bigrams: the bigram set of a query string and the bigram set of a
  document overlap heavily iff the query appears (nearly) verbatim.
  A single Chinese character carries almost no signal, so single-char queries
  are only accepted against cheap metadata fields (subject / category).
- English tokens are lowercased and we additionally index a naive singular
  form (strip trailing "s") so that "invoice" matches "invoices".
"""

import re
from typing import List, Set

CJK_PATTERN = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
# '.' and '@' are excluded on purpose: an address like library@example.edu
# must yield the token "library", otherwise searching the mailbox name of a
# sender would never match.
WORD_PATTERN = re.compile(r"[a-z0-9][a-z0-9'_+#-]*")
SINGULAR_EXCEPTIONS = ("ss", "us", "is")


def is_cjk(text: str) -> bool:
    return bool(CJK_PATTERN.search(text))


def _singular(token: str) -> str:
    """Naive English de-pluralization, used only for matching."""
    if len(token) > 3 and token.endswith("s") and not token.endswith(SINGULAR_EXCEPTIONS):
        return token[:-1]
    return token


def tokenize(text: str) -> List[str]:
    """Return the token list of a text (order preserved, duplicates kept).

    Chinese runs contribute both unigrams and bigrams so that a 1-char query
    can still match a Chinese document when the caller asks for it.
    """
    if not text:
        return []
    lowered = text.lower()
    tokens: List[str] = []
    for match in WORD_PATTERN.finditer(lowered):
        token = match.group(0).strip("._-")
        if not token:
            continue
        tokens.append(token)
        singular = _singular(token)
        if singular != token:
            tokens.append(singular)
    for match in CJK_PATTERN.finditer(lowered):
        run = match.group(0)
        tokens.extend(list(run))
        for i in range(len(run) - 1):
            tokens.append(run[i:i + 2])
    return tokens


def token_set(text: str) -> Set[str]:
    return set(tokenize(text))


def cjk_runs(text: str) -> List[str]:
    """All maximal Chinese substrings of a text."""
    return [m.group(0) for m in CJK_PATTERN.finditer((text or "").lower())]


def normalize_query(text: str) -> str:
    """Lowercase + collapse whitespace, used for substring checks and display."""
    return re.sub(r"\s+", " ", (text or "").strip().lower())
