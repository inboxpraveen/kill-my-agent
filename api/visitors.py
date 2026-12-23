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

# How many seconds, and how many requests in that time.
READS = [(60, 2000)]  # one open page makes about 140, and a whole office can share an address
WRITES = [(60, 10), (86400, 300)]


def sent_by_another_page(request: Request) -> bool:
    """True if some other web page made the visitor's browser send this, probably without them knowing."""
    if request.method == "POST" and request.headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
        return True
    # Any domain can be pointed at this machine, and the browser would then take a page there for ours.
    # Without a key nothing else would stop it. With one, a page elsewhere doesn't have the key.
    host = request.headers.get("host", "").lower().split(":")[0]
    return not OPERATOR_KEY and host not in ("localhost", "127.0.0.1")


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
    """Counts requests per visitor for a while, then forgets everybody and starts again."""

    def __init__(self):
        self._lock = threading.Lock()
        self._windows = {}

    def _counts(self, kind: str, seconds: int) -> Counter:
        now = int(time.monotonic() // seconds)
        started, counts = self._windows.get((kind, seconds), (None, None))
        if started != now:
            counts = Counter()
            self._windows[kind, seconds] = now, counts
        return counts

    def allows(self, request: Request) -> bool:
        kind, limits = ("write", WRITES) if request.method == "POST" else ("read", READS)
        who = address(request)
        with self._lock:
            counted = [self._counts(kind, seconds) for seconds, _ in limits]
            if any(counts[who] >= most for counts, (_, most) in zip(counted, limits, strict=True)):
                return False
            for counts in counted:
                counts[who] += 1
            return True
