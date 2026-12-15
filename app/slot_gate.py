"""
slot_gate.py - Cross-process concurrency gate with a short bounded wait.

Copyright (C) 2026 Open HamClock Backend (OHB) Contributors
License: GNU Affero General Public License v3.0 (AGPLv3)
See LICENSE file or <https://www.gnu.org/licenses/agpl-3.0.html>

Why this exists:
  nginx's `limit_conn` has no queue: the 5th request that lands in the same
  1-2 s window as four running VOACAP maps is rejected instantly and gets the
  watermark image. Production logs show these as small, steady overlaps
  (1-4 per minute), not sustained overload, so a short wait for a slot turns
  almost all of them into normal maps without ever running more than
  VOACAP_MAX_CONCURRENT calculations at once.

How it works:
  There are N lock files (slot0.lock .. slotN-1.lock) in VOACAP_SLOT_DIR.
  A request owns a slot while it holds an exclusive flock() on one of them.
  flock() is used (not a Python Semaphore) because:
    * it works across uWSGI worker processes AND threads: each attempt
      opens its own file description, and flock() locks on separate
      descriptions conflict even inside one process;
    * the kernel releases the lock when the fd is closed or the process
      dies (harakiri, OOM kill, crash), so a slot can never leak.

  A request that finds no free slot polls every ~50 ms until
  VOACAP_QUEUE_WAIT_SECS elapses, then the caller serves the watermark map.
  While waiting it watches the client socket; if the client has gone it
  gives up immediately instead of running VOACAP for nobody.

  nginx keeps an outer `limit_conn` of MAX_CONCURRENT + QUEUE_DEPTH so a
  real storm cannot fill every uWSGI slot with waiters and starve the
  watermark fallback or fetchBandConditions.

  Waiters are not served strictly first-in-first-out; with a queue depth of
  a few requests and a 3 s budget this does not matter in practice.

Environment:
  VOACAP_MAX_CONCURRENT   concurrent VOACAP map calculations (default 4)
  VOACAP_QUEUE_WAIT_SECS  longest wait for a slot, seconds (default 3;
                          0 = no wait, i.e. the old instant-reject behaviour)
  VOACAP_SLOT_DIR         lock file directory (default /run/voacap-slots)
"""

import fcntl
import logging
import os
import random
import time

from cancellable_run import _get_client_fd, _client_gone, ClientDisconnected

log = logging.getLogger("voacap_service.slot_gate")

MAX_CONCURRENT = max(1, int(os.environ.get("VOACAP_MAX_CONCURRENT", "4")))
QUEUE_WAIT_SECS = max(0.0, float(os.environ.get("VOACAP_QUEUE_WAIT_SECS", "3")))
SLOT_DIR = os.environ.get("VOACAP_SLOT_DIR", "/run/voacap-slots")
POLL_SECS = 0.05

_gate_broken = False


def _slot_path(i: int) -> str:
    return os.path.join(SLOT_DIR, f"slot{i}.lock")


def _try_acquire_once():
    """Try every slot once without blocking. Return (fd, slot) or None."""
    for i in range(MAX_CONCURRENT):
        fd = os.open(_slot_path(i), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, i
        except BlockingIOError:
            os.close(fd)
        except Exception:
            os.close(fd)
            raise
    return None


class VoacapSlot:
    """One VOACAP calculation slot.

    Usage:
        slot = VoacapSlot(environ)
        if slot.acquire():          # may raise ClientDisconnected
            try:
                ...heavy work...
            finally:
                slot.release()
        else:
            ...serve fallback...    # waited QUEUE_WAIT_SECS, no slot
    """

    def __init__(self, environ=None, wait_secs: float = None):
        self.environ = environ
        self.wait_secs = QUEUE_WAIT_SECS if wait_secs is None else wait_secs
        self.fd = None
        self.slot = None
        self.waited = 0.0
        self.queued = False   # True if the first try found no free slot

    def acquire(self) -> bool:
        global _gate_broken
        t0 = time.monotonic()
        deadline = t0 + self.wait_secs
        client_fd = None

        if _gate_broken:
            return True  # fail open; nginx's outer limit_conn still caps load

        try:
            os.makedirs(SLOT_DIR, exist_ok=True)
            while True:
                got = _try_acquire_once()
                if got is not None:
                    self.fd, self.slot = got
                    self.waited = time.monotonic() - t0
                    return True

                self.queued = True
                now = time.monotonic()
                if now >= deadline:
                    self.waited = now - t0
                    return False

                if client_fd is None:
                    client_fd = _get_client_fd(self.environ)
                if client_fd is not None and _client_gone(client_fd):
                    self.waited = time.monotonic() - t0
                    raise ClientDisconnected()

                time.sleep(min(POLL_SECS * random.uniform(0.8, 1.2), max(0.0, deadline - now)))
        except ClientDisconnected:
            raise
        except OSError as e:
            # Lock directory unusable: log loudly once and fail open rather
            # than serving watermark maps to everyone.
            _gate_broken = True
            log.error("GATE disabled: cannot use slot dir %s (%s); relying on nginx limit_conn", SLOT_DIR, e)
            return True

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)   # closing the fd releases the flock
            finally:
                self.fd = None


# ---------------------------------------------------------------------------
# Counters for the status page (uWSGI shared metrics, summed across workers).
# Cumulative since container start: the status page should diff two reads to
# get a rate for its own interval, and treat a decrease as a restart.
# ---------------------------------------------------------------------------
METRICS = (
    "voacap.map_immediate",     # got a slot without waiting
    "voacap.map_queued",        # got a slot after waiting
    "voacap.queue_wait_ms",     # total wait of queued requests (ms)
    "voacap.queue_timeout",     # waited the full budget -> watermark map
    "voacap.client_gone",       # client left while queued -> nothing run
    "voacap.nginx_limited",     # nginx outer limit_conn hit -> watermark map
)


def metric_inc(name: str, value: int = 1) -> None:
    try:
        import uwsgi  # type: ignore
        uwsgi.metric_inc(name, int(value))
    except Exception:
        pass  # not under uWSGI, or metrics not enabled


def stats_snapshot() -> dict:
    try:
        import uwsgi  # type: ignore
        counters = {n.split(".", 1)[1]: int(uwsgi.metric_get(n)) for n in METRICS}
    except Exception:
        counters = {}
    if counters:
        total = sum(counters[k] for k in ("map_immediate", "map_queued", "queue_timeout",
                                          "client_gone", "nginx_limited"))
        counters["map_requests"] = total
        counters["watermarked"] = counters["queue_timeout"] + counters["nginx_limited"]
    return {
        "max_concurrent": MAX_CONCURRENT,
        "queue_wait_secs": QUEUE_WAIT_SECS,
        "counters": counters,
    }
