import asyncio
import gzip
import hashlib
import json
import logging
import socket
import sys
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent / "src"))
sys.path.append(str(Path(__file__).parent.parent))

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from database import SensorDB
from config import (
    CLEANUP_DAYS,
    MAX_HISTORY_HOURS,
    READING_INTERVAL_MINUTES,
    WEB_HOST,
    WEB_PORT,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("bme280")

STATIC_DIR = Path(__file__).parent.parent / "static"
INTERVAL_S = READING_INTERVAL_MINUTES * 60
SENSOR_RETRY_S = 60

_db: SensorDB = None

# Bumped whenever a reading is inserted; part of every API cache key, so a
# repeat request between readings is answered from memory (or with a 304)
# without touching SQLite.
_data_version = 0

_state = {
    "started_at": None,
    "sensor_ok": False,
    "last_success": None,
    "last_error": None,
    "consecutive_failures": 0,
    "tasks": [],
}


# ── Response helpers ─────────────────────────────────────────────────────

class _Encoded:
    """A response body held in memory, with its gzip form and ETag."""

    __slots__ = ("body", "gz", "etag", "media_type")

    def __init__(self, body: bytes, media_type: str):
        self.body = body
        self.media_type = media_type
        self.etag = '"%s"' % hashlib.blake2s(body, digest_size=8).hexdigest()
        self.gz = gzip.compress(body, compresslevel=6) if len(body) > 1024 else None


def _send(request: Request, enc: _Encoded, cache_control: str) -> Response:
    headers = {"ETag": enc.etag, "Cache-Control": cache_control, "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == enc.etag:
        return Response(status_code=304, headers=headers)
    if enc.gz is not None and "gzip" in request.headers.get("accept-encoding", ""):
        headers["Content-Encoding"] = "gzip"
        return Response(enc.gz, media_type=enc.media_type, headers=headers)
    return Response(enc.body, media_type=enc.media_type, headers=headers)


class _LRU(OrderedDict):
    def __init__(self, maxsize: int):
        super().__init__()
        self.maxsize = maxsize

    def put(self, key, value):
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.maxsize:
            self.popitem(last=False)


_api_cache = _LRU(maxsize=32)


async def _cached_json(request: Request, key: tuple, compute) -> Response:
    """Serve compute()'s JSON, computing it at most once per data version."""
    full_key = key + (_data_version,)
    enc = _api_cache.get(full_key)
    if enc is None:
        data = await asyncio.to_thread(compute)
        body = json.dumps(data, separators=(",", ":")).encode()
        enc = await asyncio.to_thread(_Encoded, body, "application/json")
        _api_cache.put(full_key, enc)
    # no-cache = "store it, but revalidate every time" (cheap 304 via ETag).
    return _send(request, enc, "no-cache")


# Static assets are read and gzipped once at startup.
_assets: dict[str, _Encoded] = {}


def _load_assets():
    _assets["/"] = _Encoded((STATIC_DIR / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
    for f in sorted((STATIC_DIR / "vendor").glob("*.js")):
        _assets[f"/vendor/{f.name}"] = _Encoded(f.read_bytes(), "application/javascript")


# ── Background loops ─────────────────────────────────────────────────────

def _get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "unknown"


def _record_failure(msg: str) -> None:
    _state["sensor_ok"] = False
    _state["last_error"] = msg
    _state["consecutive_failures"] += 1


async def _sensor_loop(db: SensorDB) -> None:
    # Imported here so the web app (history, health) still runs if the sensor
    # libraries or hardware are unavailable.
    from sensor import BME280Sensor

    global _data_version
    sensor = None
    log.info("Sensor loop started (interval: %d min)", READING_INTERVAL_MINUTES)
    try:
        while True:
            if sensor is None:
                try:
                    sensor = await asyncio.to_thread(BME280Sensor)
                except Exception as e:
                    log.exception("Sensor init failed; retrying in %ds", SENSOR_RETRY_S)
                    _record_failure(f"init: {e}")
                    await asyncio.sleep(SENSOR_RETRY_S)
                    continue
            try:
                reading = await asyncio.to_thread(sensor.read_sensor)
                _data_version = await asyncio.to_thread(
                    db.insert_reading,
                    reading["temperature"],
                    reading["pressure"],
                    reading["humidity"],
                )
                _state.update(sensor_ok=True, last_success=datetime.now(timezone.utc),
                              consecutive_failures=0)
                log.info(
                    "%.2f°C  %.1f%% RH  %.2f hPa",
                    reading["temperature"], reading["humidity"], reading["pressure"],
                )
            except Exception as e:
                log.exception("Failed to read sensor")
                _record_failure(f"read: {e}")
            await asyncio.sleep(INTERVAL_S)
    finally:
        if sensor is not None:
            sensor.close()


async def _cleanup_loop(db: SensorDB) -> None:
    while True:
        await asyncio.sleep(24 * 3600)
        try:
            deleted = await asyncio.to_thread(db.delete_old_readings, CLEANUP_DAYS)
            if deleted:
                log.info("Removed %d readings older than %d days", deleted, CLEANUP_DAYS)
        except Exception:
            log.exception("Cleanup failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _db, _data_version
    _state["started_at"] = datetime.now(timezone.utc)
    _db = await asyncio.to_thread(SensorDB)
    _data_version = await asyncio.to_thread(_db.get_latest_id)
    await asyncio.to_thread(_load_assets)
    _state["tasks"] = [
        asyncio.create_task(_sensor_loop(_db)),
        asyncio.create_task(_cleanup_loop(_db)),
    ]
    log.info("Dashboard: http://%s:%d", _get_local_ip(), WEB_PORT)

    yield

    for t in _state["tasks"]:
        t.cancel()
    await asyncio.gather(*_state["tasks"], return_exceptions=True)
    log.info("Shutdown complete")


app = FastAPI(title="BME280 Environmental Dashboard", lifespan=lifespan)
# FastAPI < 0.93 (Debian bookworm ships 0.92) silently ignores the lifespan=
# kwarg; setting it on the router directly works on old and new versions.
app.router.lifespan_context = lifespan


# ── API ──────────────────────────────────────────────────────────────────

def _current_payload():
    reading = _db.get_latest_reading()
    if reading is None:
        return {"error": "No readings yet", "interval_seconds": INTERVAL_S}
    reading["interval_seconds"] = INTERVAL_S
    reading["first_timestamp"] = _db.get_first_timestamp()
    return reading


def _parse_utc(value: str, name: str) -> datetime:
    """Parse an ISO 8601 timestamp; naive values are taken as UTC."""
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, f"{name}: expected an ISO 8601 timestamp")
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _resolve_range(hours: int | None, start: str | None, end: str | None):
    """Return (start, end) as aware UTC datetimes from either `hours` or `start`/`end`."""
    now = datetime.now(timezone.utc)
    if start is None:
        return now - timedelta(hours=hours or 24), now
    s = _parse_utc(start, "start")
    e = _parse_utc(end, "end") if end else now
    if e <= s:
        raise HTTPException(422, "end must be after start")
    if (e - s) > timedelta(hours=MAX_HISTORY_HOURS):
        raise HTTPException(422, f"range is longer than {MAX_HISTORY_HOURS} hours")
    return s, e


@app.get("/api/current")
async def get_current_reading(request: Request):
    return await _cached_json(request, ("current",), _current_payload)


@app.get("/api/history")
async def get_history(
    request: Request,
    hours: int | None = Query(None, ge=1, le=MAX_HISTORY_HOURS),
    start: str | None = Query(None, description="ISO 8601; overrides hours"),
    end: str | None = Query(None, description="ISO 8601; defaults to now"),
    max_points: int | None = Query(None, ge=10, le=2000),
):
    _resolve_range(hours, start, end)  # validate before touching the cache
    # Relative ranges ("last N hours") are resolved against 'now' at compute time;
    # the data version in the cache key moves them forward with each reading.
    return await _cached_json(
        request, ("history", hours, start, end, max_points),
        lambda: _db.get_history(*_resolve_range(hours, start, end), max_points),
    )


@app.get("/api/export.csv")
async def export_csv(
    hours: int | None = Query(None, ge=1, le=MAX_HISTORY_HOURS),
    start: str | None = None,
    end: str | None = None,
):
    """Raw readings for a range as CSV (timestamps in UTC), streamed in chunks."""
    s, e = _resolve_range(hours, start, end)

    def rows():
        yield "timestamp_utc,temperature_c,humidity_pct,pressure_hpa\n"
        for chunk in _db.iter_raw(s, e):
            yield "".join(f"{t},{tc},{h},{p}\n" for t, tc, h, p in chunk)

    fname = f"bme280_{s:%Y%m%d}-{e:%Y%m%d}.csv"
    return StreamingResponse(
        rows(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/stats")
async def get_stats(request: Request, hours: int = Query(24, ge=1, le=MAX_HISTORY_HOURS)):
    return await _cached_json(
        request, ("stats", hours),
        lambda: _db.get_stats(hours) or {"error": "No data available"},
    )


@app.get("/api/health")
async def health():
    now = datetime.now(timezone.utc)
    latest = await asyncio.to_thread(_db.get_latest_reading)
    age_s = None
    if latest:
        ts = datetime.strptime(latest["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        age_s = int((now - ts).total_seconds())

    tasks = _state["tasks"]
    loop_running = bool(tasks) and not tasks[0].done()
    stale = age_s is None or age_s > 2 * INTERVAL_S + 60
    ok = loop_running and _state["sensor_ok"] and not stale

    last_success = _state["last_success"]
    body = {
        "status": "ok" if ok else "degraded",
        "sensor_loop_running": loop_running,
        "sensor_ok": _state["sensor_ok"],
        "consecutive_failures": _state["consecutive_failures"],
        "last_error": _state["last_error"],
        "last_success": last_success.strftime("%Y-%m-%d %H:%M:%S") if last_success else None,
        "last_reading": latest["timestamp"] if latest else None,
        "last_reading_age_seconds": age_s,
        "stale": stale,
        "interval_seconds": INTERVAL_S,
        "uptime_seconds": int((now - _state["started_at"]).total_seconds()),
    }
    return JSONResponse(body, status_code=200 if ok else 503,
                        headers={"Cache-Control": "no-store"})


# ── Pages and assets ─────────────────────────────────────────────────────

@app.get("/")
async def dashboard(request: Request):
    return _send(request, _assets["/"], "no-cache")


@app.get("/vendor/{name}")
async def vendor_asset(request: Request, name: str):
    enc = _assets.get(f"/vendor/{name}")
    if enc is None:
        return Response(status_code=404)
    # Vendored files carry their version in the name, so they never change.
    return _send(request, enc, "public, max-age=31536000, immutable")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=WEB_HOST, port=WEB_PORT)
