"""Who is asking, and how often they may."""

import ipaddress
import os
import secrets
import threading
import time
from collections import Counter

from fastapi import HTTPException, Request

# The internet can reach this, through a proxy that this app trusts to name the visitor.
PUBLIC = os.environ.get("KMA_PUBLIC") == "1"
# Without a key, everybody is the operator. That is only fine on your own machine.
OPERATOR_KEY = os.environ.get("KMA_OPERATOR_KEY", "")
if PUBLIC and len(OPERATOR_KEY) < 20:
    raise SystemExit("Set KMA_OPERATOR_KEY to at least 20 random characters before going public.")

READS_PER_MINUTE = 600  # the page alone makes about 140
WRITES_PER_MINUTE = 10


def is_operator(request: Request) -> bool:
    given = request.headers.get("authorization", "").encode()
    return not OPERATOR_KEY or secrets.compare_digest(given, f"Bearer {OPERATOR_KEY}".encode())


def operator_only(request: Request) -> None:
    if not is_operator(request):
        raise HTTPException(401, "Only the operator can do that.")


def address(request: Request) -> str:
    """The visitor's address, or their network for IPv6, where one person has countless addresses."""
    # The last entry is the one our own proxy added. Visitors can type the others.
    given = request.headers.get("x-forwarded-for", "").rpartition(",")[2].strip()
    try:
        ip = ipaddress.ip_address(given)
    except ValueError:
        return "unknown"
    if ip.version == 4:
        return str(ip)
    return str(ip.ipv4_mapped or ipaddress.ip_network((ip, 64), strict=False))


class RateLimit:
    """Counts requests per visitor for a minute, then forgets everybody."""

    def __init__(self):
        self._lock = threading.Lock()
        self._minute = 0
        self._counts = Counter()

    def allows(self, request: Request) -> bool:
        writes = request.method == "POST"
        with self._lock:
            minute = int(time.monotonic() // 60)
            if minute != self._minute:
                self._minute, self._counts = minute, Counter()
            who = (address(request), writes)
            self._counts[who] += 1
            return self._counts[who] <= (WRITES_PER_MINUTE if writes else READS_PER_MINUTE)
