"""Simple aircraft registration lookup using multiple sources."""
import httpx
import asyncio
import re
from typing import Optional, Tuple

# In-memory cache: hex -> (registration, aircraft_type, manufacturer, icao_type)
_cache = {}


class LookupFailed(Exception):
    """The lookup service gave no answer. This says nothing about the aircraft, so try again later."""


def normalize_text(text: Optional[str]) -> Optional[str]:
    """Normalize text by converting to uppercase, replacing punctuation with spaces, and stripping whitespace."""
    if not text:
        return None
    text = text.upper()
    text = re.sub(r'[^\w\s]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()

async def lookup_registration(hex_code: str) -> Optional[Tuple[str, Optional[str], Optional[str], Optional[str]]]:
    """
    Look up aircraft registration and type by ICAO hex code.
    Uses ADSBdb database API (free).
    Returns: (registration, aircraft_type, manufacturer, icao_type), or None if ADSBdb
    answered that it doesn't know the aircraft. Raises LookupFailed if it didn't answer.
    """
    hex_code = hex_code.upper()
    
    # Check cache first. It holds only aircraft that were found.
    if get_cached_registration(hex_code):
        return _cache[hex_code]
    
    try:
        # Try ADSBdb aircraft database
        url = f"https://api.adsbdb.com/v0/aircraft/{hex_code.lower()}"
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(url)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                data = r.json()
                # API returns nested structure: response.aircraft
                aircraft = data['response'].get('aircraft') or {}
                reg = aircraft.get('registration') or aircraft.get('regid')
                if reg:
                    reg = reg.strip().upper()
                    # Extract aircraft type information
                    aircraft_type = normalize_text(aircraft.get('type'))
                    manufacturer = normalize_text(aircraft.get('manufacturer'))
                    icao_type = normalize_text(aircraft.get('icao_type'))
                    
                    result = (reg, aircraft_type, manufacturer, icao_type)
                    _cache[hex_code] = result
                    return result
                return None
    except Exception as e:
        raise LookupFailed(f"{type(e).__name__}: {e}") from e
    raise LookupFailed(f"HTTP {r.status_code}")

def get_cached_registration(hex_code: str) -> Optional[str]:
    """Get registration from cache only (non-async). Returns just the registration string."""
    cached = _cache.get(hex_code.upper())
    if isinstance(cached, tuple) and len(cached) == 4:
        return cached[0]
    elif isinstance(cached, str):
        # Migrate old string format to new tuple format in cache
        _cache[hex_code.upper()] = (cached, None, None, None)
        return cached
    else:
        return None

def get_cached_aircraft_data(hex_code: str) -> Optional[Tuple[str, Optional[str], Optional[str], Optional[str]]]:
    """Get full aircraft data from cache only (non-async)."""
    return _cache.get(hex_code.upper())

def load_cache_from_db(registry: dict):
    """Preload cache from database registry.
    registry should be dict of hex -> (registration, aircraft_type, manufacturer, icao_type)
    """
    global _cache
    _cache.update(registry)
