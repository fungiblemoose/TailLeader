import asyncio
import hmac
import os
import time
import yaml
from fastapi import FastAPI, Query, Request, HTTPException, Depends
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from .db import ensure_db, top_registrations, recent_events, day_records
from .poller import run_poller
from .poller import periodic_lookup_refresher

def load_config() -> dict:
    cfg_path = os.environ.get("TL_CONFIG", os.path.join(os.path.dirname(__file__), "config.yaml"))
    if not os.path.exists(cfg_path):
        # fall back to example
        cfg_path = os.path.join(os.path.dirname(__file__), "config.example.yaml")
    with open(cfg_path, "r") as f:
        return yaml.safe_load(f)

config = load_config()
data_dir = config.get("server", {}).get("data_dir", "./data")
db_path = os.path.join(data_dir, "tailleader.sqlite")

app = FastAPI()


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _system_controls_enabled() -> bool:
    admin_cfg = config.get("admin", {}) or {}
    env_flag = os.environ.get("TL_ENABLE_SYSTEM_CONTROLS")
    if env_flag is not None:
        return _as_bool(env_flag)
    return _as_bool(admin_cfg.get("enable_system_controls"))


def _system_controls_key() -> str:
    env_key = os.environ.get("TL_ADMIN_KEY")
    if env_key:
        return env_key
    admin_cfg = config.get("admin", {}) or {}
    cfg_key = admin_cfg.get("api_key")
    if isinstance(cfg_key, str):
        return cfg_key.strip()
    return ""


def _require_system_controls_access(request: Request):
    if not SYSTEM_CONTROLS_ENABLED:
        raise HTTPException(status_code=403, detail="System controls are disabled")
    if not SYSTEM_CONTROLS_KEY:
        raise HTTPException(status_code=503, detail="Admin key is not configured")
    provided = request.headers.get("x-tailleader-admin-key", "")
    if not provided or not hmac.compare_digest(provided, SYSTEM_CONTROLS_KEY):
        raise HTTPException(status_code=401, detail="Invalid admin key")


SYSTEM_CONTROLS_ENABLED = _system_controls_enabled()
SYSTEM_CONTROLS_KEY = _system_controls_key()


# --- Protections for heavy, unauthenticated "all" report endpoints ---
# These run full-table scans over the events/registry tables. Cap the number of
# rows returned and cache results for a short window so anonymous callers can't
# cheaply spam them and pin the Pi's CPU/disk.
ALL_REPORT_MAX_ROWS = 1000
_REPORT_CACHE_TTL = 30.0  # seconds
_report_cache: dict = {}


def _report_cache_get(key):
    entry = _report_cache.get(key)
    if entry is None:
        return None
    ts, value = entry
    if time.monotonic() - ts > _REPORT_CACHE_TTL:
        _report_cache.pop(key, None)
        return None
    return value


def _report_cache_set(key, value):
    _report_cache[key] = (time.monotonic(), value)


# Backfills are heavy maintenance jobs. Only allow one to run at a time so they
# can't be triggered concurrently and exhaust the box.
_backfill_lock = asyncio.Lock()


async def _backfill_guard():
    """FastAPI dependency: single-flight guard for backfill endpoints.

    Holds the lock for the lifetime of the request and releases it afterward,
    so only one backfill can run at any moment.
    """
    if _backfill_lock.locked():
        raise HTTPException(status_code=409, detail="A backfill job is already running")
    async with _backfill_lock:
        yield


@app.on_event("startup")
async def startup():
    await ensure_db(db_path)
    # start poller
    asyncio.create_task(run_poller(config, db_path))
    # start periodic tail lookup refresher
    asyncio.create_task(periodic_lookup_refresher(db_path))

@app.get("/api/top")
async def api_top(window: str = Query("24h", pattern="^(24h|30d|all)$"), limit: int = 20):
    return await top_registrations(db_path, window, limit)

@app.get("/api/all_registrations")
async def api_all_registrations(
    window: str = Query("all", pattern="^(24h|30d|all)$"),
    limit: int = Query(ALL_REPORT_MAX_ROWS, ge=1, le=ALL_REPORT_MAX_ROWS),
):
    """Return all registrations for a given time window, ranked by frequency"""
    import aiosqlite

    cache_key = ("all_registrations", window, limit)
    cached = _report_cache_get(cache_key)
    if cached is not None:
        return cached

    async with aiosqlite.connect(db_path) as db:
        if window == "24h":
            import time
            since = int(time.time()) - 24 * 3600
            q = (
                "SELECT ar.registration as tail, COUNT(*) as c, MAX(ar.normalized_type) as ntype "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE e.observed_at >= ? AND ar.registration IS NOT NULL "
                "GROUP BY ar.registration ORDER BY c DESC LIMIT ?"
            )
            async with db.execute(q, (since, limit)) as cur:
                rows = await cur.fetchall()
        elif window == "30d":
            import time
            since = int(time.time()) - 30 * 24 * 3600
            q = (
                "SELECT ar.registration as tail, COUNT(*) as c, MAX(ar.normalized_type) as ntype "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE e.observed_at >= ? AND ar.registration IS NOT NULL "
                "GROUP BY ar.registration ORDER BY c DESC LIMIT ?"
            )
            async with db.execute(q, (since, limit)) as cur:
                rows = await cur.fetchall()
        else:  # all
            q = (
                "SELECT ar.registration as tail, COUNT(*) as c, MAX(ar.normalized_type) as ntype "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE ar.registration IS NOT NULL "
                "GROUP BY ar.registration ORDER BY c DESC LIMIT ?"
            )
            async with db.execute(q, (limit,)) as cur:
                rows = await cur.fetchall()

        result = [dict(rank=i+1, registration=tail, count=c, normalized_type=ntype) for i, (tail, c, ntype) in enumerate(rows)]
        _report_cache_set(cache_key, result)
        return result

@app.get("/api/all_aircraft_types")
async def api_all_aircraft_types(window: str = Query("all", pattern="^(24h|30d|all)$"), source: str = Query("events", pattern="^(events|registry)$"), limit: int = Query(ALL_REPORT_MAX_ROWS, ge=1, le=ALL_REPORT_MAX_ROWS)):
    """Return aircraft types ranked by frequency, with normalized type names"""
    import aiosqlite
    import time
    from collections import defaultdict
    from .aircraft_type_normalizer import normalize_aircraft_type

    cache_key = ("all_aircraft_types", window, source, limit)
    cached = _report_cache_get(cache_key)
    if cached is not None:
        return cached

    async with aiosqlite.connect(db_path) as db:
        # Fetch raw manufacturer, aircraft_type, icao_type for normalization
        if source == "registry":
            q = (
                "SELECT manufacturer, aircraft_type, icao_type, COUNT(*) as c "
                "FROM aircraft_registry "
                "WHERE manufacturer IS NOT NULL OR aircraft_type IS NOT NULL OR icao_type IS NOT NULL "
                "GROUP BY manufacturer, aircraft_type, icao_type"
            )
            async with db.execute(q) as cur:
                rows = await cur.fetchall()
        elif window == "24h":
            since = int(time.time()) - 24 * 3600
            q = (
                "SELECT ar.manufacturer, ar.aircraft_type, ar.icao_type, COUNT(*) as c "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE e.observed_at >= ? AND (ar.manufacturer IS NOT NULL OR ar.aircraft_type IS NOT NULL OR ar.icao_type IS NOT NULL) "
                "GROUP BY ar.manufacturer, ar.aircraft_type, ar.icao_type"
            )
            async with db.execute(q, (since,)) as cur:
                rows = await cur.fetchall()
        elif window == "30d":
            since = int(time.time()) - 30 * 24 * 3600
            q = (
                "SELECT ar.manufacturer, ar.aircraft_type, ar.icao_type, COUNT(*) as c "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE e.observed_at >= ? AND (ar.manufacturer IS NOT NULL OR ar.aircraft_type IS NOT NULL OR ar.icao_type IS NOT NULL) "
                "GROUP BY ar.manufacturer, ar.aircraft_type, ar.icao_type"
            )
            async with db.execute(q, (since,)) as cur:
                rows = await cur.fetchall()
        else:  # all
            q = (
                "SELECT ar.manufacturer, ar.aircraft_type, ar.icao_type, COUNT(*) as c "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE ar.manufacturer IS NOT NULL OR ar.aircraft_type IS NOT NULL OR ar.icao_type IS NOT NULL "
                "GROUP BY ar.manufacturer, ar.aircraft_type, ar.icao_type"
            )
            async with db.execute(q) as cur:
                rows = await cur.fetchall()
        
        # Normalize and aggregate counts by normalized type
        type_counts = defaultdict(int)
        for manufacturer, aircraft_type, icao_type, count in rows:
            normalized = normalize_aircraft_type(manufacturer, aircraft_type, icao_type)
            if normalized and normalized != "Unknown":
                type_counts[normalized] += count
        
        # Sort by count descending, clamp to a max, and assign ranks
        sorted_types = sorted(type_counts.items(), key=lambda x: x[1], reverse=True)[:limit]
        result = [dict(rank=i+1, aircraft_type=type_name, count=count) for i, (type_name, count) in enumerate(sorted_types)]
        _report_cache_set(cache_key, result)
        return result


@app.post("/api/backfill_types")
async def api_backfill_types(
    limit: int = Query(500, ge=1, le=5000),
    _auth: None = Depends(_require_system_controls_access),
    _guard: None = Depends(_backfill_guard),
):
    """Backfill aircraft type/manufacturer/icao_type for cached registrations.
    Processes up to `limit` entries missing type info.
    """
    import aiosqlite
    from .aircraft_db import lookup_registration
    from .db import store_registration
    processed = 0
    remaining = 0
    async with aiosqlite.connect(db_path) as db:
        # Count remaining missing type entries
        async with db.execute(
            "SELECT COUNT(*) FROM aircraft_registry WHERE (aircraft_type IS NULL OR aircraft_type = '') AND (manufacturer IS NULL OR manufacturer = '') AND (icao_type IS NULL OR icao_type = '')"
        ) as cur:
            row = await cur.fetchone()
            remaining = int(row[0] or 0)

        # Fetch batch to process
        async with db.execute(
            "SELECT hex FROM aircraft_registry WHERE (aircraft_type IS NULL OR aircraft_type = '') AND (manufacturer IS NULL OR manufacturer = '') AND (icao_type IS NULL OR icao_type = '') LIMIT ?",
            (limit,)
        ) as cur:
            rows = await cur.fetchall()
            for (hex_code,) in rows:
                try:
                    result = await lookup_registration(hex_code)
                    if result:
                        reg, aircraft_type, manufacturer, icao_type = result
                        await store_registration(db_path, hex_code, reg or '', aircraft_type, manufacturer, icao_type)
                        processed += 1
                except Exception:
                    pass

    return {"status": "ok", "processed": processed, "remaining": max(0, remaining - processed)}

@app.post("/api/backfill_types_local")
async def api_backfill_types_local(
    limit: int = Query(10000, ge=1, le=100000),
    _auth: None = Depends(_require_system_controls_access),
    _guard: None = Depends(_backfill_guard),
):
    """Backfill aircraft type/manufacturer/icao_type using local CSV database.
    Scans the local aircraft-db.csv (misnamed .zip) and updates missing entries.
    """
    import aiosqlite
    import csv
    import os
    processed = 0
    data_file = os.path.join(data_dir, "aircraft-db.csv.zip")
    if not os.path.exists(data_file):
        return {"status": "error", "message": "Local aircraft DB CSV not found"}

    # Collect missing hexes
    missing = set()
    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT hex FROM aircraft_registry WHERE (aircraft_type IS NULL OR aircraft_type = '') AND (manufacturer IS NULL OR manufacturer = '') AND (icao_type IS NULL OR icao_type = '')"
        ) as cur:
            rows = await cur.fetchall()
            missing = {row[0].upper() for row in rows}

    if not missing:
        return {"status": "ok", "processed": 0, "remaining": 0}

    # Stream CSV and update matching rows
    try:
        with open(data_file, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if processed >= limit:
                    break
                icao24 = (row.get("icao24") or "").strip().upper()
                if icao24 and icao24 in missing:
                    reg = (row.get("registration") or "").strip().upper()
                    manufacturer = (row.get("manufacturername") or "").strip() or (row.get("manufacturericao") or "").strip()
                    aircraft_type = (row.get("model") or "").strip() or (row.get("typecode") or "").strip()
                    icao_type = (row.get("icaoaircrafttype") or "").strip()
                    # Only update if we have at least one type field
                    if manufacturer or aircraft_type or icao_type:
                        from .db import store_registration
                        await store_registration(db_path, icao24, reg or "", aircraft_type or None, manufacturer or None, icao_type or None)
                        processed += 1
                        # remove from missing to avoid re-processing
                        missing.remove(icao24)
    except Exception as e:
        return {"status": "error", "message": str(e)}

    # Compute remaining after updates
    remaining = len(missing)
    return {"status": "ok", "processed": processed, "remaining": remaining}

@app.post("/api/backfill_normalized")
async def api_backfill_normalized(
    limit: int = Query(10000, ge=1, le=100000),
    _auth: None = Depends(_require_system_controls_access),
    _guard: None = Depends(_backfill_guard),
):
    """Backfill normalized_type column for existing aircraft registry entries.
    Processes up to `limit` entries missing normalized type.
    """
    import aiosqlite
    from .aircraft_type_normalizer import normalize_aircraft_type
    
    processed = 0
    remaining = 0
    
    async with aiosqlite.connect(db_path) as db:
        # Count entries needing normalized type
        async with db.execute(
            "SELECT COUNT(*) FROM aircraft_registry WHERE normalized_type IS NULL AND (manufacturer IS NOT NULL OR aircraft_type IS NOT NULL OR icao_type IS NOT NULL)"
        ) as cur:
            row = await cur.fetchone()
            remaining = int(row[0] or 0)
        
        if remaining == 0:
            return {"status": "ok", "processed": 0, "remaining": 0}
        
        # Fetch batch to process
        async with db.execute(
            "SELECT hex, manufacturer, aircraft_type, icao_type FROM aircraft_registry WHERE normalized_type IS NULL AND (manufacturer IS NOT NULL OR aircraft_type IS NOT NULL OR icao_type IS NOT NULL) LIMIT ?",
            (limit,)
        ) as cur:
            rows = await cur.fetchall()
        
        # Update each row
        for hex_code, manufacturer, aircraft_type, icao_type in rows:
            normalized = normalize_aircraft_type(manufacturer, aircraft_type, icao_type)
            if normalized and normalized != "Unknown":
                await db.execute(
                    "UPDATE aircraft_registry SET normalized_type = ? WHERE hex = ?",
                    (normalized, hex_code)
                )
                processed += 1
        
        await db.commit()
    
    return {"status": "ok", "processed": processed, "remaining": max(0, remaining - processed)}

@app.get("/api/all_aircraft_types")
async def api_all_aircraft_types(window: str = Query("all", pattern="^(24h|30d|all)$"), limit: int = Query(ALL_REPORT_MAX_ROWS, ge=1, le=ALL_REPORT_MAX_ROWS)):
    """Return all aircraft types for a given time window, ranked by frequency"""
    import aiosqlite
    import time

    cache_key = ("all_aircraft_types_v2", window, limit)
    cached = _report_cache_get(cache_key)
    if cached is not None:
        return cached

    async with aiosqlite.connect(db_path) as db:
        if window == "24h":
            since = int(time.time()) - 24 * 3600
            q = (
                "SELECT "
                "CASE "
                "  WHEN ar.manufacturer IS NOT NULL AND ar.aircraft_type IS NOT NULL "
                "    THEN ar.manufacturer || ' ' || ar.aircraft_type "
                "  WHEN ar.icao_type IS NOT NULL "
                "    THEN ar.icao_type "
                "  ELSE 'Unknown' "
                "END as type_display, "
                "COUNT(*) as c "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE e.observed_at >= ? "
                "GROUP BY type_display "
                "HAVING type_display != 'Unknown' "
                "ORDER BY c DESC LIMIT ?"
            )
            async with db.execute(q, (since, limit)) as cur:
                rows = await cur.fetchall()
        elif window == "30d":
            since = int(time.time()) - 30 * 24 * 3600
            q = (
                "SELECT "
                "CASE "
                "  WHEN ar.manufacturer IS NOT NULL AND ar.aircraft_type IS NOT NULL "
                "    THEN ar.manufacturer || ' ' || ar.aircraft_type "
                "  WHEN ar.icao_type IS NOT NULL "
                "    THEN ar.icao_type "
                "  ELSE 'Unknown' "
                "END as type_display, "
                "COUNT(*) as c "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "WHERE e.observed_at >= ? "
                "GROUP BY type_display "
                "HAVING type_display != 'Unknown' "
                "ORDER BY c DESC LIMIT ?"
            )
            async with db.execute(q, (since, limit)) as cur:
                rows = await cur.fetchall()
        else:  # all
            q = (
                "SELECT "
                "CASE "
                "  WHEN ar.manufacturer IS NOT NULL AND ar.aircraft_type IS NOT NULL "
                "    THEN ar.manufacturer || ' ' || ar.aircraft_type "
                "  WHEN ar.icao_type IS NOT NULL "
                "    THEN ar.icao_type "
                "  ELSE 'Unknown' "
                "END as type_display, "
                "COUNT(*) as c "
                "FROM events e "
                "JOIN aircraft_registry ar ON e.hex = ar.hex "
                "GROUP BY type_display "
                "HAVING type_display != 'Unknown' "
                "ORDER BY c DESC LIMIT ?"
            )
            async with db.execute(q, (limit,)) as cur:
                rows = await cur.fetchall()

        result = [dict(rank=i+1, aircraft_type=type_display, count=c) for i, (type_display, c) in enumerate(rows)]
        _report_cache_set(cache_key, result)
        return result

@app.get("/api/recent")
async def api_recent(limit: int = 50):
    return await recent_events(db_path, limit)

@app.get("/api/day_records")
async def api_day_records(limit: int = Query(10, ge=1, le=100)):
    """All-time daily leaderboards: days with the most planes and most aircraft types."""
    return await day_records(db_path, limit)

@app.get("/api/live")
async def api_live():
    """Return currently visible aircraft from the poller cache"""
    from .poller import seen_aircraft
    live = []
    for hex_id, (reg, rssi, lat, lon, track, last_seen) in seen_aircraft.items():
        if lat and lon:  # Only include aircraft with valid positions
            live.append({
                "hex": hex_id,
                "registration": reg,
                "lat": lat,
                "lon": lon,
                "track": track,
                "rssi": rssi,
                "last_seen": last_seen
            })
    return live

@app.get("/api/stats")
async def api_stats():
    """Return system stats (CPU, RAM, temp)"""
    import psutil
    stats = {
        "cpu_percent": round(psutil.cpu_percent(interval=0.1), 1),
        "memory_percent": round(psutil.virtual_memory().percent, 1),
        "memory_used_mb": round(psutil.virtual_memory().used / 1024 / 1024, 0),
        "memory_total_mb": round(psutil.virtual_memory().total / 1024 / 1024, 0),
    }
    
    # Try to get CPU temperature (Raspberry Pi specific)
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            temp_c = int(f.read().strip()) / 1000
            stats["temp_c"] = round(temp_c, 1)
    except:
        stats["temp_c"] = None
    
    return stats

@app.get("/api/lookup_stats")
async def api_lookup_stats():
    """Return tail lookup stats: known tails in registry and pending seen aircraft without tails."""
    import aiosqlite
    from .poller import seen_aircraft
    known = 0
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT COUNT(*) FROM aircraft_registry") as cur:
            row = await cur.fetchone()
            known = row[0] or 0
    pending = sum(1 for _, (reg, *_rest) in seen_aircraft.items() if not reg)
    return {"known": known, "pending": pending}

@app.get("/api/feed_status")
async def api_feed_status():
    """Check status of connected feed services"""
    import subprocess
    import json
    
    services = {
        "fr24": "fr24feed.service",
        "piaware": "piaware.service",
        "adsbexchange": "adsbexchange-feed.service",
    }
    
    status = {}
    for name, service in services.items():
        try:
            result = subprocess.run(
                ["systemctl", "is-active", service],
                capture_output=True,
                text=True,
                timeout=2
            )
            is_active = result.stdout.strip() == "active"
            status[name] = {"online": is_active}
        except Exception as e:
            status[name] = {"online": False}
    
    return status


@app.get("/api/station")
async def api_station():
    """Return feeder station location"""
    # First try config.yaml
    station = config.get("station") or {}
    lat = station.get("latitude")
    lon = station.get("longitude")
    
    # If not in config, try to read from adsbexchange config
    if not lat or not lon:
        try:
            with open('/etc/default/adsbexchange', 'r') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('LATITUDE='):
                        lat = float(line.split('=')[1].strip('"'))
                    elif line.startswith('LONGITUDE='):
                        lon = float(line.split('=')[1].strip('"'))
        except:
            pass
    
    return {
        "latitude": lat,
        "longitude": lon,
        "name": (station.get("name") if station else None) or "ADS-B Station"
    }


@app.get("/api/system_controls")
async def api_system_controls():
    """Return whether restart/reboot controls are enabled."""
    return {"enabled": SYSTEM_CONTROLS_ENABLED}


@app.post("/api/restart_service")
async def restart_service(request: Request):
    """Restart the tailleader systemd service"""
    import subprocess
    _require_system_controls_access(request)
    try:
        subprocess.run(["sudo", "systemctl", "restart", "tailleader.service"], check=True)
        return {"status": "success", "message": "Service restart initiated"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/restart_pi")
async def restart_pi(request: Request):
    """Restart the Raspberry Pi"""
    import subprocess
    _require_system_controls_access(request)
    try:
        subprocess.run(["sudo", "shutdown", "-r", "now"], check=True)
        return {"status": "success", "message": "Pi restart initiated"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# Static frontend
static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")

@app.get("/")
async def index():
    return FileResponse(os.path.join(static_dir, "index.html"))

@app.get("/all-registrations")
async def all_registrations_page():
    return FileResponse(os.path.join(static_dir, "all-registrations.html"))
