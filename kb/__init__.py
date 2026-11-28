"""Email knowledge base package (side A of the AISC runtime).

Only reads the archive (email_dataset) — never writes to it.
"""

from . import index, search, tokenize  # noqa: F401
