"""Central PROACTIVE Fyers API rate-limit gate.

Official FYERS Standard plan limits:
  Data APIs             : 5/sec, 50/min, 5,000/day
  Transaction/User APIs : 10/sec, 200/min, 1,00,000/day

We stay well BELOW limits (proactive ceilings):
  data        : 3/sec, 30/min, 3,000/day, max 2 concurrent
  transaction : 6/sec, 120/min, 20,000/day, max 1 concurrent (orders serialized)

All REST calls (broker_fyers._request + contract_pricer._fyers_get) pass
through this synchronized sliding-window queue with enforced pacing.
On HTTP 429 we honor Retry-After, apply cooldown and HALVE the minute ceiling
for the rest of the day (proactive frequency reduction BEFORE hitting 429).
"""
import logging
import threading
import time
from collections import deque

logger = logging.getLogger(__name__)


class _Bucket:
    def __init__(self, name, per_sec, per_min, per_day, max_conc):
        self.name = name
        self.per_sec = per_sec
        self.per_min = per_min
        self.min_cap = per_min          # reduced on 429
        self.per_day = per_day
        self.max_conc = max_conc
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(max_conc)
        self._sec = deque()
        self._min = deque()
        self._day = deque()
        self.cooldown_until = 0.0
        self.r429 = 0

    def _prune(self, now):
        while self._sec and now - self._sec[0] >= 1.0:
            self._sec.popleft()
        while self._min and now - self._min[0] >= 60.0:
            self._min.popleft()
        # Daily window = IST midnight
        ist_day = int((now + 19800) // 86400)
        while self._day and int((self._day[0] + 19800) // 86400) != ist_day:
            self._day.popleft()

    def acquire(self, timeout=12.0) -> bool:
        """Wait in controlled queue until a slot is available. False on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                now = time.time()
                if now < self.cooldown_until:
                    wait = self.cooldown_until - now
                else:
                    self._prune(now)
                    if (len(self._sec) < self.per_sec and
                            len(self._min) < self.min_cap and
                            len(self._day) < self.per_day):
                        self._sec.append(now)
                        self._min.append(now)
                        self._day.append(now)
                        break
                    wait = 0.05
                    if len(self._sec) >= self.per_sec:
                        wait = max(wait, self._sec[0] + 1.0 - now)
                    if len(self._min) >= self.min_cap:
                        wait = max(wait, self._min[0] + 60.0 - now)
                if time.monotonic() >= deadline:
                    return False
            time.sleep(min(max(0.02, wait), 0.25))
        try:
            return bool(self._sem.acquire(timeout=max(0.05, deadline - time.monotonic())))
        except Exception:
            return False

    def release(self):
        try:
            self._sem.release()
        except Exception:
            pass

    def on_429(self, retry_after=None):
        """Honor Retry-After + proactive cooldown & frequency reduction."""
        try:
            ra = float(retry_after) if retry_after is not None else 0.0
        except Exception:
            ra = 0.0
        with self._lock:
            self.r429 += 1
            self.cooldown_until = time.time() + max(ra, 30.0)
            self.min_cap = max(5, int(self.min_cap * 0.5))
        logger.warning("RATE LIMIT 429 [%s] retry_after=%.1fs cooldown=%.1fs min_cap=%d",
                       self.name, ra, max(ra, 30.0), self.min_cap)

    def stats(self):
        with self._lock:
            now = time.time()
            self._prune(now)
            return {"name": self.name, "sec": len(self._sec), "min": len(self._min),
                    "day": len(self._day), "min_cap": self.min_cap,
                    "r429": self.r429, "cooldown_s": max(0, self.cooldown_until - now),
                    "max_conc": self.max_conc}


DATA = _Bucket("data", 3, 30, 3000, 2)
TRANSACTION = _Bucket("transaction", 6, 120, 20000, 1)
_BUCKETS = {"data": DATA, "transaction": TRANSACTION}


def category_for(method: str, path: str) -> str:
    p = str(path or "").lower()
    if "/data/" in p or "/quotes" in p or "/history" in p or "/options-chain" in p:
        return "data"
    return "transaction"


def acquire(category: str, timeout=12.0) -> bool:
    b = _BUCKETS.get(category, TRANSACTION)
    return b.acquire(timeout=timeout)


def release(category: str):
    _BUCKETS.get(category, TRANSACTION).release()


def on_429(category: str, retry_after=None):
    _BUCKETS.get(category, TRANSACTION).on_429(retry_after)


def stats() -> dict:
    return {k: v.stats() for k, v in _BUCKETS.items()}
