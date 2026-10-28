#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
from pathlib import Path

MARKERS = {
    b"You are victorious!": b"victory\n",
    b"You are defeated!": b"defeat\n",
}
MAX_MARKER = max(map(len, MARKERS))


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    destination = Path(sys.argv[1])
    destination.parent.mkdir(parents=True, exist_ok=True)
    seen: set[bytes] = set()
    tail = b""
    with destination.open("ab", buffering=0) as output:
        while chunk := os.read(sys.stdin.fileno(), 4096):
            data = tail + chunk
            for marker, record in MARKERS.items():
                if marker in data and marker not in seen:
                    output.write(record)
                    os.fsync(output.fileno())
                    seen.add(marker)
            tail = data[-(MAX_MARKER - 1) :]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
