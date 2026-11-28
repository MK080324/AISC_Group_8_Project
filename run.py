#!/usr/bin/env python3
"""Entry point for the AISC runtime.

Run it from the project directory:

    python3 run.py

It stays in the foreground until interrupted (Ctrl-C). This is a prototype
service: it is started by hand and is not registered with launchd, so it
does not come back on its own after a reboot.
"""

import os
import sys

# Make the project importable no matter where the process was started from.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from runtime import server  # noqa: E402


def main() -> int:
    if "--selftest" in sys.argv[1:]:
        from runtime import selftest

        return selftest.main()

    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        sys.stdout.write(__doc__ or "")
        return 0

    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
