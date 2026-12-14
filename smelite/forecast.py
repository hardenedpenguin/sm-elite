"""Daily forecast for the dashboard header.

Location comes from the same ``node_info.ini`` weather settings the node-status
updater uses. The browser Display menu picks Open-Meteo or NWS
(``api.weather.gov``, US). All outbound hosts are allowlisted.
"""

from __future__ import annotations

import asyncio
import configparser
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import aiohttp

log = logging.getLogger("smelite")

NODE_INFO = Path(os.environ.get("SMELITE_NODE_INFO", "/etc/sm-elite/node_info.ini"))
GPS_FIX = Path(os.environ.get("SAYTIME_TMP", "/tmp")) / "saytime-gps-fix.json"
CACHE_TTL = 30 * 60
GEOCODE_TTL = 7 * 24 * 3600
MAX_REDIRECTS = 3
FORECAST_HOSTS = frozenset({
    "api.open-meteo.com",
    "geocoding-api.open-meteo.com",
    "api.weather.gov",
    "nominatim.openstreetmap.org",
})
USER_AGENT = "SM-Elite/0.2 (https://github.com/hardenedpenguin/sm-elite; weather@localhost)"
PLACEHOLDER_CODES = frozenset({"", "00000", "0", "none", "n/a"})
COORD_RE = re.compile(
    r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$"
)
US_ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# WMO weather interpretation codes → short header labels.
_WMO_LABELS = {
    0: "Clear",
    1: "Fair",
    2: "Partly cloudy",
    3: "Cloudy",
    45: "Fog",
    48: "Fog",
    51: "Drizzle",
    53: "Drizzle",
    55: "Drizzle",
    56: "Freezing drizzle",
    57: "Freezing drizzle",
    61: "Rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Freezing rain",
    71: "Snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow",
    80: "Showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Snow showers",
    86: "Snow showers",
    95: "Thunder",
    96: "Thunder",
    99: "Thunder",
}

_cache: dict[str, tuple[float, dict]] = {}
_lock = asyncio.Lock()


def _wmo_label(code: object) -> str:
    try:
        return _WMO_LABELS.get(int(code), "—")
    except (TypeError, ValueError):
        return "—"


def _short_label(text: object) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return "—"
    if len(raw) <= 22:
        return raw
    return raw[:21].rstrip() + "…"


def _read_node_info(path: Path | None = None) -> dict[str, str]:
    target = path or NODE_INFO
    parser = configparser.ConfigParser()
    try:
        read = parser.read(target, encoding="utf-8")
    except OSError as exc:
        log.warning("forecast: could not read %s: %s", target, exc)
        return {}
    if not read or not parser.has_section("general"):
        return {}
    general = parser["general"]
    return {
        "wx_code": general.get("WX_CODE", "").strip(),
        "wx_location": general.get("WX_LOCATION", "").strip(),
        "wx_use_gps": general.get("WX_USE_GPS", "no").strip().lower(),
        "temp_unit": general.get("TEMP_UNIT", "F").strip().upper() or "F",
    }


def _gps_coords() -> tuple[float, float] | None:
    try:
        data = json.loads(GPS_FIX.read_text(encoding="utf-8"))
        lat = float(data["lat"])
        lon = float(data["lon"])
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if abs(lat) < 0.0001 and abs(lon) < 0.0001:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _parse_coords(text: str) -> tuple[float, float] | None:
    match = COORD_RE.match(text or "")
    if not match:
        return None
    lat = float(match.group(1))
    lon = float(match.group(2))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _cache_get(key: str, ttl: float) -> dict | None:
    hit = _cache.get(key)
    if not hit:
        return None
    stamped, payload = hit
    if time.monotonic() - stamped > ttl:
        return None
    return payload


def _cache_put(key: str, payload: dict) -> dict:
    _cache[key] = (time.monotonic(), payload)
    return payload


def _to_unit(temp: float, from_unit: str, to_unit: str) -> float:
    if from_unit == to_unit:
        return temp
    if to_unit == "C":
        return (temp - 32.0) * 5.0 / 9.0
    return (temp * 9.0 / 5.0) + 32.0


def _https_allowlisted(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return (parsed.scheme or "").lower() == "https" and host in FORECAST_HOSTS


async def _get_json(session: aiohttp.ClientSession, url: str) -> dict | None:
    """GET JSON from an allowlisted host; validate every redirect hop before following."""
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if not _https_allowlisted(current):
                log.warning("forecast: refused URL host %s", urlparse(current).hostname)
                return None
            async with session.get(
                current,
                headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json, application/json"},
                allow_redirects=False,
            ) as response:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        log.warning("forecast: redirect without Location from %s", current.split("?", 1)[0])
                        return None
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    log.warning("forecast: %s returned %s", current.split("?", 1)[0], response.status)
                    return None
                if not _https_allowlisted(str(response.url)):
                    log.warning("forecast: refused unexpected host %s", response.url.host)
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, dict) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        log.warning("forecast: request failed: %s", exc)
        return None
    log.warning("forecast: too many redirects for %s", url.split("?", 1)[0])
    return None


async def _geocode_open_meteo(
    session: aiohttp.ClientSession,
    query: str,
) -> tuple[float, float, str] | None:
    url = (
        "https://geocoding-api.open-meteo.com/v1/search"
        f"?name={quote(query)}&count=1&language=en&format=json"
    )
    data = await _get_json(session, url)
    results = data.get("results") if data else None
    if not isinstance(results, list) or not results:
        return None
    row = results[0]
    try:
        lat = float(row["latitude"])
        lon = float(row["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    name = str(row.get("name") or query)
    admin = row.get("admin1")
    if admin:
        name = f"{name}, {admin}"
    return lat, lon, name


async def _get_json_list(session: aiohttp.ClientSession, url: str) -> list | None:
    """Like ``_get_json`` but for endpoints that return a JSON array (Nominatim)."""
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if not _https_allowlisted(current):
                log.warning("forecast: refused URL host %s", urlparse(current).hostname)
                return None
            async with session.get(
                current,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    log.warning("forecast: %s returned %s", current.split("?", 1)[0], response.status)
                    return None
                if not _https_allowlisted(str(response.url)):
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, list) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        log.warning("forecast: request failed: %s", exc)
        return None
    log.warning("forecast: too many redirects for %s", url.split("?", 1)[0])
    return None


async def _geocode_us_zip(
    session: aiohttp.ClientSession,
    zip_code: str,
    label: str = "",
) -> tuple[float, float, str] | None:
    """Resolve a US ZIP via Nominatim when Open-Meteo geocoding is unavailable."""
    postal = zip_code.split("-", 1)[0]
    url = (
        "https://nominatim.openstreetmap.org/search"
        f"?postalcode={quote(postal)}&country=us&format=json&limit=1"
    )
    rows = await _get_json_list(session, url)
    if not rows:
        return None
    row = rows[0]
    if not isinstance(row, dict):
        return None
    try:
        lat = float(row["lat"])
        lon = float(row["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    name = label or str(row.get("display_name") or zip_code).split(",")[0]
    return lat, lon, name


async def _geocode(session: aiohttp.ClientSession, query: str) -> tuple[float, float, str] | None:
    key = f"geo:{query.lower()}"
    cached = _cache_get(key, GEOCODE_TTL)
    if cached:
        return cached["lat"], cached["lon"], cached["name"]
    hit = await _geocode_open_meteo(session, query)
    if not hit and US_ZIP_RE.match(query.strip()):
        # Keep NWS reachable for US ZIPs when Open-Meteo geocoding is down.
        hit = await _geocode_us_zip(session, query.strip())
    if hit:
        _cache_put(key, {"lat": hit[0], "lon": hit[1], "name": hit[2]})
        return hit
    return None


async def _resolve_location(
    session: aiohttp.ClientSession,
    info: dict[str, str],
) -> tuple[float, float, str] | None:
    use_gps = info.get("wx_use_gps", "no") in {"yes", "true", "1"}
    code = (info.get("wx_code") or "").strip()
    label = (info.get("wx_location") or "").strip()

    if use_gps:
        gps = _gps_coords()
        if gps:
            # Never put raw coordinates in the client-facing location string.
            return gps[0], gps[1], label

    coords = _parse_coords(code)
    if coords:
        return coords[0], coords[1], label

    if code.lower() in PLACEHOLDER_CODES:
        if label:
            return await _geocode(session, label)
        return None

    for query in (code, label):
        if not query:
            continue
        hit = await _geocode(session, query)
        if hit:
            return hit
    return None


def _daily_days(daily: dict) -> list[dict]:
    dates = daily.get("time") or []
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    codes = daily.get("weathercode") or daily.get("weather_code") or []
    days: list[dict] = []
    for index, date in enumerate(dates[:7]):
        try:
            high = highs[index]
            low = lows[index]
        except IndexError:
            break
        if high is None or low is None:
            continue
        if not (math.isfinite(float(high)) and math.isfinite(float(low))):
            continue
        code = codes[index] if index < len(codes) else None
        days.append({
            "date": str(date),
            "high": round(float(high)),
            "low": round(float(low)),
            "label": _wmo_label(code),
            "code": int(code) if isinstance(code, (int, float)) and math.isfinite(code) else None,
        })
    return days


def _nws_days(periods: list, unit: str) -> list[dict]:
    """Fold NWS 12-hour periods into up to seven calendar days.

    Daytime and nighttime temps stay separate so a single period does not
    become both the high and the low.
    """
    buckets: OrderedDict[str, dict] = OrderedDict()
    for period in periods:
        if not isinstance(period, dict):
            continue
        start = str(period.get("startTime") or "")
        try:
            when = datetime.fromisoformat(start)
        except ValueError:
            continue
        date = when.date().isoformat()
        if date not in buckets and len(buckets) >= 7:
            break
        bucket = buckets.setdefault(
            date, {"day": None, "night": None, "day_label": "", "night_label": ""}
        )
        temp = period.get("temperature")
        try:
            value = float(temp)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        from_unit = "C" if str(period.get("temperatureUnit") or "F").upper().startswith("C") else "F"
        converted = _to_unit(value, from_unit, unit)
        label = _short_label(period.get("shortForecast") or period.get("name"))
        if period.get("isDaytime"):
            bucket["day"] = converted
            bucket["day_label"] = label
        else:
            bucket["night"] = converted
            if not bucket["night_label"]:
                bucket["night_label"] = label

    days: list[dict] = []
    for date, bucket in buckets.items():
        day = bucket["day"]
        night = bucket["night"]
        if day is None and night is None:
            continue
        high = round(day) if day is not None else None
        low = round(night) if night is not None else None
        days.append({
            "date": date,
            "high": high,
            "low": low,
            "label": bucket["day_label"] or bucket["night_label"] or "—",
            "code": None,
        })
    return days


async def _fetch_open_meteo(
    session: aiohttp.ClientSession,
    lat: float,
    lon: float,
    unit: str,
) -> list[dict] | None:
    temp_unit = "celsius" if unit == "C" else "fahrenheit"
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat:.4f}&longitude={lon:.4f}"
        "&daily=weathercode,temperature_2m_max,temperature_2m_min"
        f"&temperature_unit={temp_unit}&forecast_days=7&timezone=auto"
    )
    data = await _get_json(session, url)
    daily = data.get("daily") if data else None
    if not isinstance(daily, dict):
        return None
    days = _daily_days(daily)
    return days or None


async def _fetch_nws(
    session: aiohttp.ClientSession,
    lat: float,
    lon: float,
    unit: str,
) -> list[dict] | None:
    points = await _get_json(session, f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}")
    props = points.get("properties") if points else None
    if not isinstance(props, dict):
        return None
    forecast_url = props.get("forecast")
    if not isinstance(forecast_url, str) or not forecast_url.startswith("https://"):
        return None
    data = await _get_json(session, forecast_url)
    periods = (data.get("properties") or {}).get("periods") if data else None
    if not isinstance(periods, list):
        return None
    days = _nws_days(periods, unit)
    return days or None


def normalize_provider(value: object) -> str:
    text = str(value or "").strip().lower()
    if text in {"nws", "weather.gov", "api.weather.gov"}:
        return "nws"
    return "open-meteo"


async def fetch_forecast(
    *,
    node_info: Path | None = None,
    session: aiohttp.ClientSession | None = None,
    demo: bool = False,
    provider: str = "open-meteo",
) -> dict:
    """Return ``{ok, days, location, unit, source}`` for the header strip."""
    source = normalize_provider(provider)
    if demo:
        return {
            "ok": True,
            "days": [
                {"date": "2026-12-14", "high": 72, "low": 54, "label": "Partly cloudy", "code": 2},
                {"date": "2026-12-15", "high": 68, "low": 51, "label": "Showers", "code": 80},
                {"date": "2026-12-16", "high": 64, "low": 48, "label": "Rain", "code": 63},
                {"date": "2026-12-17", "high": 70, "low": 52, "label": "Fair", "code": 1},
                {"date": "2026-12-18", "high": 74, "low": 55, "label": "Clear", "code": 0},
                {"date": "2026-12-19", "high": 76, "low": 58, "label": "Fair", "code": 1},
                {"date": "2026-12-20", "high": 73, "low": 56, "label": "Partly cloudy", "code": 2},
            ],
            "location": "Demo",
            "unit": "F",
            "source": "demo",
        }

    info = _read_node_info(node_info)
    unit = "C" if info.get("temp_unit") == "C" else "F"
    cache_key = f"fc:{source}:{info.get('wx_code')}:{info.get('wx_location')}:{info.get('wx_use_gps')}:{unit}"
    cached = _cache_get(cache_key, CACHE_TTL)
    if cached:
        return cached

    async with _lock:
        cached = _cache_get(cache_key, CACHE_TTL)
        if cached:
            return cached

        owns_session = session is None
        if owns_session:
            timeout = aiohttp.ClientTimeout(total=12)
            session = aiohttp.ClientSession(timeout=timeout, trust_env=False)
        assert session is not None
        try:
            resolved = await _resolve_location(session, info)
            if not resolved:
                payload = {"ok": False, "days": [], "location": "", "unit": unit, "source": "none"}
                return _cache_put(cache_key, payload)

            lat, lon, name = resolved
            if source == "nws":
                days = await _fetch_nws(session, lat, lon, unit)
            else:
                days = await _fetch_open_meteo(session, lat, lon, unit)
            if not days:
                payload = {"ok": False, "days": [], "location": name, "unit": unit, "source": "error"}
                return _cache_put(cache_key, payload)

            payload = {
                "ok": True,
                "days": days,
                "location": name,
                "unit": unit,
                "source": source,
            }
            return _cache_put(cache_key, payload)
        finally:
            if owns_session:
                await session.close()
