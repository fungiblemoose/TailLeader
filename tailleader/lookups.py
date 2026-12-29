"""Finds tail numbers for aircraft that don't have one, one polite request at a time.

Planes overhead come first, then every plane already in the event log, most seen
first. A plane ADSBdb doesn't know is asked about again after RETRY_MISS_AFTER. A
request that fails is not an answer: the plane goes back in line and lookups slow
down until the service answers again.
"""
import asyncio
import logging
import re
import time

from .aircraft_db import LookupFailed, lookup_registration
from .db import hexes_without_registration, recent_lookup_misses, store_lookup_miss, store_registration

PACE = 2.0  # seconds between requests
FIRST_BACKOFF, MAX_BACKOFF = 60.0, 1800.0  # seconds to wait after failures
RETRY_MISS_AFTER = 30 * 24 * 3600
BACKLOG_EVERY = 24 * 3600

# Real 24-bit addresses only. Feeds mark other kinds of track with a leading "~".
_ICAO = re.compile(r"[0-9A-F]{6}")

logger = logging.getLogger(__name__)

# Dicts serve as ordered sets: first in, first out, no duplicates.
_overhead: dict = {}
_backlog: dict = {}
_missed: dict = {}  # hex -> when ADSBdb said it doesn't know it


def request_lookup(hex_code: str):
    """Put an aircraft in line, unless ADSBdb recently said it doesn't know it."""
    if _ICAO.fullmatch(hex_code) and not _recently_missed(hex_code):
        _backlog.pop(hex_code, None)
        _overhead[hex_code] = True


def waiting() -> int:
    return len(_overhead) + len(_backlog)


def _recently_missed(hex_code: str) -> bool:
    return time.time() - _missed.get(hex_code, 0) < RETRY_MISS_AFTER


async def fill_backlog(db_path: str):
    """Line up every logged aircraft that still has no tail."""
    for hex_code in await hexes_without_registration(db_path):
        if hex_code not in _overhead and _ICAO.fullmatch(hex_code) and not _recently_missed(hex_code):
            _backlog[hex_code] = True


async def lookup_next(db_path: str) -> bool:
    """Look up the next aircraft in line. Returns False when the line is empty."""
    queue = _overhead or _backlog
    if not queue:
        return False
    hex_code = next(iter(queue))
    del queue[hex_code]
    try:
        found = await lookup_registration(hex_code)
        if found:
            await store_registration(db_path, hex_code, *found)
        else:
            _missed[hex_code] = time.time()
            await store_lookup_miss(db_path, hex_code)
    except Exception:
        queue[hex_code] = True  # back of the line
        raise
    return True


async def run_lookups(db_path: str):
    backoff = FIRST_BACKOFF
    next_backlog = 0.0
    loaded = False
    while True:
        delay = PACE
        try:
            if not loaded:
                _missed.update(await recent_lookup_misses(db_path, int(time.time()) - RETRY_MISS_AFTER))
                loaded = True
            if time.monotonic() >= next_backlog:
                await fill_backlog(db_path)
                next_backlog = time.monotonic() + BACKLOG_EVERY
                logger.info("%d aircraft waiting for a tail lookup", waiting())
            await lookup_next(db_path)
            backoff = FIRST_BACKOFF
        except LookupFailed as e:
            logger.warning("Tail lookup failed (%s); next try in %d s", e, backoff)
            delay, backoff = backoff, min(backoff * 2, MAX_BACKOFF)
        except Exception:
            logger.exception("Tail lookup error")
            delay = FIRST_BACKOFF
        await asyncio.sleep(delay)
